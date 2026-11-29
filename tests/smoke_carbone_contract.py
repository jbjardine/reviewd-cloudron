"""Check the retained Carbone contract with synthetic data and no remote services."""

import copy
import io
import json
import os
import runpy
import tempfile
import unittest
from contextlib import closing, nullcontext
from email.message import Message
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import Mock, patch

import httpx

from reviewd import cloudron_codex, daemon, isolated_codex
from reviewd.cloudron_context import GitLabContext
from reviewd.cloudron_publisher import Publisher
from reviewd.config import get_provider, load_global_config
from reviewd.state import StateDB

CODE = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
SETTINGS = runpy.run_path(str(CODE / "settings.py"))
STATUS = runpy.run_path(str(CODE / "status.py"))
SERVICE = runpy.run_path(str(CODE / "service.py"))
ORIGIN = "https://gitlab.example.invalid"
SLUG = "fixture/private"
GROUP = "synthetic-group-token"
DEDICATED = "synthetic-project-token"
HEAD = "c" * 40

STATE = {
    "mode": "idle", "armed": False, "auth": "disconnected", "usage_allowed": None, "device": None,
    "recovery_check": False, "repos": [], "remaining": 10, "activation_revision": "fixture",
    "shared_origin": "", "shared_revision": "", "interval_revision": 0, "poll_interval": 60,
    "activity": {"running": 0, "completed": 0, "attention": 0, "uncertain": 0, "queued": 0,
                 "recent": [], "manual": []},
}


class CarboneContract(unittest.TestCase):
    def test_address_alone_is_not_registered_or_presented_as_connected(self):
        data = {"operator_only": True, "repos": []}
        with patch("httpx.Client") as client:
            with self.assertRaises(ValueError):
                SETTINGS["save_shared"](data, {"origin": ORIGIN, "token": ""})
            with self.assertRaises(ValueError):
                SETTINGS["save"](data, {"origin": ORIGIN, "slug": SLUG, "credential": "dedicated", "token": ""})
            client.assert_not_called()
        self.assertEqual(data, {"operator_only": True, "repos": []})
        self.assertEqual(SETTINGS["summarize"](data)["shared_origin"], "")
        page = STATUS["view"]("/projets", copy.deepcopy(STATE), "csrf", draft={"origin": ORIGIN}).decode()
        self.assertIn("Aucun projet inscrit", page)
        self.assertNotIn("Gérer le jeton partagé", page)
        self.assertNotIn("Connexion GitLab</a>", page)

    def test_deferred_controls_and_fake_states_are_not_rendered(self):
        pages = [STATUS["view"](path, copy.deepcopy(STATE), "csrf").decode()
                 for path in ("/", "/projets", "/configuration")]
        card = {"name": "fixture", "key": ORIGIN + "/22", "origin": ORIGIN, "slug": SLUG,
                "bot": "project_22_bot_fixture", "token_configured": True, "hook_enabled": False,
                "dedicated": True, "uses_shared": False, "scan": {}, "credential_revision": "fixture",
                "collection": {"selected": True, "monitored": False, "reason": "global-pause", "access": None}}
        pages.append(STATUS["card_view"]({**copy.deepcopy(STATE), "card": card, "legacy_page": 1,
                                          "legacy_more": False, "manual_running": False,
                                          "collection_paused": True}, "csrf").decode())
        archived = {**card, "archived": True}
        pages.append(STATUS["card_view"]({**copy.deepcopy(STATE), "card": archived, "legacy_page": 1,
                                          "legacy_more": False, "enrollment_allowed": True,
                                          "collection_paused": True}, "csrf").decode())
        for page in pages:
            self.assertNotIn("publication confirmée", page.casefold())
        self.assertIn("Aucune revue enregistrée", pages[0])
        self.assertIn("Déconnecté", pages[2])
        self.assertNotIn("Connecté</span>", pages[2])
        for value, label in ((None, "Usage Codex inclus à vérifier"),
                             (False, "Usage Codex inclus indisponible"),
                             (True, "Usage Codex inclus disponible")):
            state = {**copy.deepcopy(STATE), "auth": "connected", "usage_allowed": value}
            page = STATUS["view"]("/configuration", state, "csrf").decode()
            self.assertIn(label, page)
            self.assertNotIn("Tokens consommés", page)

        state = {**copy.deepcopy(STATE), "auth": "connected"}
        state["activity"]["manual"] = [{"slug": SLUG, "iid": 42, "status": "publication-uncertain",
                                        "project": None, "created_at": "2026-11-28 12:00:00", "finished_at": None}]
        page = STATUS["view"]("/", state, "csrf").decode()
        self.assertIn("GitLab n’a pas confirmé la publication", page)
        self.assertNotIn("Publiée dans GitLab", page)

    def test_deferred_actions_are_rejected_by_the_http_handler(self):
        handler = object.__new__(STATUS["StatusHandler"])
        handler.path = "/settings"
        handler.authenticate = lambda: "synthetic-admin"
        replies = []
        handler.send = lambda status, *_args, **_kwargs: replies.append(status)
        with patch.dict(STATUS["StatusHandler"].do_POST.__globals__, APP_ORIGIN="https://console.example.invalid"):
            for action in ("save-review-policy", "save-inline-comments", "save-metrics"):
                body = urlencode({"csrf": STATUS["csrf"]("synthetic-admin"), "action": action}).encode()
                handler.headers = Message()
                handler.headers["Content-Type"] = "application/x-www-form-urlencoded"
                handler.headers["Content-Length"] = str(len(body))
                handler.headers["Origin"] = "https://console.example.invalid"
                handler.rfile = io.BytesIO(body)
                handler.do_POST()
        self.assertEqual(replies, [400] * 3)

    def test_unavailable_or_unknown_usage_blocks_activation_even_with_api_key(self):
        operator = SERVICE["Operator"]()
        key = ORIGIN + "/22"
        settings = {"repos": [{"key": key, "name": "project-22", "bot": "project_22_bot_fixture",
                                "token_configured": True}]}
        calls = []
        def child(_uid, name, action):
            calls.append((name, action))
            if (name, action) == ("settings", "read"):
                return settings
            if action == "access":
                return {"primary": "chatgpt", "fallback": False, "api_key_set": False}
            if action == "check":
                return {"auth": "connected"}
            return {"included_usage_allowed": allowed}
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-api-key"}), \
                patch.dict(operator.enable.__globals__, run_child=child,
                           ACTIVATION=Path(directory) / "poll-repository", RESTORED=Path(directory) / "restore"), \
                patch.object(operator, "remember") as remember, \
                patch.object(operator.enable.__globals__["subprocess"], "Popen") as start:
            for allowed in (False, None):
                with self.subTest(allowed=allowed), self.assertRaises(SERVICE["OperatorError"]):
                    operator.enable({"project": [key]})
                self.assertFalse((Path(directory) / "poll-repository").exists())
                self.assertIsNone(operator.poller)
            remember.assert_not_called()
            start.assert_not_called()
        self.assertEqual(calls, [("settings", "read"), ("codex_account", "access"),
                                 ("codex_account", "check"), ("codex_account", "refresh")] * 2)

    def test_runner_does_not_inherit_the_environment_api_key(self):
        observed = {}
        class Child:
            returncode = 0
            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1,"cached_input_tokens":0}}\n')
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def wait(self, timeout=None):
                return 0
        def fake_start(command, **options):
            observed.update(command=command, env=options["env"])
            Path(command[command.index("-o") + 1]).write_text("{}")
            return Child()
        with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-api-key"}), \
                patch.object(cloudron_codex, "routing", return_value={"primary": "chatgpt", "fallback": False}), \
                patch.object(cloudron_codex, "require_chatgpt_auth"), \
                patch.object(cloudron_codex.subprocess, "Popen", side_effect=fake_start):
            self.assertEqual(cloudron_codex.review(b"Synthetic review"), b"{}")
        self.assertNotIn("OPENAI_API_KEY", observed["env"])
        self.assertIn('forced_login_method="chatgpt"', observed["command"])

    def test_collection_pause_preserves_explicit_requests(self):
        operator = SERVICE["Operator"]()
        first, second = ORIGIN + "/22", ORIGIN + "/23"
        settings = {"repos": [{"key": first, "name": "one"}, {"key": second, "name": "two"}],
                    "selected": [first, second]}
        def child(_uid, _module, action, values=None):
            if action == "read":
                return settings
            if action == "webhook-target":
                return {"authorized": True, "name": first, "iid": 42}
            if action == "enqueue":
                self.assertEqual({key: values[key] for key in ("name", "iid")}, {"name": first, "iid": 42})
                return {"queued": True}
            raise AssertionError(action)
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(operator.change_selection.__globals__, run_child=child,
                           activation_file=lambda *_args, **_kwargs: nullcontext(),
                           RESTORED=Path(directory) / "restore"), \
                patch.object(operator, "remember") as remember, \
                patch.object(operator, "write_scope") as write_scope, \
                patch.object(operator, "pause") as pause:
            with patch.object(operator, "scope", return_value=["one", "two"]):
                operator.change_selection({"key": first}, project_pause=True)
            remember.assert_called_once_with([second])
            write_scope.assert_called_once_with(["two"])
            pause.assert_not_called()

            operator.poller = Mock()
            self.assertEqual(operator.handle("enqueue", "admin", {"name": first, "iid": 42}), {"queued": True})
            self.assertEqual(operator.handle("webhook", "admin", {"synthetic": True}), {"status": 202})

            remember.reset_mock()
            with patch.object(operator, "scope", return_value=["two"]):
                operator.change_selection({"key": second}, project_pause=True)
            remember.assert_called_once_with([])
            pause.assert_called_once_with()

            operator.requests_only = True
            with patch.object(operator, "scope", return_value=["two"]), self.assertRaises(SERVICE["OperatorError"]):
                operator.change_selection({"key": second}, project_pause=True)

    def test_next_review_uses_the_selected_credential_and_excludes_other_sha(self):
        for credential, token in (("group", GROUP), ("dedicated", DEDICATED)):
            with self.subTest(credential=credential), tempfile.TemporaryDirectory() as directory:
                calls, writes, prompts, providers = [], [], [], []
                project = "/api/v4/projects/fixture/private"
                mr = project + "/merge_requests/42"
                revision = {"id": 123, "base_commit_sha": "a" * 40, "start_commit_sha": "b" * 40,
                            "head_commit_sha": HEAD, "state": "collected", "real_size": 1,
                            "diffs": [{"old_path": "old.py", "new_path": "new.py",
                                       "diff": "@@ -1 +1 @@\n-old\n+new\n"}]}
                pr = {"iid": 42, "state": "opened", "title": "Synthetic", "author": {"username": "fixture"},
                      "source_project_id": 22, "target_project_id": 22, "source_branch": "fixture",
                      "target_branch": "main", "sha": HEAD, "diff_refs": {"base_sha": "a" * 40,
                      "start_sha": "b" * 40, "head_sha": HEAD}, "web_url": ORIGIN + "/mr/42"}

                expected_token = GROUP

                def gitlab(request):
                    self.assertEqual(request.url.host, "gitlab.example.invalid")
                    secret = request.headers.get("PRIVATE-TOKEN") or request.headers.get(
                        "Authorization", "").removeprefix("Bearer ")
                    self.assertEqual(secret, expected_token)
                    path = request.url.path.replace("/api/v4/projects/22", project, 1)
                    calls.append((request.method, request.url.path))
                    if request.method == "POST":
                        self.assertIn(path, {mr + "/discussions", mr + "/notes"})
                        payload = json.loads(request.content)
                        writes.append((path, payload))
                        note = {"id": 100 + len(writes), "author": {"id": 7}, **payload}
                        return httpx.Response(201, json={"notes": [note]} if path.endswith("/discussions") else note)
                    if path == "/api/v4/user":
                        bot = "group_42_bot_fixture" if secret == GROUP else "project_22_bot_fixture"
                        return httpx.Response(200, json={"id": 7, "username": bot, "bot": True})
                    responses = {
                        project: {"id": 22, "visibility": "private", "archived": False, "path_with_namespace": SLUG},
                        mr: pr, mr + "/versions": [revision], mr + "/versions/123": revision,
                        mr + "/discussions": [], mr + "/pipelines": [{"id": 88, "sha": "d" * 40}],
                    }
                    return httpx.Response(200, json=responses[path])

                client = httpx.Client
                def fake_client(origin, secret):
                    return client(base_url=origin + "/api/v4/", headers={"PRIVATE-TOKEN": secret},
                                  transport=httpx.MockTransport(gitlab))

                data = {"operator_only": True, "repos": []}
                with patch.dict(SETTINGS["save"].__globals__, gitlab_client=fake_client):
                    SETTINGS["save_shared"](data, {"origin": ORIGIN, "token": GROUP})
                    expected_token = token
                    values = {"origin": ORIGIN, "slug": SLUG, "credential": credential}
                    if credential == "group":
                        values["shared_revision"] = SETTINGS["shared_revision"](data["gitlab"])
                    else:
                        values["token"] = token
                    data = SETTINGS["save"](data, values)
                self.assertEqual(data["gitlab"]["token"], GROUP)
                if credential == "dedicated":
                    self.assertEqual(data["repos"][0]["gitlab"]["token"], DEDICATED)

                path = Path(directory) / "config.json"
                path.write_text(json.dumps(data))
                config = load_global_config(path)
                config.state_db = str(Path(directory) / "state.db")
                daemon._shutdown_event.clear()
                def provider_for(global_config, repo):
                    provider = get_provider(global_config, repo)
                    original = provider.client
                    provider.client = client(base_url=original.base_url, headers=original.headers,
                                             transport=httpx.MockTransport(gitlab))
                    original.close()
                    providers.append(provider)
                    return provider

                def model(prompt, context=None):
                    prompts.append((prompt, context))
                    return {"summary": "Synthetic review", "findings": [{"severity": "suggestion",
                            "category": "Correctness", "title": "Fixture", "file": "new.py", "line": 1,
                            "issue": "Synthetic issue", "priority": "P2"}]}

                def contextual(provider, review_pr, version, files, instructions):
                    context = GitLabContext(provider, review_pr, version)
                    self.assertEqual(context.test_report(), {"status": "unavailable", "commit": HEAD})
                    self.assertIsNone(context.test_evidence())
                    return isolated_codex.review_gitlab_diff(version, files, instructions,
                                                             context=("http://127.0.0.1:1234/mcp/" + "a" * 64, False))

                def publish(provider, state, review_pr, version, generate):
                    Publisher(provider, state, review_pr, version).publish(generate)

                with patch.object(daemon, "get_provider", side_effect=provider_for), \
                        patch.object(isolated_codex.sys, "platform", "linux"), \
                        patch.object(cloudron_codex, "request_review", side_effect=model), \
                        patch.object(daemon.signal, "signal"):
                    self.assertTrue(daemon.review_single_pr(config, "project-22", 42,
                                    contextual_reviewer=contextual, operator_publish=publish))
                for provider in providers:
                    provider.client.close()
                self.assertEqual(len(prompts), 1)
                self.assertIn("correctness and security", prompts[0][0])
                self.assertIn("call test_report", prompts[0][0])
                self.assertIn("Only report test results actually observed", prompts[0][0])
                self.assertEqual([path for path, _ in writes], [mr + "/discussions", mr + "/notes"])
                self.assertEqual(writes[0][1]["position"]["new_line"], 1)
                self.assertNotIn("GitLab pipeline", writes[-1][1]["body"])
                self.assertNotIn("JUnit", writes[-1][1]["body"])
                self.assertFalse(any("/projects/fixture/private" in path for _, path in calls if "/merge_requests" in path))
                with closing(StateDB(config.state_db)) as state:
                    self.assertTrue(state.has_review(ORIGIN + "/22", 42,
                                    f"{HEAD}:{'a' * 40}:{'b' * 40}:123"))


if __name__ == "__main__":
    unittest.main()
