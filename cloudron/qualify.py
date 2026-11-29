#!/app/code/reviewd/.venv/bin/python -I
"""Operator command for GitLab qualification reviews on Cloudron."""

import argparse
import fcntl
import logging
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from copy import copy
from functools import partial
from pathlib import Path

# The interpreter ignores environment import paths, including for the root setup.
sys.path.insert(0, "/app/code/reviewd/src")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
import yaml

from reviewd import cloudron_requests as requests
from reviewd import cloudron_usage as usage
from reviewd.cloudron_codex import CODEX_UID, IO_TIMEOUT, POLLER_UID, SOCKET
from reviewd.cloudron_context import ApprovedJob, GitLabContext, serve_context
from reviewd.config import get_provider, load_global_config, load_project_config
from reviewd.cloudron_projects import ProjectIdentityError, project_key
from reviewd.cloudron_publisher import PublicationInterrupted, Publisher
from reviewd.daemon import _process_pr, _should_skip, _shutdown_event, review_single_pr, run_poll_loop
from reviewd.isolated_codex import review_gitlab_diff
from reviewd.providers.gitlab import GitlabReviewUnavailableError
from reviewd.reviewer import DEFAULT_TIMEOUT
from reviewd.state import StateDB
from service import ACTIVATION, ALL_ENROLLED, activation_file, selected_repositories
from settings import project, review_options

CONFIG = Path("/app/data/config/config.yaml")
STATE_DB = "/app/data/state/state.db"
LOCK = Path("/run/reviewd-qualify.lock")
PID_LOCK = Path(STATE_DB).with_name("reviewd.pid")
ENV = {"PATH": "/usr/bin:/bin", "PYTHONPATH": "/app/code/reviewd/src"}
RUNNER_COMMAND = (sys.executable, "-P", "-B", "-m", "reviewd.cloudron_codex")
REVIEW_COMMAND = ("/app/code/reviewd-qualify",)
CHECK_AUTH = (
    sys.executable, "-P", "-B", "-c",
    "from reviewd.cloudron_codex import require_available_route; require_available_route()",
)
ACTIVE_REVIEW_OPTIONS = ContextVar("review_options", default=None)


def review_options_snapshot(provider):
    if provider.project_id is None:
        raise ProjectIdentityError("A verified GitLab project ID is required")
    origin = str(provider.client.base_url).rstrip("/").removesuffix("/api/v4")
    key = project_key(origin, provider.project_id)
    data = yaml.safe_load(CONFIG.read_bytes())
    return review_options(project(data, key))


def gitlab_failure(error):
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        if code in {401, 403}:
            return "gitlab-access"
        if code == 404:
            return "gitlab-target"
        if code == 429:
            return "gitlab-rate"
    return "gitlab-unavailable"


def review_requested(job, global_config, state, reviewer, publisher):
    repo = next((item for item in global_config.repos if item.gitlab_project_key == job["repo"]), None)
    if repo is None:
        return "gitlab-target"
    provider = get_provider(global_config, repo)
    try:
        pr = provider.get_pr(repo.slug, job["iid"])
        if pr.draft or not pr.source_commit or _should_skip(pr, global_config):
            return "revision"
        revision = provider.get_review_revision(repo.slug, pr.pr_id, pr.source_commit)
    except GitlabReviewUnavailableError:
        return "revision"
    except httpx.HTTPError as error:
        return gitlab_failure(error)
    finally:
        provider.client.close()
    if state.has_review(repo.history_key, pr.pr_id, revision.state_key):
        return "already-reviewed"
    project = load_project_config(repo.path, global_config)
    if _process_pr(pr, repo, project, global_config, state, force=True,
                   expected_revision=revision, contextual_reviewer=reviewer, operator_publish=publisher):
        return "published"
    row = state.conn.execute("""SELECT error_message FROM reviews
        WHERE repo_slug = ? AND pr_id = ? AND source_commit = ? AND status = 'error'""",
                             (repo.history_key, pr.pr_id, revision.state_key)).fetchone()
    if row and (row["error_message"] or "").startswith("operator:"):
        return row["error_message"].removeprefix("operator:")
    return "review-failed"


def review(repo, iid, *, context=False, approval=None, publish=False, poll=False, review_existing=False,
           all_enrolled=False, selected=(), accept_requests=False, requests_only=False):
    logging.disable(logging.CRITICAL)
    config = load_global_config(CONFIG)
    enrolled = config.repos
    names = set(selected or ([repo] if repo else []))
    identities = [entry.gitlab_project_key for entry in enrolled if entry.gitlab_project_key]
    repos = enrolled if all_enrolled or requests_only else [entry for entry in enrolled if entry.name in names]
    if (not config.operator_only or not 1 <= len(repos) <= 10
            or (names and names != {entry.name for entry in repos})
            or any(entry.provider != "gitlab" for entry in enrolled)
            or len({entry.name for entry in enrolled}) != len(enrolled)
            or len(set(identities)) != len(identities)):
        raise ValueError("Select private GitLab enrollments in operator-only mode")
    if not requests_only and any(not entry.gitlab_project_key for entry in repos):
        raise ProjectIdentityError("Verify the GitLab origin and project ID of each selected enrollment.")
    config.state_db = STATE_DB
    usage.initialize(STATE_DB)
    poll_run = os.environ.get("REVIEWD_POLL_RUN")
    if poll and poll_run:
        # Allow a verified enrollment to join the live scope after startup.
        # The collector checks the active allowlist before each scan and write.
        repos = [entry for entry in enrolled if entry.gitlab_project_key]
    polling_names = {entry.history_key: entry.name for entry in repos}

    def collects(name):
        try:
            scope = selected_repositories(ACTIVATION)
        except (OSError, ValueError):
            return False
        return scope == ALL_ENROLLED or name in scope

    @contextmanager
    def collection_write_lease():
        with ExitStack() as stack:
            try:
                stack.enter_context(activation_file(ACTIVATION, lock=fcntl.LOCK_SH))
            except (OSError, ValueError):
                raise PublicationInterrupted("The active selection could not be confirmed") from None
            yield

    def review_with_context(provider, pr, revision, files, instructions):
        options = ACTIVE_REVIEW_OPTIONS.get() or review_options_snapshot(provider)
        gitlab = GitLabContext(provider, pr, revision, approval, tests=options["tests"])
        with serve_context(gitlab) as endpoint:
            key = project_key(str(provider.client.base_url).rstrip("/").removesuffix("/api/v4"), provider.project_id)
            attempt = usage.AttemptGroup(STATE_DB, key, pr.pr_id, revision.state_key)
            result = review_gitlab_diff(revision, files, instructions, context=endpoint, options=options,
                                        usage_event=attempt.observe)
        print("GitLab context", {"commit": revision.head_sha, "files_read": gitlab.files_read}, flush=True)
        if gitlab.approval and not gitlab.started:
            raise RuntimeError("The approved CI job was not started")
        if gitlab.approval:
            print("CI test job", gitlab.ci_status(), flush=True)
        result.ci_evidence = gitlab.test_evidence()
        return result

    def review_without_context(provider, pr, revision, files, instructions):
        options = review_options_snapshot(provider)
        key = project_key(str(provider.client.base_url).rstrip("/").removesuffix("/api/v4"), provider.project_id)
        attempt = usage.AttemptGroup(STATE_DB, key, pr.pr_id, revision.state_key)
        return review_gitlab_diff(revision, files, instructions, options=options, usage_event=attempt.observe)

    def publish_review(provider, state, pr, revision, generate, *, collection=False):
        options = review_options_snapshot(provider)
        publisher = Publisher(provider, state, pr, revision, inline=options["inline"])

        def cancelled():
            return (_shutdown_event.is_set() or
                    (collection and poll_run and not collects(polling_names[publisher.history_key])))

        key = (publisher.history_key, pr.pr_id, revision.state_key)
        with state.conn:
            # A dashboard running state does not participate in upstream deduplication.
            requests.record_title(state.conn, *key, getattr(pr, "title", None))
            state.conn.execute("""INSERT INTO reviews (repo_slug, pr_id, source_commit, status)
                VALUES (?, ?, ?, 'running') ON CONFLICT (repo_slug, pr_id, source_commit) DO UPDATE SET
                status = 'running', created_at = CURRENT_TIMESTAMP, finished_at = NULL, error_message = NULL""", key)
        reason = "interrupted"
        options_token = ACTIVE_REVIEW_OPTIONS.set(options)
        try:
            publisher.publish(generate, cancelled=cancelled,
                              write_lease=collection_write_lease if collection and poll_run else nullcontext)
        except Exception as error:
            outbox = state.conn.execute("""SELECT uncertain FROM gitlab_review_outbox
                WHERE origin = ? AND repo = ? AND iid = ? AND revision = ?""",
                publisher.key).fetchone()
            if outbox and outbox["uncertain"]:
                reason = "publication-uncertain"
            elif _shutdown_event.is_set() or isinstance(error, PublicationInterrupted):
                reason = "interrupted"
            elif isinstance(error, GitlabReviewUnavailableError):
                reason = "revision"
            elif isinstance(error, httpx.HTTPError):
                reason = gitlab_failure(error)
            else:
                reason = "review-failed"
            raise
        finally:
            ACTIVE_REVIEW_OPTIONS.reset(options_token)
            with state.conn:
                state.conn.execute("""UPDATE reviews SET status = 'error', finished_at = CURRENT_TIMESTAMP,
                    error_message = ? WHERE repo_slug = ? AND pr_id = ? AND source_commit = ? AND status = 'running'""",
                    (f"operator:{reason}", *key))
        print(f"MR !{pr.pr_id}: review published for GitLab diff {revision.version_id} at {revision.head_sha}",
              flush=True)

    def run_request(state):
        if _shutdown_event.is_set():
            return
        try:
            job = requests.claim()
        except sqlite3.OperationalError:
            print("Review request queue temporarily unavailable.", file=sys.stderr, flush=True)
            return
        if job is None:
            return
        result = "interrupted"
        try:
            result = review_requested(job, config, state, reviewer, publisher)
        except Exception:
            result = "review-failed"
        finally:
            requests.finish(job, "interrupted" if _shutdown_event.is_set() else result)

    def scan(slug, error=None):
        requests.scan(slug, gitlab_failure(error) if error is not None else None,
                      poll_run=poll_run)

    reviewer = review_with_context if context or publish else review_without_context
    publisher = publish_review if publish else None
    if requests_only:
        signal.signal(signal.SIGTERM, lambda *_: _shutdown_event.set())
        state = StateDB(STATE_DB)
        try:
            run_request(state)
        finally:
            state.close()
    elif poll:
        poll_config = copy(config)
        poll_config.repos = repos
        run_poll_loop(poll_config, dry_run=not publish, review_existing=review_existing,
                      contextual_reviewer=reviewer,
                      operator_publish=partial(publisher, collection=True) if publisher else None,
                      operator_request=run_request if accept_requests else None,
                      operator_scan=scan if accept_requests else None,
                      operator_selected=collects if poll_run else None)
    elif not review_single_pr(config, repo, iid, dry_run=not publish,
                             contextual_reviewer=reviewer, operator_publish=publisher):
        raise RuntimeError("No review was completed")
    return 0


def wait_for_socket(runner):
    deadline = time.monotonic() + IO_TIMEOUT
    while time.monotonic() < deadline:
        if runner.poll() is not None:
            break
        try:
            details = SOCKET.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISSOCK(details.st_mode) and details.st_gid == POLLER_UID and stat.S_IMODE(details.st_mode) == 0o660:
                return
        time.sleep(0.05)
    raise RuntimeError("The local Codex runner did not become ready")


def stop_process(process, timeout):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


def stop_runner(runner):
    stop_process(runner, 1)
    SOCKET.unlink(missing_ok=True)
    if SOCKET.parent.exists():
        SOCKET.parent.rmdir()


def qualify(repo, iid, options=()):
    status = Path("/proc/self/status").read_text().splitlines()
    if "NoNewPrivs:\t1" not in status:
        raise RuntimeError("Run this command with setpriv --no-new-privs")
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another qualification is already running") from None
        if SOCKET.parent.exists() or SOCKET.parent.is_symlink():
            raise RuntimeError("The Codex runner directory is already in use")
        auth = subprocess.run(
            CHECK_AUTH, user=CODEX_UID, group=CODEX_UID, extra_groups=[], env=ENV, timeout=IO_TIMEOUT,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if auth.returncode:
            raise RuntimeError("A configured private Codex access route is required")
        runner = subprocess.Popen(
            RUNNER_COMMAND, env=ENV, umask=0o077,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        worker = None
        try:
            wait_for_socket(runner)
            target = [] if repo is None else [repo]
            if iid is not None:
                target.append(str(iid))
            if "--poll" in options:
                # The supervisor lock covers all app-managed polls. A PID from
                # the previous container may belong to a different process now.
                PID_LOCK.unlink(missing_ok=True)
                subprocess.run((sys.executable, "-P", "-B", "/app/code/settings.py", "interrupt"),
                               user=POLLER_UID, group=POLLER_UID, extra_groups=[], env=ENV,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               check=True, timeout=5)
            # Keep the lease until the worker exits, even if this parent dies.
            worker = subprocess.Popen(
                [*REVIEW_COMMAND, *options, "--", *target],
                user=POLLER_UID, group=POLLER_UID, extra_groups=[],
                env={**ENV, "REVIEWD_POLL_RUN": os.environ.get("REVIEWD_POLL_RUN", "")},
                stdin=subprocess.DEVNULL, start_new_session=True, pass_fds=(lock.fileno(),),
            )
            return worker.wait(timeout=None if "--poll" in options else DEFAULT_TIMEOUT + IO_TIMEOUT + 360)
        finally:
            try:
                stop_process(worker, 4)
            finally:
                stop_runner(runner)


def interrupt(*_):
    raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", nargs="?", help="Name of an enrolled GitLab repository")
    parser.add_argument("iid", type=int, nargs="?", help="Merge request number for a one-shot review")
    parser.add_argument("--context", action="store_true", help="Enable read-only GitLab context and pipeline reports")
    parser.add_argument("--ci-job", nargs=4, metavar=("PROJECT_ID", "JOB_ID", "PIPELINE_SHA", "JOB_NAME"),
                        help="Allow one preauthorized manual test job in a separate trusted CI project")
    parser.add_argument("--publish", action="store_true", help="Publish to the enrolled private qualification project")
    parser.add_argument("--poll", action="store_true", help="Watch one enrolled repository until the operator stops it")
    parser.add_argument("--all-enrolled", action="store_true", help="Poll only the GitLab repository allowlist")
    parser.add_argument("--selected", action="append", default=[], help="Explicit subset of enrolled projects")
    parser.add_argument("--accept-requests", action="store_true", help="Accept Cloudron operator requests while polling")
    parser.add_argument("--requests-only", action="store_true", help="Run one queued Cloudron operator request")
    parser.add_argument("--review-existing", action="store_true", help="Admit open revisions on polling startup")
    args = parser.parse_args()
    if args.requests_only:
        if (not args.publish or args.poll or args.repository or args.iid is not None or args.ci_job
                or args.all_enrolled or args.selected or args.review_existing or args.accept_requests):
            parser.error("Use --requests-only with --publish")
    elif args.poll:
        if (args.iid is not None or args.ci_job or sum(map(bool, (args.repository, args.all_enrolled, args.selected))) != 1
                or (args.accept_requests and not args.publish) or len(args.selected) > 10
                or len(args.selected) != len(set(args.selected))):
            parser.error("Select one polling scope")
    elif (not args.repository or args.iid is None or args.iid <= 0 or args.review_existing
          or args.all_enrolled or args.selected or args.accept_requests):
        parser.error("Use a positive IID, or use --poll with optional --review-existing")
    try:
        approval = ApprovedJob.from_args(args.ci_job) if args.ci_job else None
    except ValueError as error:
        parser.error(str(error))
    if os.geteuid() == POLLER_UID:
        try:
            return review(args.repository, args.iid, context=args.context or approval is not None, approval=approval,
                          publish=args.publish, poll=args.poll, review_existing=args.review_existing,
                          all_enrolled=args.all_enrolled, selected=args.selected,
                          accept_requests=args.accept_requests, requests_only=args.requests_only)
        except ProjectIdentityError as error:
            print(error, file=sys.stderr)
            return 1
        except (Exception, SystemExit):
            print("The requested qualification did not complete", file=sys.stderr)
            return 1
    try:
        if os.geteuid() != 0:
            raise RuntimeError("Qualification must be started by the container operator")
        signal.signal(signal.SIGTERM, interrupt)
        options = [flag for flag, enabled in (
            ("--context", args.context), ("--publish", args.publish),
            ("--poll", args.poll), ("--review-existing", args.review_existing),
            ("--all-enrolled", args.all_enrolled),
            ("--accept-requests", args.accept_requests), ("--requests-only", args.requests_only),
        ) if enabled]
        for name in args.selected:
            options.extend(("--selected", name))
        if approval:
            options.extend(("--ci-job", *args.ci_job))
        return qualify(args.repository, args.iid, options)
    except (RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print("Cloudron qualification could not complete", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
