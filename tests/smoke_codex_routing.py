"""Offline routing and vault checks; optional real CLI test uses only loopback."""

import importlib.util
import io
import json
import os
import runpy
import sys
import tempfile
import types
import unittest
import struct
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

CODE = Path(os.environ.get("REVIEWD_CODE_DIR", "/app/code"))
if (CODE / "service.py").exists():
    from reviewd import cloudron_codex as runner
    service = runpy.run_path(str(CODE / "service.py"))
else:
    ROOT = Path(__file__).resolve().parents[1]
    if "reviewd.reviewer" not in sys.modules:
        reviewd = types.ModuleType("reviewd")
        reviewd.__path__ = []
        reviewer = types.ModuleType("reviewd.reviewer")
        reviewer.DEFAULT_TIMEOUT = 30
        reviewer.REVIEW_SCHEMA = {"type": "object", "properties": {"findings": {"type": "array", "items": {
            "type": "object", "properties": {}, "required": []}}}}
        sys.modules.update({"reviewd": reviewd, "reviewd.reviewer": reviewer})
    spec = importlib.util.spec_from_file_location("routing_runner", ROOT / "cloudron/codex_runner.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    service = runpy.run_path(str(ROOT / "cloudron/service.py"))


class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="reviewd-routing-test-")
        self.home = Path(self.directory.name)
        self.home_patch = patch.object(runner, "CODEX_HOME", self.home)
        self.uid_patch = patch.object(runner, "CODEX_UID", os.getuid())
        self.home_patch.start()
        self.uid_patch.start()
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.home_patch.stop)
        self.addCleanup(self.uid_patch.stop)

    def revision(self):
        return runner.routing_state()["revision"]

    def test_key_is_opt_in_private_and_removed_safely(self):
        self.assertEqual(runner.routing(), {"primary": "chatgpt", "fallback": False})
        runner.save_routing("api", False, self.revision())
        self.assertEqual(runner.routing(), {"primary": "api", "fallback": False})
        with self.assertRaises(ValueError):
            runner.require_available_route()
        runner.save_routing("chatgpt", False, self.revision())
        runner.save_api_key("sk-synthetic-key", self.revision())
        self.assertEqual(runner.routing(), {"primary": "chatgpt", "fallback": False})
        self.assertEqual((self.home / "api-key").stat().st_mode & 0o777, 0o600)
        runner.save_routing("api", True, self.revision())
        self.assertEqual(runner.routing(), {"primary": "api", "fallback": True})
        runner.remove_api_key(self.revision())
        self.assertEqual(runner.routing(), {"primary": "api", "fallback": True})
        self.assertIsNone(runner.api_key())
        for value in ("", "key with spaces", "key\n", "é", "x" * 4097):
            with self.subTest(value=repr(value[:20])), self.assertRaises(ValueError):
                runner.save_api_key(value, self.revision())

    def test_vault_refuses_links_and_permissive_files(self):
        runner.save_api_key("sk-synthetic-key", self.revision())
        key = self.home / "api-key"
        key.chmod(0o644)
        with self.assertRaises(ValueError):
            runner.api_key()
        key.unlink()
        key.symlink_to(self.home / "outside")
        with self.assertRaises(OSError):
            runner.api_key()

    def test_stale_tabs_cannot_reenable_fallback_or_overwrite_rotated_key(self):
        runner.save_routing("chatgpt", True, self.revision())
        old_tab = self.revision()
        runner.save_routing("chatgpt", False, old_tab)
        with self.assertRaises(runner.RoutingConflict):
            runner.save_routing("chatgpt", True, old_tab)
        self.assertFalse(runner.routing()["fallback"])
        runner.save_api_key("sk-old-fixture", self.revision())
        old_tab = self.revision()
        runner.save_api_key("sk-new-fixture", old_tab)
        with self.assertRaises(runner.RoutingConflict):
            runner.remove_api_key(old_tab)
        with self.assertRaises(runner.RoutingConflict):
            runner.save_api_key("sk-stale-fixture", old_tab)
        self.assertEqual(runner.api_key(), "sk-new-fixture")

    def test_service_returns_a_specific_routing_conflict(self):
        operator = service["Operator"]()
        def child(_uid, _module, _action, _values):
            return {"routing_conflict": True}
        with patch.object(operator, "reserve_idle", return_value=nullcontext()), \
                patch.dict(operator.handle.__globals__, run_child=child):
            result = operator.handle("save-routing", "fixture", {"revision": "stale"})
        self.assertTrue(result["routing_conflict"])
        self.assertIn("chang", result["error"])

    def test_explicit_fallback_and_failback_in_both_directions(self):
        for primary, alternate in (("chatgpt", "api"), ("api", "chatgpt")):
            with self.subTest(primary=primary):
                called = []
                def attempt(_prompt, _context, route, attempts, *, timeout, attempt_event):
                    called.append(route)
                    attempts.append({"attempt": len(attempts), "route": route, "usage": None})
                    return (None, True) if len(called) == 1 else (b"{}", False)
                with patch.object(runner, "routing", return_value={"primary": primary, "fallback": True}), \
                        patch.object(runner, "route_available", return_value=True), \
                        patch.object(runner, "review_once", side_effect=attempt):
                    observed = []
                    self.assertEqual(runner.review(b"fixture", attempts=observed), b"{}")
                    self.assertEqual(called, [primary, alternate])
                    self.assertEqual([entry["attempt"] for entry in observed], [0, 1])
                    called.clear()
                    with patch.object(runner, "review_once", return_value=(b"{}", False)) as success:
                        runner.review(b"fixture")
                        self.assertEqual(success.call_args.args[2], primary)

    def test_completed_attempt_followed_by_failure_never_retries(self):
        events = runner.Events()
        events.read(io.BytesIO(b'{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":1,"cached_input_tokens":0}}\n'
                               b'{"type":"turn.failed","error":{"message":"unexpected status 429 Too Many Requests: fixture"}}\n'))
        self.assertFalse(events.can_retry())

    def test_chatgpt_quota_switches_only_when_explicit_and_recovers_next_review(self):
        runner.save_api_key("sk-synthetic-key", self.revision())
        runner.save_routing("chatgpt", True, self.revision())
        with patch.object(runner, "require_chatgpt_auth"), \
                patch.object(runner, "chatgpt_usage_allowed", side_effect=[False, True]), \
                patch.object(runner, "review_once", return_value=(b"{}", False)) as attempt:
            runner.review(b"fixture")
            self.assertEqual(attempt.call_args.args[2], "api")
            runner.review(b"fixture")
            self.assertEqual(attempt.call_args.args[2], "chatgpt")

    def test_no_retry_without_opt_in_or_after_noneligible_failure(self):
        for fallback, retryable in ((False, True), (True, False)):
            with self.subTest(fallback=fallback, retryable=retryable), \
                    patch.object(runner, "routing", return_value={"primary": "chatgpt", "fallback": fallback}), \
                    patch.object(runner, "route_available", return_value=True), \
                    patch.object(runner, "review_once", return_value=(None, retryable)) as attempt:
                with self.assertRaises(ValueError):
                    runner.review(b"fixture")
                self.assertEqual(attempt.call_count, 1)

    def test_missing_key_cannot_launch_api_or_override_chatgpt_default(self):
        runner.save_routing("api", False, self.revision())
        with patch.object(runner, "review_once") as attempt:
            with self.assertRaises(ValueError):
                runner.review(b"fixture")
            attempt.assert_not_called()
        runner.save_routing("chatgpt", False, self.revision())
        runner.save_api_key("sk-synthetic-key", self.revision())
        with patch.object(runner, "require_chatgpt_auth"), \
                patch.object(runner, "review_once", return_value=(b"{}", False)) as attempt:
            runner.review(b"fixture")
            self.assertEqual(attempt.call_args.args[2], "chatgpt")

    def test_only_terminal_known_errors_without_model_items_allow_retry(self):
        failed = {"type": "turn.failed", "error": {"message": "unexpected status 429 Too Many Requests: fixture"}}
        def classify(events):
            collector = runner.Events()
            collector.read(io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in events)))
            return collector.can_retry()
        self.assertTrue(classify([{"type": "thread.started"}, {"type": "turn.started"}, failed]))
        self.assertTrue(classify([{"type": "item.completed", "item": {"type": "error"}}, failed]))
        self.assertFalse(classify([{"type": "item.started", "item": {"type": "mcp_tool_call"}}, failed]))
        self.assertFalse(classify([{"type": "turn.failed", "error": {"message": "unexpected status 400 Bad Request"}}]))
        self.assertFalse(classify([{"type": "turn.failed", "error": {"message": "fixture"}}]))
        collector = runner.Events()
        collector.read(io.BytesIO(json.dumps(failed).encode()))
        self.assertFalse(collector.can_retry())

    def test_truncated_or_duplicate_usage_is_not_trusted(self):
        completed = {"type": "turn.completed", "usage": {
            "input_tokens": 9, "output_tokens": 4, "cached_input_tokens": 0}}
        line = json.dumps(completed).encode() + b"\n"
        for raw in (line + line, line + b"not-json\n", line + b"truncated"):
            with self.subTest(raw=raw):
                events = runner.Events()
                events.read(io.BytesIO(raw))
                self.assertFalse(events.valid)

    def test_socket_validates_all_attempts_before_callback(self):
        class Connection:
            def __init__(self, payload):
                self.payload = payload
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return None
            def settimeout(self, _timeout):
                pass
            def connect(self, _socket):
                pass
            def sendall(self, _data):
                pass
            def shutdown(self, _how):
                pass
            def makefile(self, _mode):
                return io.BytesIO(json.dumps(self.payload).encode())
        first = {"attempt": 0, "route": "chatgpt", "usage": None}
        second = {"attempt": 1, "route": "api", "usage": None}
        callbacks = []
        envelope = {"review": None, "attempts": [first, second], "error": True}
        with patch.object(runner.socket, "socket", side_effect=lambda *_args: Connection(envelope)):
            with self.assertRaises(RuntimeError):
                runner.request_review("fixture", usage_event=callbacks.append)
        self.assertEqual(callbacks, [{"phase": "begin", "attempt": 0, "route": "chatgpt"},
                                     {"phase": "complete", **first},
                                     {"phase": "begin", "attempt": 1, "route": "api"},
                                     {"phase": "complete", **second}])
        callbacks.clear()
        envelope["attempts"][1] = {**second, "usage": {"text": "do not forward"}}
        with patch.object(runner.socket, "socket", side_effect=lambda *_args: Connection(envelope)):
            with self.assertRaises(RuntimeError):
                runner.request_review("fixture", usage_event=callbacks.append)
        self.assertEqual(callbacks, [])

    def test_missing_ack_never_launches_a_review(self):
        request = {"protocol": 2, "prompt": "fixture", "context": None}
        for ack in (b"", b'{"ack":false}\n', b'{"ack":1}\n'):
            with self.subTest(ack=ack):
                handler = object.__new__(runner.ReviewRequest)
                handler.request = types.SimpleNamespace(getsockopt=lambda *_args: struct.pack("3i", 1, runner.POLLER_UID, 1))
                handler.rfile = io.BytesIO(json.dumps(request).encode() + b"\n" + ack)
                handler.wfile = io.BytesIO()
                launched = []
                def fake_review(_prompt, _context, *, attempts, attempt_event):
                    attempt_event({"phase": "begin", "attempt": 0, "route": "api"})
                    launched.append(True)
                    return b"{}"
                with patch.object(runner.socket, "SO_PEERCRED", 17, create=True), \
                        patch.object(runner, "review", side_effect=fake_review):
                    handler.handle()
                self.assertEqual(launched, [])
                self.assertTrue(json.loads(handler.wfile.getvalue().splitlines()[-1])["error"])

        runner.save_api_key("sk-synthetic-key", self.revision())
        def refuse_ack(_event):
            raise ValueError("ack refused")
        with patch.object(runner.subprocess, "Popen") as popen:
            with self.assertRaises(ValueError):
                runner.review_once(b"fixture", None, "api", [], attempt_event=refuse_ack)
            popen.assert_not_called()

    def test_begin_is_acknowledged_only_after_successful_callback(self):
        class Connection:
            def __init__(self):
                self.sent = []
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return None
            def settimeout(self, _timeout):
                pass
            def connect(self, _socket):
                pass
            def sendall(self, data):
                self.sent.append(data)
            def makefile(self, _mode):
                frame = {"phase": "begin", "attempt": 0, "route": "api"}
                return io.BytesIO(json.dumps(frame).encode() + b"\n")
        connection = Connection()
        def fail(_event):
            raise ValueError("persistence failed")
        with patch.object(runner.socket, "socket", return_value=connection):
            with self.assertRaises(RuntimeError):
                runner.request_review("fixture", usage_event=fail)
        self.assertEqual(len(connection.sent), 1)  # Initial request only, never the ACK.

    def test_api_cli_gets_isolated_vault_and_no_inherited_environment(self):
        runner.save_api_key("sk-synthetic-key", self.revision())
        seen = {}
        class Child:
            returncode = 0
            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b'{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":2,"cached_input_tokens":1}}\n')
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return None
            def wait(self, timeout=None):
                return 0
        def start(command, **options):
            temporary_home = Path(options["env"]["CODEX_HOME"])
            seen.update(command=command, env=options["env"], home=temporary_home,
                        mode=(temporary_home / "auth.json").stat().st_mode & 0o777,
                        auth=json.loads((temporary_home / "auth.json").read_text()))
            Path(command[command.index("-o") + 1]).write_text("{}")
            return Child()
        with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-unrelated-key"}), \
                patch.object(runner.subprocess, "Popen", side_effect=start):
            attempts = []
            self.assertEqual(runner.review_once(b"fixture", None, "api", attempts), (b"{}", False))
        self.assertNotIn("OPENAI_API_KEY", seen["env"])
        self.assertNotIn("sk-synthetic-key", repr(seen["command"]))
        self.assertNotIn("sk-synthetic-key", repr(seen["env"]))
        self.assertEqual(seen["auth"], {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-synthetic-key"})
        self.assertEqual(seen["mode"], 0o600)
        self.assertFalse(seen["home"].exists())
        self.assertIn('forced_login_method="api"', seen["command"])
        self.assertEqual(attempts[0]["usage"]["usage"]["input_tokens"], 3)

    def test_usage_gate_preserves_secure_default_and_explicit_api(self):
        operator = service["Operator"]()
        response = {"primary": "chatgpt", "fallback": False, "api_key_set": True}
        def child(_uid, _module, action):
            if action == "access":
                return response
            if action == "check":
                return {"auth": "connected"}
            if action == "refresh":
                return {"included_usage_allowed": False}
            raise AssertionError(action)
        with patch.dict(operator.ensure_usage.__globals__, run_child=child):
            with self.assertRaises(service["OperatorError"]):
                operator.ensure_usage()
            response["fallback"] = True
            operator.ensure_usage()
            response.update(primary="api", fallback=False)
            operator.ensure_usage()
            response["api_key_set"] = False
            with self.assertRaises(service["OperatorError"]):
                operator.ensure_usage()


if __name__ == "__main__":
    unittest.main()
