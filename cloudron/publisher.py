"""Publish an immutable GitLab review with a durable, single-writer outbox."""

import hashlib
import html
import json
import re
from collections import Counter
from contextlib import nullcontext

import httpx

from reviewd import cloudron_requests as requests
from reviewd.cloudron_codex import PRIORITIES
from reviewd.cloudron_projects import project_key
from reviewd.daemon import _shutdown_event
from reviewd.providers.gitlab import GitlabReviewUnavailableError

MAX_FINDINGS = 10
REJECTED = {400, 401, 403, 404, 422, 429}


class PublicationInterrupted(InterruptedError):
    """A publication stopped before sending its next GitLab write."""


def plain(value, limit):
    """Render untrusted text without Markdown, mentions or GitLab quick actions."""
    value = " ".join(value.split())[:limit]
    value = re.sub(r"([\\`*_{}\[\]()#+!|~])", r"\\\1", value)
    return html.escape(value, quote=False).replace("/", "&#47;").replace("@", "&#64;")


class Publisher:
    def __init__(self, provider, state, pr, revision, *, inline=True):
        self.provider = provider
        self.db = state.conn
        self.pr = pr
        self.revision = revision
        self.inline = inline
        self.project_url = provider._mr_url(pr.repo_slug).removesuffix("/merge_requests")
        base_url = str(provider.client.base_url)
        self.project_id = provider.project_id
        self.history_key = (project_key(base_url.rstrip("/").removesuffix("/api/v4"), self.project_id)
                            if self.project_id is not None else pr.repo_slug)
        self.key = (base_url, self.history_key, pr.pr_id, revision.state_key)
        self.legacy_marker = self.marker_for((base_url, pr.repo_slug, pr.pr_id, revision.state_key))
        self.url = provider._mr_url(pr.repo_slug, pr.pr_id)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS gitlab_review_outbox (
                origin TEXT, repo TEXT, iid INTEGER, revision TEXT,
                plan TEXT NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
                uncertain INTEGER NOT NULL DEFAULT 0, project_key TEXT,
                PRIMARY KEY (origin, repo, iid, revision)
            )
        """)
        self.where = "WHERE origin = ? AND repo = ? AND iid = ? AND revision = ?"
        self.marker = self.marker_for(self.key)

    def recover_plan(self):
        if self.project_id is None:
            return
        origin = self.history_key.rsplit("/", 1)[0]
        bases = requests.legacy_origins(self.db, origin)
        rows = self.db.execute("""SELECT origin, repo, iid, revision, project_key
            FROM gitlab_review_outbox WHERE iid = ? AND revision = ?
                AND (project_key = ? OR project_key IS NULL)""",
                               (self.pr.pr_id, self.revision.state_key, self.history_key))
        plans = [row for row in rows if row["project_key"] == self.history_key or row["origin"] in bases]
        if len(plans) > 1:
            raise GitlabReviewUnavailableError("More than one publication plan matches the GitLab project and revision")
        if plans:
            self.key = tuple(plans[0])[:4]
            self.marker = self.marker_for(self.key)
            # current() has already verified the numeric project and exact revision.
            with self.db:
                requests.bind_verified_plan(self.db, self.key, self.history_key)

    @staticmethod
    def marker_for(key):
        return hashlib.sha256(json.dumps(key).encode()).hexdigest()

    def current(self):
        if _shutdown_event.is_set():
            raise GitlabReviewUnavailableError("Review was interrupted")
        project = self.request("GET", self.project_url).json()
        project_id = project.get("id")
        if (project.get("visibility") != "private" or type(project_id) is not int or project.get("archived") is not False
                or (self.project_id is not None and project_id != self.project_id)):
            raise GitlabReviewUnavailableError("Publication requires an active private qualification project")
        mr = self.request("GET", self.url).json()
        if mr.get("source_project_id") != project_id or mr.get("target_project_id") != project_id:
            raise GitlabReviewUnavailableError("Publication requires both branches in the enrolled project")
        self.provider.assert_review_current(self.pr.repo_slug, self.pr.pr_id)

    def request(self, method, path, **kwargs):
        response = self.provider.client.request(method, path, timeout=8, **kwargs)
        response.raise_for_status()
        return response

    def authored_notes(self):
        bot = self.request("GET", "/user").json()["id"]
        if type(bot) is not int or bot <= 0:
            raise GitlabReviewUnavailableError("GitLab did not identify the publishing bot")
        for thread in self.provider._paginate(f"{self.url}/discussions", {"per_page": "100"}):
            # A human reply must never acknowledge a write on behalf of the bot.
            notes = thread["notes"]
            if notes and notes[0].get("author", {}).get("id") == bot:
                yield notes[0]

    def ending(self, label):
        return f"\n\n<!-- reviewd:{self.marker}:{label} -->"

    def plan(self, result):
        jobs = []
        findings = []
        seen = set()
        counts = Counter()
        omitted = 0
        for finding in sorted(result.findings, key=lambda item: item.priority or "Z"):
            path, line = finding.file, finding.line
            if finding.priority not in PRIORITIES:
                omitted += 1
                continue
            title = plain(finding.title, 180)
            issue = plain(finding.issue, 1600)
            key = (path, line, title.casefold())
            if key in seen:
                continue
            if not title or not issue or (self.inline and len(jobs) >= MAX_FINDINGS):
                omitted += 1
                continue
            if self.inline:
                if type(line) is not int or line <= 0:
                    omitted += 1
                    continue
                position = self.provider.review_line_position(self.pr.repo_slug, self.pr.pr_id, path, line)
                if not position:
                    omitted += 1
                    continue
            seen.add(key)
            priority = finding.priority
            body = f"**[{priority}] {title}**\n\n{issue}"
            if self.inline:
                jobs.append({"body": body + self.ending(len(jobs)), "position": position})
            else:
                location = f" ({plain(path, 240)}:{line})" if isinstance(path, str) and type(line) is int and line > 0 else ""
                findings.append(f"**[{priority}] {title}**{location}\n\n{issue}")
            counts[priority] += 1

        lines = [
            "## Codex review",
            f"GitLab diff version {self.revision.version_id} at `{self.revision.head_sha}`.",
            " · ".join(f"{key}: {counts[key]}" for key in PRIORITIES),
        ]
        if result.ci_evidence:
            lines.append(result.ci_evidence)
        if omitted:
            lines.append(f"{omitted} findings omitted because of invalid anchors, output limits or incomplete data.")
        if result.summary:
            lines.append(plain(result.summary, 2000))
        if not self.inline and findings:
            lines.extend(findings)
        jobs.append({"body": "\n\n".join(lines) + self.ending("summary")})
        return jobs

    @staticmethod
    def matches(note, payload):
        return (
            type(note.get("id")) is int
            and note.get("body") == payload["body"]
            and all((note.get("position") or {}).get(key) == value
                    for key, value in payload.get("position", {}).items())
        )

    def acknowledged(self, notes, jobs, index):
        label = "summary" if index == len(jobs) - 1 else index
        marked = [note for note in notes if note.get("body", "").endswith(self.ending(label))]
        if marked and (len(marked) != 1 or not self.matches(marked[0], jobs[index])):
            raise GitlabReviewUnavailableError("GitLab returned conflicting notes for the publication plan")
        return bool(marked)

    def complete(self):
        self.current()
        with self.db:
            self.db.execute("UPDATE gitlab_review_outbox SET cursor = json_array_length(plan), uncertain = 0 "
                            + self.where, self.key)
            self.db.execute(
                """INSERT INTO reviews (repo_slug, pr_id, source_commit, status, finished_at)
                VALUES (?, ?, ?, 'success', CURRENT_TIMESTAMP)
                ON CONFLICT (repo_slug, pr_id, source_commit) DO UPDATE SET
                    status = 'success', finished_at = CURRENT_TIMESTAMP, error_message = NULL""",
                (self.history_key, self.pr.pr_id, self.revision.state_key),
            )

    def prior_summary(self, note):
        body = note.get("body", "")
        heading = f"## Codex review\n\nGitLab diff version {self.revision.version_id} at `{self.revision.head_sha}`."
        return (self.project_id is not None and body.startswith(heading + "\n")
                and re.search(r"\n\n<!-- reviewd:[0-9a-f]{64}:summary -->\Z", body))

    def prior_inline(self, note):
        position = note.get("position") or {}
        return (self.project_id is not None
                and all(position.get(key) == value for key, value in self.revision.position.items())
                and re.search(r"\n\n<!-- reviewd:[0-9a-f]{64}:[0-9]+ -->\Z", note.get("body", "")))

    def publish(self, review, *, cancelled=None, write_lease=nullcontext):
        def check_pause():
            if cancelled is not None and cancelled():
                raise PublicationInterrupted("Review publication interrupted")

        check_pause()
        self.current()
        self.recover_plan()
        row = self.db.execute(
            "SELECT plan, cursor, uncertain FROM gitlab_review_outbox " + self.where, self.key,
        ).fetchone()
        remote = []
        if row is None:
            # A restored DB can predate publication under the former marker.
            # Only trust markers observed on this exact GitLab project's MR.
            markers = tuple(f"\n\n<!-- reviewd:{value}:" for value in {self.marker, self.legacy_marker})
            remote = list(self.authored_notes())
            summaries = tuple(marker + "summary -->" for marker in markers)
            if any(note.get("body", "").endswith(summaries) or self.prior_summary(note) for note in remote):
                self.complete()
                return
            if any(self.prior_inline(note) or any(marker in note.get("body", "") for marker in markers)
                   for note in remote):
                raise GitlabReviewUnavailableError("Partial review exists without its local outbox")
            remote = []
            check_pause()
            result = review()
            check_pause()
            jobs, cursor, uncertain = self.plan(result), 0, False
            with self.db:
                self.db.execute(
                    """INSERT INTO gitlab_review_outbox (origin, repo, iid, revision, plan, project_key)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (*self.key, json.dumps(jobs), self.history_key if self.project_id is not None else None),
                )
        else:
            jobs, cursor, uncertain = json.loads(row["plan"]), row["cursor"], row["uncertain"]
            if cursor < len(jobs):
                # A restored snapshot can predate a completed write without
                # retaining its uncertain bit. Reconcile every pending marker.
                remote = list(self.authored_notes())
                if any(self.matches(note, jobs[-1]) or self.prior_summary(note) for note in remote):
                    if uncertain and not all(self.acknowledged(remote, jobs, index)
                                             for index in range(cursor, len(jobs))):
                        raise GitlabReviewUnavailableError("Publication is uncertain and GitLab did not confirm the note")
                    self.complete()
                    return

        for index in range(cursor, len(jobs)):
            payload = jobs[index]
            self.current()
            if not self.acknowledged(remote, jobs, index):
                if uncertain:
                    raise GitlabReviewUnavailableError("Publication is uncertain and GitLab did not confirm the note")
                check_pause()
                with self.db:
                    self.db.execute("UPDATE gitlab_review_outbox SET uncertain = 1 " + self.where, self.key)
                endpoint = "discussions" if "position" in payload else "notes"
                try:
                    with write_lease():
                        check_pause()
                        response = self.request("POST", f"{self.url}/{endpoint}", json=payload)
                except PublicationInterrupted:
                    with self.db:
                        self.db.execute("UPDATE gitlab_review_outbox SET uncertain = 0 " + self.where, self.key)
                    raise
                except httpx.HTTPStatusError as error:
                    if error.response.status_code in REJECTED:
                        with self.db:
                            self.db.execute("UPDATE gitlab_review_outbox SET uncertain = 0 " + self.where, self.key)
                    raise
                data = response.json()
                note = data["notes"][0] if endpoint == "discussions" else data
                if response.status_code != 201 or not self.matches(note, payload):
                    raise ValueError("GitLab did not confirm note creation")
            with self.db:
                self.db.execute(
                    "UPDATE gitlab_review_outbox SET cursor = ?, uncertain = 0 " + self.where,
                    (index + 1, *self.key),
                )
            uncertain = False
        self.complete()
