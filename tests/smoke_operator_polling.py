"""Exercise the installed poller with finite ticks and synthetic GitLab revisions."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from reviewd import daemon
from reviewd.models import GlobalConfig, PRInfo, ProjectConfig, RepoConfig, ReviewResult
from reviewd.providers.gitlab import GitlabProvider, GitlabReviewUnavailableError, GitlabRevision
from reviewd.state import StateDB

HEAD = "c" * 40
BASELINE = GitlabRevision(123, "a" * 40, "b" * 40, HEAD)
CHANGED = GitlabRevision(124, "d" * 40, "e" * 40, HEAD)


def merge_request(slug, iid):
    return PRInfo(
        repo_slug=slug, pr_id=iid, title="Fixture change", author="fixture",
        source_branch="topic", destination_branch="main", source_commit=HEAD,
        url="https://gitlab.example.invalid/merge_requests/42",
    )


class FixtureGitLab(GitlabProvider):
    def __init__(self):
        self.opened = {}
        self.revisions = {}
        self.fail_listing = False

    def list_open_prs(self, slug):
        if self.fail_listing:
            raise RuntimeError("Synthetic API outage")
        return self.opened.get(slug, [])

    def get_review_revision(self, slug, iid, expected_head):
        assert expected_head == HEAD
        revision = self.revisions.get((slug, iid))
        if revision is None:
            raise GitlabReviewUnavailableError("Synthetic missing diff version")
        return revision

    def load_review_diff(self, *_):
        return []


class Ticks:
    def __init__(self, cycles):
        self.cycles = cycles
        self.tick = 0
        self.stopped = False

    def clear(self):
        self.stopped = False

    def set(self):
        self.stopped = True

    def is_set(self):
        return self.stopped

    def wait(self, interval):
        assert interval == 2
        self.tick += 1
        if self.tick == self.cycles:
            self.set()
        return self.stopped


class OperatorPollingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_path = str(Path(self.temp.name) / "reviewd.db")
        self.repo = RepoConfig(name="fixture", path=self.temp.name, repo_slug="test/fixture")
        self.config = GlobalConfig(
            repos=[self.repo], operator_only=True, state_db=self.state_path,
            poll_interval_seconds=2, max_concurrent_reviews=10,
        )
        self.gitlab = FixtureGitLab()

    def test_first_complete_listing_is_a_baseline_without_review_history(self):
        seen = {}
        slug = self.repo.slug
        self.gitlab.opened[slug] = [merge_request(slug, 1), merge_request(slug, 2)]
        self.gitlab.revisions[slug, 1] = BASELINE
        with patch.object(daemon, "get_provider", return_value=self.gitlab):
            state = StateDB(self.state_path)
            self.addCleanup(state.close)
            self.gitlab.fail_listing = True
            with self.assertRaises(RuntimeError):
                daemon._poll_operator_repo(self.repo, self.config, state, seen, review_existing=False)
            self.assertEqual(seen, {})

            self.gitlab.fail_listing = False
            self.assertFalse(daemon._poll_operator_repo(self.repo, self.config, state, seen, review_existing=False))
            self.assertEqual(seen[slug], {1: BASELINE, 2: None})
            self.gitlab.revisions[slug, 2] = BASELINE
            with patch.object(daemon, "_process_pr") as process:
                self.assertFalse(daemon._poll_operator_repo(self.repo, self.config, state, seen, review_existing=False))
                process.assert_not_called()
            self.assertEqual(state.get_review_history(slug), [])

            self.gitlab.revisions[slug, 1] = CHANGED
            with patch.object(daemon, "_process_pr", return_value=True) as process:
                self.assertTrue(daemon._poll_operator_repo(self.repo, self.config, state, seen, review_existing=False))
                self.assertEqual(process.call_args.args[0].pr_id, 1)
                self.assertEqual(process.call_args.kwargs["expected_revision"], CHANGED)
                self.assertFalse(daemon._poll_operator_repo(self.repo, self.config, state, seen, review_existing=False))
                process.assert_called_once()
            self.assertEqual(state.get_review_history(slug), [])

    def test_operator_entrypoint_consumes_one_job_per_tick_and_rotates_repos(self):
        other = RepoConfig(name="other", path=self.temp.name, repo_slug="test/other")
        self.config.repos.append(other)
        for repo in self.config.repos:
            self.gitlab.opened[repo.slug] = [merge_request(repo.slug, 1), merge_request(repo.slug, 2)]
            for iid in (1, 2):
                self.gitlab.revisions[repo.slug, iid] = BASELINE
        ticks = Ticks(cycles=5)
        attempts = []

        def process(pr, *_args, **options):
            self.assertEqual(options, {"dry_run": True, "expected_revision": BASELINE,
                                       "contextual_reviewer": None, "operator_publish": None})
            attempts.append((ticks.tick, pr.repo_slug, pr.pr_id))
            if pr.repo_slug == self.repo.slug and pr.pr_id == 1:
                raise RuntimeError("Synthetic failure after model request")
            return True

        with (
            patch.object(daemon, "get_provider", return_value=self.gitlab),
            patch.object(daemon, "_shutdown_event", ticks),
            patch.object(daemon.signal, "signal"),
            patch.object(daemon, "_process_pr", side_effect=process),
        ):
            daemon.run_poll_loop(self.config, dry_run=True, review_existing=True)
        self.assertEqual(attempts, [
            (0, self.repo.slug, 1),
            (1, other.slug, 1),
            (2, self.repo.slug, 2),
            (3, other.slug, 2),
        ])

    def test_state_is_not_acknowledged_on_obsolete_revision(self):
        slug = self.repo.slug
        self.gitlab.revisions[slug, 1] = CHANGED
        state = StateDB(self.state_path)
        self.addCleanup(state.close)
        with (
            patch.object(daemon, "get_provider", return_value=self.gitlab),
            patch.object(daemon, "review_gitlab_diff", return_value=ReviewResult("", [], "")) as review,
            patch.object(daemon, "post_review") as publish,
        ):
            self.assertFalse(daemon._process_pr(
                merge_request(slug, 1), self.repo, ProjectConfig(), self.config, state,
                expected_revision=BASELINE, dry_run=True,
            ))
        review.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(state.get_review_history(slug), [])

    def test_live_suspension_preserves_the_other_projects_baseline(self):
        other = RepoConfig(name="other", path=self.temp.name, repo_slug="test/other")
        self.config.repos.append(other)
        for repo in self.config.repos:
            self.gitlab.opened[repo.slug] = [merge_request(repo.slug, 1)]
            self.gitlab.revisions[repo.slug, 1] = BASELINE
        ticks = Ticks(cycles=2)

        def selected(name):
            if ticks.tick == 1:
                self.gitlab.revisions[other.slug, 1] = CHANGED
                return name == other.name
            return True

        with (
            patch.object(daemon, "get_provider", return_value=self.gitlab) as provider,
            patch.object(daemon, "_shutdown_event", ticks),
            patch.object(daemon.signal, "signal"),
            patch.object(daemon, "_process_pr") as process,
        ):
            daemon.run_poll_loop(self.config, dry_run=True, operator_selected=selected)
        self.assertEqual([call.args[1].name for call in provider.call_args_list],
                         [self.repo.name, other.name, other.name])
        process.assert_called_once()
        self.assertEqual(process.call_args.args[0].repo_slug, other.slug)
        self.assertEqual(process.call_args.kwargs["expected_revision"], CHANGED)

    def test_operator_polling_rejects_publication_before_api_or_state_access(self):
        with (
            patch.object(daemon, "StateDB") as state,
            patch.object(daemon, "get_provider") as provider,
        ):
            with self.assertRaisesRegex(ValueError, "dry-run"):
                daemon.run_poll_loop(self.config)
        state.assert_not_called()
        provider.assert_not_called()


if __name__ == "__main__":
    unittest.main()
