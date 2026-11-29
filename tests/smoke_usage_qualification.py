"""Qualification-to-dashboard token accounting with synthetic fixtures only.

Run with the patched Reviewd source and the packaged cloudron modules on PYTHONPATH.
"""

import io
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, nullcontext, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from reviewd import cloudron_codex as codex
from reviewd import cloudron_usage as recorded_usage
from reviewd import isolated_codex
from reviewd import cloudron_requests as requests
from reviewd.state import StateDB

CODE = Path(os.environ.get("REVIEWD_CODE_DIR", "/app/code"))
WORKER = CODE / ("qualify.py" if "REVIEWD_CODE_DIR" in os.environ else "reviewd-qualify")
if not WORKER.exists():
    WORKER = Path.cwd() / "cloudron/qualify.py"
loader = importlib.machinery.SourceFileLoader("usage_qualification_fixture", str(WORKER))
qualify = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(qualify)
settings = importlib.import_module("settings")

ORIGIN = "https://gitlab.example.invalid"
REVISION = f"{'a' * 40}:{'b' * 40}:{'c' * 40}:123"
OPTIONS = {"tests": True, "security": True, "performance": True, "inline": True}


def event(input_tokens, output_tokens, cached):
    return {"type": "turn.completed", "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                                                  "cached_input_tokens": cached}}


class QualificationUsage(unittest.TestCase):
    def test_both_review_paths_flow_to_global_and_project_views(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            database = str(root / "state.db")
            config_file = root / "config.yaml"
            StateDB(database).close()
            data = {"operator_only": True, "operator_instance_origin": ORIGIN, "repos": [
                {"name": name, "provider": "gitlab", "repo_slug": f"team/{name}", "gitlab_project_id": project_id,
                 "gitlab": {"url": ORIGIN, "token": "synthetic-token-only"}}
                for name, project_id in (("one", 42), ("two", 43))]}
            config_file.write_text(yaml.safe_dump(data))
            repos = [SimpleNamespace(name=entry["name"], provider="gitlab", gitlab_project_key=f"{ORIGIN}/{entry['gitlab_project_id']}",
                                     history_key=f"{ORIGIN}/{entry['gitlab_project_id']}") for entry in data["repos"]]
            config = SimpleNamespace(operator_only=True, repos=repos)
            stack.enter_context(patch.object(qualify, "STATE_DB", database))
            stack.enter_context(patch.object(qualify, "load_global_config", return_value=config))
            stack.enter_context(patch.object(qualify, "review_options_snapshot", return_value=OPTIONS))
            stack.enter_context(patch.object(settings, "STATE_DB", database))
            stack.enter_context(patch.object(settings, "CONFIG", config_file))
            stack.enter_context(patch.object(requests, "STATE_DB", database))
            requests.initialize()
            context_fixture = SimpleNamespace(files_read=1, approval=None, test_evidence=lambda: None)
            stack.enter_context(patch.object(qualify, "GitLabContext", return_value=context_fixture))
            stack.enter_context(patch.object(qualify, "serve_context", return_value=nullcontext(("fixture", False))))
            real_review_diff = qualify.review_gitlab_diff

            def model(_revision, _files, instructions, *, options, usage_event, context=None):
                self.assertEqual(options, OPTIONS)
                emitted = codex.Events()
                if instructions == "one":
                    self.assertIsNotNone(context)
                    usage_line = event(100, 20, 40)
                else:
                    self.assertIsNone(context)
                    usage_line = event(50, 5, 5)
                lines = ({"type": "item.completed", "item": {"text": "synthetic output, never stored"}}, usage_line)
                emitted.read(io.BytesIO(b"".join((json.dumps(line) + "\n").encode() for line in lines)))
                if instructions == "one":
                    attempts = [{"attempt": 0, "route": "chatgpt", "usage": None},
                                {"attempt": 1, "route": "api", "usage": emitted.usage}]
                else:
                    attempts = [{"attempt": 0, "route": "chatgpt", "usage": emitted.usage}]
                frames = []
                for attempt in attempts:
                    frames.append({"phase": "begin", "attempt": attempt["attempt"], "route": attempt["route"]})
                    frames.append({"phase": "complete", **attempt})
                frames.append({"phase": "result", "review": {"summary": "synthetic", "findings": []}, "error": False})
                stream = b"".join((json.dumps(frame) + "\n").encode() for frame in frames)

                class LocalSocket:
                    def __init__(self):
                        self.sent = []
                    def __enter__(self):
                        return self
                    def __exit__(self, *_args):
                        pass
                    def settimeout(self, *_args):
                        pass
                    def connect(self, *_args):
                        pass
                    def sendall(self, data):
                        self.sent.append(data)
                    def shutdown(self, *_args):
                        pass
                    def makefile(self, *_args):
                        return io.BytesIO(stream)

                connection = LocalSocket()
                with patch.object(codex.socket, "socket", return_value=connection), \
                        patch.object(isolated_codex.sys, "platform", "linux"):
                    result = real_review_diff(_revision, _files, instructions, context=context, options=options,
                                              usage_event=usage_event)
                self.assertEqual([json.loads(value) for value in connection.sent[1:]],
                                 [{"ack": index} for index in range(len(attempts))])
                self.assertEqual(result.summary, "synthetic")
                return result

            def single(_config, name, iid, *, dry_run, contextual_reviewer, operator_publish):
                self.assertTrue(dry_run)
                self.assertIsNone(operator_publish)
                project_id = {"one": 42, "two": 43}[name]
                provider = SimpleNamespace(project_id=project_id, client=SimpleNamespace(base_url=ORIGIN + "/api/v4/"))
                pr = SimpleNamespace(pr_id=iid)
                revision = SimpleNamespace(state_key=REVISION, head_sha="a" * 40, version_id=123,
                                           position={"head_sha": "a" * 40, "base_sha": "b" * 40,
                                                     "start_sha": "c" * 40})
                contextual_reviewer(provider, pr, revision, [], name)
                return True

            stack.enter_context(patch.object(qualify, "review_gitlab_diff", side_effect=model))
            stack.enter_context(patch.object(qualify, "review_single_pr", side_effect=single))
            self.assertEqual(qualify.review("one", 1, context=True), 0)
            self.assertEqual(qualify.review("two", 2), 0)
            output = io.StringIO()
            with redirect_stdout(output):
                settings.main("read")
            state = json.loads(output.getvalue())
            self.assertEqual(state["usage"]["today"], {"input": 150, "output": 25, "cached_input": 45,
                                                         "measured": 2, "unmeasured": 1})
            card = settings.project_card(data, f"{ORIGIN}/42")
            self.assertEqual(card["usage"]["today"], {"input": 100, "output": 20, "cached_input": 40,
                                                        "measured": 1, "unmeasured": 1})
            self.assertNotIn(b"synthetic-token-only", Path(database).read_bytes())
            self.assertNotIn(b"synthetic output, never stored", Path(database).read_bytes())

    def test_socket_interruption_after_second_begin_preserves_both_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "state.db")
            StateDB(database).close()
            attempt = recorded_usage.AttemptGroup(database, f"{ORIGIN}/42", 1, REVISION)
            frames = [
                {"phase": "begin", "attempt": 0, "route": "chatgpt"},
                {"phase": "complete", "attempt": 0, "route": "chatgpt", "usage": event(100, 20, 40)},
                {"phase": "begin", "attempt": 1, "route": "api"},
            ]
            stream = b"".join((json.dumps(frame) + "\n").encode() for frame in frames)

            class InterruptedSocket:
                def __init__(self):
                    self.sent = []
                def __enter__(self):
                    return self
                def __exit__(self, *_args):
                    pass
                def settimeout(self, *_args):
                    pass
                def connect(self, *_args):
                    pass
                def sendall(self, data):
                    self.sent.append(data)
                def makefile(self, *_args):
                    return io.BytesIO(stream)

            connection = InterruptedSocket()
            with patch.object(codex.socket, "socket", return_value=connection):
                with self.assertRaises(RuntimeError):
                    codex.request_review("synthetic", usage_event=attempt.observe)
            self.assertEqual([json.loads(value) for value in connection.sent[1:]], [{"ack": 0}, {"ack": 1}])
            self.assertEqual(recorded_usage.summarize(database, project=f"{ORIGIN}/42")["today"],
                             {"input": 100, "output": 20, "cached_input": 40, "measured": 1, "unmeasured": 1})

    def test_missing_socket_does_not_create_a_model_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "state.db")
            StateDB(database).close()
            attempt = recorded_usage.AttemptGroup(database, f"{ORIGIN}/42", 1, REVISION)
            with patch.object(codex.socket, "socket", side_effect=OSError("fixture socket missing")):
                with self.assertRaises(RuntimeError):
                    codex.request_review("synthetic", usage_event=attempt.observe)
            self.assertEqual(recorded_usage.summarize(database, project=f"{ORIGIN}/42")["today"],
                             {"input": 0, "output": 0, "cached_input": 0, "measured": 0, "unmeasured": 0})


if __name__ == "__main__":
    unittest.main()
