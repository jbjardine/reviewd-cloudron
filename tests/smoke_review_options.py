"""Synthetic checks for per-project review options and immutable publication plans."""

import json
import os
import runpy
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx
import yaml

from reviewd import cloudron_codex, daemon, isolated_codex
from reviewd.cloudron_context import ContextError, GitLabContext
from reviewd.cloudron_publisher import Publisher
from reviewd.models import CLI, Finding, GitlabConfig, GlobalConfig, RepoConfig, ReviewResult, Severity
from reviewd.providers.gitlab import GitlabProvider, GitlabRevision
from reviewd.state import StateDB

CODE = Path(os.getenv("REVIEWD_CODE_DIR", "/app/code"))
SETTINGS = runpy.run_path(str(CODE / "settings.py"))
DEFAULTS = {"tests": True, "security": True, "performance": False, "inline": True}
SLUG = "fixture/private"
ORIGIN = "https://gitlab.example.invalid"
KEY = f"{ORIGIN}/22"
MR = "/api/v4/projects/22/merge_requests/42"
REVS = (GitlabRevision(123, "a" * 40, "b" * 40, "c" * 40),
        GitlabRevision(124, "a" * 40, "b" * 40, "d" * 40))


class SyntheticLab:
    def __init__(self):
        self.revision = REVS[0]
        self.notes, self.writes = [], []
        self.next_write = None

    def request(self, request):
        path, revision = request.url.path, self.revision
        project = "/api/v4/projects/22"
        pr = {"iid": 42, "state": "opened", "title": "Synthetic", "draft": False,
              "author": {"username": "fixture"}, "source_project_id": 22, "target_project_id": 22,
              "source_branch": "fixture", "target_branch": "main", "sha": revision.head_sha,
              "diff_refs": revision.position, "web_url": ORIGIN + "/mr/42"}
        version = {"id": revision.version_id, "base_commit_sha": revision.base_sha,
                   "start_commit_sha": revision.start_sha, "head_commit_sha": revision.head_sha,
                   "state": "collected", "real_size": 1,
                   "diffs": [{"old_path": "old.py", "new_path": "new.py",
                              "diff": "@@ -1,2 +1,2 @@\n-old\n+new\n shared\n"}]}
        if request.method == "POST":
            assert path in {MR + "/discussions", MR + "/notes"}
            self.writes.append((path, json.loads(request.content)))
            effect, self.next_write = self.next_write, None
            if effect == "rejected":
                return httpx.Response(429)
            note = {"id": 100 + len(self.notes), "author": {"id": 7}, **self.writes[-1][1]}
            self.notes.append({"notes": [note]})
            return httpx.Response(201, json={"notes": [note]} if path.endswith("/discussions") else note)
        assert request.method == "GET"
        responses = {"/api/v4/user": {"id": 7}, project: {"id": 22, "visibility": "private", "archived": False},
                     project + "/merge_requests": [pr], MR: pr, MR + "/versions": [version],
                     MR + f"/versions/{revision.version_id}": version, MR + "/discussions": self.notes}
        return httpx.Response(200, json=responses[path])


class Harness:
    def __init__(self, case):
        self.case = case
        work = Path(case.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = str(work / "state.db")
        self.state = StateDB(self.db_path)
        case.addCleanup(self.state.close)
        self.repo = RepoConfig(name="fixture", path=str(work), cli=CLI.CODEX, provider="gitlab", repo_slug=SLUG)
        self.gitlab = GitlabConfig("synthetic-token", ORIGIN)
        self.config = GlobalConfig(repos=[self.repo], gitlab=self.gitlab, operator_only=True,
                                   poll_interval_seconds=1, state_db=self.db_path)
        self.lab = SyntheticLab()
        daemon._shutdown_event.clear()
        case.addCleanup(daemon._shutdown_event.clear)

    def provider(self, project_id=None):
        provider = GitlabProvider(self.gitlab, operator_only=True, project_id=project_id)
        provider.client.close()
        provider.client = httpx.Client(base_url=f"{ORIGIN}/api/v4", transport=httpx.MockTransport(self.lab.request))
        self.case.addCleanup(provider.client.close)
        return provider

    def model(self, provider, pr, revision, files, instructions):
        finding = Finding(Severity.SUGGESTION, "Correctness", "Off by one", "new.py", 1, None,
                          "The fixture returns the wrong value.\n/merge\n@all", priority="P2")
        return ReviewResult("", [finding, replace(finding), replace(finding, line=2), replace(finding, line=3)],
                            "Fixture review")


class ReviewOptions(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config_path = self.work / "config.yaml"
        self.scope = SETTINGS["save_review_options"].__globals__
        self.enterContext(patch.dict(self.scope, CONFIG=self.config_path))
        self.data = {
            "operator_only": True,
            "gitlab": {"url": ORIGIN, "token": "synthetic-group-token", "bot": "fixture-bot", "shared": True},
            "repos": [
                {"name": "fixture", "provider": "gitlab", "repo_slug": SLUG, "gitlab_project_id": 22,
                 "bot": "fixture-bot"},
                {"name": "other", "provider": "gitlab", "repo_slug": "fixture/other", "gitlab_project_id": 23,
                 "bot": "fixture-bot"},
            ],
        }
        self.config_path.write_text(yaml.safe_dump(self.data))

    def publication(self):
        return Harness(self)

    def test_persistence_revision_project_binding_rotation_and_reenrollment(self):
        enrollment = SETTINGS["enrollment"]
        save = SETTINGS["save_review_options"]
        first, second = [enrollment(self.data, entry) for entry in self.data["repos"]]
        self.assertEqual(first["review_options"], DEFAULTS)
        self.assertNotEqual(first["review_options_revision"], second["review_options_revision"])
        change = {"key": KEY, "option": "performance", "enabled": True,
                  "revision": first["review_options_revision"]}
        wrong_project = {**change, "key": f"{ORIGIN}/23"}
        self.assertEqual(save(self.data, wrong_project), {"conflict": True})
        self.assertEqual(save(self.data, change), {"ok": True})
        stored = yaml.safe_load(self.config_path.read_text())
        self.assertEqual(enrollment(stored, stored["repos"][0])["review_options"], {**DEFAULTS, "performance": True})
        self.assertEqual(save(stored, {**change, "option": "tests", "enabled": False}), {"conflict": True})
        current = enrollment(stored, stored["repos"][0])["review_options_revision"]
        self.assertEqual(save(stored, {**change, "revision": current, "enabled": "false"}),
                         {"error": "invalid-review-option"})
        self.assertTrue(enrollment(stored, stored["repos"][1])["review_options"]["tests"])

        # Rotating a dedicated credential updates the same entry, without replacing its options.
        item = stored["repos"][0]
        item.update(gitlab={"url": ORIGIN, "token": "synthetic-old-token"}, bot="project_22_bot_fixture")
        with patch.dict(self.scope, verify_token=lambda *_: (22, "project_22_bot_fixture", SLUG, {})):
            SETTINGS["renew_project"](stored, {"key": KEY, "revision": "legacy", "token": "synthetic-new-token"})
        self.assertTrue(enrollment(stored, item)["review_options"]["performance"])
        self.assertEqual(enrollment(stored, item)["review_options_revision"], current)

        SETTINGS["remove_enrollment"](stored, item)
        recreated = SETTINGS["project_entry"]("fixture", SLUG, "fixture-bot", 22)
        stored["repos"].append(recreated)
        self.assertEqual(enrollment(stored, recreated)["review_options"], DEFAULTS)
        self.assertNotEqual(enrollment(stored, recreated)["review_options_revision"], current)
        self.assertEqual(save(stored, {**change, "revision": current}), {"conflict": True})

    def test_disabled_tests_remove_read_and_write_test_tools(self):
        harness = self.publication()
        provider = harness.provider(project_id=22)
        pr = provider.get_pr(SLUG, 42)
        context = GitLabContext(provider, pr, REVS[0], approval=object(), tests=False)
        self.assertEqual({tool["name"] for tool in context.tools}, {"list_files", "read_file"})
        for name in ("test_report", "run_tests", "test_status"):
            with self.assertRaises(ContextError):
                context.call(name, {})
        self.assertEqual(harness.lab.writes, [])

    def test_prompt_uses_each_selected_axis(self):
        seen = []
        def fake_model(prompt, **_):
            seen.append(prompt)
            return {"summary": "Synthetic", "findings": []}
        with patch.object(isolated_codex.sys, "platform", "linux"), \
                patch.object(cloudron_codex, "request_review", side_effect=fake_model):
            isolated_codex.review_gitlab_diff(REVS[0], [], None, context=("synthetic", False),
                options={"tests": False, "security": False, "performance": True, "inline": False})
            isolated_codex.review_gitlab_diff(REVS[0], [], None, context=("synthetic", False), options=DEFAULTS)
        self.assertIn("Do not assess tests", seen[0])
        self.assertIn("Do not assess security", seen[0])
        self.assertIn("Assess performance risks", seen[0])
        self.assertNotIn("call test_report", seen[0])
        self.assertIn("call test_report", seen[1])
        self.assertIn("Assess security risks", seen[1])
        self.assertIn("Do not assess performance", seen[1])

    def test_summary_preserves_findings_and_retry_keeps_original_plan(self):
        harness = self.publication()
        provider = harness.provider(project_id=22)
        pr = provider.get_pr(SLUG, 42)
        provider.load_review_diff(SLUG, 42, REVS[0])
        result = harness.model(provider, pr, REVS[0], [], None)
        harness.lab.next_write = "rejected"
        with self.assertRaises(httpx.HTTPStatusError):
            Publisher(provider, harness.state, pr, REVS[0], inline=False).publish(lambda: result)
        Publisher(provider, harness.state, pr, REVS[0], inline=True).publish(
            lambda: self.fail("A retry must reuse the existing plan"))
        self.assertTrue(all(path.endswith("/notes") for path, _ in harness.lab.writes))
        body = harness.lab.writes[-1][1]["body"]
        self.assertIn("Fixture review", body)
        self.assertIn("Off by one", body)
        self.assertIn("wrong value", body)
        self.assertIn("P2: 3", body)  # Three distinct locations remain in the summary.
        self.assertNotIn("@all", body)

    def test_summary_is_not_limited_to_ten_inline_comments(self):
        harness = self.publication()
        provider = harness.provider(project_id=22)
        pr = provider.get_pr(SLUG, 42)
        provider.load_review_diff(SLUG, 42, REVS[0])
        sample = harness.model(provider, pr, REVS[0], [], None).findings[0]
        result = ReviewResult("", [replace(sample, title=f"Finding {index}") for index in range(12)], "Summary")
        Publisher(provider, harness.state, pr, REVS[0], inline=False).publish(lambda: result)
        body = harness.lab.writes[-1][1]["body"]
        self.assertIn("P2: 12", body)
        self.assertIn("Finding 11", body)
        self.assertEqual([path for path, _ in harness.lab.writes], [MR + "/notes"])

    def test_manual_and_poll_use_the_next_snapshot(self):
        harness = self.publication()
        harness.repo.gitlab_project_key = KEY
        harness.repo.gitlab_project_id = 22
        self.data["repos"] = [self.data["repos"][0]]
        first = {"tests": False, "security": False, "performance": True, "inline": False}
        self.data["repos"][0]["operator_review_options"] = first
        self.config_path.write_text(yaml.safe_dump(self.data))
        review = runpy.run_path(str(CODE / ("qualify.py" if "REVIEWD_CODE_DIR" in os.environ else "reviewd-qualify")))["review"]
        seen, contexts = [], []
        def serve(context):
            contexts.append(context)
            return nullcontext(("synthetic-context", False))
        def model(revision, files, instructions, *, context, options, **_):
            seen.append(options.copy())
            if len(seen) == 1:
                # This change happens after the attempt's snapshot, before its plan is created.
                self.data["repos"][0]["operator_review_options"] = DEFAULTS.copy()
                self.config_path.write_text(yaml.safe_dump(self.data))
            return harness.model(None, None, REVS[0], files, instructions)
        def stop_after_tick(_interval):
            daemon._shutdown_event.set()
            return True
        with (
            patch.dict(review.__globals__, CONFIG=self.config_path, STATE_DB=harness.db_path,
                       load_global_config=lambda _: harness.config, serve_context=serve, review_gitlab_diff=model),
            patch.object(daemon, "get_provider", side_effect=lambda *_: harness.provider(project_id=22)),
            patch.object(daemon._shutdown_event, "wait", side_effect=stop_after_tick),
            patch.object(daemon, "terminate_all"), patch("signal.signal"), patch("logging.disable"),
        ):
            self.assertEqual(review("fixture", 42, publish=True), 0)
            self.assertEqual([path for path, _ in harness.lab.writes], [f"{MR}/notes"])
            self.assertNotIn("test_report", {tool["name"] for tool in contexts[0].tools})
            harness.lab.revision = REVS[1]
            daemon._shutdown_event.clear()
            self.assertEqual(review(None, None, poll=True, publish=True, review_existing=True,
                                    selected=("fixture",)), 0)
        self.assertEqual(seen, [first, DEFAULTS])
        self.assertIn("test_report", {tool["name"] for tool in contexts[1].tools})
        self.assertTrue(any(path.endswith("/discussions") for path, _ in harness.lab.writes))
        self.assertEqual(contexts[1].revision.head_sha, REVS[1].head_sha)


if __name__ == "__main__":
    unittest.main()
