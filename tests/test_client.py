"""Offline CLI tests. Run python -B -m unittest discover -s tests."""
from contextlib import redirect_stdout, redirect_stderr
import importlib.util
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave


SCRIPT = Path(__file__).resolve().parents[1] / "skills/polylark/scripts/polylark.py"
spec = importlib.util.spec_from_file_location("polylark", SCRIPT)
pl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pl)
TOKEN = "plk_" + "X" * 24 + "." + "Y" * 43
JOB = "j" + "a" * 18
QUOTE = {"credits": 10, "quote_id": "q_example", "targets": ["zh", "ja"]}


def live_config():
    def mode(kind, formats, sources, mib, **options):
        return {"kind": kind, "formats": formats, "sources": sources, "max_mib": mib,
                "targets": ["en", "zh", "ja"], "max_targets": 3, **options}
    return {"contract": 1, "upload": {"threshold_bytes": 20 * pl.MIB, "chunk_bytes": 8 * pl.MIB},
            "modes": {"document": mode("document", ["pdf", "docx"], ["auto"], 20),
                      "image": mode("image", ["jpg", "webp"], ["en", "zh"], 10),
                      "audio": mode("audio", ["wav"], ["auto"], 6, pcm16_mono_hz=16000, max_seconds=180),
                      "speech": mode("video", ["mp4", "mov"], ["en", "zh"], 200, max_seconds=180),
                      "visual": mode("video", ["mp4", "mov"], ["en", "zh"], 200, max_seconds=180)}}


class Reply(BytesIO):
    def __init__(self, data, status=200, **headers):
        super().__init__(data if isinstance(data, bytes) else json.dumps(data).encode())
        self.status = status
        self.headers = {"Content-Type": "application/json", **headers}

    def getheader(self, key, default=None):
        return self.headers.get(key, default)


def binary(data, length=None):
    return Reply(data, **{"Content-Length": str(len(data) if length is None else length),
                          "Content-Type": "application/octet-stream"})


class ClientTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.responses = []
        self.requests = []
        self.config = live_config()
        self.catalog_gets = 0

        def connection(host, **options):
            self.assertEqual(host, "polylark.com")
            self.assertGreater(options["timeout"], 0)
            fetching = False

            def record(method, path, body, headers):
                nonlocal fetching
                if path == "/mcp/v1/catalog":
                    self.assertEqual((method, body), ("GET", None))
                    self.assertNotIn("Authorization", headers)
                    self.assertEqual(headers["Cache-Control"], "no-cache")
                    self.catalog_gets += 1
                    fetching = True
                    return
                self.requests.append((method, path, body, dict(headers)))

            def reply():
                if fetching:
                    return self.config if isinstance(self.config, Reply) else Reply(self.config)
                if not self.responses:
                    self.fail("Unexpected request")
                response = self.responses.pop(0)
                if isinstance(response, Exception):
                    raise response
                return response

            return type("LocalConnection", (), {"request": staticmethod(record),
                                                  "getresponse": staticmethod(reply),
                                                  "close": staticmethod(lambda: None)})()

        mock = patch.object(pl.http.client, "HTTPSConnection", connection)
        mock.start()
        self.addCleanup(mock.stop)

    def cli(self, *argv, code=0, token=TOKEN):
        stdout, stderr = StringIO(), StringIO()
        with patch.dict(os.environ, {"POLYLARK_TOKEN": token, "HTTPS_PROXY": "http://example.invalid"}):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(pl.main([str(a) for a in argv]), code)
        self.assertNotIn(TOKEN, stdout.getvalue() + stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(self.responses), 0)
        return json.loads(stdout.getvalue())

    def rpc(self, result, error=False):
        self.responses.extend([
            Reply({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}),
            Reply(b"", 202),
            Reply({"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": result, "isError": error}})
        ])

    def test_catalog_never_sends_secret_and_negotiates_version(self):
        self.rpc({"mode": "document"})
        self.assertEqual(self.cli("catalog", "--mode", "document"), {"mode": "document"})
        for method, path, _, headers in self.requests:
            self.assertEqual((method, path), ("POST", "/mcp"))
            self.assertNotIn("Authorization", headers)
        messages = [json.loads(r[2]) for r in self.requests]
        self.assertEqual([m["method"] for m in messages], ["initialize", "notifications/initialized", "tools/call"])
        self.assertNotIn("id", messages[1])
        self.assertEqual(messages[2]["params"], {"name": "polylark_catalog", "arguments": {"mode": "document"}})
        self.assertEqual(self.requests[2][3]["MCP-Protocol-Version"], "2025-06-18")
        self.assertEqual(self.catalog_gets, 0)

    def test_public_catalog_does_not_read_env_and_accepts_new_mode_names(self):
        self.rpc({"mode": "dubbing-v2"})
        original = os.environ.get

        def reject_token(key, default=None):
            if key == "POLYLARK_TOKEN":
                self.fail("Catalog cannot read the token")
            return original(key, default)

        with patch.object(os.environ, "get", reject_token):
            self.cli("catalog", "--mode", "dubbing-v2")
        msg = json.loads(self.requests[0][2])
        self.assertEqual(msg["params"]["clientInfo"]["version"], "1.0.1")
        self.assertEqual(json.loads(self.requests[-1][2])["params"]["arguments"], {"mode": "dubbing-v2"})

    def test_missing_tokens_and_invalid_ids_never_contact_server(self):
        self.cli("balance", code=1, token="")
        self.cli("balance", code=1, token="unrelated-token-for-another-service")
        self.cli("status", JOB, code=1, token=TOKEN + "\n")
        self.cli("download", "https://example.invalid", self.folder / "output", code=1)
        self.cli("submit", "q_example", "--confirm-credits", 0, code=1)
        self.assertFalse(self.requests)

    def test_quote_sends_just_file_bytes_and_language_codes(self):
        path = self.folder / "private-name.pdf"
        path.write_bytes(b"pdf fixture")
        self.responses.append(Reply(QUOTE))
        self.assertEqual(self.cli("quote", path, "--targets", "zh,ja"), QUOTE)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.catalog_gets, 1)
        method, url, body, headers = self.requests[0]
        self.assertEqual((method, url, body), ("POST", "/mcp/upload", path.read_bytes()))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertNotIn(path.name, str(headers))
        self.assertEqual(headers["X-Translation-Mode"], "document")
        self.assertEqual(headers["X-Document-Type"], "pdf")
        self.assertEqual(headers["X-Source"], "auto")
        self.assertEqual(headers["X-Targets"], "zh,ja")
        self.assertNotIn("Content-Range", headers)

    def test_quote_refreshes_format_mode_languages_and_limits_each_time(self):
        path = self.folder / "slides.PPTX"
        path.write_bytes(b"slides")
        args = ["quote", path, "--source", "en-US", "--targets", "pt-BR,zh-Hant"]
        self.cli(*args, code=1)
        spec = self.config["modes"]["slides-v2"] = {
            "kind": "document", "formats": ["pptx"], "sources": ["en-US"], "targets": ["pt-BR", "zh-Hant"],
            "max_mib": 1, "max_targets": 1,
        }
        self.cli(*args, code=1)
        spec["max_targets"] = 2
        self.config["service_url"] = "https://example.invalid/other"
        self.responses.append(Reply({"quote_id": "q_example", "targets": spec["targets"], "credits": 19}))
        self.assertEqual(self.cli(*args)["credits"], 19)
        self.assertEqual(self.requests[0][1], "/mcp/upload")
        self.assertEqual(self.requests[0][3]["X-Translation-Mode"], "slides-v2")
        self.assertEqual(self.requests[0][3]["X-Targets"], "pt-BR,zh-Hant")
        spec["targets"].pop()
        self.cli(*args, code=1)
        spec["targets"].append("zh-Hant")
        path.write_bytes(b"f" * (pl.MIB + 1))
        self.cli(*args, code=1)
        spec["max_mib"] = 2
        self.responses.append(Reply(QUOTE))
        self.cli(*args, "--mode", "slides-v2")
        self.assertEqual((self.catalog_gets, len(self.requests)), (6, 2))

    def test_bad_catalogs_fail_closed_without_credentials_or_file(self):
        path = self.folder / "example.pdf"
        path.write_bytes(b"local")
        for invalid in [None, {}, {"contract": 2}, {"contract": True}, {"modes": []},
                        {"upload": {"chunk_bytes": 0, "threshold_bytes": 50}},
                        {"upload": {"chunk_bytes": 1, "threshold_bytes": 65 * pl.MIB}},
                        {"upload": {"chunk_bytes": "12", "threshold_bytes": 52}},
                        Reply(b"invalid"), Reply({}, 302), Reply({}, 503)]:
            self.config = {**live_config(), **invalid} if isinstance(invalid, dict) and invalid else invalid
            self.cli("quote", path, "--targets", "zh", code=1)
        for field, value in (("targets", "zh"), ("sources", ["auto\n"]), ("max_mib", True),
                             ("max_targets", None), ("kind", {}), ("max_seconds", -1),
                             ("formats", [None]), ("formats", []), ("targets", ["zh", "en\r\n"])):
            self.config = live_config()
            self.config["modes"]["document"][field] = value
            self.cli("quote", path, "--targets", "zh", code=1)
        self.assertFalse(self.requests)

    def test_new_upload_plan_and_unambiguous_video_mode(self):
        path = self.folder / "file.mp4"
        path.write_bytes(b"1234567")
        self.config["modes"].pop("visual")
        self.config["upload"] = {"threshold_bytes": 6, "chunk_bytes": 3}
        self.responses.extend([Reply({"upload_id": "u_1", "received": i, "total": 7}) for i in (3, 6)])
        self.responses.append(Reply(QUOTE))
        self.cli("quote", path, "--source", "en", "--targets", "zh,ja")
        self.assertEqual([r[2] for r in self.requests], [b"123", b"456", b"7"])
        self.assertEqual(self.requests[-1][3]["Content-Range"], "bytes 6-6/7")
        self.assertEqual(self.requests[-1][3]["X-Translation-Mode"], "speech")

    def test_bad_language_and_incompatible_formats_are_local_errors(self):
        image = self.folder / "sample.jpeg"
        image.write_bytes(b"jpg fixture")
        self.cli("quote", image, "--targets", "zh", code=1)
        self.cli("quote", image, "--source", "en", "--targets", "zh,zh", code=1)
        self.cli("quote", image, "--source", "en", "--targets", "en", code=1)
        self.cli("quote", image, "--source", "en", "--targets", "ja", "--mode", "speech", code=1)
        self.cli("quote", image, "--source", "en", "--targets", "ja\r\n", code=1)
        self.cli("quote", "song.mp3", "--targets", "ja", code=1)
        self.assertFalse(self.requests)
        self.responses.append(Reply(QUOTE))
        self.cli("quote", image, "--source", "en", "--targets", "zh,ja")
        self.assertEqual(self.requests[0][3]["X-Document-Type"], "jpg")

    def test_audio_is_checked_before_upload(self):
        path = self.folder / "audio.wav"
        for rate in (48000, 16000):
            with wave.open(str(path), "wb") as f:
                f.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                f.writeframes(b"\0\0" * rate)
            if rate == 48000:
                self.cli("quote", path, "--targets", "zh", code=1)
                self.assertFalse(self.requests)
            else:
                self.responses.append(Reply(QUOTE))
                self.cli("quote", path, "--targets", "zh,ja")
                self.assertEqual(self.requests[0][2], path.read_bytes())
        self.config["modes"]["audio"]["max_seconds"] = 0.5
        self.cli("quote", path, "--targets", "zh", code=1)
        self.assertEqual(len(self.requests), 1)

    def test_video_requires_explicit_mode_and_sequential_chunk_acknowledgements(self):
        path = self.folder / "clip.mp4"
        size = 20 * pl.MIB + 1
        with path.open("wb") as f:
            f.truncate(size)
        args = ["quote", path, "--source", "en", "--targets", "zh,ja"]
        self.cli(*args, code=1)
        self.responses.append(Reply({"received": 1, "total": size, "upload_id": "u_wrong"}))
        self.cli(*args, "--mode", "speech", code=1)
        self.assertEqual(len(self.requests), 1)
        self.requests.clear()
        for index in (1, 2):
            self.responses.append(Reply({"received": index * 8 * pl.MIB, "total": size, "upload_id": f"u_{index}"}))
        self.responses.append(Reply(QUOTE))
        self.assertEqual(self.cli(*args, "--mode", "speech"), QUOTE)
        for i, (_, url, body, headers) in enumerate(self.requests):
            self.assertEqual(url, "/mcp/upload")
            start = i * 8 * pl.MIB
            end = min(start + 8 * pl.MIB, size)
            self.assertEqual(len(body), end - start)
            self.assertEqual(headers["Content-Range"], f"bytes {start}-{end-1}/{size}")
            self.assertEqual(headers.get("X-Upload-Id"), f"u_{i}" if i else None)

    def test_exact_approval_and_no_automatic_submit_retry(self):
        self.rpc({"job_ids": [JOB]})
        self.cli("submit", "q_example", "--confirm-credits", 10)
        params = json.loads(self.requests[2][2])["params"]
        self.assertEqual(params, {"name": "polylark_submit", "arguments": {"quote_id": "q_example", "confirm_credits": 10}})
        self.rpc({})
        self.responses[-1] = TimeoutError(TOKEN)
        result = self.cli("submit", "q_example", "--confirm-credits", 10, code=1)
        self.assertIn("advice", result)
        self.assertEqual(len(self.requests), 6)

    def test_status_tool_and_sanitized_error(self):
        self.rpc({"error": "not_found", "detail": TOKEN}, error=True)
        self.assertEqual(self.cli("status", JOB, code=1), {"error": "not_found"})
        self.assertEqual(json.loads(self.requests[2][2])["params"]["arguments"], {"job_id": JOB})

    def test_redirect_and_error_body_never_reveal_credentials(self):
        self.responses.append(Reply(b"", 307, **{"Location": "https://example.invalid", "Content-Type": "text/html"}))
        self.cli("balance", code=1)
        self.assertEqual(len(self.requests), 1)
        self.responses.append(Reply({"error": "bad header " + TOKEN}, 401))
        self.assertEqual(self.cli("balance", code=1), {"error": "HTTP 401"})

    def test_download_streamed_and_existing_file_preserved(self):
        data = b"a" * (2 * pl.MIB + 99)
        path = self.folder / "translated.pdf"
        self.responses.append(binary(data))
        result = self.cli("download", JOB, path)
        self.assertEqual(result["bytes"], len(data))
        self.assertEqual(self.requests[0][:3], ("GET", "/mcp/files/" + JOB, None))
        self.cli("download", JOB, path, code=1)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(len(self.requests), 1)

    def test_bad_download_leaves_no_partial_files(self):
        for response in [binary(b"abc", 10), binary(b""), Reply({"error": "not_ready"})]:
            self.responses.append(response)
            self.cli("download", JOB, self.folder / "result.pdf", code=1)
            self.assertFalse(list(self.folder.iterdir()))


if __name__ == "__main__":
    unittest.main()
