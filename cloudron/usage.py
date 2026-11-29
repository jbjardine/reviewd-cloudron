"""Record only verified token counts for each isolated Codex attempt."""

import re
import secrets
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

MAX_TOKENS = (1 << 63) - 1
PROJECT_KEY = re.compile(r"https://[a-z0-9][a-z0-9.-]+(?::[1-9][0-9]{0,4})?/[1-9][0-9]{0,18}\Z")
REVISION = re.compile(r"[0-9a-f]{40}:[0-9a-f]{40}:[0-9a-f]{40}:[1-9][0-9]{0,18}\Z")


def _connect(path):
    connection = sqlite3.connect(path, timeout=2)
    connection.row_factory = sqlite3.Row
    return connection


def _table_exists(connection, name):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def initialize(path):
    """Snapshot old review rows once; their original token use is unknowable."""
    with closing(_connect(path)) as connection, connection:
        indexes = connection.execute("""SELECT count(*) FROM sqlite_master WHERE type = 'index'
            AND name IN ('review_token_usage_date', 'review_token_usage_project_date')""").fetchone()[0]
        if indexes == 2 and _table_exists(connection, "review_token_usage"):
            return
        connection.execute("BEGIN IMMEDIATE")
        if _table_exists(connection, "review_token_usage"):
            _create_indexes(connection)
            return
        connection.execute("""CREATE TABLE review_token_usage (
            run_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
            project_key TEXT, iid INTEGER, revision TEXT, started_at TEXT,
            route TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER,
            observed INTEGER NOT NULL DEFAULT 0, complete INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (run_id, ordinal)
        )""")
        _create_indexes(connection)
        if _table_exists(connection, "reviews"):
            for row in connection.execute("SELECT id, repo_slug, pr_id, source_commit, created_at FROM reviews"):
                project = row["repo_slug"] if isinstance(row["repo_slug"], str) and PROJECT_KEY.fullmatch(row["repo_slug"]) else None
                iid = row["pr_id"] if type(row["pr_id"]) is int and row["pr_id"] > 0 else None
                revision = row["source_commit"] if isinstance(row["source_commit"], str) and REVISION.fullmatch(row["source_commit"]) else None
                try:
                    stamp = datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")
                except (TypeError, ValueError):
                    stamp = None
                connection.execute("""INSERT INTO review_token_usage
                    (run_id, ordinal, project_key, iid, revision, started_at, observed)
                    VALUES (?, 0, ?, ?, ?, ?, 1)""",
                                   (f"legacy:{row['id']}", project, iid, revision, stamp))


def _create_indexes(connection):
    connection.execute("CREATE INDEX IF NOT EXISTS review_token_usage_date ON review_token_usage(started_at)")
    connection.execute("""CREATE INDEX IF NOT EXISTS review_token_usage_project_date
        ON review_token_usage(project_key, started_at)""")


def _number(value):
    return value if type(value) is int and 0 <= value <= MAX_TOKENS else None


def parse_usage(event):
    """Return validated numeric counts, or unknown; never retain the event itself.

    `turn.completed` is the CLI's turn aggregate, so it supersedes any
    per-response events for the same process. A CLI all-zero event is ambiguous:
    Codex 0.172 emits that default when it has no usage report.
    """
    if not isinstance(event, dict):
        return None
    kind = event.get("type")
    if kind == "turn.completed":
        values = event.get("usage")
        if not isinstance(values, dict):
            return None
        cached = _number(values.get("cached_input_tokens"))
    elif kind == "response.completed":
        response = event.get("response")
        values = response.get("usage") if isinstance(response, dict) else None
        if not isinstance(values, dict):
            return None
        details = values.get("input_tokens_details")
        if details is not None and not isinstance(details, dict):
            return None
        cached = _number(details.get("cached_tokens")) if details is not None else None
        if isinstance(details, dict) and "cached_tokens" in details and cached is None:
            return None
    else:
        return None
    input_tokens, output_tokens = _number(values.get("input_tokens")), _number(values.get("output_tokens"))
    if input_tokens is None or output_tokens is None or (cached is not None and cached > input_tokens):
        return None
    if kind == "turn.completed" and (cached is None or (input_tokens == output_tokens == cached == 0)):
        return None
    if "total_tokens" in values:
        total = _number(values["total_tokens"])
        if total is None or total != input_tokens + output_tokens:
            return None
    return {"input": input_tokens, "output": output_tokens, "cached_input": cached}


class AttemptGroup:
    """Persist at most two attempts as they actually begin."""

    def __init__(self, path, project_key, iid, revision):
        if not isinstance(project_key, str) or not PROJECT_KEY.fullmatch(project_key):
            raise ValueError("A verified GitLab project key is required")
        if type(iid) is not int or iid <= 0 or not isinstance(revision, str) or not REVISION.fullmatch(revision):
            raise ValueError("A valid merge request and revision are required")
        self.path, self.project_key, self.iid, self.revision = path, project_key, iid, revision
        self.run_id = secrets.token_hex(16)
        initialize(path)

    @staticmethod
    def _validate_attempt(ordinal, route):
        if type(ordinal) is not int or ordinal not in (0, 1) or route not in ("chatgpt", "api"):
            raise ValueError("Invalid Codex attempt")

    def begin(self, ordinal, route):
        """Persist before the runner is allowed to launch this route."""
        self._validate_attempt(ordinal, route)
        with closing(_connect(self.path)) as connection, connection:
            if ordinal == 1:
                first = connection.execute("SELECT observed FROM review_token_usage WHERE run_id = ? AND ordinal = 0",
                                           (self.run_id,)).fetchone()
                if first is None or first["observed"] != 1:
                    raise ValueError("The first Codex attempt has not finished")
            connection.execute("""INSERT OR IGNORE INTO review_token_usage
                (run_id, ordinal, project_key, iid, revision, started_at, route)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)""",
                               (self.run_id, ordinal, self.project_key, self.iid, self.revision, route))
            row = connection.execute("SELECT route FROM review_token_usage WHERE run_id = ? AND ordinal = ?",
                                     (self.run_id, ordinal)).fetchone()
            if row is None or row["route"] != route:
                raise ValueError("Codex attempt identity changed")

    def complete(self, ordinal, route, event):
        """Finalize once, without persisting any source event or content."""
        self._validate_attempt(ordinal, route)
        values = parse_usage(event)
        with closing(_connect(self.path)) as connection, connection:
            row = connection.execute("SELECT route FROM review_token_usage WHERE run_id = ? AND ordinal = ?",
                                     (self.run_id, ordinal)).fetchone()
            if row is None or row["route"] != route:
                raise ValueError("Codex attempt has not started")
            connection.execute("""UPDATE review_token_usage SET route = ?, input_tokens = ?, output_tokens = ?,
                cached_input_tokens = ?, complete = ?, observed = 1
                WHERE run_id = ? AND ordinal = ? AND observed = 0""",
                               (route, values["input"] if values else None, values["output"] if values else None,
                                values["cached_input"] if values else None,
                                int(values is not None and values["cached_input"] is not None), self.run_id, ordinal))

    def observe(self, observation):
        if not isinstance(observation, dict):
            raise ValueError("Invalid Codex attempt event")
        ordinal, route = observation.get("attempt"), observation.get("route")
        phase = observation.get("phase")
        if phase == "begin" and set(observation) == {"phase", "attempt", "route"}:
            self.begin(ordinal, route)
        elif phase == "complete" and set(observation) == {"phase", "attempt", "route", "usage"}:
            self.complete(ordinal, route, observation["usage"])
        elif phase is None and set(observation) == {"attempt", "route", "usage"}:
            # Old socket envelopes report both phases only after the process exits.
            self.begin(ordinal, route)
            self.complete(ordinal, route, observation["usage"])
        else:
            raise ValueError("Invalid Codex attempt event")


def _empty():
    return {"input": 0, "output": 0, "cached_input": 0, "measured": 0, "unmeasured": 0}


def summarize(path, *, project=None, origin=None, today=None):
    """Aggregate today and seven UTC calendar days without guessing legacy data."""
    today = today or datetime.now(timezone.utc).date()
    start = (today - timedelta(days=6)).isoformat() + " 00:00:00"
    end = (today + timedelta(days=1)).isoformat() + " 00:00:00"
    result = {"today": _empty(), "seven_days": _empty()}
    with closing(_connect(path)) as connection:
        if _table_exists(connection, "review_token_usage"):
            fields = "project_key, started_at, input_tokens, output_tokens, cached_input_tokens, complete"
            table, stamp, key = "review_token_usage", "started_at", "project_key"
            unknown = "started_at IS NULL"
            valid_date = ""
        elif _table_exists(connection, "reviews"):
            fields = ("repo_slug AS project_key, created_at AS started_at, NULL AS input_tokens, "
                      "NULL AS output_tokens, NULL AS cached_input_tokens, 0 AS complete")
            table, stamp, key = "reviews", "created_at", "repo_slug"
            unknown = "datetime(created_at) IS NULL"
            valid_date = " AND datetime(created_at) IS NOT NULL"
        else:
            return result
        filters, identity = [], []
        if project is not None:
            filters.append(f"{key} = ?")
            identity.append(project)
        if origin is not None:
            # Every verified key is the exact normalized origin, '/' and an integer ID.
            filters.append(f"{key} >= ? AND {key} < ?")
            identity.extend((origin + "/", origin + "0"))
        restriction = "".join(" AND " + condition for condition in filters)
        rows = connection.execute(
            f"SELECT {fields} FROM {table} WHERE {stamp} >= ? AND {stamp} < ?{valid_date}{restriction} "
            f"UNION ALL SELECT {fields} FROM {table} WHERE {unknown}{restriction}",
            (start, end, *identity, *identity),
        )
        for row in rows:
            try:
                stamp = date.fromisoformat(row["started_at"][:10])
            except (ValueError, TypeError, IndexError):
                stamp = None
            inputs = _number(row["input_tokens"])
            outputs = _number(row["output_tokens"])
            cached = _number(row["cached_input_tokens"])
            valid = (inputs is not None and outputs is not None and
                     (row["cached_input_tokens"] is None or (cached is not None and cached <= inputs)))
            for period, start in (("today", today), ("seven_days", today - timedelta(days=6))):
                if stamp is not None and not start <= stamp <= today:
                    continue
                entry = result[period]
                if valid:
                    entry["input"] += inputs
                    entry["output"] += outputs
                    if cached is not None:
                        entry["cached_input"] += cached
                complete = valid and cached is not None and row["complete"] == 1
                entry["measured" if complete else "unmeasured"] += 1
    return result
