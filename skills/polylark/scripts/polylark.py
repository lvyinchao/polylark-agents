#!/usr/bin/env python3
"""PolyLark client for Python 3.10+. No dependencies or local credential store."""
import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import wave


MIB = 1024 * 1024
VIDEO = ("speech", "visual", "combined")
MODES = ("document", "image", "audio", *VIDEO)
EXTENSIONS = {"pdf": "document", "docx": "document", "png": "image", "jpg": "image",
              "webp": "image", "wav": "audio", "mp4": "video", "mov": "video"}
LIMITS = {"document": 20, "image": 10, "audio": 6, "video": 200}
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
WAV_HELP = ("Use mono 16 kHz PCM16 WAV up to 180 seconds. If conversion is authorized, "
            "convert locally with ffmpeg -n -i INPUT -vn -ac 1 -ar 16000 -c:a pcm_s16le OUTPUT.wav")


class ClientError(Exception):
    """Only fixed messages or short error codes are safe to print."""


def error_code(data, fallback):
    value = data.get("error") if isinstance(data, dict) else None
    if isinstance(value, dict):
        value = value.get("code")
    return value if isinstance(value, str) and re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]{0,63}", value) else fallback


def read_json(response):
    raw = response.read(MIB + 1)
    if len(raw) > MIB:
        raise ClientError("Response too large")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ClientError("Invalid JSON response") from None
    if not isinstance(data, dict):
        raise ClientError("Invalid response")
    return data


@contextmanager
def request(path, token, body=None, headers=None):
    # HTTPSConnection sends to this host only. No proxy, redirect or retry logic.
    connection = http.client.HTTPSConnection("polylark.com", timeout=180)
    try:
        fields = {"Accept": "application/json", "User-Agent": "polylark-skill/1.0.0", **(headers or {})}
        if token:
            fields["Authorization"] = "Bearer " + token
        connection.request("GET" if body is None else "POST", "/mcp" + path, body, fields)
        with connection.getresponse() as response:
            if not 200 <= response.status < 300:
                message = f"HTTP {response.status}"
                if response.getheader("Content-Type", "").lower().startswith("application/json"):
                    message = error_code(read_json(response), message)
                raise ClientError(message)
            yield response
    finally:
        connection.close()


def tool(token, name, arguments):
    def rpc(method, params, request_id=None, version=None):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if version:
            headers["MCP-Protocol-Version"] = version
        if request_id is not None:
            payload["id"] = request_id
        with request("", token, json.dumps(payload).encode(), headers) as response:
            if request_id is None:
                return
            data = read_json(response)
        if data.get("jsonrpc") != "2.0" or data.get("id") != request_id or not isinstance(data.get("result"), dict):
            raise ClientError("MCP request failed")
        return data["result"]

    init = rpc("initialize", {"protocolVersion": VERSIONS[0], "capabilities": {},
                              "clientInfo": {"name": "polylark-skill", "version": "1.0.0"}}, 1)
    version = init.get("protocolVersion")
    if version not in VERSIONS:
        raise ClientError("Unsupported MCP protocol")
    rpc("notifications/initialized", {}, version=version)
    result = rpc("tools/call", {"name": "polylark_" + name, "arguments": arguments}, 2, version)
    out = result.get("structuredContent")
    if result.get("isError") or not isinstance(out, dict) or "error" in out:
        raise ClientError(error_code(out, "Tool call failed"))
    return out


def check_audio(file):
    try:
        with wave.open(file, "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, 16000, "NONE"):
                raise ClientError(WAV_HELP)
            if not 0 < wav.getnframes() <= 180 * 16000:
                raise ClientError("Audio must be at most 180 seconds and nonempty")
    except (wave.Error, EOFError, ValueError):
        raise ClientError(WAV_HELP) from None
    file.seek(0)


def quote(token, args):
    ext = args.file.suffix.lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    kind = EXTENSIONS.get(ext)
    if not kind:
        if ext in ("mp3", "m4a", "aac", "flac", "opus", "ogg", "aiff") or args.mode == "audio":
            raise ClientError(WAV_HELP)
        raise ClientError("Use PDF, DOCX, JPG, PNG, WebP, WAV, MP4 or MOV")
    mode = args.mode or kind
    if kind == "video" and mode not in VIDEO:
        raise ClientError("Choose --mode speech, visual or combined")
    if kind != "video" and mode != kind:
        raise ClientError("Translation mode does not match file type")
    source = args.source or "auto"
    if kind in ("image", "video"):
        if not re.fullmatch("[a-z]{2,3}", source):
            raise ClientError("Specify --source for images and videos")
    elif source != "auto":
        raise ClientError("Use --source auto for documents and audio")
    targets = args.targets.split(",")
    if (len(set(targets)) != len(targets) or source in targets or len(targets) > (25 if kind == "audio" else 15)
            or any(not re.fullmatch("[a-z]{2,3}", t) for t in targets)):
        raise ClientError("Use distinct comma-separated target language codes different from the source")
    headers = {"Content-Type": "application/octet-stream", "X-Document-Type": ext,
               "X-Translation-Mode": mode, "X-Source": source, "X-Targets": args.targets}
    if args.file.is_symlink() or not args.file.is_file():
        raise ClientError("Choose a regular local file")
    with args.file.open("rb") as file:
        info = os.fstat(file.fileno())
        size = info.st_size
        if not stat.S_ISREG(info.st_mode) or not 0 < size <= LIMITS[kind] * MIB:
            raise ClientError(f"Choose a nonempty {kind} up to {LIMITS[kind]} MiB")
        if kind == "audio":
            check_audio(file)
        part = 8 * MIB if size > 20 * MIB else size
        for start in range(0, size, part):
            end = min(start + part, size)
            chunk = file.read(end - start)
            if len(chunk) != end - start or os.fstat(file.fileno()).st_mtime_ns != info.st_mtime_ns:
                raise ClientError("File changed during upload")
            if part != size:
                headers["Content-Range"] = f"bytes {start}-{end-1}/{size}"
            with request("/upload", token, chunk, headers) as response:
                result = read_json(response)
            if end < size:
                handle = result.get("upload_id")
                if (not isinstance(handle, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{1,4096}", handle)
                        or result.get("received") != end or result.get("total") != size):
                    raise ClientError("Invalid upload acknowledgment")
                headers["X-Upload-Id"] = handle
    if not result.get("quote_id") or type(result.get("credits")) is not int or result["credits"] <= 0:
        raise ClientError(error_code(result, "Invalid quote"))
    return result


def download(token, job, output):
    if os.path.lexists(output):
        raise ClientError("Output already exists")
    with request("/files/" + job, token, headers={"Accept": "application/octet-stream"}) as response:
        if response.status != 200 or response.getheader("Content-Type", "").split(";")[0] != "application/octet-stream":
            raise ClientError("Expected a translated file")
        expected = response.getheader("Content-Length")
        if expected is not None and not re.fullmatch(r"[0-9]{1,12}", expected):
            raise ClientError("Invalid download length")
        # Publish the completed file without replacing any concurrent writer.
        with tempfile.TemporaryDirectory(dir=output.parent) as directory:
            temporary = Path(directory) / "result"
            with temporary.open("xb") as file:
                while block := response.read(256 * 1024):
                    file.write(block)
                length = file.tell()
            if not length or (expected is not None and length != int(expected)):
                raise ClientError("Incomplete download")
            if os.name == "nt":
                temporary.rename(output)  # Windows rejects an existing destination.
            else:
                os.link(temporary, output)
    return {"job_id": job, "output": str(output), "bytes": length}


def run(args, token):
    if args.command == "catalog":
        return tool(None, "catalog", {"mode": args.mode} if args.mode else {})
    # Reject unrelated credentials locally before sending anything.
    if not re.fullmatch(r"plk_[A-Za-z0-9_-]{24}\.[A-Za-z0-9_-]{43}", token):
        raise ClientError("Set POLYLARK_TOKEN privately. Manage access at https://polylark.com/mcp/access")
    if args.command == "balance":
        return tool(token, "balance", {})
    if args.command == "quote":
        return quote(token, args)
    if args.command == "submit":
        if args.confirm_credits <= 0 or not re.fullmatch(r"[A-Za-z0-9._~-]{1,16384}", args.quote_id):
            raise ClientError("Provide a quote ID and its exact positive credit total")
        return tool(token, "submit", {"quote_id": args.quote_id, "confirm_credits": args.confirm_credits})
    if not re.fullmatch(r"j[0-9a-f]{18}", args.job_id):
        raise ClientError("Invalid job ID")
    if args.command == "status":
        return tool(token, "status", {"job_id": args.job_id})
    return download(token, args.job_id, args.output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    catalog = commands.add_parser("catalog", help="Check formats, language pairs and pricing")
    catalog.add_argument("--mode", choices=MODES)
    commands.add_parser("balance", help="Check available credits")
    upload = commands.add_parser("quote", help="Upload a file for a quote without starting translation", allow_abbrev=False)
    upload.add_argument("file", type=Path)
    upload.add_argument("--source", help="Language code, required for images and video")
    upload.add_argument("--targets", required=True, help="Comma-separated codes, e.g. zh,ja")
    upload.add_argument("--mode", choices=MODES, help="Required for videos")
    submit = commands.add_parser("submit", help="Spend credits on an approved quote", allow_abbrev=False)
    submit.add_argument("quote_id")
    submit.add_argument("--confirm-credits", type=int, required=True, help="Exact approved total")
    commands.add_parser("status", help="Check a submitted job").add_argument("job_id")
    save = commands.add_parser("download", help="Save a result to a new local file")
    save.add_argument("job_id")
    save.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    token = os.environ.get("POLYLARK_TOKEN", "")
    try:
        result = run(args, token)
        code = 0
    except ClientError as exc:
        result, code = {"error": str(exc)}, 1
    except (OSError, http.client.HTTPException):
        result, code = {"error": "Network or local file operation failed"}, 1
    if code and args.command == "submit":
        result["advice"] = "Check your PolyLark account before retrying an uncertain submission."
    text = json.dumps(result, ensure_ascii=True)
    print(text.replace(token, "[redacted]") if len(token) >= 16 else text)
    return code


if __name__ == "__main__":
    sys.exit(main())
