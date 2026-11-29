"""Durable operator requests and non-sensitive GitLab status in the app database."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone

from reviewd.cloudron_projects import gitlab_origin

MAX_REQUESTS = 10
STATE_DB = "/app/data/state/state.db"


@contextmanager
def database(path=None, *, write=False):
    with closing(sqlite3.connect(path or STATE_DB, timeout=2)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def initialize():
    with database() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS review_requests (
                id INTEGER PRIMARY KEY, repo TEXT NOT NULL, slug TEXT NOT NULL,
                iid INTEGER NOT NULL, note INTEGER, status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT,
                UNIQUE (repo, note)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS review_requests_active
                ON review_requests(repo, iid) WHERE status IN ('queued', 'running');
            CREATE TABLE IF NOT EXISTS gitlab_scan (
                slug TEXT PRIMARY KEY, success_at TEXT, error TEXT, poll_run TEXT, checked_at TEXT
            );
            CREATE TABLE IF NOT EXISTS gitlab_project_archives (
                project_key TEXT PRIMARY KEY, slug TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gitlab_project_labels (
                project_key TEXT PRIMARY KEY, display_name TEXT, default_branch TEXT
            );
            CREATE TABLE IF NOT EXISTS gitlab_tokens (
                fingerprint TEXT PRIMARY KEY, expires_at TEXT, error TEXT, checked_at TEXT
            );
        """)
        for table, columns in (("gitlab_scan", ("poll_run", "checked_at")), ("gitlab_tokens", ("checked_at",))):
            existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
            for column in columns:
                if column not in existing:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")


def record_title(db, key, iid, revision, title):
    """Keep the display title from the same verified MR revision, also on legacy databases."""
    db.execute("""CREATE TABLE IF NOT EXISTS operator_mr_titles (
        project_key TEXT NOT NULL, iid INTEGER NOT NULL, revision TEXT NOT NULL, title TEXT NOT NULL,
        PRIMARY KEY (project_key, iid, revision))""")
    if isinstance(title, str) and title.strip():
        db.execute("INSERT OR REPLACE INTO operator_mr_titles VALUES (?,?,?,?)", (key, iid, revision, title[:512]))


def archive(key, slug):
    with database(write=True) as db:
        db.execute("INSERT OR REPLACE INTO gitlab_project_archives VALUES (?, ?)", (key, slug))


def prepare_legacy_history():
    with database(write=True) as db:
        db.execute("""UPDATE review_requests SET status = 'gitlab-target', finished_at = CURRENT_TIMESTAMP
            WHERE status = 'queued' AND repo NOT LIKE 'https://%'""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(gitlab_review_outbox)")}
        if columns and "project_key" not in columns:
            db.execute("ALTER TABLE gitlab_review_outbox ADD COLUMN project_key TEXT")


def legacy_origins(db, origin):
    """Identify the former API base URLs for this origin, including explicit default ports."""
    bases = set()
    for row in db.execute("SELECT DISTINCT origin FROM gitlab_review_outbox WHERE repo NOT LIKE 'https://%'"):
        base = row["origin"]
        if not isinstance(base, str) or not base.rstrip("/").endswith("/api/v4"):
            continue
        try:
            if gitlab_origin(base.rstrip("/").removesuffix("/api/v4")) == origin:
                bases.add(base)
        except ValueError:
            continue
    return bases


def bind_verified_plan(db, plan_key, key):
    db.execute("""UPDATE gitlab_review_outbox SET project_key = ?
        WHERE origin = ? AND repo = ? AND iid = ? AND revision = ? AND project_key IS NULL""",
               (key, *plan_key))


def retry_candidate(db, repo, iid):
    """Return the latest retryable event, conservatively handling equal timestamps."""
    active = db.execute("""SELECT 1 FROM review_requests
        WHERE repo = ? AND iid = ? AND status IN ('queued', 'running') LIMIT 1""", (repo, iid)).fetchone()
    size = db.execute("SELECT count(*) FROM review_requests WHERE status IN ('queued', 'running')").fetchone()[0]
    if active or size >= MAX_REQUESTS:
        return None
    request = db.execute("""SELECT id, status, COALESCE(finished_at, created_at) AS stamp
        FROM review_requests WHERE repo = ? AND iid = ? AND status <> 'coalesced'
        ORDER BY stamp DESC, id DESC LIMIT 1""", (repo, iid)).fetchone()
    review = db.execute("""SELECT id, status, COALESCE(finished_at, created_at) AS stamp
        FROM reviews WHERE repo_slug = ? AND pr_id = ?
        ORDER BY stamp DESC, id DESC LIMIT 1""", (repo, iid)).fetchone()
    if (request and not request["stamp"]) or (review and not review["stamp"]):
        return None
    request_failures = {"interrupted", "unavailable", "revision", "gitlab-target", "gitlab-access",
                        "gitlab-rate", "gitlab-unavailable", "review-failed", "publication-uncertain"}
    review_failures = {"error", "interrupted"}
    if review and (not request or review["stamp"] >= request["stamp"]):
        conflict = db.execute("""SELECT 1 FROM reviews WHERE repo_slug = ? AND pr_id = ?
            AND COALESCE(finished_at, created_at) = ? AND status NOT IN ('error', 'interrupted') LIMIT 1""",
                              (repo, iid, review["stamp"])).fetchone()
        if conflict:
            return None
    if request and review and request["stamp"] == review["stamp"]:
        # The databases have second-level timestamps. Never let an old failure
        # override a successful or active event whose ordering is ambiguous.
        if request["status"] not in request_failures or review["status"] not in review_failures:
            return None
        return ("request", request["id"])
    if request and (not review or request["stamp"] > review["stamp"]):
        return ("request", request["id"]) if request["status"] in request_failures else None
    if review and review["status"] in review_failures:
        return ("review", review["id"])
    return None


def enqueue(repo, slug, iid, note=None, *, retry=None):
    with database(write=True) as db:
        if retry is not None and retry_candidate(db, repo, iid) != retry:
            return False
        if note is not None and db.execute(
            "SELECT 1 FROM review_requests WHERE repo = ? AND note = ?", (repo, note),
        ).fetchone():
            return False
        active = db.execute("SELECT repo, iid FROM review_requests WHERE status IN ('queued', 'running')").fetchall()
        duplicate = any(row["repo"] == repo and row["iid"] == iid for row in active)
        if not duplicate and len(active) >= MAX_REQUESTS:
            raise ValueError("Review queue is full")
        if not duplicate or note is not None:
            db.execute("INSERT INTO review_requests (repo, slug, iid, note, status) VALUES (?, ?, ?, ?, ?)",
                       (repo, slug, iid, note, "coalesced" if duplicate else "queued"))
        return not duplicate


def pending():
    with database() as db:
        return db.execute("SELECT 1 FROM review_requests WHERE status = 'queued' LIMIT 1").fetchone() is not None


def claim():
    if not pending():
        return None
    with database(write=True) as db:
        job = db.execute("SELECT * FROM review_requests WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
        if job:
            db.execute("UPDATE review_requests SET status = 'running' WHERE id = ?", (job["id"],))
        return job


def finish(job, status):
    with database() as db:
        db.execute("UPDATE review_requests SET status = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ?",
                   (status, job["id"]))


def interrupt(*, restore=False, unavailable=False):
    with database() as db:
        db.execute("""UPDATE review_requests SET status = ?, finished_at = CURRENT_TIMESTAMP
            WHERE status = 'running' OR (? AND status = 'queued')""",
                   ("unavailable" if unavailable else "interrupted", restore or unavailable))


def scan(slug, error=None, *, poll_run=None):
    with database() as db:
        db.execute("""INSERT INTO gitlab_scan (slug, success_at, error, poll_run, checked_at)
            VALUES (?, CASE WHEN ? IS NULL THEN CURRENT_TIMESTAMP END, ?, ?, ?)
            ON CONFLICT (slug) DO UPDATE SET
                success_at = COALESCE(excluded.success_at, gitlab_scan.success_at),
                error = excluded.error, poll_run = excluded.poll_run, checked_at = excluded.checked_at""",
                   (slug, error, error, poll_run, datetime.now(timezone.utc).isoformat(timespec="microseconds")))


def update_token(fingerprint, expiry, error):
    with database() as db:
        db.execute("INSERT OR REPLACE INTO gitlab_tokens (fingerprint, expires_at, error, checked_at) VALUES (?, ?, ?, ?)",
                   (fingerprint, expiry, error, datetime.now(timezone.utc).isoformat(timespec="microseconds")))
