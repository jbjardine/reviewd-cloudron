"""Exercise the packaged publisher against a mutable, private GitLab fixture."""

import hashlib
import io
import json
import os
import re
import runpy
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlencode
from unittest.mock import patch

import httpx
import yaml

from reviewd import cloudron_requests as requests
from reviewd import daemon
from reviewd.cloudron_context import ContextError, GitLabContext
from reviewd.cloudron_publisher import Publisher
from reviewd.models import CLI, Finding, GitlabConfig, GlobalConfig, RepoConfig, ReviewResult, Severity
from reviewd.providers.gitlab import GitlabProvider, GitlabReviewUnavailableError, GitlabRevision
from reviewd.state import StateDB

SLUG = "fixture/private"
HEAD = "c" * 40
REVISED_HEAD = "d" * 40
ORIGIN = "https://gitlab.example.invalid"
PROJECT = f"/api/v4/projects/{SLUG}"
MR = f"{PROJECT}/merge_requests/42"
REVS = (GitlabRevision(123, "a" * 40, "b" * 40, HEAD),
        GitlabRevision(124, "a" * 40, "b" * 40, REVISED_HEAD))


class Lab:
    revision = REVS[0]
    visibility = "private"
    source_id = 22
    next_write = None
    report_head = HEAD

    def __init__(self):
        self.notes = []
        self.writes = []
        self.paths = []

    def request(self, request):
        self.paths.append(request.url.path)
        path = request.url.path.replace("/api/v4/projects/22", PROJECT, 1)
        revision = self.revision
        version = {
            "id": revision.version_id, "base_commit_sha": revision.base_sha,
            "start_commit_sha": revision.start_sha, "head_commit_sha": revision.head_sha,
            "state": "collected", "real_size": 1,
            "diffs": [{"old_path": "old.py", "new_path": "new.py", "diff": "@@ -1,2 +1,2 @@\n-old\n+new\n shared\n"}],
        }
        pr = {
            "iid": 42, "state": "opened", "title": "Synthetic <fixture>", "draft": False, "author": {"username": "fixture"},
            "source_project_id": self.source_id, "target_project_id": 22,
            "source_branch": "fixture", "target_branch": "main", "sha": revision.head_sha,
            "diff_refs": revision.position, "web_url": f"{ORIGIN}/-/merge_requests/42",
        }
        if request.method == "POST":
            assert path in {f"{MR}/discussions", f"{MR}/notes"}
            effect, self.next_write = self.next_write, None
            self.writes.append((path, json.loads(request.content)))
            if effect == "rejected":
                return httpx.Response(429)
            if effect == "missing":
                raise httpx.ReadTimeout("response missing", request=request)
            note = {"id": 100 + len(self.notes), "author": {"id": 7}, **self.writes[-1][1]}
            self.notes.append({"notes": [note]})
            if effect == "accepted":
                raise httpx.ReadTimeout("response missing", request=request)
            if effect == "stale":
                self.revision = REVS[1]
            return httpx.Response(201, json={"notes": [note]} if path.endswith("/discussions") else note)
        assert request.method == "GET"
        response = {
            "/api/v4/user": {"id": 7},
            PROJECT: {"id": 22, "visibility": self.visibility, "archived": False, "path_with_namespace": SLUG},
            f"{PROJECT}/merge_requests": [pr],
            MR: pr,
            f"{MR}/versions": [version],
            f"{MR}/versions/{revision.version_id}": version,
            f"{MR}/discussions": self.notes,
            f"{MR}/pipelines": [{"id": 88, "sha": REVISED_HEAD}, {"id": 87, "sha": HEAD}],
            f"{PROJECT}/pipelines/87": {"id": 87, "sha": self.report_head, "status": "failed"},
            f"{PROJECT}/pipelines/87/test_report_summary": {
                "total": {"count": 1, "success": 0, "failed": 1, "skipped": 0, "error": 0},
            },
        }
        return httpx.Response(200, json=response[path])


class Publication(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(daemon.logger, "exception"))
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = str(Path(work) / "state.db")
        self.state = StateDB(self.db_path)
        self.repo = RepoConfig(name="fixture", path=work, cli=CLI.CODEX, provider="gitlab", repo_slug=SLUG)
        self.gitlab = GitlabConfig("fixture-token", ORIGIN)
        self.config = GlobalConfig(repos=[self.repo], gitlab=self.gitlab, operator_only=True,
                                   poll_interval_seconds=1, state_db=self.db_path)
        self.lab = Lab()
        self.models = []
        daemon._shutdown_event.clear()
        self.addCleanup(lambda: self.state.close())

    def provider(self, origin=ORIGIN, project_id=None, lab=None):
        provider = GitlabProvider(self.gitlab, operator_only=True, project_id=project_id)
        provider.client.close()
        provider.client = httpx.Client(base_url=f"{origin}/api/v4", transport=httpx.MockTransport((lab or self.lab).request))
        self.addCleanup(provider.client.close)
        return provider

    def model(self, provider, pr, revision, files, instructions):
        self.models.append(revision)
        finding = Finding(Severity.SUGGESTION, "Correctness", "Off by one", "new.py", 1, None,
                          "The fixture returns the wrong value.\n/merge\n@all", priority="P2")
        findings = [finding, replace(finding), replace(finding, line=2), replace(finding, line=3)]
        return ReviewResult("", findings if revision == REVS[0] else [], "Fixture review")

    def publish(self, provider, state, pr, revision, generate):
        Publisher(provider, state, pr, revision).publish(generate)

    def one(self):
        with patch.object(daemon, "get_provider", side_effect=lambda *_: self.provider()):
            return daemon.review_single_pr(self.config, "fixture", 42, contextual_reviewer=self.model,
                                           operator_publish=self.publish)

    def test_requested_review_reconciles_uncertain_write_and_deduplicates(self):
        code = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
        worker = code / ("qualify.py" if "REVIEWD_CODE_DIR" in os.environ else "reviewd-qualify")
        review = runpy.run_path(str(worker))["review"]
        scope = review.__globals__
        key = f"{ORIGIN}/22"
        self.repo.gitlab_project_key = key
        self.repo.gitlab_project_id = 22
        with (
            patch.object(requests, "STATE_DB", self.db_path),
            patch.dict(scope, STATE_DB=self.db_path, load_global_config=lambda _: self.config,
                       review_options_snapshot=lambda _: {"tests": True, "security": True, "performance": False, "inline": True},
                       get_provider=lambda *_: self.provider(project_id=22),
                       review_gitlab_diff=lambda revision, files, instructions, **_:
                       self.model(None, None, revision, files, instructions),
                       serve_context=lambda _: nullcontext("synthetic-context")),
            patch.object(daemon, "get_provider", side_effect=lambda *_: self.provider(project_id=22)),
            patch("signal.signal"),
            patch("logging.disable"),
        ):
            requests.initialize()
            self.assertTrue(requests.enqueue(key, SLUG, 42, 1))
            self.lab.next_write = "accepted"
            self.assertEqual(review(None, None, publish=True, requests_only=True), 0)
            with requests.database() as db:
                self.assertEqual(db.execute("SELECT status FROM review_requests").fetchone()[0],
                                 "publication-uncertain")
            self.assertTrue(requests.enqueue(key, SLUG, 42))
            self.assertEqual(review(None, None, publish=True, requests_only=True), 0)
            self.assertEqual(len(self.models), 1)
            self.assertTrue(self.state.has_review(key, 42, REVS[0].state_key))
            writes = len(self.lab.writes)
            self.assertTrue(requests.enqueue(key, SLUG, 42, 2))
            self.assertEqual(review(None, None, publish=True, requests_only=True), 0)
            self.assertEqual(len(self.lab.writes), writes)
            with requests.database() as db:
                self.assertEqual([row[0] for row in db.execute("SELECT status FROM review_requests ORDER BY id")],
                                 ["publication-uncertain", "published", "already-reviewed"])

    def test_console_request_retry_and_restored_recovery(self):
        code = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
        settings = runpy.run_path(str(code / "settings.py"))
        service = runpy.run_path(str(code / "service.py"))
        status = runpy.run_path(str(code / "status.py"))
        worker = code / ("qualify.py" if "REVIEWD_CODE_DIR" in os.environ else "reviewd-qualify")
        review = runpy.run_path(str(worker))["review"]
        target, hook_secret = f"{ORIGIN}/22", "h" * 43
        self.repo.gitlab_project_key = target
        self.repo.gitlab_project_id = 22
        work = Path(self.db_path).parent
        config = work / "config.yaml"
        config.write_text(yaml.safe_dump({"operator_only": True, "repos": [{
            "name": "fixture", "provider": "gitlab", "repo_slug": SLUG, "gitlab_project_id": 22,
            "bot": "project_22_bot_fixture", "gitlab": {"url": ORIGIN, "token": "synthetic-project-token"},
            "review_hook": {"project": 22, "digest": hashlib.sha256(hook_secret.encode()).hexdigest()},
        }]}))
        restored, activation = work / "restored", work / "activation"
        operator = service["Operator"]()
        settings_scope = settings["main"].__globals__
        service_scope = service["Operator"].handle.__globals__
        status_scope = status["StatusHandler"].do_POST.__globals__
        running_views = []

        def gitlab(request):
            path = request.url.path.replace("/api/v4/projects/22", PROJECT, 1)
            if path == f"{MR}/notes/99":
                return httpx.Response(200, json={"id": 99, "system": False,
                    "body": "@project_22_bot_fixture review", "created_at": datetime.now(timezone.utc).isoformat(),
                    "author": {"id": 77, "username": "developer"}})
            if path == f"{PROJECT}/members/all/77":
                return httpx.Response(200, json={"id": 77, "state": "active", "access_level": 30})
            return self.lab.request(request)

        def gitlab_client(origin, token):
            self.assertEqual((origin, token), (ORIGIN, "synthetic-project-token"))
            return httpx.Client(base_url=f"{origin}/api/v4/", transport=httpx.MockTransport(gitlab))

        def child(_uid, module, action, values=None, **_):
            if module == "codex_account":
                if action == "access":
                    return {"primary": "chatgpt", "fallback": False, "api_key_set": False}
                return {"auth": "connected"} if action == "check" else {"included_usage_allowed": True}
            self.assertEqual(module, "settings")
            with patch("sys.stdin", io.StringIO(json.dumps(values or {}))), patch("sys.stdout", new_callable=io.StringIO) as output:
                settings["main"](action)
                return json.loads(output.getvalue() or "{}")

        def call(action, user, values=None):
            try:
                return operator.handle(action, user, values or {})
            except (ValueError, KeyError, OSError) as error:
                return {"error": str(error)}

        def model(revision, files, instructions, **_):
            snapshot = operator.state("synthetic-admin")
            running_views.append(status["view"]("/", snapshot, "synthetic-csrf").decode())
            return self.model(None, None, revision, files, instructions)

        class SCIM(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"totalResults": 1, "Resources": [{
                    "id": "synthetic-admin", "userName": "admin", "active": True, "roles": [{"value": "admin"}],
                }]}).encode())

        with (
            patch.object(requests, "STATE_DB", self.db_path),
            patch.dict(settings_scope, CONFIG=config, STATE_DB=self.db_path, RESTORED=restored, gitlab_client=gitlab_client),
            patch.dict(service_scope, ACTIVATION=activation, RESTORED=restored, LOCK=str(work / "lease"), run_child=child),
            patch.dict(review.__globals__, STATE_DB=self.db_path, load_global_config=lambda _: self.config,
                       CONFIG=config,
                       get_provider=lambda *_: self.provider(project_id=22),
                       review_gitlab_diff=model,
                       serve_context=lambda _: nullcontext("synthetic-context")),
            patch.object(daemon, "get_provider", side_effect=lambda *_: self.provider(project_id=22)),
            patch("signal.signal"), patch("logging.disable"), patch.dict(os.environ, CLOUDRON_PROXY_AUTH="1"),
            HTTPServer(("127.0.0.1", 0), SCIM) as scim,
            HTTPServer(("127.0.0.1", 0), status["StatusHandler"]) as web,
        ):
            requests.initialize()
            threads = [Thread(target=server.serve_forever, daemon=True) for server in (scim, web)]
            for thread in threads:
                thread.start()
            self.addCleanup(lambda: [thread.join() for thread in threads])
            self.addCleanup(web.shutdown)
            self.addCleanup(scim.shutdown)
            origin = "https://reviewd.example.invalid"
            with patch.dict(status_scope, operator=call, PROXY_IP="127.0.0.1", SCIM_TOKEN="synthetic-scim",
                            SCIM_ORIGIN=f"http://127.0.0.1:{scim.server_port}", APP_ORIGIN=origin):
                def http(path, data=None, *, user=True, headers=None):
                    conn = HTTPConnection("127.0.0.1", web.server_port, timeout=10)
                    fields = {"X-Remote-User": "admin"} if user else {}
                    if data is not None:
                        fields.update({"Content-Type": "application/x-www-form-urlencoded", "Origin": origin})
                    fields.update(headers or {})
                    try:
                        conn.request("POST" if data is not None else "GET", path, urlencode(data) if data is not None else None,
                                     fields)
                        response = conn.getresponse()
                        return response.status, dict(response.getheaders()), response.read().decode()
                    finally:
                        conn.close()

                def token(body):
                    return re.search(r'name="csrf" value="([^"]+)"', body).group(1)

                def post(action, body, **values):
                    forms = re.findall(r"<form\b[^>]*>.*?</form>", body, flags=re.S)
                    target = next((form for form in forms if f'name="action" value="{action}"' in form), body)
                    return http("/settings", {"action": action, "csrf": token(target), **values})

                def run_worker():
                    operator.requests_only = True
                    try:
                        return review(None, None, publish=True, requests_only=True)
                    finally:
                        operator.requests_only = False

                self.assertEqual(http("/", user=False)[0], 403)
                code_, headers, home = http("/")
                self.assertEqual(code_, 200)
                self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
                self.assertNotIn("'unsafe-inline'", headers["Content-Security-Policy"])
                self.assertEqual(http("/settings", {"csrf": "invalid", "action": "enqueue", "name": target, "iid": "42"})[0], 403)
                code_, _, listed = post("list-mrs", home, name=target)
                self.assertEqual(code_, 200)
                self.assertIn("Synthetic &lt;fixture&gt;", listed)
                self.assertNotIn("synthetic-project-token", listed)
                self.assertEqual(post("enqueue", listed, name=target, iid="42")[0], 303)
                self.assertFalse(activation.exists())
                _, _, home = http("/")
                self.assertIn("En file d’attente", home)
                self.assertIn("En attente</dt><dd>1", home)
                self.assertIn("/fiche?project=https%3A%2F%2Fgitlab.example.invalid%2F22&amp;mr=42", home)
                self.assertEqual(run_worker(), 0)
                self.assertIn("En cours</dt><dd>1", running_views[0])
                self.assertIn("En cours</p>", running_views[0])
                _, _, home = http("/")
                self.assertIn("Publiée dans GitLab", home)
                self.assertEqual(http("/fiche?project=https%3A%2F%2Fgitlab.example.invalid%2F22&mr=42")[1]["Location"],
                                 f"{ORIGIN}/{SLUG}/-/merge_requests/42")
                writes = len(self.lab.writes)
                self.assertEqual(post("enqueue", home, name=target, iid="42")[0], 303)
                self.assertEqual(run_worker(), 0)
                self.assertEqual(len(self.lab.writes), writes)
                self.assertIn("Cette révision a déjà été revue", http("/")[2])

                self.lab.revision = REVS[1]
                self.lab.next_write = "rejected"
                self.assertEqual(post("enqueue", home, name=target, iid="42")[0], 303)
                self.assertEqual(run_worker(), 0)
                # The store uses second-level timestamps; make the fixture's order explicit.
                with requests.database(write=True) as db:
                    db.execute("UPDATE reviews SET finished_at = '2026-01-01 00:00:00' WHERE status = 'success'")
                    db.execute("UPDATE review_requests SET finished_at = '2026-01-01 00:00:00' WHERE status IN ('published', 'already-reviewed')")
                    db.execute("UPDATE reviews SET finished_at = '2026-01-02 00:00:00' WHERE status = 'error'")
                    db.execute("UPDATE review_requests SET finished_at = '2026-01-02 00:00:00' WHERE status = 'gitlab-rate'")
                _, _, home = http("/")
                self.assertIn("Limite GitLab atteinte", home)
                _, _, card = http("/fiche?project=https%3A%2F%2Fgitlab.example.invalid%2F22")
                self.assertIn("Limite GitLab atteinte", card)
                self.assertIn('name="action" value="retry"', card)
                self.assertNotIn("Connecte ChatGPT et configure GitLab", card)
                failure = re.search(r'name="kind" value="request"><input type="hidden" name="event" value="([0-9]+)">', home).group(1)
                self.assertEqual(post("retry", home, name=target, iid="42", kind="request", event=failure)[0], 303)
                self.lab.next_write = "accepted"
                self.assertEqual(run_worker(), 0)
                with requests.database(write=True) as db:
                    db.execute("UPDATE reviews SET finished_at = '2026-01-03 00:00:00' WHERE status = 'error'")
                    db.execute("UPDATE review_requests SET finished_at = '2026-01-03 00:00:00' WHERE status = 'publication-uncertain'")
                _, _, home = http("/")
                self.assertIn("Publications à vérifier", home)
                self.assertIn("GitLab n’a pas confirmé la publication", home)
                event = re.search(r'name="kind" value="request"><input type="hidden" name="event" value="([0-9]+)">', home).group(1)
                stale_retry = {"name": target, "iid": "42", "kind": "request", "event": event}
                self.assertEqual(http("/settings", {"action": "retry", "csrf": "invalid", **stale_retry})[0], 403)
                self.assertEqual(post("retry", home, **stale_retry)[0], 303)
                _, _, queued = http("/")
                self.assertNotIn('name="action" value="retry"', queued)
                code_, _, stale = post("retry", home, **stale_retry)
                self.assertEqual(code_, 200)
                self.assertIn("Cette relance n’est plus disponible", stale)
                writes = len(self.lab.writes)
                self.assertEqual(run_worker(), 0)
                self.assertEqual(len(self.lab.writes), writes)
                self.assertEqual(self.models, [REVS[0], REVS[1]])
                self.assertNotIn("Publications à vérifier", http("/")[2])

                # A restored snapshot may contain a pending outbox write and queued work.
                before_restore = http("/")[2]
                self.assertEqual(post("enqueue", before_restore, name=target, iid="42")[0], 303)
                with requests.database(write=True) as db:
                    db.execute("UPDATE gitlab_review_outbox SET uncertain = 1 WHERE revision = ?", (REVS[1].state_key,))
                    db.executemany("""INSERT INTO gitlab_review_outbox (origin, repo, iid, revision, plan, uncertain, project_key)
                        VALUES (?, ?, ?, ?, '[]', 1, ?)""",
                        [(f"{ORIGIN}/api/v4/", target, iid, REVS[1].state_key, target) for iid in range(100, 107)])
                restored.touch()
                settings["main"]("boot")
                _, _, home = http("/")
                self.assertIn("Publications à vérifier", home)
                self.assertIn("Seules les publications présentes dans la sauvegarde sont affichées", home)
                self.assertIn('/?publications=2#publications', home)
                _, _, card = http("/fiche?project=https%3A%2F%2Fgitlab.example.invalid%2F22")
                self.assertIn('href="/#publications"', card)
                self.assertNotIn('/?publications=2#publications', card)
                code_, _, second = http("/?publications=2")
                self.assertEqual(code_, 200)
                self.assertIn("MR !42", second)
                self.assertIn(REVS[1].state_key, second)
                self.assertIn('/?publications=1#publications', second)
                self.assertEqual(http("/?publications=2", user=False)[0], 403)
                code_, _, empty_page = http("/?publications=99")
                self.assertEqual(code_, 200)
                self.assertIn("Aucune publication à vérifier sur cette page.", empty_page)
                self.assertIn('href="/#publications">Revenir à la première page', empty_page)
                self.assertIn("Revue interrompue", home)
                self.assertNotIn('name="action" value="retry"', home)
                self.assertEqual(post("enqueue", before_restore, name=target, iid="42")[0], 422)
                self.assertEqual(post("retry", before_restore, **stale_retry)[0], 422)
                event_payload = {"object_kind": "note", "project": {"id": 22}, "merge_request": {"iid": 42},
                    "object_attributes": {"id": 99, "noteable_type": "MergeRequest", "note": "@project_22_bot_fixture review"}}
                conn = HTTPConnection("127.0.0.1", web.server_port, timeout=10)
                conn.request("POST", "/gitlab/webhook", json.dumps(event_payload),
                             {"Content-Type": "application/json", "X-Gitlab-Event": "Note Hook", "X-Gitlab-Token": hook_secret})
                self.assertEqual(conn.getresponse().status, 503)
                conn.close()
                _, _, projects = http("/projets")
                self.assertEqual(post("confirm-restore", projects)[0], 422)
                self.assertTrue(restored.exists())
                self.assertEqual(post("confirm-restore", projects, confirm="yes")[0], 303)
                self.assertFalse(restored.exists())
                self.assertEqual(post("enqueue", http("/")[2], name=target, iid="42")[0], 303)

    def test_qualification_rejects_unverified_legacy_enrollment(self):
        code = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
        worker = code / ("qualify.py" if "REVIEWD_CODE_DIR" in os.environ else "reviewd-qualify")
        review = runpy.run_path(str(worker))["review"]
        with patch.dict(review.__globals__, load_global_config=lambda _: self.config):
            with self.assertRaisesRegex(ValueError, "Verify the GitLab origin and project ID"):
                review(self.repo.name, 42, publish=True)
        self.assertEqual(self.lab.paths, [])

    def test_same_mr_and_revision_on_two_origins_do_not_share_state(self):
        origins = (ORIGIN, "https://another-gitlab.example.invalid")
        for origin in origins:
            lab = Lab()
            provider = self.provider(origin=origin, project_id=22, lab=lab)
            pr = provider.get_pr(SLUG, 42)
            provider.load_review_diff(SLUG, 42, REVS[0])
            publisher = Publisher(provider, self.state, pr, REVS[0])
            publisher.publish(lambda: ReviewResult("", [], "Synthetic review"))
            self.assertTrue(self.state.has_review(f"{origin}/22", 42, REVS[0].state_key))
            self.assertEqual(len(lab.notes), 1)
            self.assertFalse(any(f"/projects/{SLUG}" in path for path in lab.paths))
        self.assertFalse(self.state.has_review(SLUG, 42, REVS[0].state_key))
        self.assertEqual(self.state.conn.execute("SELECT count(*) FROM gitlab_review_outbox").fetchone()[0], 2)

    def test_upgrade_reconciles_a_legacy_summary_on_a_renamed_gitlab_mr(self):
        legacy = self.provider()
        pr = legacy.get_pr(SLUG, 42)
        legacy.load_review_diff(SLUG, 42, REVS[0])
        legacy_publisher = Publisher(legacy, self.state, pr, REVS[0])
        legacy_publisher.marker = Publisher.marker_for((str(legacy.client.base_url), "fixture/new-name", 42, REVS[0].state_key))
        legacy_publisher.publish(lambda: ReviewResult("", [], "Synthetic review"))
        # The restored database predates the renamed project's publication.
        with self.state.conn:
            self.state.conn.execute("DELETE FROM gitlab_review_outbox")
            self.state.conn.execute("DELETE FROM reviews")
        scoped = self.provider(project_id=22)
        scoped.load_review_diff(SLUG, 42, REVS[0])
        Publisher(scoped, self.state, pr, REVS[0]).publish(lambda: self.fail("Review was already published"))
        self.assertEqual(len(self.lab.writes), 1)
        self.assertTrue(self.state.has_review(f"{ORIGIN}/22", 42, REVS[0].state_key))

    def test_upgrade_does_not_bypass_an_unassigned_uncertain_plan(self):
        legacy = self.provider()
        pr = legacy.get_pr(SLUG, 42)
        legacy.load_review_diff(SLUG, 42, REVS[0])
        self.lab.next_write = "missing"
        old = Publisher(legacy, self.state, pr, REVS[0])
        with self.assertRaises(httpx.ReadTimeout):
            old.publish(lambda: ReviewResult("", [], "Synthetic review"))
        scoped = self.provider(project_id=22)
        scoped.load_review_diff(SLUG, 42, REVS[0])
        restored = Publisher(scoped, self.state, pr, REVS[0])
        with self.assertRaisesRegex(GitlabReviewUnavailableError, "uncertain"):
            restored.publish(lambda: self.fail("The original plan already exists"))
        self.assertEqual(restored.key, old.key)
        self.assertEqual(len(self.lab.writes), 1)
        row = self.state.conn.execute("SELECT uncertain, project_key FROM gitlab_review_outbox").fetchone()
        self.assertEqual(tuple(row), (1, f"{ORIGIN}/22"))

    def test_poller_new_head_after_baseline(self):
        seen = {}
        with patch.object(daemon, "get_provider", side_effect=lambda *_: self.provider()):
            def poll(existing=False):
                return daemon._poll_operator_repo(self.repo, self.config, self.state, seen, review_existing=existing,
                                                  contextual_reviewer=self.model, operator_publish=self.publish)
            self.assertTrue(poll(existing=True))
            self.assertFalse(poll())
            self.lab.revision = REVS[1]
            self.assertTrue(poll())
            self.assertFalse(poll())
        self.assertEqual(self.models, list(REVS))
        self.assertEqual([path for path, _ in self.lab.writes], [f"{MR}/discussions", f"{MR}/notes", f"{MR}/notes"])
        _, inline = self.lab.writes[0]
        self.assertEqual(inline["position"], {**REVS[0].position, "position_type": "text", "new_path": "new.py",
                                              "old_path": "old.py", "new_line": 1})
        self.assertIn("[P2]", inline["body"])
        self.assertNotIn("/merge", inline["body"])
        self.assertNotIn("@all", inline["body"])
        self.assertIn("P2: 0", self.lab.writes[-1][1]["body"])

    def test_response_lost_after_creation_then_restart(self):
        self.lab.next_write = "accepted"
        self.assertFalse(self.one())
        self.state.close()
        self.state = StateDB(self.db_path)
        self.assertTrue(self.one())
        self.assertFalse(self.one())
        self.assertEqual(len(self.lab.writes), 2)
        self.assertEqual(self.models, [REVS[0]])
        self.assertTrue(self.state.has_review(SLUG, 42, REVS[0].state_key))

    def test_lost_summary_response_clears_outbox_after_gitlab_confirms_it(self):
        provider = self.provider(project_id=22)
        self.lab.revision = REVS[1]
        pr = provider.get_pr(SLUG, 42)
        provider.load_review_diff(SLUG, 42, REVS[1])
        publisher = Publisher(provider, self.state, pr, REVS[1])
        self.lab.next_write = "accepted"
        with self.assertRaises(httpx.ReadTimeout):
            publisher.publish(lambda: ReviewResult("", [], "Synthetic review"))
        row = self.state.conn.execute("SELECT cursor, uncertain FROM gitlab_review_outbox").fetchone()
        self.assertEqual(tuple(row), (0, 1))
        publisher.publish(lambda: self.fail("GitLab already confirmed the summary"))
        row = self.state.conn.execute("SELECT cursor, uncertain FROM gitlab_review_outbox").fetchone()
        self.assertEqual(tuple(row), (1, 0))
        self.assertTrue(self.state.has_review(f"{ORIGIN}/22", 42, REVS[1].state_key))
        self.assertEqual(len(self.lab.writes), 1)

    def test_prior_summary_does_not_clear_another_uncertain_note(self):
        provider = self.provider(project_id=22)
        self.lab.revision = REVS[1]
        pr = provider.get_pr(SLUG, 42)
        provider.load_review_diff(SLUG, 42, REVS[1])
        publisher = Publisher(provider, self.state, pr, REVS[1])
        self.lab.next_write = "missing"
        with self.assertRaises(httpx.ReadTimeout):
            publisher.publish(lambda: ReviewResult("", [], "Synthetic pending summary"))
        older_summary = publisher.plan(ReviewResult("", [], "Earlier synthetic summary"))[-1]
        older_summary["body"] = older_summary["body"].replace(publisher.marker, "0" * 64)
        self.lab.notes.append({"notes": [{"id": 100, "author": {"id": 7}, **older_summary}]})
        with self.assertRaisesRegex(GitlabReviewUnavailableError, "did not confirm the note"):
            publisher.publish(lambda: self.fail("The local plan must be retained"))
        row = self.state.conn.execute("SELECT cursor, uncertain FROM gitlab_review_outbox").fetchone()
        self.assertEqual(tuple(row), (0, 1))
        self.assertEqual(len(self.lab.writes), 1)

    def test_prior_summary_does_not_acknowledge_a_partial_or_duplicate_plan(self):
        provider = self.provider(project_id=22)
        pr = provider.get_pr(SLUG, 42)
        provider.load_review_diff(SLUG, 42, REVS[0])
        publisher = Publisher(provider, self.state, pr, REVS[0])
        self.lab.next_write = "accepted"
        with self.assertRaises(httpx.ReadTimeout):
            publisher.publish(lambda: self.model(provider, pr, REVS[0], [], ""))
        older_summary = publisher.plan(ReviewResult("", [], "Earlier synthetic summary"))[-1]
        older_summary["body"] = older_summary["body"].replace(publisher.marker, "0" * 64)
        self.lab.notes.append({"notes": [{"id": 200, "author": {"id": 7}, **older_summary}]})
        with self.assertRaisesRegex(GitlabReviewUnavailableError, "did not confirm the note"):
            publisher.publish(lambda: self.fail("The local plan must be retained"))
        duplicate = {**self.lab.notes[0]["notes"][0], "id": 201}
        self.lab.notes.append({"notes": [duplicate]})
        with self.assertRaisesRegex(GitlabReviewUnavailableError, "returned conflicting notes"):
            publisher.publish(lambda: self.fail("The local plan must be retained"))
        row = self.state.conn.execute("SELECT cursor, uncertain FROM gitlab_review_outbox").fetchone()
        self.assertEqual(tuple(row), (0, 1))
        self.assertEqual(len(self.lab.writes), 1)

    def test_pause_during_model_prevents_publication(self):
        provider = self.provider(project_id=22)
        pr = provider.get_pr(SLUG, 42)
        provider.load_review_diff(SLUG, 42, REVS[0])
        publisher = Publisher(provider, self.state, pr, REVS[0])

        def review():
            daemon._shutdown_event.set()
            return self.model(provider, pr, REVS[0], [], "")

        with self.assertRaises(InterruptedError):
            publisher.publish(review, cancelled=daemon._shutdown_event.is_set)
        self.assertEqual(self.lab.writes, [])
        self.assertFalse(self.state.has_review(publisher.history_key, 42, REVS[0].state_key))
        self.assertIsNone(self.state.conn.execute("SELECT 1 FROM gitlab_review_outbox").fetchone())

    def test_pause_during_outbox_update_prevents_post_and_clears_uncertainty(self):
        provider = self.provider(project_id=22)
        pr = provider.get_pr(SLUG, 42)
        provider.load_review_diff(SLUG, 42, REVS[0])
        publisher = Publisher(provider, self.state, pr, REVS[0])

        def pause_at_update(sql):
            if sql.startswith("UPDATE gitlab_review_outbox SET uncertain = 1 "):
                daemon._shutdown_event.set()

        self.state.conn.set_trace_callback(pause_at_update)
        self.addCleanup(self.state.conn.set_trace_callback, None)
        with self.assertRaises(InterruptedError):
            publisher.publish(lambda: self.model(provider, pr, REVS[0], [], ""),
                              cancelled=daemon._shutdown_event.is_set)
        self.assertEqual(self.lab.writes, [])
        self.assertEqual(tuple(self.state.conn.execute("SELECT cursor, uncertain FROM gitlab_review_outbox").fetchone()),
                         (0, 0))

    def test_missing_creation_and_human_reply_do_not_trigger_retry(self):
        self.lab.next_write = "missing"
        self.assertFalse(self.one())
        self.lab.notes.append({"notes": [{"author": {"id": 1}, **self.lab.writes[0][1]}]})
        self.assertFalse(self.one())
        self.assertEqual(len(self.lab.writes), 1)
        self.assertFalse(self.state.has_review(SLUG, 42, REVS[0].state_key))

    def test_rejected_write_can_resume_without_second_model_call(self):
        self.lab.next_write = "rejected"
        self.assertFalse(self.one())
        self.assertTrue(self.one())
        self.assertEqual(len(self.lab.notes), 2)
        self.assertEqual(self.models, [REVS[0]])

    def test_diff_races_during_post_only_leave_pinned_inline(self):
        self.lab.next_write = "stale"
        self.assertFalse(self.one())
        self.assertFalse(self.state.has_review(SLUG, 42, REVS[0].state_key))
        self.assertEqual(len(self.lab.writes), 1)
        self.assertEqual(self.lab.writes[0][1]["position"]["head_sha"], HEAD)
        self.assertTrue(self.one())
        self.assertEqual(len(self.lab.writes), 2)
        self.assertIn(REVISED_HEAD, self.lab.writes[1][1]["body"])

    def test_restored_database_reconciles_existing_summary(self):
        self.assertTrue(self.one())
        self.config.state_db = str(Path(self.db_path).with_name("restored.db"))
        self.assertTrue(self.one())
        self.assertEqual(self.models, [REVS[0]])
        self.assertEqual(len(self.lab.writes), 2)

    def test_restore_before_remote_write_reconciles_partial_plan(self):
        self.lab.next_write = "accepted"
        self.assertFalse(self.one())
        with self.state.conn:
            # Reproduce a backup taken after saving the plan and before attempting its first POST.
            self.state.conn.execute("UPDATE gitlab_review_outbox SET uncertain = 0")
        self.assertTrue(self.one())
        self.assertEqual(self.models, [REVS[0]])
        self.assertEqual(len(self.lab.writes), 2)

    def test_visibility_and_fork_are_rejected_before_model(self):
        self.lab.visibility = "public"
        self.assertFalse(self.one())
        self.lab.visibility, self.lab.source_id = "private", 21
        self.assertFalse(self.one())
        self.assertEqual(self.models, [])
        self.assertEqual(self.lab.writes, [])

    def test_ci_report_is_bound_to_head_and_rejects_mismatches(self):
        provider = self.provider()
        context = GitLabContext(provider, provider.get_pr(SLUG, 42), REVS[0])
        self.assertEqual(context.test_report()["tests"]["failed"], 1)
        self.assertIn("1 failed", context.test_evidence())
        self.lab.report_head = REVISED_HEAD
        with self.assertRaises(ContextError):
            context.test_report()
        self.assertEqual(self.lab.writes, [])

    def test_qualification_attaches_matching_ci_evidence_to_publication(self):
        code = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
        worker = code / ("qualify.py" if "REVIEWD_CODE_DIR" in os.environ else "reviewd-qualify")
        review = runpy.run_path(str(worker))["review"]
        self.repo.gitlab_project_key = f"{ORIGIN}/22"
        self.repo.gitlab_project_id = 22
        contexts = []

        # The model and context transport are simulated; the GitLabContext,
        # qualification callback and publisher are the installed implementations.
        def serve(context):
            contexts.append(context)
            return nullcontext(("synthetic-context", False))

        def model(revision, files, instructions, *, context, **_):
            self.assertEqual(context, ("synthetic-context", False))
            report = contexts[-1].test_report()
            self.assertEqual((report["commit"], report["pipeline_id"], report["status"]), (HEAD, 87, "failed"))
            self.assertEqual(report["tests"], {"count": 1, "success": 0, "failed": 1, "skipped": 0, "error": 0})
            result = self.model(None, None, revision, files, instructions)
            self.assertIsNone(result.ci_evidence)
            return result

        with (
            patch.dict(review.__globals__, STATE_DB=self.db_path, load_global_config=lambda _: self.config,
                       review_options_snapshot=lambda _: {"tests": True, "security": True, "performance": False, "inline": True},
                       serve_context=serve, review_gitlab_diff=model),
            patch.object(daemon, "get_provider", side_effect=lambda *_: self.provider(project_id=22)),
            patch("signal.signal"),
            patch("logging.disable"),
        ):
            self.assertEqual(review("fixture", 42, publish=True), 0)

        self.assertEqual(len(contexts), 1)
        self.assertEqual(self.models, [REVS[0]])
        self.assertEqual([path for path, _ in self.lab.writes], [f"{MR}/discussions", f"{MR}/notes"])
        summary = self.lab.writes[-1][1]["body"]
        self.assertIn(HEAD, summary)
        self.assertIn("GitLab pipeline #87: failed. JUnit: 0 passed, 1 failed, 0 errors, 0 skipped.", summary)
        self.assertNotIn("pipeline #88", summary)
        self.assertIn("/api/v4/projects/22/pipelines/87/test_report_summary", self.lab.paths)

    def test_qualification_blocks_automatic_write_after_project_suspension(self):
        code = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
        worker = code / ("qualify.py" if "REVIEWD_CODE_DIR" in os.environ else "reviewd-qualify")
        review = runpy.run_path(str(worker))["review"]
        self.repo.gitlab_project_key = f"{ORIGIN}/22"
        self.repo.gitlab_project_id = 22
        other = replace(self.repo, name="other", repo_slug="fixture/other",
                        gitlab_project_key=f"{ORIGIN}/23", gitlab_project_id=23)
        self.config.repos.append(other)
        selected, reads = ["fixture", "other"], []

        # Only the selection-file reader, context transport and model are
        # simulated; polling, qualification and the publication guard are real.
        def scope(_path):
            reads.append(tuple(selected))
            return selected.copy()

        def model(revision, files, instructions, *, context, **_):
            self.assertEqual(selected, ["fixture", "other"])
            selected.remove("fixture")
            return self.model(None, None, revision, files, instructions)

        def stop_after_tick(_interval):
            daemon._shutdown_event.set()
            return True

        with (
            patch.dict(os.environ, {"REVIEWD_POLL_RUN": "synthetic-poll"}),
            patch.dict(review.__globals__, STATE_DB=self.db_path, load_global_config=lambda _: self.config,
                       review_options_snapshot=lambda _: {"tests": True, "security": True, "performance": False, "inline": True},
                       selected_repositories=scope, serve_context=lambda _: nullcontext(("synthetic-context", False)),
                       review_gitlab_diff=model),
            patch.object(daemon, "get_provider", side_effect=lambda *_: self.provider(project_id=22)),
            patch.object(daemon._shutdown_event, "wait", side_effect=stop_after_tick),
            patch.object(daemon, "terminate_all"),
            patch("signal.signal"),
            patch("logging.disable"),
        ):
            self.assertEqual(review(None, None, poll=True, publish=True, review_existing=True,
                                    selected=("fixture", "other")), 0)

        self.assertEqual(self.models, [REVS[0]])
        self.assertEqual(selected, ["other"])
        self.assertIn(("fixture", "other"), reads)
        self.assertIn(("other",), reads)
        self.assertEqual(self.lab.writes, [])
        row = self.state.conn.execute("SELECT status, error_message FROM reviews WHERE repo_slug = ?",
                                      (self.repo.gitlab_project_key,)).fetchone()
        self.assertEqual(tuple(row), ("error", "operator:interrupted"))

    def test_inline_priorities_are_ordered_and_counted(self):
        provider = self.provider()
        pr = provider.get_pr(SLUG, 42)
        revision = REVS[0]
        provider.load_review_diff(SLUG, 42, revision)
        sample = self.model(provider, pr, revision, [], None).findings[0]
        findings = [replace(sample, priority=value, title=f"{value} example") for value in ("P3", "P1", "P0", "P2")]
        Publisher(provider, self.state, pr, revision).publish(lambda: ReviewResult("", findings, "Fixture"))
        inline = [payload["body"][:8] for path, payload in self.lab.writes if path.endswith("/discussions")]
        self.assertEqual(inline, ["**[P0] P", "**[P1] P", "**[P2] P", "**[P3] P"])
        self.assertIn("P0: 1 · P1: 1 · P2: 1 · P3: 1", self.lab.writes[-1][1]["body"])


if __name__ == "__main__":
    unittest.main()
