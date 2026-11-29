"""GitLab origin registration, history identity and project selection on synthetic state."""

import fcntl
import io
import json
import os
import runpy
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml
from reviewd import cloudron_requests as requests
from reviewd.state import StateDB

CODE = Path(os.environ.get("REVIEWD_CODE_DIR", "/app/code"))
SETTINGS = runpy.run_path(str(CODE / "settings.py"))
SERVICE = runpy.run_path(str(CODE / "service.py"))
A, B = "https://a.example.invalid", "https://b.example.invalid:8443"


@contextmanager
def local_activation_file(path, *, lock=None):
    # The service requires a root-owned marker; these local fixtures run as the test user.
    with path.open("rb") as handle:
        if lock is not None:
            fcntl.flock(handle.fileno(), lock)
        yield handle


class InstanceConfiguration(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = directory / "config.yaml"
        self.database = str(directory / "state.db")
        self.enterContext(
            patch.dict(
                SETTINGS["save_origin"].__globals__,
                CONFIG=self.config,
                STATE_DB=self.database,
                RESTORED=directory / "restore",
            )
        )
        self.enterContext(patch.object(requests, "STATE_DB", self.database))
        self.db = StateDB(self.database)
        self.addCleanup(self.db.close)
        requests.initialize()

    def test_register_without_network_and_isolate_credentials_and_history(self):
        data = {"operator_only": True, "repos": []}
        with patch(
            "httpx.Client",
            side_effect=AssertionError("No network for address registration"),
        ):
            self.assertEqual(
                SETTINGS["save_origin"](
                    data,
                    {"origin": A, "expected_origin": "", "instance_revision": "legacy"},
                ),
                {"ok": True},
            )
        state = SETTINGS["summarize"](data)
        self.assertEqual(
            (state["instance_origin"], state["shared_origin"], state["repos"]),
            (A, "", []),
        )
        data.update(
            gitlab={
                "shared": True,
                "url": A,
                "bot": "groupbot",
                "token": "synthetic-group-fixture",
            },
            repos=[
                SETTINGS["project_entry"]("project-42", "atelier/atlas", "groupbot", 42)
            ],
        )
        for origin in (A, B):
            key = origin + "/42"
            with self.db.conn:
                self.db.conn.execute(
                    "INSERT INTO reviews(repo_slug,pr_id,source_commit,status,finished_at) VALUES(?,1,'rev','success',CURRENT_TIMESTAMP)",
                    (key,),
                )
                requests.record_title(self.db.conn, key, 1, "rev", "MR on " + origin)
        args = {
            "origin": B,
            "expected_origin": A,
            "instance_revision": state["instance_revision"],
        }
        self.assertTrue(SETTINGS["save_origin"](data, args)["ok"])
        data = yaml.safe_load(self.config.read_text())
        state = SETTINGS["summarize"](data)
        self.assertEqual(
            (state["instance_origin"], state["shared_origin"], len(state["repos"])),
            (B, "", 0),
        )
        self.assertNotIn("synthetic-group-fixture", json.dumps(state))
        self.assertTrue(SETTINGS["save_origin"](data, args)["conflict"])
        history = SETTINGS["activity"]([], origin=B)
        self.assertEqual(history["completed"], 1)
        self.assertEqual([r["title"] for r in history["recent"]], ["MR on " + B])
        with self.assertRaises(ValueError):
            SETTINGS["check_origin"](data, A)
        self.assertTrue(
            SETTINGS["save_origin"](
                data,
                {
                    "origin": A,
                    "expected_origin": B,
                    "instance_revision": state["instance_revision"],
                },
            )["ok"]
        )
        restored = SETTINGS["summarize"](data)
        self.assertEqual(
            (restored["shared_origin"], restored["repos"][0]["key"]), (A, A + "/42")
        )

    def test_origin_keeps_uncertain_legacy_writes_without_assigning_a_project(self):
        with self.db.conn as db:
            db.execute("CREATE TABLE gitlab_review_outbox(origin,repo,iid,revision,project_key,uncertain)")
            for host in (A + "/api/v4/", A + ":443/api/v4", B + "/api/v4"):
                db.execute("INSERT INTO gitlab_review_outbox VALUES(?, 'atelier/ancien',1,'rev',NULL,1)", (host,))
        result = SETTINGS["activity"]([], origin=A)
        self.assertEqual(result["uncertain"], 2)
        self.assertTrue(all(row["project"] is None for row in result["publications_uncertain"]))

    def project_selection_fixture(self, selected):
        self.config.write_text(yaml.safe_dump({
            "operator_only": True,
            "gitlab": {"url": A, "bot": "fixture", "token": "synthetic-token", "shared": True},
            "repos": [SETTINGS["project_entry"]("project-42", "atelier/atlas", "fixture", 42),
                      SETTINGS["project_entry"]("project-43", "atelier/beta", "fixture", 43)],
            "operator_selection": selected,
        }))
        self.activation = self.config.parent / "activation"
        self.restored = self.config.parent / "restore"
        self.account_auth, self.included_usage = "connected", True
        self.token_states = {}

        def child(_uid, module, action, values=None):
            if module == "codex_account":
                if action == "access":
                    return {"primary": "chatgpt", "fallback": False, "api_key_set": False}
                if action == "check":
                    return {"auth": self.account_auth}
                if action == "refresh":
                    return {"included_usage_allowed": self.included_usage}
            if module == "settings" and action == "read":
                settings = SETTINGS["summarize"](yaml.safe_load(self.config.read_text()))
                for item in settings["repos"]:
                    item.update({"scan": {}, **self.token_states.get(item["key"], {})})
                return settings
            if module == "settings" and action == "remember-selection":
                with patch("sys.stdin", io.StringIO(json.dumps(values))):
                    SETTINGS["main"](action)
                return {}
            if module == "settings" and action == "interrupt":
                return {}
            raise AssertionError((module, action))

        operator = SERVICE["Operator"]()
        self.enterContext(patch.dict(operator.handle.__globals__, ACTIVATION=self.activation,
                                     RESTORED=self.restored, LOCK=str(self.config.parent / "lease"),
                                     POLLER_UID=os.getgid(), activation_file=local_activation_file, run_child=child))
        return operator

    def test_resume_from_global_pause_arms_only_the_clicked_project(self):
        operator = self.project_selection_fixture([])
        for key in (A + "/42", A + "/43"):
            operator.handle("resume-project", "operator", {"key": key, "revision": operator.activation_revision})
        operator.handle("pause", "operator", {"revision": operator.activation_revision})
        self.assertFalse(self.activation.exists())
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/42", A + "/43"])
        old_revision = operator.activation_revision
        result = operator.handle("resume-project", "operator", {"key": A + "/42", "revision": old_revision})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(self.activation.read_text(), "project-42\n")
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/42"])
        with self.assertRaises(SERVICE["OperatorError"]):
            operator.handle("pause-project", "operator", {"key": A + "/42", "revision": old_revision})
        self.assertEqual(self.activation.read_text(), "project-42\n")

    def test_adding_and_removing_projects_preserves_the_running_poller(self):
        operator = self.project_selection_fixture([])
        operator.check_tokens = lambda _now: None

        class Poller:
            stopped = False

            def poll(self):
                return 0 if self.stopped else None

            def send_signal(self, _signal):
                self.stopped = True

            def wait(self, timeout):
                return 0

        poller = Poller()
        operator.handle("resume-project", "operator", {"key": A + "/42", "revision": operator.activation_revision})
        with patch.object(SERVICE["subprocess"], "Popen", return_value=poller) as start:
            operator.tick()
        self.assertEqual(operator.mode, "running")
        self.assertEqual(start.call_args.args[0][-2:], ("--selected", "project-42"))
        operator.handle("resume-project", "operator", {"key": A + "/43", "revision": operator.activation_revision})
        self.assertEqual(operator.scope(), ["project-42", "project-43"])
        self.assertIs(operator.poller, poller)
        operator.handle("pause-project", "operator", {"key": A + "/42", "revision": operator.activation_revision})
        self.assertEqual(operator.scope(), ["project-43"])
        self.assertIs(operator.poller, poller)
        operator.handle("pause-project", "operator", {"key": A + "/43", "revision": operator.activation_revision})
        self.assertFalse(self.activation.exists())
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [])
        self.assertTrue(poller.stopped)

    def test_missing_prerequisites_refuse_resume_without_changing_selection(self):
        operator = self.project_selection_fixture([A + "/43"])
        revision = operator.activation_revision
        request = {"key": A + "/42", "revision": revision}
        with self.subTest("restored backup"):
            self.restored.touch()
            with self.assertRaisesRegex(SERVICE["OperatorError"], "restauration"):
                operator.handle("resume-project", "operator", request)
            self.restored.unlink()
        with self.subTest("unavailable account"):
            self.account_auth = "expired"
            with self.assertRaises(SERVICE["OperatorError"]):
                operator.handle("resume-project", "operator", request)
            self.account_auth = "connected"
        with self.subTest("unavailable quota"):
            self.included_usage = False
            with self.assertRaises(SERVICE["OperatorError"]):
                operator.handle("resume-project", "operator", request)
            self.included_usage = True
        with self.subTest("unknown project"):
            with self.assertRaises(SERVICE["OperatorError"]):
                operator.handle("resume-project", "operator", {**request, "key": A + "/99"})
        with self.subTest("missing credential"):
            data = yaml.safe_load(self.config.read_text())
            data["gitlab"]["token"] = ""
            self.config.write_text(yaml.safe_dump(data))
            with self.assertRaises(SERVICE["OperatorError"]):
                operator.handle("resume-project", "operator", request)
            data["gitlab"]["token"] = "synthetic-token"
            self.config.write_text(yaml.safe_dump(data))
        with self.subTest("account operation holds the lease"):
            with operator.reserve_execution():
                with self.assertRaises(SERVICE["OperatorError"]):
                    operator.handle("resume-project", "operator", request)
        self.assertFalse(self.activation.exists())
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/43"])
        self.assertEqual(operator.activation_revision, revision)

    def test_cannot_add_a_project_while_codex_or_restore_is_blocked(self):
        operator = self.project_selection_fixture([])
        operator.handle("resume-project", "operator", {"key": A + "/42", "revision": operator.activation_revision})
        revision = operator.activation_revision
        request = {"key": A + "/43", "revision": revision}
        self.account_auth = "expired"
        with self.assertRaises(SERVICE["OperatorError"]):
            operator.handle("resume-project", "operator", request)
        self.account_auth = "connected"
        operator.usage_allowed = False
        with self.assertRaises(SERVICE["OperatorError"]):
            operator.handle("resume-project", "operator", request)
        operator.usage_allowed = True
        self.restored.touch()
        with self.assertRaises(SERVICE["OperatorError"]):
            operator.handle("resume-project", "operator", request)
        self.assertEqual(operator.scope(), ["project-42"])
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/42"])
        self.assertEqual(operator.activation_revision, revision)

    def test_restore_requires_confirmation_before_single_project_activation(self):
        operator = self.project_selection_fixture([A + "/42", A + "/43"])
        self.restored.touch()
        request = {"key": A + "/42", "revision": operator.activation_revision}
        with self.assertRaises(SERVICE["OperatorError"]):
            operator.handle("resume-project", "operator", request)
        operator.handle("confirm-restore", "operator", {"confirm": "yes"})
        operator.handle("resume-project", "operator", request)
        self.assertFalse(self.restored.exists())
        self.assertEqual(operator.scope(), ["project-42"])
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/42"])

    def assert_token_blocks_collection(self, token_state, reason, *, active):
        operator = self.project_selection_fixture([A + "/43"])
        target = A + "/43" if active else A + "/42"
        if active:
            operator.handle("resume-project", "operator", {"key": A + "/42", "revision": operator.activation_revision})
        self.token_states[target] = token_state
        revision = operator.activation_revision
        selection = yaml.safe_load(self.config.read_text())["operator_selection"]
        with self.assertRaisesRegex(SERVICE["OperatorError"], reason):
            operator.handle("resume-project", "operator", {"key": target, "revision": revision})
        self.assertEqual(operator.scope(), ["project-42"] if active else None)
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], selection)
        self.assertEqual(operator.activation_revision, revision)

    def test_expired_token_cannot_start_collection(self):
        self.assert_token_blocks_collection({"token_days": 0}, "expiré", active=False)

    def test_revoked_token_cannot_start_collection(self):
        self.assert_token_blocks_collection({"token_error": "token-revoked"}, "révoqué", active=False)

    def test_expired_token_cannot_join_active_collection(self):
        self.assert_token_blocks_collection({"token_days": 0}, "expiré", active=True)

    def test_revoked_token_cannot_join_active_collection(self):
        self.assert_token_blocks_collection({"token_error": "token-revoked"}, "révoqué", active=True)

    def test_newer_successful_current_scan_supersedes_old_token_revocation(self):
        operator = self.project_selection_fixture([])
        operator.handle("resume-project", "operator", {"key": A + "/42", "revision": operator.activation_revision})
        operator.poll_run = "current"
        self.token_states[A + "/43"] = {
            "token_error": "token-revoked", "token_checked_at": "2026-11-28 10:00:00",
            "scan": {"poll_run": "current", "error": None, "checked_at": "2026-11-28 11:00:00"},
        }
        operator.handle("resume-project", "operator", {"key": A + "/43", "revision": operator.activation_revision})
        self.assertEqual(operator.scope(), ["project-42", "project-43"])

    def test_failed_activation_write_preserves_the_previous_selection(self):
        operator = self.project_selection_fixture([A + "/43"])
        revision = operator.activation_revision
        with patch.object(operator, "write_scope", side_effect=OSError("fixture write failure")):
            with self.assertRaises(OSError):
                operator.handle("resume-project", "operator", {"key": A + "/42", "revision": revision})
        self.assertFalse(self.activation.exists())
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/43"])
        self.assertEqual(operator.activation_revision, revision)

    def test_failed_live_scope_write_leaves_running_selection_unchanged(self):
        operator = self.project_selection_fixture([])
        operator.handle("resume-project", "operator", {"key": A + "/42", "revision": operator.activation_revision})
        revision = operator.activation_revision
        with patch.object(operator, "write_scope", side_effect=OSError("fixture write failure")):
            with self.assertRaises(OSError):
                operator.handle("resume-project", "operator", {"key": A + "/43", "revision": revision})
        self.assertEqual(operator.scope(), ["project-42"])
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/42"])
        self.assertEqual(operator.activation_revision, revision)

    def test_failed_remember_does_not_stop_the_last_project(self):
        operator = self.project_selection_fixture([])
        operator.handle("resume-project", "operator", {"key": A + "/42", "revision": operator.activation_revision})
        revision = operator.activation_revision
        with patch.object(operator, "remember", side_effect=OSError("fixture write failure")):
            with self.assertRaises(OSError):
                operator.handle("pause-project", "operator", {"key": A + "/42", "revision": revision})
        self.assertEqual(operator.scope(), ["project-42"])
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/42"])
        self.assertEqual(operator.activation_revision, revision)

    def test_failed_pause_keeps_the_persisted_selection_when_marker_remains(self):
        operator = self.project_selection_fixture([])
        operator.handle("resume-project", "operator", {"key": A + "/42", "revision": operator.activation_revision})
        revision = operator.activation_revision
        with patch.object(operator, "pause", side_effect=OSError("fixture unlink failure")):
            with self.assertRaises(OSError):
                operator.handle("pause-project", "operator", {"key": A + "/42", "revision": revision})
        self.assertEqual(operator.scope(), ["project-42"])
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/42"])
        self.assertEqual(operator.activation_revision, revision)

    def test_restart_and_restore_do_not_arm_remembered_projects(self):
        operator = self.project_selection_fixture([A + "/42", A + "/43"])
        operator.check_tokens = lambda _now: None
        operator.pending_requests = False
        with patch.object(SERVICE["subprocess"], "Popen") as start:
            operator.tick()
            self.restored.touch()
            restarted = SERVICE["Operator"]()
            restarted.check_tokens = lambda _now: None
            restarted.pending_requests = False
            restarted.tick()
        start.assert_not_called()
        self.assertFalse(self.activation.exists())
        self.assertEqual(yaml.safe_load(self.config.read_text())["operator_selection"], [A + "/42", A + "/43"])


if __name__ == "__main__":
    unittest.main()
