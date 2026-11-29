"""Synthetic token accounting; no credentials, network or model calls."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path

try:
    from reviewd import cloudron_usage as usage
except ModuleNotFoundError as error:
    if error.name != "reviewd":
        raise
    from cloudron import usage

A = "https://a.gitlab.example.invalid/42"
B = "https://b.gitlab.example.invalid/42"
REVISION = f"{'a' * 40}:{'b' * 40}:{'c' * 40}:123"
TODAY = date(2026, 11, 28)


def cli(input_tokens=100, output_tokens=20, cached=40):
    return {"type": "turn.completed", "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                                                  "cached_input_tokens": cached}}


def responses(input_tokens=10, output_tokens=4, cached=3):
    return {"type": "response.completed", "response": {"usage": {"input_tokens": input_tokens,
            "output_tokens": output_tokens, "total_tokens": input_tokens + output_tokens,
            "input_tokens_details": {"cached_tokens": cached}}}}


class Parsing(unittest.TestCase):
    def test_codex_jsonl_and_responses_source_counts(self):
        self.assertEqual(usage.parse_usage(cli()), {"input": 100, "output": 20, "cached_input": 40})
        self.assertEqual(usage.parse_usage(responses()), {"input": 10, "output": 4, "cached_input": 3})
        self.assertEqual(usage.parse_usage(responses(0, 0, 0)), {"input": 0, "output": 0, "cached_input": 0})
        partial = responses()
        del partial["response"]["usage"]["input_tokens_details"]
        self.assertEqual(usage.parse_usage(partial), {"input": 10, "output": 4, "cached_input": None})

    def test_missing_default_and_invalid_counts_are_not_measurements(self):
        invalid = [None, {}, cli(0, 0, 0), cli(-1, 1, 0), cli(True, 1, 0), cli(1, 1, 2),
                   cli(1, 1, False), cli(1, usage.MAX_TOKENS + 1, 0),
                   {"type": "item.completed", "usage": cli()["usage"]},
                   {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
                   {"type": "response.completed", "response": {"usage": {"input_tokens": 2, "output_tokens": 1,
                                                                            "total_tokens": 4}}}]
        malformed = responses()
        malformed["response"]["usage"]["input_tokens_details"]["cached_tokens"] = "0"
        invalid.append(malformed)
        for event in invalid:
            with self.subTest(event=event):
                self.assertIsNone(usage.parse_usage(event))


class Accounting(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "state.db")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("""CREATE TABLE reviews (id INTEGER PRIMARY KEY, repo_slug TEXT, pr_id INTEGER,
                source_commit TEXT, status TEXT, created_at TEXT)""")

    def legacy(self, project, iid, stamp):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO reviews(repo_slug,pr_id,source_commit,status,created_at) VALUES (?,?,?,?,?)",
                               (project, iid, REVISION, "success", stamp))

    def on(self, attempt, day):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE review_token_usage SET started_at = ? WHERE run_id = ?", (day, attempt.run_id))

    def test_legacy_migration_retry_fallback_and_project_isolation(self):
        self.legacy(A, 1, "2026-11-28 08:00:00")
        self.legacy("legacy/repo", 2, "2026-11-28 08:00:00")
        # Before the first upgrade, the read-only path still exposes unknown history.
        prior = usage.summarize(self.db, today=TODAY)
        self.assertEqual(prior["today"]["unmeasured"], 2)
        usage.initialize(self.db)
        usage.initialize(self.db)
        first = usage.AttemptGroup(self.db, A, 1, REVISION)
        first.observe({"attempt": 0, "route": "chatgpt", "usage": cli(100, 20, 40)})
        first.observe({"attempt": 1, "route": "api", "usage": responses(10, 4, 3)})
        # Duplicated delivery must not change the first observation.
        first.observe({"attempt": 1, "route": "api", "usage": responses(900, 900, 0)})
        self.on(first, "2026-11-28 11:00:00")
        other = usage.AttemptGroup(self.db, B, 1, REVISION)
        other.observe({"attempt": 0, "route": "chatgpt", "usage": cli(50, 5, 5)})
        self.on(other, "2026-11-27 11:00:00")
        old = usage.AttemptGroup(self.db, A, 3, REVISION)
        old.observe({"attempt": 0, "route": "chatgpt", "usage": cli(500, 50, 0)})
        self.on(old, "2026-11-21 11:00:00")
        a = usage.summarize(self.db, project=A, today=TODAY)
        self.assertEqual(a["today"], {"input": 110, "output": 24, "cached_input": 43,
                                       "measured": 2, "unmeasured": 1})
        self.assertEqual(a["seven_days"], a["today"])
        combined = usage.summarize(self.db, today=TODAY)
        self.assertEqual(combined["today"]["unmeasured"], 2)
        self.assertEqual(combined["seven_days"]["input"], 160)
        by_origin = usage.summarize(self.db, origin="https://b.gitlab.example.invalid", today=TODAY)
        self.assertEqual(by_origin["seven_days"], {"input": 50, "output": 5, "cached_input": 5,
                                                   "measured": 1, "unmeasured": 0})
        with closing(sqlite3.connect(self.db)) as connection, connection:
            rows = connection.execute("SELECT run_id, ordinal FROM review_token_usage").fetchall()
            self.assertEqual(len(rows), len(set(rows)))
            self.assertEqual(len(rows), 6)  # two legacy rows plus four distinct model attempts

    def test_unknown_partial_and_interruption_remain_visible(self):
        unknown = usage.AttemptGroup(self.db, A, 1, REVISION)
        unknown.begin(0, "chatgpt")
        self.on(unknown, "2026-11-28 12:00:00")
        partial = usage.AttemptGroup(self.db, A, 2, REVISION)
        event = responses()
        del event["response"]["usage"]["input_tokens_details"]
        event["response"]["sensitive"] = "not persisted"
        event["prompt"] = "synthetic secret must not be stored"
        partial.observe({"attempt": 0, "route": "api", "usage": event})
        self.on(partial, "2026-11-28 13:00:00")
        empty_cli = usage.AttemptGroup(self.db, A, 3, REVISION)
        empty_cli.observe({"attempt": 0, "route": "chatgpt", "usage": cli(0, 0, 0)})
        self.on(empty_cli, "2026-11-28 14:00:00")
        result = usage.summarize(self.db, project=A, today=TODAY)["today"]
        self.assertEqual(result, {"input": 10, "output": 4, "cached_input": 0,
                                  "measured": 0, "unmeasured": 3})
        self.assertNotIn(b"synthetic secret", Path(self.db).read_bytes())
        self.assertNotIn(b"not persisted", Path(self.db).read_bytes())

    def test_ordinal_and_identity_validation(self):
        attempt = usage.AttemptGroup(self.db, A, 1, REVISION)
        for observation in ({"attempt": 2, "route": "api", "usage": cli()},
                            {"attempt": True, "route": "api", "usage": cli()},
                            {"attempt": 0, "route": "secret text", "usage": cli()}):
            with self.assertRaises(ValueError):
                attempt.observe(observation)
        with closing(sqlite3.connect(self.db)) as connection, connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM review_token_usage").fetchone()[0], 0)
        for project, iid, revision in (("legacy/slug", 1, REVISION), (A, 0, REVISION), (A, 1, "raw text")):
            with self.subTest(project=project, iid=iid), self.assertRaises(ValueError):
                usage.AttemptGroup(self.db, project, iid, revision)

    def test_no_begin_creates_no_attempt_and_crash_after_begin_is_unknown(self):
        attempt = usage.AttemptGroup(self.db, A, 1, REVISION)
        empty = {"input": 0, "output": 0, "cached_input": 0, "measured": 0, "unmeasured": 0}
        self.assertEqual(usage.summarize(self.db, project=A, today=TODAY)["today"], empty)
        with closing(sqlite3.connect(self.db)) as connection, connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM review_token_usage").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            attempt.begin(1, "api")
        attempt.begin(0, "chatgpt")
        self.on(attempt, "2026-11-28 12:00:00")
        self.assertEqual(usage.summarize(self.db, project=A, today=TODAY)["today"],
                         {**empty, "unmeasured": 1})
        with self.assertRaises(ValueError):
            attempt.begin(1, "api")

    def test_interruption_after_fallback_begin_keeps_both_attempts(self):
        attempt = usage.AttemptGroup(self.db, A, 1, REVISION)
        first = {"phase": "begin", "attempt": 0, "route": "chatgpt"}
        complete = {"phase": "complete", "attempt": 0, "route": "chatgpt", "usage": cli()}
        fallback = {"phase": "begin", "attempt": 1, "route": "api"}
        for observation in (first, first, complete, complete, fallback, fallback):
            attempt.observe(observation)
        self.on(attempt, "2026-11-28 12:00:00")
        # Simulate process loss after the second begin: no second completion arrives.
        self.assertEqual(usage.summarize(self.db, project=A, today=TODAY)["today"],
                         {"input": 100, "output": 20, "cached_input": 40, "measured": 1, "unmeasured": 1})
        with closing(sqlite3.connect(self.db)) as connection, connection:
            self.assertEqual(connection.execute("SELECT ordinal, route, observed FROM review_token_usage ORDER BY ordinal").fetchall(),
                             [(0, "chatgpt", 1), (1, "api", 0)])
        with self.assertRaises(ValueError):
            attempt.begin(1, "chatgpt")

    def test_seven_day_range_uses_date_indexes(self):
        usage.initialize(self.db)
        with closing(sqlite3.connect(self.db)) as connection, connection:
            general = connection.execute("EXPLAIN QUERY PLAN SELECT * FROM review_token_usage "
                                         "WHERE started_at >= ? AND started_at < ?",
                                         ("2026-11-22", "2026-11-29")).fetchall()
            project = connection.execute("EXPLAIN QUERY PLAN SELECT * FROM review_token_usage "
                                         "WHERE project_key = ? AND started_at >= ? AND started_at < ?",
                                         (A, "2026-11-22", "2026-11-29")).fetchall()
        self.assertTrue(any("review_token_usage_date" in row[3] for row in general), general)
        self.assertTrue(any("review_token_usage_project_date" in row[3] for row in project), project)


if __name__ == "__main__":
    unittest.main()
