"""Exercise console access flows with synthetic OAuth and GitLab services."""

import io
import hashlib
import json
import os
import runpy
import struct
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import httpx
import yaml

CODE = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
SETTINGS = runpy.run_path(str(CODE / "settings.py"))
SERVICE = runpy.run_path(str(CODE / "service.py"))
STATUS = runpy.run_path(str(CODE / "status.py"))
ORIGIN = "https://gitlab.example.invalid"
APP_ORIGIN = "https://reviewd.example.invalid"
GROUP = "synthetic-group-token"
GROUP_ROTATED = "synthetic-group-rotated"
OTHER_GROUP = "synthetic-group-other"
BOT = "group_fixture_bot"


class OAuthTransitions(unittest.TestCase):
    def test_english_account_states_and_blocked_actions(self):
        language = STATUS["LANGUAGE"].set("en")
        self.addCleanup(STATUS["LANGUAGE"].reset, language)
        base = {"auth": "authorizing", "usage_allowed": None, "device": {"code": "TEST-CODE"},
                "armed": False}
        panel = STATUS["chatgpt_panel"](base, "csrf")
        self.assertIn("TEST-CODE", panel)
        self.assertIn("Reviewd waits for authorization for up to 15 minutes.", panel)
        other = STATUS["chatgpt_panel"]({**base, "device": None}, "csrf")
        self.assertIn("A sign-in is in progress from another operator session.", other)
        busy = STATUS["chatgpt_panel"]({**base, "device": None, "auth": "connected", "manual_running": True}, "csrf")
        self.assertIn("Wait for the on-demand review to finish before changing the connection.", busy)
        expired = STATUS["chatgpt_panel"]({**base, "device": None, "auth": "expired"}, "csrf")
        self.assertIn("The sign-in expired or cannot be verified. Reconnect ChatGPT.", expired)
        self.assertIn("Reconnect ChatGPT", expired)
        armed = STATUS["chatgpt_panel"]({**base, "device": None, "auth": "connected", "armed": True}, "csrf")
        self.assertIn("Pause collection before changing the ChatGPT connection.", armed)
        self.assertNotIn('value="connect"', armed)
        self.assertNotIn('value="refresh"', armed)
        self.assertNotIn('value="disconnect"', armed)

    def test_device_cancel_expire_reconnect_and_unavailable_usage(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        operator = SERVICE["Operator"]()
        clock = SimpleNamespace(now=1000, monotonic=lambda: clock.now)
        account = {"auth": "disconnected", "allowed": False}
        processes, leases = [], []

        class Process:
            def __init__(self):
                self.stdout = io.BytesIO(b'{"url":"https://auth.openai.com/codex/device","code":"TEST-CODE"}\n')
                self.returncode = None

            def poll(self):
                return self.returncode

        def start(*_args, **_kwargs):
            process = Process()
            processes.append(process)
            return process

        def stop(process, *_args, **_kwargs):
            if process is not None and process.returncode is None:
                process.returncode = -15

        def child(_uid, module, action, *_args):
            if module == "codex_account":
                if action == "check":
                    return {"auth": account["auth"]}
                if action == "access":
                    return {"primary": "chatgpt", "fallback": False, "api_key_set": False}
                if action == "refresh":
                    return {"auth": "connected", "included_usage_allowed": account["allowed"]}
                if action == "disconnect":
                    account["auth"] = "disconnected"
                    return {"auth": "disconnected"}
            if action == "queue-pending":
                return {"pending": False}
            if module == "settings" and action == "read":
                return {"repos": [], "selected": [], "activity": {"recent": [], "manual": []}}
            raise AssertionError((module, action))

        def lease():
            handle = io.StringIO()
            leases.append(handle)
            return handle

        globals_ = SERVICE["Operator"].handle.__globals__
        self.enterContext(patch.dict(globals_, ACTIVATION=work / "active", RESTORED=work / "restored",
                                     time=clock, stop=stop, run_child=child,
                                     select=SimpleNamespace(select=lambda *_: ([True], [], [])),
                                     subprocess=SimpleNamespace(Popen=start, TimeoutExpired=subprocess.TimeoutExpired,
                                                                DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE)))
        self.enterContext(patch.object(operator, "reserve_idle", side_effect=lease))
        self.enterContext(patch.object(operator, "check_tokens"))

        operator.handle("connect", "admin", {})
        state = operator.state("admin")
        panel = STATUS["chatgpt_panel"](state, "csrf")
        self.assertIn("TEST-CODE", panel)
        self.assertIn("https://auth.openai.com/codex/device", panel)
        self.assertIn("En attente de l’autorisation", panel)
        self.assertIn('value="cancel"', panel)
        other = STATUS["chatgpt_panel"](operator.state("other-admin"), "csrf")
        self.assertNotIn("TEST-CODE", other)
        self.assertIn("autre session opérateur", other)
        with self.assertRaises(ValueError):
            operator.handle("cancel", "other-admin", {})
        operator.handle("cancel", "admin", {})
        self.assertTrue(leases[-1].closed)
        self.assertEqual(operator.runtime()["auth"], "disconnected")

        clock.now += 61
        operator.handle("connect", "admin", {})
        clock.now += SERVICE["DEVICE_SECONDS"] + 1
        operator.tick()
        self.assertTrue(leases[-1].closed)
        expired = {**operator.runtime(), "device": operator.device}
        self.assertEqual(expired["auth"], "expired")
        self.assertIn("Reconnecter ChatGPT", STATUS["chatgpt_panel"](expired, "csrf"))
        armed = STATUS["chatgpt_panel"]({**expired, "armed": True}, "csrf")
        self.assertIn("Suspends la collecte", armed)
        self.assertNotIn('value="connect"', armed)
        operator.handle("connect", "admin", {})
        account["auth"] = "connected"
        processes[-1].returncode = 0
        operator.tick()
        self.assertEqual(operator.runtime()["auth"], "connected")
        self.assertIn("Reconnecter", STATUS["chatgpt_panel"]({**operator.runtime(), "device": None}, "csrf"))
        connected_armed = STATUS["chatgpt_panel"]({**operator.runtime(), "device": None, "armed": True}, "csrf")
        self.assertIn("Suspends la collecte", connected_armed)
        self.assertNotIn('value="connect"', connected_armed)
        self.assertNotIn('value="refresh"', connected_armed)
        self.assertNotIn('value="disconnect"', connected_armed)
        busy = STATUS["chatgpt_panel"]({**operator.runtime(), "device": None, "manual_running": True}, "csrf")
        self.assertIn("Attends la fin de la revue à la demande", busy)
        self.assertNotIn('value="connect"', busy)
        operator.handle("refresh", "admin", {})
        self.assertFalse(operator.runtime()["usage_allowed"])
        self.assertIn("Usage Codex inclus indisponible", STATUS["chatgpt_panel"](
            {**operator.runtime(), "device": None}, "csrf"))
        with self.assertRaisesRegex(ValueError, "usage Codex inclus"):
            operator.ensure_usage()
        self.assertFalse((work / "active").exists())
        account["allowed"] = True
        operator.handle("refresh", "admin", {})
        self.assertTrue(operator.runtime()["usage_allowed"])
        operator.handle("disconnect", "admin", {})
        self.assertEqual(operator.runtime()["auth"], "disconnected")

    def test_active_collection_rejects_access_mutations(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active = work / "active"
        active.write_text("fixture\n")
        globals_ = SERVICE["Operator"].handle.__globals__
        self.enterContext(patch.dict(globals_, ACTIVATION=active))
        with patch.dict(globals_, run_child=lambda *_: self.fail("unexpected mutation")):
            for action in ("connect", "save", "save-shared", "renew-project", "save-origin",
                           "enroll-projects", "enable-hook", "disable-hook", "save-routing", "save-api-key", "remove-api-key"):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "Pause polling"):
                    SERVICE["Operator"]().handle(action, "admin", {})


class GitLabConsole(unittest.TestCase):
    def setUp(self):
        self.data = {"operator_only": True, "repos": [], "gitlab": {
            "url": ORIGIN, "token": GROUP, "bot": BOT, "shared": True, "operator_revision": "fixture"}}
        self.pages = {1: list(range(1, 26)), 2: [26, 27, 28]}
        self.calls = []
        self.credentials_seen = []
        self.status_globals = STATUS["StatusHandler"].do_POST.__globals__
        self.settings_globals = SETTINGS["discover_projects"].__globals__
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = work / "config.yaml"
        self.enterContext(patch.dict(self.settings_globals, gitlab_client=self.client, CONFIG=self.config))
        self.service_globals = SERVICE["Operator"].handle.__globals__
        self.supervisor = SERVICE["Operator"]()
        self.child_errors = io.StringIO()

        class SettingsProcess:
            # The real run_child still builds and parses the private JSON protocol;
            # this fixture replaces only the OS child process and its GitLab I/O.
            def __init__(process, command, **options):
                self.assertEqual(Path(command[-2]).name, "settings.py")
                self.assertEqual(options["stdout"], subprocess.PIPE)
                self.assertEqual(options["stderr"], subprocess.DEVNULL)
                process.action = command[-1]
                process.returncode = None

            def __enter__(process):
                return process

            def __exit__(process, *_):
                return False

            def communicate(process, payload, timeout):
                self.assertGreater(timeout, 0)
                protocol = io.StringIO()
                with patch("sys.stdin", io.StringIO(payload.decode())), redirect_stdout(protocol), \
                        redirect_stderr(self.child_errors):
                    SETTINGS["main"](process.action)
                process.returncode = 0
                return protocol.getvalue().encode(), None

            def poll(process):
                return process.returncode

        fake_subprocess = SimpleNamespace(Popen=SettingsProcess, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
                                          TimeoutExpired=subprocess.TimeoutExpired)
        peer_socket = SimpleNamespace(SOL_SOCKET=1, SO_PEERCRED=2)
        self.enterContext(patch.dict(self.service_globals, ACTIVATION=work / "active", RESTORED=work / "restored",
                                     LOCK=str(work / "lock"), subprocess=fake_subprocess, socket=peer_socket))
        self.enterContext(patch.dict(self.status_globals, APP_ORIGIN=APP_ORIGIN, PROXY_IP="127.0.0.1",
                                     operator=self.operator))
        self.enterContext(patch.object(STATUS["StatusHandler"], "authenticate", lambda _self: "admin"))
        self.logs = io.StringIO()
        self.stdout_logs = io.StringIO()
        self.enterContext(redirect_stderr(self.logs))
        self.enterContext(redirect_stdout(self.stdout_logs))
        self.server = HTTPServer(("127.0.0.1", 0), STATUS["StatusHandler"])
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def client(self, origin, token):
        self.assertEqual(origin, ORIGIN)
        return httpx.Client(base_url=f"{origin}/api/v4/", headers={"PRIVATE-TOKEN": token},
                            transport=httpx.MockTransport(self.gitlab))

    def gitlab(self, request):
        path = request.url.path
        token = request.headers["PRIVATE-TOKEN"]
        self.credentials_seen.append(token)
        self.calls.append((path, dict(request.url.params)))
        if path == "/api/v4/user":
            name = {GROUP: BOT, GROUP_ROTATED: BOT, OTHER_GROUP: "other_group_bot",
                    "synthetic-project-old": "project_1_bot_fixture",
                    "synthetic-project-new": "project_1_bot_fixture",
                    "synthetic-project-other": "project_1_bot_other"}[token]
            return httpx.Response(200, json={"username": name, "bot": True, "is_admin": False})
        if path == "/api/v4/projects":
            params = request.url.params
            self.assertEqual((params["membership"], params["visibility"], params["archived"]),
                             ("true", "private", "false"))
            page = int(params["page"])
            ids = self.pages.get(page, [])
            if params.get("search") == "needle":
                ids = [item for item in ids if item in (26, 27)]
            elif params.get("search") == "empty":
                ids = []
            return httpx.Response(200, json=[self.project(item) for item in ids])
        parts = path.split("/")
        project = int(parts[4])
        if len(parts) == 5:
            return httpx.Response(200, json=self.project(project))
        if parts[-2] == "notes":
            return httpx.Response(200, json={"id": int(parts[-1]), "system": False,
                    "body": f"@project_{project}_bot_fixture review", "created_at": datetime.now(timezone.utc).isoformat(),
                    "author": {"id": 77, "username": "developer"}})
        if parts[-2:] == ["all", "77"]:
            return httpx.Response(200, json={"id": 77, "state": "active", "access_level": 30})
        raise AssertionError(path)

    @staticmethod
    def project(project):
        return {"id": project, "path_with_namespace": f"team/project-{project}",
                "visibility": "private", "archived": False}

    def state(self):
        state = SETTINGS["summarize"](self.data)
        for repo in state["repos"]:
            repo.update(scan={}, token_expiry=None, token_days=None, token_error=None,
                        collection={"selected": False, "monitored": False, "reason": "outside", "access": None})
        return {**state, "mode": "paused", "armed": False, "auth": "connected", "usage_allowed": None,
                "device": None, "recovery_check": False, "manual_running": False,
                "activation_revision": "fixture", "shared_token": {},
                "activity": {"running": 0, "completed": 0, "attention": 0, "uncertain": 0,
                             "queued": 0, "recent": [], "manual": []}}

    def operator(self, action, user, values=None):
        if action == "state":
            return self.state()
        try:
            if action == "browse-projects":
                return {"projects": SETTINGS["discover_projects"](self.data, values)}
            if action == "enroll-projects":
                self.data = SETTINGS["enroll_projects"](self.data, values)
                return {"ok": True}
            if action in {"enable-hook", "disable-hook"}:
                self.config.write_text(json.dumps(self.data))
                request = SERVICE["OperatorRequest"].__new__(SERVICE["OperatorRequest"])
                request.request = SimpleNamespace(settimeout=lambda _seconds: None,
                                                  getsockopt=lambda *_: struct.pack("3i", 1, SERVICE["STATUS_UID"], 1))
                request.rfile = io.BytesIO(json.dumps({"action": action, "user": user, "values": values}).encode() + b"\n")
                request.wfile = io.BytesIO()
                request.server = SimpleNamespace(operator=self.supervisor)
                request.handle()
                self.data = yaml.safe_load(self.config.read_text())
                return json.loads(request.wfile.getvalue())
            if action == "webhook":
                result = SETTINGS["webhook_target"](self.data, values)
                return {"status": 202 if result.get("authorized") else 403}
        except ValueError:
            return {"error": "La sélection a changé. Recharge la liste."}
        raise AssertionError(action)

    def request(self, action=None, values=None, *, webhook=None):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            if webhook is not None:
                secret, event = webhook
                client.request("POST", "/gitlab/webhook", json.dumps(event), headers={
                    "Content-Type": "application/json", "X-Gitlab-Event": "Note Hook", "X-Gitlab-Token": secret})
            elif action:
                data = {"csrf": STATUS["csrf"]("admin"), "action": action, **(values or {})}
                client.request("POST", "/settings", urlencode(data, doseq=True), headers={
                    "Content-Type": "application/x-www-form-urlencoded", "Origin": APP_ORIGIN})
            else:
                client.request("GET", "/projets")
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            client.close()

    def test_catalogue_pages_search_multiple_and_stale_selection(self):
        code, _, first = self.request("browse-projects", {"page": "1"})
        self.assertEqual(code, 200)
        self.assertIn("Page suivante", first)
        self.assertIn('name="project" value="25"', first)
        code, _, second = self.request("browse-projects", {"page": "2", "search": "needle"})
        self.assertEqual(code, 200)
        self.assertIn("Page précédente", second)
        self.assertNotIn("Page suivante", second)
        self.assertIn('name="project" value="26"', second)
        self.assertIn('name="project" value="27"', second)
        self.assertIn('name="search" value="needle"', second)
        empty = self.request("browse-projects", {"page": "2", "search": "empty"})[2]
        self.assertIn("Aucun projet disponible sur cette page", empty)
        selection = {"page": "2", "search": "needle", "origin": ORIGIN,
                     "shared_revision": "fixture", "project": ["26", "27"]}
        code, _, empty_selection = self.request("enroll-projects", {**selection, "project": []})
        self.assertEqual(code, 422)
        self.assertIn("La sélection a changé", empty_selection)
        self.assertEqual(self.data["repos"], [])
        self.pages[2].remove(27)
        code, _, stale = self.request("enroll-projects", selection)
        self.assertEqual(code, 422)
        self.assertIn("La sélection a changé", stale)
        self.assertEqual(self.data["repos"], [])
        self.pages[2].append(27)
        self.assertEqual(self.request("enroll-projects", selection)[0], 303)
        self.assertEqual({item["gitlab_project_id"] for item in self.data["repos"]}, {26, 27})
        self.assertTrue(any(params.get("page") == "2" and params.get("search") == "needle"
                            for path, params in self.calls if path.endswith("/projects")))
        old_revision = self.data["gitlab"]["operator_revision"]
        updated = SETTINGS["save_shared"](self.data, {"origin": ORIGIN, "token": GROUP_ROTATED})
        self.assertEqual(updated["gitlab"]["token"], GROUP_ROTATED)
        self.assertEqual(updated["gitlab"]["bot"], BOT)
        self.assertNotEqual(updated["gitlab"]["operator_revision"], old_revision)
        self.credentials_seen.clear()
        SETTINGS["discover_projects"](updated, {"page": "2"})
        self.assertEqual(self.credentials_seen, [GROUP_ROTATED, GROUP_ROTATED])
        with self.assertRaisesRegex(ValueError, "same GitLab bot"):
            SETTINGS["save_shared"](updated, {"origin": ORIGIN, "token": OTHER_GROUP})
        self.assertEqual(updated["gitlab"]["token"], GROUP_ROTATED)
        with self.assertRaises(ValueError):
            SETTINGS["enroll_projects"](updated, selection)
        self.assertNotIn(GROUP, self.request()[2])
        self.assertNotIn(GROUP_ROTATED, self.request()[2])

    def test_dedicated_renewal_must_remain_the_same_bot(self):
        self.data["repos"] = [{"name": "project-1", "provider": "gitlab", "repo_slug": "team/project-1",
                               "gitlab_project_id": 1, "bot": "project_1_bot_fixture",
                               "gitlab": {"url": ORIGIN, "token": "synthetic-project-old"}}]
        values = {"key": f"{ORIGIN}/1", "revision": "legacy", "token": "synthetic-project-other"}
        self.enterContext(patch.dict(self.settings_globals, write=lambda _data: None))
        with self.assertRaisesRegex(ValueError, "same GitLab bot"):
            SETTINGS["renew_project"](self.data, values)
        self.assertEqual(self.data["repos"][0]["gitlab"]["token"], "synthetic-project-old")
        SETTINGS["renew_project"](self.data, {**values, "token": "synthetic-project-new"})
        self.assertEqual(self.data["repos"][0]["gitlab"]["token"], "synthetic-project-new")

    def test_two_project_webhooks_rotate_disable_and_keep_secrets_out_of_logs(self):
        self.data["repos"] = [{"name": f"project-{i}", "provider": "gitlab", "repo_slug": f"team/project-{i}",
                               "gitlab_project_id": i, "bot": f"project_{i}_bot_fixture",
                               "gitlab": {"url": ORIGIN, "token": "synthetic-project-old"}} for i in (1, 2)]
        secrets = {}
        for project in (1, 2):
            code, headers, body = self.request("enable-hook", {"name": f"{ORIGIN}/{project}"})
            self.assertEqual(code, 200)
            self.assertIn("attachment", headers["Content-Disposition"])
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn(f"Projet GitLab : team/project-{project}\n", body)
            self.assertIn(f"URL : {APP_ORIGIN}/gitlab/webhook\n", body)
            self.assertIn(f"Commande : @project_{project}_bot_fixture review\n", body)
            secrets[project] = body.split("Secret : ")[1].splitlines()[0]
            hook = self.data["repos"][project - 1]["review_hook"]
            self.assertEqual(hook, {"project": project, "digest": hashlib.sha256(secrets[project].encode()).hexdigest()})
            self.assertNotIn(secrets[project], self.config.read_text())
        self.assertNotEqual(secrets[1], secrets[2])
        dashboard = self.request()[2]
        for project in (1, 2):
            self.assertIn(f"@project_{project}_bot_fixture review", dashboard)
            self.assertNotIn(secrets[project], dashboard)

        def event(project):
            return {"object_kind": "note", "object_attributes": {"id": 5, "noteable_type": "MergeRequest",
                    "action": "create", "note": f"@project_{project}_bot_fixture review"},
                    "project": {"id": project}, "merge_request": {"iid": 1}}

        all_secrets = list(secrets.values())
        for project in (1, 2):
            self.assertEqual(self.request(webhook=(secrets[project], event(project)))[0], 202)
            self.assertEqual(self.request(webhook=(secrets[3 - project], event(project)))[0], 403)
            old_hook = self.data["repos"][project - 1]["review_hook"].copy()
            code, _, rotated = self.request("enable-hook", {"name": f"{ORIGIN}/{project}"})
            self.assertEqual(code, 200)
            replacement = rotated.split("Secret : ")[1].splitlines()[0]
            all_secrets.append(replacement)
            self.assertNotEqual(secrets[project], replacement)
            hook = self.data["repos"][project - 1]["review_hook"]
            self.assertEqual(hook, {"project": project, "digest": hashlib.sha256(replacement.encode()).hexdigest()})
            self.assertNotEqual(hook["digest"], old_hook["digest"])
            self.assertNotIn(replacement, self.config.read_text())
            self.assertNotIn(secrets[project], self.config.read_text())
            self.assertEqual(self.request(webhook=(secrets[project], event(project)))[0], 403)
            self.assertEqual(self.request(webhook=(replacement, event(project)))[0], 202)
            self.assertEqual(self.request("disable-hook", {"name": f"{ORIGIN}/{project}"})[0], 303)
            self.assertEqual(self.request(webhook=(replacement, event(project)))[0], 403)
            self.assertNotIn(replacement, json.dumps(self.data))
        logs = self.logs.getvalue() + self.stdout_logs.getvalue() + self.child_errors.getvalue()
        self.assertFalse(any(secret in logs for secret in all_secrets))


if __name__ == "__main__":
    unittest.main()
