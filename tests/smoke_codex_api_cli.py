"""Run the real Codex CLI against a loopback Responses fixture using a fake key.

Set REVIEWD_TEST_CODEX and REVIEWD_TEST_CATALOG to the binary and bundled model catalog.
The URL override exists only in this fixture; the shipped runner accepts no endpoint override.
"""

import ctypes
import ctypes.util
import http.server
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from reviewd import cloudron_codex as runner
except ModuleNotFoundError:
    from smoke_codex_routing import runner


class Fixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "zstd":
            library = ctypes.util.find_library("zstd")
            if not library:
                self.send_error(500)
                return
            zstd = ctypes.CDLL(library)
            zstd.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t]
            zstd.ZSTD_decompress.restype = ctypes.c_size_t
            output = ctypes.create_string_buffer(2 * 1024 * 1024)
            size = zstd.ZSTD_decompress(output, len(output), raw, len(raw))
            if size > len(output):
                self.send_error(500)
                return
            raw = output.raw[:size]
        body = json.loads(raw)
        self.server.seen.append({"path": self.path,
                                 "correct_key": self.headers.get("Authorization") == "Bearer sk-synthetic-fixture",
                                 "key_absent_from_body": "sk-synthetic-fixture" not in json.dumps(body),
                                 "fixture_prompt": "synthetic-review-prompt" in json.dumps(body)})
        if self.server.fail_status:
            payload = b'{"error":{"message":"Synthetic unauthorized"}}'
            self.send_response(self.server.fail_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        item = {"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                "phase": "final_answer", "content": [{"type": "output_text", "text": '{"findings":[]}',
                                                          "annotations": []}]}
        response = {"id": "resp_fixture", "status": "completed", "model": "gpt-6.2-sol", "output": [item],
                    "usage": {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13}}
        def event(kind, **fields):
            return ("data: " + json.dumps({"type": kind, **fields}) + "\n\n").encode()
        payload = (event("response.created", response={"id": "resp_fixture"}) +
                   event("response.output_item.done", output_index=0, item=item) +
                   event("response.completed", response=response))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class RealCodexFixture(unittest.TestCase):
    @unittest.skipUnless(os.getenv("REVIEWD_TEST_CODEX") and os.getenv("REVIEWD_TEST_CATALOG"),
                         "set REVIEWD_TEST_CODEX and REVIEWD_TEST_CATALOG")
    def test_api_auth_uses_temporary_vault_with_real_cli(self):
        binary = Path(os.environ["REVIEWD_TEST_CODEX"]).resolve()
        catalog = json.loads(Path(os.environ["REVIEWD_TEST_CATALOG"]).read_text())
        model, = (entry for entry in catalog["models"] if entry["slug"] == "gpt-6.2-sol")
        model.update(tool_mode="direct", multi_agent_version="disabled", experimental_supported_tools=[],
                     supports_search_tool=False, apply_patch_tool_type=None)
        with tempfile.TemporaryDirectory(prefix="reviewd-api-cli-") as directory, \
                http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            root = Path(directory)
            (root / "review-models.json").write_text(json.dumps({"models": [model]}))
            home = root / "home"
            home.mkdir(mode=0o700)
            server.seen = []
            server.fail_status = None
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            popen = subprocess.Popen
            endpoint = f'openai_base_url="http://127.0.0.1:{server.server_port}/v1"'
            def loopback_only(command, **kwargs):
                self.assertEqual(command[0], str(binary))
                return popen([*command[:2], "-c", endpoint, *command[2:]], **kwargs)
            try:
                with patch.object(runner, "CODEX_UID", os.getuid()), patch.object(runner, "CODEX_HOME", home), \
                        patch.object(runner, "CODEX_BINARY", binary), patch.object(runner, "CODEX_ROOT", root), \
                        patch.object(runner.subprocess, "Popen", side_effect=loopback_only):
                    runner.save_api_key("sk-synthetic-fixture", runner.routing_state()["revision"])
                    runner.save_routing("api", False, runner.routing_state()["revision"])
                    attempts = []
                    progress = []
                    output = runner.review(b"synthetic-review-prompt", attempts=attempts,
                                           attempt_event=progress.append)
                    server.fail_status = 401
                    failed_attempts = []
                    failed, eligible = runner.review_once(b"synthetic-review-prompt", None, "api", failed_attempts)
            finally:
                server.shutdown()
                thread.join(timeout=5)
            self.assertEqual(json.loads(output), {"findings": []})
            self.assertTrue(server.seen)
            self.assertTrue(all(observed == {"path": "/v1/responses", "correct_key": True,
                                            "key_absent_from_body": True, "fixture_prompt": True}
                                for observed in server.seen))
            self.assertEqual(attempts[0]["route"], "api")
            self.assertEqual([event["phase"] for event in progress], ["begin", "complete"])
            self.assertEqual(attempts[0]["usage"], {"type": "turn.completed", "usage": {
                "input_tokens": 9, "output_tokens": 4, "cached_input_tokens": 0}})
            self.assertIsNone(failed)
            self.assertTrue(eligible)
            self.assertIsNone(failed_attempts[0]["usage"])


if __name__ == "__main__":
    unittest.main()
