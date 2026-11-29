"""Exercise the request queue, project bounds and GitLab's note authorization."""

import io
import fcntl
import json
import os
import runpy
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

import httpx

from reviewd import cloudron_requests as requests
from reviewd.state import StateDB

CODE = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
SETTINGS = runpy.run_path(str(CODE / "settings.py"))
SERVICE = runpy.run_path(str(CODE / "service.py"))
STATUS = runpy.run_path(str(CODE / "status.py"))

ORIGIN = "https://gitlab.example.invalid"
BOT = "group_42_bot_fixture"
TOKEN = "synthetic-group-token"
SLUG = "team/fixture"
NAME = "project-42"
KEY = f"{ORIGIN}/42"


class OperatorRequests(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = str(work / "state.db")
        StateDB(self.path).close()
        self.enterContext(patch.object(requests, "STATE_DB", self.path))
        self.enterContext(patch.dict(SETTINGS["activity"].__globals__, STATE_DB=self.path))
        requests.initialize()
        self.data = {
            "operator_only": True,
            "gitlab": {"url": ORIGIN, "token": TOKEN, "bot": BOT, "shared": True},
            "repos": [{"name": NAME, "provider": "gitlab", "repo_slug": SLUG, "bot": BOT, "gitlab_project_id": 42},
                      {"name": "project-17", "provider": "gitlab", "repo_slug": "team/other",
                       "bot": BOT, "gitlab_project_id": 17}],
        }
        self.api_calls = []
        self.role = 30
        self.note_author = "developer"
        self.note_body = f"@{BOT} review"
        self.note_created = datetime.now(timezone.utc)
        self.expiry = (self.note_created.date() + timedelta(days=14)).isoformat()
        self.token_active = True
        self.private = True
        self.client = httpx.Client
        self.enterContext(patch.dict(SETTINGS["gitlab_client"].__globals__, gitlab_client=self.fixture_client))

    def fixture_client(self, origin, token):
        self.assertEqual((origin, token), (ORIGIN, TOKEN))
        return self.client(base_url=f"{origin}/api/v4/", transport=httpx.MockTransport(self.gitlab))

    def test_completed_today_counts_only_successful_finishes_in_the_current_utc_day(self):
        db = StateDB(self.path)
        try:
            with db.conn:
                for iid, outcome, day in ((1, "success", "0 days"), (2, "success", "-1 day"),
                                          (3, "interrupted", "0 days")):
                    db.conn.execute("""INSERT INTO reviews(repo_slug, pr_id, source_commit, status, finished_at)
                        VALUES (?, ?, ?, ?, datetime('now', 'start of day', ?))""", (KEY, iid, "fixture", outcome, day))
        finally:
            db.close()
        activity = SETTINGS["activity"]([], KEY)
        self.assertEqual((activity["completed"], activity["completed_today"]), (2, 1))

    def gitlab(self, request):
        self.assertEqual(request.method, "GET")
        path = request.url.path
        self.api_calls.append(path)
        entries = [
            {"iid": 1, "title": 'Normal <change>', "draft": False, "source_project_id": 42, "target_project_id": 42},
            {"iid": 2, "title": "Draft", "draft": True, "source_project_id": 42, "target_project_id": 42},
            {"iid": 3, "title": "Fork", "draft": False, "source_project_id": 17, "target_project_id": 42},
        ]
        response = {
            "/api/v4/projects/42": {"id": 42, "visibility": "private" if self.private else "public", "archived": False},
            "/api/v4/projects/42/merge_requests/1/notes/5": {
                "id": 5, "system": False, "body": self.note_body,
                "created_at": self.note_created.isoformat(), "author": {"id": 77, "username": self.note_author},
            },
            "/api/v4/projects/42/members/all/77": {"id": 77, "state": "active", "access_level": self.role},
            "/api/v4/projects/42/merge_requests": entries,
            "/api/v4/personal_access_tokens/self": {"active": self.token_active, "expires_at": self.expiry},
        }
        return httpx.Response(200, json=response[path])

    def test_queue_replay_retry_and_restore(self):
        self.assertTrue(requests.enqueue(KEY, SLUG, 1))
        self.assertFalse(requests.enqueue(KEY, SLUG, 1, 5))
        job = requests.claim()
        self.assertEqual((job["iid"], job["status"]), (1, "queued"))
        self.assertFalse(requests.enqueue(KEY, SLUG, 1))
        requests.finish(job, "publication-uncertain")
        self.assertFalse(requests.enqueue(KEY, SLUG, 1, 5))
        self.assertTrue(requests.enqueue(KEY, SLUG, 1))
        self.assertTrue(requests.enqueue(KEY, SLUG, 2))
        requests.claim()
        requests.interrupt()
        self.assertTrue(requests.pending())
        requests.interrupt(restore=True)
        self.assertFalse(requests.pending())
        manual = SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])["manual"]
        self.assertEqual({row["status"] for row in manual}, {"publication-uncertain", "interrupted"})

    def test_queue_limit_and_no_duplicate_active(self):
        with requests.database(write=True) as db:
            db.execute("INSERT INTO reviews (repo_slug, pr_id, source_commit, status) VALUES (?, 999, ?, 'error')",
                       (KEY, "a" * 40))
            failed = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        for iid in range(1, requests.MAX_REQUESTS + 1):
            self.assertTrue(requests.enqueue(KEY, SLUG, iid))
        with self.assertRaisesRegex(ValueError, "full"):
            requests.enqueue(KEY, SLUG, 999)
        self.assertFalse(requests.enqueue(KEY, SLUG, 1))
        rows = SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])["recent"]
        self.assertFalse(rows[0]["retry_eligible"])
        self.assertFalse(requests.enqueue(KEY, SLUG, 999, retry=("review", failed)))

    def test_retry_eligibility_revalidates_latest_event_and_queue(self):
        with requests.database(write=True) as db:
            db.execute("""INSERT INTO reviews (repo_slug, pr_id, source_commit, status, created_at, finished_at)
                VALUES (?, 1, ?, 'error', '2026-01-01 00:00:00', '2026-01-01 00:00:00')""", (KEY, "a" * 40))
            older = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.assertTrue(requests.enqueue(KEY, SLUG, 1))
        job = requests.claim()
        requests.finish(job, "publication-uncertain")
        with requests.database(write=True) as db:
            db.execute("UPDATE review_requests SET finished_at = '2026-01-02 00:00:00' WHERE id = ?", (job["id"],))
        activity = SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])
        self.assertFalse(activity["recent"][0]["retry_eligible"])
        self.assertTrue(activity["manual"][0]["retry_eligible"])
        self.assertFalse(requests.enqueue(KEY, SLUG, 1, retry=("review", older)))
        self.assertTrue(requests.enqueue(KEY, SLUG, 1, retry=("request", job["id"])))
        activity = SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])
        self.assertFalse(any(row["retry_eligible"] for row in activity["manual"] + activity["recent"]))
        self.assertFalse(requests.enqueue(KEY, SLUG, 1, retry=("request", job["id"])))
        latest = requests.claim()
        self.assertFalse(requests.enqueue(KEY, SLUG, 1, retry=("request", job["id"])))
        requests.finish(latest, "published")
        with requests.database(write=True) as db:
            db.execute("UPDATE review_requests SET finished_at = '2026-01-03 00:00:00' WHERE id = ?", (latest["id"],))
        self.assertFalse(requests.enqueue(KEY, SLUG, 1, retry=("request", job["id"])))

        # Equal timestamps cannot prove a failure came after a success.
        with requests.database(write=True) as db:
            db.execute("UPDATE reviews SET status = 'success', finished_at = '2026-01-03 00:00:00' WHERE id = ?", (older,))
            db.execute("UPDATE review_requests SET status = 'review-failed' WHERE id = ?", (latest["id"],))
        activity = SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])
        self.assertFalse(any(row["retry_eligible"] for row in activity["manual"] + activity["recent"]))
        self.assertFalse(requests.enqueue(KEY, SLUG, 1, retry=("request", latest["id"])))

    def test_same_second_reviews_with_a_success_do_not_offer_retry(self):
        with requests.database(write=True) as db:
            for revision, status in (("a" * 40, "error"), ("b" * 40, "error")):
                db.execute("""INSERT INTO reviews (repo_slug, pr_id, source_commit, status, created_at, finished_at)
                    VALUES (?, 1, ?, ?, '2026-01-03 00:00:00', '2026-01-03 00:00:00')""",
                           (KEY, revision, status))
            # A later upsert of the older revision retains its smaller row ID.
            db.execute("UPDATE reviews SET status = 'success' WHERE source_commit = ?", ("a" * 40,))
        activity = SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])
        failure = next(row for row in activity["recent"] if row["status"] == "error")
        self.assertFalse(failure["retry_eligible"])
        self.assertFalse(requests.enqueue(KEY, SLUG, 1, retry=("review", failure["id"])))

    def test_crashed_collector_is_interrupted_only_after_execution_lease_is_free(self):
        work = Path(self.path).parent
        config = work / "config.yaml"
        config.write_text(yaml.safe_dump(self.data))
        activation, restored, lock = work / "activation", work / "restore", work / "lease"
        with requests.database(write=True) as db:
            for iid in (1, 2):
                db.execute("INSERT INTO reviews (repo_slug, pr_id, source_commit, status) VALUES (?, ?, ?, 'running')",
                           (KEY, iid, str(iid) * 40))
        operator = SERVICE["Operator"]()
        operator.check_tokens = lambda _: None
        operator.mode = "running"

        class Poller:
            result = None

            def poll(self):
                return self.result

        poller = Poller()
        operator.poller = poller
        now = [1000.0]

        class Clock:
            @staticmethod
            def monotonic():
                return now[0]

        def child(_uid, module, action, values=None, **_):
            if module == "codex_account":
                if action == "access":
                    return {"primary": "chatgpt", "fallback": False, "api_key_set": False}
                return {"auth": "connected"} if action == "check" else {"included_usage_allowed": True}
            self.assertEqual(module, "settings")
            with patch("sys.stdin", io.StringIO(json.dumps(values or {}))), patch("sys.stdout", new_callable=io.StringIO) as output:
                SETTINGS["main"](action)
                return json.loads(output.getvalue() or "{}")

        with (patch.dict(SETTINGS["main"].__globals__, CONFIG=config, RESTORED=restored),
              patch.dict(SERVICE["Operator"].handle.__globals__, ACTIVATION=activation, RESTORED=restored,
                         LOCK=str(lock), run_child=child, time=Clock()),
              lock.open("w+") as other_worker):
            fcntl.flock(other_worker.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            operator.tick()
            self.assertEqual(operator.interruption_pending, None)
            poller.result = 1
            operator.tick()
            self.assertEqual(operator.interruption_pending, "interrupt")
            with requests.database() as db:
                self.assertEqual([row[0] for row in db.execute("SELECT status FROM reviews ORDER BY pr_id")],
                                 ["running", "running"])
            running = operator.state("synthetic-admin")
            self.assertIn("En cours</dt><dd>2", STATUS["view"]("/", running, "csrf").decode())
            self.assertFalse(any(row["retry_eligible"] for row in running["activity"]["recent"]))
            with self.assertRaisesRegex(ValueError, "confirmation de l’arrêt"):
                operator.handle("enqueue", "synthetic-admin", {"name": KEY, "iid": "1"})
            self.assertFalse(requests.pending())

            fcntl.flock(other_worker.fileno(), fcntl.LOCK_UN)
            now[0] += SERVICE["INTERRUPT_RETRY_SECONDS"]
            operator.tick()
            self.assertIsNone(operator.interruption_pending)
            stopped = operator.state("synthetic-admin")
            self.assertEqual({row["status"] for row in stopped["activity"]["recent"]}, {"interrupted"})
            first = next(row for row in stopped["activity"]["recent"] if row["pr_id"] == 1)
            self.assertTrue(first["retry_eligible"])
            self.assertIn('name="action" value="retry"', STATUS["view"]("/", stopped, "csrf").decode())
            result = operator.handle("retry", "synthetic-admin", {
                "name": KEY, "iid": "1", "kind": "review", "event": str(first["id"]),
            })
            self.assertTrue(result["queued"])
            self.assertTrue(requests.pending())

    def test_failed_pause_interruption_is_retried_with_backoff(self):
        work = Path(self.path).parent
        activation, restored, lock = work / "activation", work / "restore", work / "lease"
        with requests.database(write=True) as db:
            db.execute("INSERT INTO reviews (repo_slug, pr_id, source_commit, status) VALUES (?, 1, ?, 'running')",
                       (KEY, "a" * 40))
        operator = SERVICE["Operator"]()
        operator.check_tokens = lambda _: None
        now, attempts = [1000.0], []

        class Clock:
            @staticmethod
            def monotonic():
                return now[0]

        def child(_uid, module, action, *_args, **_kwargs):
            self.assertEqual((module, action), ("settings", "interrupt"))
            attempts.append(action)
            if len(attempts) == 1:
                raise SERVICE["OperatorError"]("Synthetic temporary database failure")
            SETTINGS["main"]("interrupt")
            return {}

        with patch.dict(SERVICE["Operator"].pause.__globals__, ACTIVATION=activation, RESTORED=restored,
                        LOCK=str(lock), run_child=child, time=Clock()):
            operator.pause()
            self.assertEqual(operator.interruption_pending, "interrupt")
            self.assertEqual(attempts, ["interrupt"])
            with requests.database() as db:
                self.assertEqual(db.execute("SELECT status FROM reviews").fetchone()[0], "running")
            operator.retry_at = now[0] + 60
            operator.tick()
            self.assertEqual(attempts, ["interrupt"])
            now[0] += SERVICE["INTERRUPT_RETRY_SECONDS"]
            operator.tick()
            self.assertEqual(attempts, ["interrupt", "interrupt"])
            self.assertIsNone(operator.interruption_pending)
            with requests.database() as db:
                self.assertEqual(db.execute("SELECT status FROM reviews").fetchone()[0], "interrupted")

    def test_failed_queue_unavailable_is_preserved_through_pause_and_retried(self):
        work = Path(self.path).parent
        activation, restored, lock = work / "activation", work / "restore", work / "lease"
        self.assertTrue(requests.enqueue(KEY, SLUG, 1))
        operator = SERVICE["Operator"]()
        operator.check_tokens = lambda _: None
        operator.interruption_pending = "queue-unavailable"
        now, attempts = [1000.0], []

        class Clock:
            @staticmethod
            def monotonic():
                return now[0]

        def child(_uid, module, action, *_args, **_kwargs):
            self.assertEqual((module, action), ("settings", "queue-unavailable"))
            attempts.append(action)
            if len(attempts) == 1:
                raise subprocess.TimeoutExpired("synthetic-interruption", 1)
            SETTINGS["main"]("queue-unavailable")
            return {}

        with patch.dict(SERVICE["Operator"].pause.__globals__, ACTIVATION=activation, RESTORED=restored,
                        LOCK=str(lock), run_child=child, time=Clock()):
            operator.pause()
            self.assertEqual(operator.interruption_pending, "queue-unavailable")
            self.assertTrue(requests.pending())
            operator.retry_at = now[0] + 60
            operator.tick()
            self.assertEqual(len(attempts), 1)
            now[0] += SERVICE["INTERRUPT_RETRY_SECONDS"]
            operator.tick()
            self.assertIsNone(operator.interruption_pending)
            self.assertFalse(requests.pending())
            with requests.database() as db:
                self.assertEqual(db.execute("SELECT status FROM review_requests").fetchone()[0], "unavailable")

    def test_worker_keeps_lease_after_parent_dies_without_passing_it_to_grandchild(self):
        work = Path(self.path).parent
        worker_file = CODE / ("qualify.py" if "REVIEWD_CODE_DIR" in os.environ else "reviewd-qualify")
        script = r'''
import os, runpy, subprocess, sys
from pathlib import Path
from types import SimpleNamespace
namespace = runpy.run_path(sys.argv[1])
qualify = namespace["qualify"]
scope = qualify.__globals__
real_path = scope["Path"]
def path(value):
    if value == "/proc/self/status":
        return SimpleNamespace(read_text=lambda: "NoNewPrivs:\t1\n")
    return real_path(value)
scope.update(Path=path, LOCK=Path(sys.argv[2]), SOCKET=Path(sys.argv[3]),
             wait_for_socket=lambda _: None, stop_runner=lambda _: None)
real_popen = subprocess.Popen
def popen(command, **kwargs):
    if command == scope["RUNNER_COMMAND"]:
        return object()
    for key in ("user", "group", "extra_groups"):
        kwargs.pop(key, None)
    worker = ("import os,subprocess,sys,time; "
              "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
              "print(os.getpid(),p.pid,flush=True); time.sleep(30)")
    return real_popen([sys.executable, "-c", worker], **kwargs)
subprocess.Popen = popen
subprocess.run = lambda *args, **kwargs: SimpleNamespace(returncode=0)
qualify(None, None, ("--requests-only",))
'''
        lock = work / "qualification.lock"
        parent = subprocess.Popen([sys.executable, "-c", script, str(worker_file), str(lock),
                                   str(work / "missing" / "runner.sock")],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        worker_pid = grandchild_pid = None
        try:
            self.assertTrue(select.select([parent.stdout], [], [], 5)[0], "Synthetic worker did not start")
            line = parent.stdout.readline().strip()
            if not line:
                self.fail(parent.stderr.read())
            worker_pid, grandchild_pid = map(int, line.split())
            parent.kill()
            parent.wait(timeout=5)
            with lock.open("r+") as competitor:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(competitor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.kill(worker_pid, signal.SIGTERM)
                worker_pid = None
                os.kill(grandchild_pid, 0)
                deadline = time.monotonic() + 5
                while True:
                    try:
                        fcntl.flock(competitor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail("The worker did not release its execution lease")
                        time.sleep(0.01)
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            if worker_pid is not None:
                try:
                    os.kill(worker_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            if grandchild_pid is not None:
                try:
                    os.kill(grandchild_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            parent.stdout.close()
            parent.stderr.close()

    def test_review_retry_follows_current_enrollment(self):
        with requests.database(write=True) as db:
            db.execute("""INSERT INTO reviews (repo_slug, pr_id, source_commit, status)
                VALUES (?, 1, ?, 'error')""", (KEY, "a" * 40))
        state = SETTINGS["summarize"](self.data)
        row = SETTINGS["activity"](state["repos"])["recent"][0]
        self.assertTrue(row["retry_eligible"])
        self.data["repos"][0]["bot"] = ""
        self.assertFalse(SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])["recent"][0]["retry_eligible"])
        config = Path(self.path).with_name("config.yaml")
        config.write_text(yaml.safe_dump(self.data))
        values = {"name": KEY, "iid": "1", "kind": "review", "event": str(row["id"])}
        with (patch.dict(SETTINGS["main"].__globals__, CONFIG=config),
              patch("sys.stdin", io.StringIO(json.dumps(values))), patch("sys.stdout", new_callable=io.StringIO) as output):
            SETTINGS["main"]("retry")
            self.assertEqual(json.loads(output.getvalue()), {"queued": False})
        self.assertFalse(requests.pending())

    def test_all_uncertain_publications_are_pageable_and_scoped(self):
        other = f"{ORIGIN}/17"
        with requests.database(write=True) as db:
            db.execute("""CREATE TABLE gitlab_review_outbox (
                repo TEXT, project_key TEXT, iid INTEGER, uncertain INTEGER, revision TEXT
            )""")
            db.executemany("INSERT INTO gitlab_review_outbox VALUES (?, ?, ?, 1, ?)", [
                *((KEY, KEY, iid, f"revision-{iid}") for iid in range(1, 8)),
                (other, other, 8, "revision-8"), (SLUG, None, 9, "revision-9"), (KEY, None, 10, "revision-10"),
            ])
        repos = SETTINGS["summarize"](self.data)["repos"]
        first = SETTINGS["activity"](repos)
        second = SETTINGS["activity"](repos, publication_page=2)
        self.assertEqual((first["uncertain"], second["uncertain"]), (10, 10))
        self.assertEqual({row["iid"] for row in first["publications_uncertain"] + second["publications_uncertain"]},
                         set(range(1, 11)))
        self.assertIsNone(first["publications_uncertain"][0]["project"])
        self.assertIsNone(first["publications_uncertain"][1]["project"])
        self.assertEqual(SETTINGS["activity"](repos, KEY)["uncertain"], 7)
        self.assertIn('/?publications=2#publications', STATUS["uncertain_publications"](first))
        self.assertIn('/?publications=1#publications', STATUS["uncertain_publications"](second))
        self.assertIn("Identité GitLab non vérifiable", STATUS["uncertain_publications"](first))
        scoped = SETTINGS["activity"](repos, KEY)
        card = STATUS["uncertain_publications"](scoped, project_card=True)
        self.assertIn('href="/#publications"', card)
        self.assertNotIn('/?publications=2', card)

    def test_uncertain_publications_distinguish_revisions_on_the_same_mr(self):
        with requests.database(write=True) as db:
            db.execute("""CREATE TABLE gitlab_review_outbox (
                repo TEXT, project_key TEXT, iid INTEGER, uncertain INTEGER, revision TEXT
            )""")
            db.executemany("INSERT INTO gitlab_review_outbox VALUES (?, ?, 1, 1, ?)", [
                (KEY, KEY, "first:<version>"), (KEY, KEY, "second:version"),
            ])
        activity = SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])
        html = STATUS["uncertain_publications"](activity)
        self.assertEqual(html.count("MR !1"), 2)
        self.assertIn("first:&lt;version&gt;", html)
        self.assertIn("second:version", html)
        self.assertNotIn("<version>", html)

    def test_only_a_recent_authorized_canonical_comment_is_accepted(self):
        hook = SETTINGS["set_hook"](self.data, {"name": KEY}, enable=True)
        secret = hook["secret"]
        self.assertNotIn(secret, json.dumps(self.data))
        target = SETTINGS["webhook_target"]
        event = {"project": 42, "iid": 1, "note": 5, "secret": secret}
        self.api_calls.clear()
        self.assertEqual(target(self.data, {**event, "secret": "a" * 43}), {})
        self.assertEqual(target(self.data, {**event, "project": 17}), {})
        self.assertEqual(self.api_calls, [])
        self.assertEqual(target(self.data, event), {"authorized": True, "name": KEY, "iid": 1, "note": 5})
        self.role = 20
        self.assertEqual(target(self.data, event), {"authorized": True})
        self.role = 30
        self.note_body += " and merge"
        self.assertEqual(target(self.data, event), {"authorized": True})
        self.note_body = f"@{BOT} review"
        self.note_author = BOT
        self.assertEqual(target(self.data, event), {"authorized": True})
        self.note_author = "developer"
        self.note_created -= timedelta(minutes=11)
        self.assertEqual(target(self.data, event), {"authorized": True})
        self.private = False
        self.assertEqual(target(self.data, event), {})
        SETTINGS["set_hook"](self.data, {"name": KEY}, enable=False)
        self.assertEqual(target(self.data, event), {})

    def test_subset_scan_notes_and_approaching_expiry_in_dashboard(self):
        settings = SETTINGS["summarize"](self.data)
        self.assertEqual(SETTINGS["list_mrs"](self.data, {"name": KEY})["choices"],
                         [{"iid": 1, "title": "Normal <change>"}])
        SETTINGS["check_tokens"](self.data)
        self.assertEqual(self.api_calls.count("/api/v4/personal_access_tokens/self"), 1)
        requests.scan(KEY, poll_run="old")
        requests.scan(f"{ORIGIN}/17", poll_run="current")
        requests.scan(KEY, "gitlab-access", poll_run="current")
        settings = SETTINGS["dashboard_gitlab"](self.data, settings)
        self.assertEqual(settings["shared_token"]["token_days"], 14)
        self.assertTrue(settings["repos"][0]["scan"]["success_at"])
        self.assertEqual(settings["repos"][0]["scan"]["error"], "gitlab-access")
        self.assertNotIn(TOKEN, json.dumps(settings))
        operator = SERVICE["Operator"]()
        with tempfile.TemporaryDirectory() as work:
            flag = Path(work) / "poll-repository"
            settings_globals = SERVICE["Operator"].enable.__globals__
            self.enterContext(patch.dict(settings_globals, ACTIVATION=flag, RESTORED=Path(work) / "restore",
                                         POLLER_UID=os.getgid(), run_child=lambda *_: settings))
            self.enterContext(patch.object(operator, "ensure_usage"))
            old_enable = {"project": [KEY], "revision": operator.activation_revision}
            operator.enable(old_enable)
            self.assertEqual(flag.read_text(), f"{NAME}\n")
            flag.unlink()
            with self.assertRaisesRegex(ValueError, "sélection de collecte a changé"):
                operator.handle("enable", "synthetic-admin", old_enable)
            self.assertFalse(flag.exists())
            operator.enable({"project": [KEY, f"{ORIGIN}/17"]})
            self.assertEqual(flag.read_text().splitlines(), [NAME, "project-17"])
            with self.assertRaisesRegex(ValueError, "sélection GitLab a changé"):
                operator.enable({"project": [KEY, f"{ORIGIN}/99"]})

        state = {**settings, "scope": [NAME, "project-17"], "armed": True, "mode": "running", "recovery_check": False,
                 "activation_revision": operator.activation_revision,
                 "manual_running": False, "auth": "connected", "device": None, "usage_allowed": True,
                 "codex_access": {"primary": "chatgpt", "fallback": False, "api_key_set": False,
                                  "effective": "chatgpt"},
                 "activity": SETTINGS["activity"](SETTINGS["summarize"](self.data)["repos"])}
        operator.poll_run = "current"
        for repo in settings["repos"]:
            repo["collection"] = operator.project_collection(repo, [KEY, f"{ORIGIN}/17"], state)
        mrs = SETTINGS["list_mrs"](self.data, {"name": KEY})
        home = STATUS["view"]("/", state, "synthetic-csrf", mrs=mrs).decode()
        projects = STATUS["view"]("/projets", state, "synthetic-csrf").decode()
        self.assertEqual(projects.count(">Surveillé<"), 1)
        for page in (home, projects):
            self.assertIn("Projets sélectionnés · 2. Projets effectivement surveillés · 1.", page)
            self.assertNotIn(TOKEN, page)
        self.assertIn("Normal &lt;change&gt;", home)
        self.assertIn("Dernier passage GitLab réussi", STATUS["project_surveillance"](settings["repos"][0])[0])
        self.assertIn("À renouveler avant le " + self.expiry, projects)
        operator.poll_run = "new"
        self.assertEqual(operator.project_collection(settings["repos"][0], [KEY], state)["reason"], "awaiting-scan")
        ready = {**state, "usage_allowed": False}
        self.assertEqual(operator.project_collection(settings["repos"][0], [KEY], ready)["reason"], "quota")
        self.expiry = None
        SETTINGS["check_tokens"](self.data)
        unknown = SETTINGS["dashboard_gitlab"](self.data, SETTINGS["summarize"](self.data))
        self.assertIn("Date d’expiration indisponible", STATUS["token_notice"](unknown["shared_token"], "Groupe"))
        self.token_active = False
        SETTINGS["check_tokens"](self.data)
        revoked = SETTINGS["dashboard_gitlab"](self.data, SETTINGS["summarize"](self.data))
        self.assertEqual(operator.project_collection(revoked["repos"][0], [KEY], state)["access"], "group-access")
        key = SETTINGS["fingerprint"](ORIGIN, TOKEN)
        requests.update_token(key, None, "gitlab-access")
        requests.scan(KEY, poll_run="new")

        def latest():
            return SETTINGS["dashboard_gitlab"](self.data, SETTINGS["summarize"](self.data))["repos"][0]

        self.assertTrue(operator.project_collection(latest(), [KEY], state)["monitored"])
        requests.update_token(key, None, "gitlab-access")
        self.assertTrue(operator.project_collection(latest(), [KEY], state)["monitored"])
        requests.update_token(key, None, "token-revoked")
        self.assertEqual(operator.project_collection(latest(), [KEY], state)["access"], "group-access")
        requests.scan(KEY, poll_run="new")
        self.assertTrue(operator.project_collection(latest(), [KEY], state)["monitored"])


class ProjectIdentity(unittest.TestCase):
    ORIGINS = ("https://a.gitlab.example.invalid", "https://b.gitlab.example.invalid")
    A, B = (f"{origin}/42" for origin in ORIGINS)
    BASE, START, HEAD = "a" * 40, "b" * 40, "c" * 40
    REVISION = f"{HEAD}:{BASE}:{START}:123"

    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = work / "config.yaml"
        self.state_db = str(work / "state.db")
        StateDB(self.state_db).close()
        self.enterContext(patch.object(requests, "STATE_DB", self.state_db))
        self.enterContext(patch.dict(SETTINGS["main"].__globals__, CONFIG=self.config, STATE_DB=self.state_db,
                                     RESTORED=work / "restore", gitlab_client=self.client))
        self.api_calls = []
        self.available = True
        self.verified_review_ids = {33}
        self.project_slug = SLUG
        self.project_result_id = 42
        self.catalogue = {}
        self.client_class = httpx.Client
        self.config.write_text(yaml.safe_dump({"operator_only": True, "repos": []}))
        SETTINGS["main"]("boot")

    def client(self, origin, token):
        self.assertIn(origin, self.ORIGINS)
        self.assertIn(token, ("synthetic-project-token", "synthetic-new-project-token", TOKEN,
                              "synthetic-rotated-group-token"))
        return self.client_class(base_url=f"{origin}/api/v4/", headers={"PRIVATE-TOKEN": token},
                                 transport=httpx.MockTransport(self.gitlab))

    def gitlab(self, request):
        self.assertEqual(request.method, "GET")
        self.api_calls.append((request.url.host, request.url.path))
        if not self.available:
            return httpx.Response(503)
        if request.url.path == "/api/v4/user":
            username = "project_42_bot_fixture" if request.headers["PRIVATE-TOKEN"].endswith("project-token") else BOT
            return httpx.Response(200, json={"username": username, "bot": True})
        if request.url.path == "/api/v4/projects":
            return httpx.Response(200, json=[{"id": key, "path_with_namespace": slug, "visibility": "private",
                                              "archived": False} for key, slug in self.catalogue.items()])
        prefix = "/api/v4/projects/42/merge_requests/"
        if request.url.path.startswith(prefix):
            iid, _, version = request.url.path.removeprefix(prefix).split("/")
            if (str(request.url).startswith(self.ORIGINS[0]) and int(iid) in self.verified_review_ids
                    and version == "123"):
                return httpx.Response(200, json={"id": 123, "base_commit_sha": self.BASE,
                                                 "start_commit_sha": self.START, "head_commit_sha": self.HEAD})
            return httpx.Response(404)
        target = request.url.path.removeprefix("/api/v4/projects/")
        if target not in (SLUG, self.project_slug, "42"):
            match = next((key for key, slug in self.catalogue.items() if slug == target), None)
            return (httpx.Response(200, json={"id": match, "path_with_namespace": target, "visibility": "private",
                                             "archived": False}) if match else httpx.Response(404))
        return httpx.Response(200, json={"visibility": "private", "archived": False,
                                         "path_with_namespace": self.project_slug, "id": self.project_result_id})

    def run_action(self, action, **values):
        with patch("sys.stdin", io.StringIO(json.dumps(values))), patch("sys.stdout", new_callable=io.StringIO) as output:
            SETTINGS["main"](action)
            return json.loads(output.getvalue() or "{}")

    def enroll(self, origin):
        self.run_action("save", origin=origin, slug=SLUG, token="synthetic-project-token", credential="dedicated")

    def test_renewal_only_replaces_the_named_enrollments_credential(self):
        origin = self.ORIGINS[0]
        self.enroll(origin)
        self.run_action("save-shared", origin=origin, token=TOKEN)
        before = yaml.safe_load(self.config.read_bytes())
        other = {"name": "project-17", "provider": "gitlab", "gitlab_project_id": 17,
                 "repo_slug": "team/other", "bot": BOT}
        before["repos"].append(other)
        before["operator_selection"] = [self.A, f"{origin}/17"]
        before["repos"][0]["review_hook"] = {"project": 42, "digest": "fixture"}
        self.config.write_text(yaml.safe_dump(before))
        revision = self.run_action("read")["repos"][0]["credential_revision"]
        replacement = {"key": self.A, "revision": revision, "token": "synthetic-new-project-token"}
        self.run_action("renew-project", **replacement)
        after = yaml.safe_load(self.config.read_bytes())
        self.assertEqual(after["gitlab"], before["gitlab"])
        self.assertEqual(after["repos"][1], other)
        self.assertEqual(after["repos"][0]["review_hook"], before["repos"][0]["review_hook"])
        self.assertEqual(after["operator_selection"], before["operator_selection"])
        self.assertEqual(after["repos"][0]["gitlab"]["token"], replacement["token"])
        with self.assertRaisesRegex(ValueError, "credential-changed"):
            self.run_action("renew-project", **replacement)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.enroll(origin)
        with self.assertRaisesRegex(ValueError, "dedicated credential"):
            self.run_action("renew-project", **{**replacement, "key": f"{origin}/17"})
        self.assertNotIn(replacement["token"], json.dumps(self.run_action("read")))

    def test_catalogue_path_and_archived_project_share_ten_slots(self):
        origin = self.ORIGINS[0]
        self.enroll(origin)
        self.run_action("remove", name=self.A)
        self.run_action("save-shared", origin=origin, token=TOKEN)
        self.catalogue = {key: f"team/subgroup/project-{key}" for key in range(51, 62)}
        catalogue = self.run_action("browse-projects")
        group = {"origin": origin, "shared_revision": catalogue["shared_revision"]}
        self.run_action("enroll-projects", **group, project=[str(key) for key in range(51, 60)])
        self.run_action("save", **group, credential="group", slug="team/subgroup/project-60")
        self.assertEqual(self.run_action("read")["remaining"], 0)
        original = self.config.read_bytes()
        for action, values in (
            ("enroll-projects", {**group, "project": ["61"]}),
            ("save", {**group, "slug": f"{origin}/team/subgroup/project-61", "credential": "group"}),
            ("reenroll", {"key": self.A, "credential": "dedicated", "token": "synthetic-project-token"}),
            ("reenroll", {**group, "key": self.A, "credential": "group"}),
        ):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "full"):
                self.run_action(action, **values)
            self.assertEqual(self.config.read_bytes(), original)
        archive = self.run_action("project-card", key=self.A)
        self.assertIn("Les dix places sont occupées", STATUS["card_view"](archive, "csrf").decode())
        self.assertEqual(len(self.run_action("read")["repos"]), 10)

        self.run_action("remove", name=f"{origin}/60")
        with self.assertRaisesRegex(ValueError, "Select private projects"):
            self.run_action("enroll-projects", **group, project=["60", "60"])
        with self.assertRaisesRegex(ValueError, "full"):
            self.run_action("enroll-projects", **group, project=["60", "61"])
        self.assertEqual(self.run_action("read")["remaining"], 1)
        self.run_action("reenroll", **group, key=self.A, credential="group")
        self.assertTrue(self.run_action("project-card", key=self.A)["card"]["uses_shared"])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.run_action("reenroll", **group, key=self.A, credential="group")
        self.assertEqual(len(self.run_action("read")["repos"]), 10)

    def test_archived_identity_and_history_survive_token_choice_and_retry(self):
        origin = self.ORIGINS[0]
        self.enroll(origin)
        active = yaml.safe_load(self.config.read_bytes())
        active["repos"][0]["review_hook"] = {"project": 42, "secret_hash": "synthetic-hook-digest"}
        self.config.write_text(yaml.safe_dump(active))
        self.run_action("enqueue", name=self.A, iid="11")
        self.run_action("remove", name=self.A)
        archive = self.run_action("project-card", key=self.A)
        html = STATUS["card_view"](archive, "csrf", project_token="scoped-csrf").decode()
        self.assertIn("MR !11", html)
        self.assertIn("Les réglages du projet repartent de zéro", html)
        self.assertIn('<option value="">Choisir un type de jeton</option>', html)
        self.assertIn('<option value="group" disabled>', html)
        self.assertNotIn("synthetic-project-token", self.config.read_text() + html)
        with self.assertRaisesRegex(ValueError, "Choose the group token"):
            self.run_action("reenroll", key=self.A, token="synthetic-project-token")

        self.run_action("save-shared", origin=origin, token=TOKEN)
        stale = self.run_action("project-card", key=self.A)["shared_revision"]
        self.run_action("remove-shared", origin=origin, shared_revision=stale)
        calls = len(self.api_calls)
        with self.assertRaisesRegex(ValueError, "shared-changed"):
            self.run_action("reenroll", key=self.A, shared_revision=stale, credential="group")
        self.assertEqual(len(self.api_calls), calls)
        self.run_action("save-shared", origin=origin, token="synthetic-rotated-group-token")
        with self.assertRaisesRegex(ValueError, "shared-changed"):
            self.run_action("reenroll", key=self.A, shared_revision=stale, credential="group")
        current = self.run_action("project-card", key=self.A)["shared_revision"]
        self.project_result_id = 17
        with self.assertRaisesRegex(ValueError, "confirm the archived project ID"):
            self.run_action("reenroll", key=self.A, shared_revision=current, credential="group")
        self.assertEqual(self.run_action("read")["repos"], [])

        self.project_result_id = 42
        self.project_slug = "team/subgroup/renamed"
        self.run_action("reenroll", key=self.A, credential="dedicated", token="synthetic-project-token",
                        slug="team/other", origin=self.ORIGINS[1])
        restored = self.run_action("project-card", key=self.A)
        self.assertEqual(restored["card"]["slug"], self.project_slug)
        self.assertFalse(restored["card"]["hook_enabled"])
        self.assertFalse(restored["card"]["uses_shared"])
        self.assertEqual([event["iid"] for event in restored["activity"]["manual"]], [11])
        self.assertTrue(any(path == "/api/v4/projects/42" for _, path in self.api_calls))

    def test_same_index_slug_and_id_on_two_origins(self):
        self.enroll(self.ORIGINS[0].upper() + ":443/")
        self.run_action("enqueue", name=self.A, iid="11")
        self.assertEqual(self.run_action("project-card", key=self.A)["card"]["name"], NAME)
        self.assertEqual(self.run_action("project-mr", name=self.A, iid="11")["url"],
                         f"{self.ORIGINS[0]}/{SLUG}/-/merge_requests/11")
        with self.assertRaisesRegex(ValueError, "configured GitLab origin"):
            self.enroll(self.ORIGINS[1])
        self.run_action("remove", name=self.A)
        self.enroll(self.ORIGINS[1])
        self.run_action("enqueue", name=self.B, iid="22")
        SETTINGS["main"]("boot")
        card_a = self.run_action("project-card", key=self.A)
        card_b = self.run_action("project-card", key=self.B)
        self.assertEqual(card_b["card"]["name"], NAME)
        self.assertEqual(card_a["card"]["origin"], self.ORIGINS[0])
        self.assertEqual(card_b["card"]["origin"], self.ORIGINS[1])
        self.assertTrue(card_a["card"]["archived"])
        self.assertEqual([row["iid"] for row in card_a["activity"]["manual"]], [11])
        self.assertEqual([row["iid"] for row in card_b["activity"]["manual"]], [22])
        html = STATUS["card_view"](card_a, "synthetic-csrf").decode()
        self.assertIn("Projet archivé", html)
        self.assertIn("MR !11", html)
        self.assertNotIn("MR !22", html)
        self.assertNotIn(self.ORIGINS[1], html)
        snapshot = self.config.read_bytes()
        api_calls = list(self.api_calls)
        for action, values in (
            ("remove", {}), ("list-mrs", {}), ("enable-hook", {}), ("disable-hook", {}),
            ("enqueue", {"iid": "22"}), ("project-mr", {"iid": "22"}),
        ):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "active enrollment"):
                self.run_action(action, name=self.A, **values)
        self.assertEqual(self.config.read_bytes(), snapshot)
        self.assertEqual(self.api_calls, api_calls)
        self.run_action("remove", name=self.B)
        self.enroll(self.ORIGINS[0])
        returned = self.run_action("project-card", key=self.A)
        self.assertFalse(returned["card"].get("archived", False))
        self.assertEqual([row["iid"] for row in returned["activity"]["manual"]], [11])
        self.assertTrue(self.run_action("project-card", key=self.B)["card"]["archived"])

    def test_legacy_name_cannot_substitute_another_gitlab_project(self):
        self.config.write_text(yaml.safe_dump({"operator_only": True, "repos": [{
            "name": NAME, "provider": "gitlab", "repo_slug": "team/different",
            "gitlab": {"url": self.ORIGINS[0], "token": "synthetic-project-token"},
        }]}))
        SETTINGS["main"]("boot")
        state = self.run_action("read")
        self.assertEqual(state["repos"][0]["key"], "")
        self.assertEqual(self.run_action("project-card", key=self.A), {})
        with self.assertRaisesRegex(ValueError, "active enrollment"):
            self.run_action("remove", name=self.A)

    def test_legacy_verification_can_retry_after_a_gitlab_outage(self):
        origin = self.ORIGINS[0]
        self.config.write_text(yaml.safe_dump({"operator_only": True, "repos": [{
            "name": NAME, "provider": "gitlab", "repo_slug": SLUG, "bot": "group_42_bot_fixture",
        }], "gitlab": {"url": origin, "token": "synthetic-project-token", "bot": "group_42_bot_fixture", "shared": True}}))
        self.available = False
        SETTINGS["main"]("boot")
        self.assertEqual(self.run_action("read")["repos"][0]["key"], "")
        self.available = True
        target = {"name": NAME, "slug": SLUG, "origin": origin}
        with self.assertRaisesRegex(ValueError, "legacy enrollment has changed"):
            self.run_action("verify-legacy-enrollment", **{**target, "origin": self.ORIGINS[1]})
        self.assertEqual(self.run_action("verify-legacy-enrollment", **target), {"verified": True})
        self.assertEqual(self.run_action("read")["repos"][0]["key"], self.A)

    def test_renamed_legacy_enrollment_can_be_retired_and_verified_again(self):
        origin = self.ORIGINS[0]
        old_slug = "team/previous-path"
        self.config.write_text(yaml.safe_dump({"operator_only": True, "repos": [{
            "name": NAME, "provider": "gitlab", "repo_slug": old_slug, "bot": "project_42_bot_fixture",
            "gitlab": {"url": origin, "token": "synthetic-project-token"},
        }]}))
        with requests.database() as db:
            db.execute("INSERT INTO reviews (repo_slug, pr_id, source_commit, status) VALUES (?, 33, ?, 'success')",
                       (old_slug, self.REVISION))
        SETTINGS["main"]("boot")
        self.assertEqual(self.run_action("read")["repos"][0]["key"], "")
        with self.assertRaisesRegex(ValueError, "name is already in use"):
            self.enroll(origin)
        target = {"name": NAME, "slug": old_slug, "origin": origin}
        snapshot = list(self.api_calls)
        with self.assertRaisesRegex(ValueError, "legacy enrollment has changed"):
            self.run_action("retire-legacy-enrollment", **{**target, "origin": self.ORIGINS[1]})
        self.run_action("retire-legacy-enrollment", **target)
        self.assertEqual(self.api_calls, snapshot)
        self.enroll(origin)
        state = self.run_action("read")
        self.assertEqual([repo["key"] for repo in state["repos"]], [self.A])
        self.assertEqual([row["slug"] for row in state["activity"]["recent"]], [old_slug])
        with self.assertRaisesRegex(ValueError, "legacy enrollment has changed"):
            self.run_action("retire-legacy-enrollment", **target)

    def test_pre_upgrade_config_history_and_ambiguous_rows(self):
        self.config.write_text(yaml.safe_dump({"operator_only": True, "repos": [{
            "name": NAME, "provider": "gitlab", "repo_slug": SLUG, "bot": "project_42_bot_fixture",
            "gitlab": {"url": self.ORIGINS[0], "token": "synthetic-project-token"},
        }]}))
        with requests.database() as db:
            db.execute("""CREATE TABLE gitlab_review_outbox (
                origin TEXT, repo TEXT, iid INTEGER, revision TEXT,
                uncertain INTEGER DEFAULT 0, cursor INTEGER, plan TEXT
            )""")
            a, b = self.ORIGINS
            plans = [(a, "team/previous-path", 33), (b, SLUG, 34), *((a, SLUG, iid) for iid in range(34, 40))]
            for origin, path, iid in plans:
                base = f"{origin}:443/api/v4/" if iid == 33 else f"{origin}/api/v4/"
                db.execute("INSERT INTO gitlab_review_outbox VALUES (?, ?, ?, ?, 0, 1, ?)",
                           (base, path, iid, self.REVISION, json.dumps([{"body": "Synthetic review"}])))
            for iid in (33, 34, 35):
                db.execute("INSERT INTO reviews (repo_slug, pr_id, source_commit, status) VALUES (?, ?, ?, 'error')",
                           (SLUG, iid, self.REVISION))
        requests.enqueue(NAME, SLUG, 36)
        SETTINGS["main"]("boot")
        SETTINGS["main"]("boot")
        self.assertFalse(requests.pending())
        card = self.run_action("project-card", key=self.A)
        self.assertEqual(card["activity"]["recent"], [])
        self.assertEqual(card["prior_publications"], [])
        self.assertTrue(card["legacy_more"])
        card["card"]["collection"] = {"selected": False, "monitored": False, "reason": "outside", "access": None}
        self.assertIn("historique=2", STATUS["card_view"]({**card, "usage_allowed": None, "collection_paused": True},
                                                         "synthetic-csrf").decode())
        card = self.run_action("project-card", key=self.A, page="2")
        self.assertFalse(card["legacy_more"])
        self.assertEqual([event["pr_id"] for event in card["prior_publications"]], [33])
        state = self.run_action("read")
        self.assertEqual({event["pr_id"] for event in state["activity"]["recent"] if not event["project"]}, {33, 34, 35})
        self.assertTrue(all(event["status"] == "error" for event in state["activity"]["recent"]))
        self.assertNotIn("synthetic-project-token", json.dumps(state))
        self.run_action("remove", name=self.A)
        self.enroll(self.ORIGINS[1])
        self.assertEqual(self.run_action("project-card", key=self.B)["prior_publications"], [])
        archived = self.run_action("project-card", key=self.A, page="2")
        self.assertEqual([event["pr_id"] for event in archived["prior_publications"]], [33])


    def test_verified_publications_are_visible_on_their_respective_pages(self):
        self.enroll(self.ORIGINS[0])
        self.verified_review_ids = set(range(1, 13))
        with requests.database() as db:
            db.execute("""CREATE TABLE gitlab_review_outbox (
                origin TEXT, repo TEXT, iid INTEGER, revision TEXT, project_key TEXT,
                uncertain INTEGER, cursor INTEGER, plan TEXT
            )""")
            for iid in range(1, 13):
                db.execute("INSERT INTO gitlab_review_outbox VALUES (?, ?, ?, ?, NULL, 0, 1, ?)",
                           (f"{self.ORIGINS[0]}/api/v4/", SLUG, iid, self.REVISION, '[{}]'))
        first = self.run_action("project-card", key=self.A)
        second = self.run_action("project-card", key=self.A, page="2")
        self.assertEqual([event["pr_id"] for event in first["prior_publications"]], list(range(12, 6, -1)))
        self.assertEqual([event["pr_id"] for event in second["prior_publications"]], list(range(6, 0, -1)))


if __name__ == "__main__":
    unittest.main()
