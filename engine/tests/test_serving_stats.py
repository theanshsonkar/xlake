"""Live warehouse totals (core.serving_stats) and how sync_d1 writes them."""
import os
import sqlite3
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import serving_stats as ss, write_ledger as wl  # noqa: E402
from pipeline import export_d1 as ex, sync_d1  # noqa: E402
from tests import test_sync_d1 as t1  # noqa: E402

T0 = t1.T0  # 2026-11-12 08:00 UTC
quiet = lambda *_: None  # noqa: E731


def db():
    con = sqlite3.connect(":memory:")
    con.executescript(ex.SCHEMA)
    con.execute(ss.SCHEMA)
    return con


def q(con):
    def query(sql, params):
        cur = con.execute(sql, params)
        cols = [d[0] for d in cur.description or []]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    return query


def add(con, i, status="open", deadline=None, country=None, family=None):
    con.execute("INSERT INTO opportunities (id, type, title, url, status, deadline, country, family) "
                "VALUES (?, 'job', 't', 'u', ?, ?, ?, ?)", ["r%d" % i, status, deadline, country, family])


class CountTest(unittest.TestCase):
    def test_counts_follow_the_api_serving_rule(self):
        con = db()
        add(con, 1, "open", country="IN")
        add(con, 2, "open", "2026-11-12", country="US")  # deadline today: served
        add(con, 3, "open", "2026-11-11")  # past deadline: not served, whatever the status
        add(con, 4, "upcoming", "2026-11-01")  # past deadline upcoming: the API hides it too
        add(con, 5, "upcoming", "2027-01-01", country="IN")
        add(con, 6, "unverified")  # legacy status, not yet rewritten: counted as recheck_due
        add(con, 7, "closed")
        add(con, 8, "listed")
        add(con, 9, "recheck_due", "2027-02-01")
        self.assertEqual(ss.count(q(con), "fellowships", T0),
                         {"total": 6, "open": 2, "upcoming": 1, "unverified": 3, "listed": 1,
                          "recheck_due": 2, "india": 2, "us": 1})

    def test_role_dbs_count_only_served_families(self):
        con = db()
        add(con, 1, family="sde_backend")
        add(con, 2, family="other")
        add(con, 3, family=None)
        add(con, 4, family="sales")  # non-tech: withheld by the API
        self.assertEqual(ss.count(q(con), "jobs", T0)["total"], 3)
        self.assertEqual(ss.count(q(con), "internships", T0)["total"], 4)  # every field (2026-12-22)
        self.assertEqual(ss.count(q(con), "open_source", T0)["total"], 4)  # no family rule outside role DBs

    def test_empty_table_is_zeros(self):
        self.assertEqual(ss.count(q(db()), "jobs", T0), {f: 0 for f in ss.FIELDS})

    def test_served_families_mirror_roles(self):
        from core import roles
        self.assertEqual(set(ss.SERVED_FAMILIES), set(roles.TECH_FAMILIES) | {"other"})


class UpsertTest(unittest.TestCase):
    def row(self, con, cat="jobs"):
        return con.execute("SELECT total, open, as_of FROM serving_stats WHERE category = ?", [cat]).fetchone()

    def test_insert_then_update(self):
        con = db()
        c = {f: 1 for f in ss.FIELDS}
        con.execute(ss.upsert_sql("jobs", c, "2026-11-12T08:00:00Z"))
        self.assertEqual(self.row(con), (1, 1, "2026-11-12T08:00:00Z"))
        con.execute(ss.upsert_sql("jobs", dict(c, total=5), "2026-11-12T09:00:00Z"))
        self.assertEqual(self.row(con), (5, 1, "2026-11-12T09:00:00Z"))

    def test_an_older_count_never_overwrites_a_newer_one(self):
        con = db()
        con.execute(ss.upsert_sql("jobs", {f: 9 for f in ss.FIELDS}, "2026-11-12T09:00:00Z"))
        con.execute(ss.upsert_sql("jobs", {f: 1 for f in ss.FIELDS}, "2026-11-12T08:00:00Z"))
        self.assertEqual(self.row(con), (9, 9, "2026-11-12T09:00:00Z"))

    def test_quotes_are_escaped(self):
        con = db()
        con.execute(ss.upsert_sql("o'k", {}, "2026-11-12T08:00:00Z"))
        self.assertEqual(self.row(con, "o'k")[0], 0)

    def test_schema_is_idempotent_and_without_rowid(self):
        con = db()
        con.execute(ss.SCHEMA)
        self.assertIn("WITHOUT ROWID", ss.SCHEMA)

    def test_ledger_keys(self):
        self.assertEqual(ss.ledger_key("jobs"), "stats:jobs")
        self.assertEqual(wl.key_for(ss.ledger_key("jobs"), "turso"), "turso:stats:jobs")


class SyncWritesStatsTest(unittest.TestCase):
    def setUp(self):
        self.c = t1.FakeClient(ratio=t1.D1)

    def run_sync(self, rows, **kw):
        return sync_d1.sync(t1.JSHARD, self.c, rows=rows, now=T0, log=quiet, **kw)

    def stats(self, title):
        return self.c.q(title, "SELECT category, total, open, india, as_of FROM serving_stats")

    def test_live_sync_writes_one_row_per_db(self):
        rows = [t1.job(1), t1.job(2), t1.job(3, is_internship=True)]
        s = self.run_sync(rows)
        self.assertEqual(self.stats("xlake-jobs"), [("jobs", 2, 2, 2, "2026-11-12T08:00:00Z")])
        self.assertEqual(self.stats("xlake-internships"), [("internships", 1, 1, 1, "2026-11-12T08:00:00Z")])
        line = s.line(t1.JSHARD).split()
        self.assertIn("serving_stats=internships:ok/1,jobs:ok/2", line)
        self.assertIn("rows_read_stats=0", line)  # the fake bills no reads

    def test_a_later_sync_refreshes_the_row(self):
        self.run_sync([t1.job(1)])
        sync_d1.sync(t1.JSHARD, self.c, rows=[t1.job(1), t1.job(2)], now=T0 + timedelta(hours=1), log=quiet)
        self.assertEqual(self.stats("xlake-jobs")[0][1:2], (2,))

    def test_dry_run_writes_nothing(self):
        s = self.run_sync([t1.job(1)], dry_run=True)
        self.assertEqual(self.c.q("xlake-jobs", "SELECT name FROM sqlite_master WHERE name = 'serving_stats'"), [])
        self.assertIn("serving_stats=internships:dry,jobs:dry", s.line(t1.JSHARD).split())

    def test_a_failed_read_writes_nothing(self):
        s = self.run_sync([t1.job(1, is_live=False)])  # shard serves 0 rows
        self.assertEqual(self.c.q("xlake-jobs", "SELECT name FROM sqlite_master WHERE name = 'serving_stats'"), [])
        self.assertIn("serving_stats=none", s.line(t1.JSHARD).split())

    def test_a_sync_that_raises_writes_nothing(self):
        self.c.fail = "boom"
        with self.assertRaises(sync_d1.D1Error):
            self.run_sync([t1.job(1)])
        self.c.fail = None
        self.assertEqual(self.c.q("xlake-jobs", "SELECT name FROM sqlite_master WHERE name = 'serving_stats'"), [])

    def test_a_zero_budget_freezes_the_stats_too(self):
        s = self.run_sync([t1.job(1)], max_writes=0, max_internship_writes=0)
        self.assertEqual(self.c.chunks, [])
        self.assertIn("serving_stats=internships:skipped_budget,jobs:skipped_budget", s.line(t1.JSHARD).split())

    def test_a_failing_stats_write_never_fails_the_leg(self):
        orig = self.c.query

        def query(title, sql, params=None):
            if "serving_stats" in sql:
                raise sync_d1.D1Error("stats down")
            return orig(title, sql, params)
        self.c.query = query
        logs = []
        s = sync_d1.sync(t1.JSHARD, self.c, rows=[t1.job(1)], now=T0, log=logs.append)
        self.assertEqual(self.c.q("xlake-jobs", "SELECT COUNT(*) FROM opportunities"), [(1,)])
        self.assertIn("serving_stats=internships:failed,jobs:failed", s.line(t1.JSHARD).split())
        self.assertTrue(any("serving stats jobs failed" in x for x in logs))

    def test_stats_writes_go_to_their_own_ledger_key(self):
        self.c = t1.FakeClient()  # reports SQLite's change count: the UPSERT writes 1 row
        lg = sync_d1.open_ledger(self.c, False, wl.ACCOUNT_DAILY_CAP, log=quiet)
        lg.day = wl.utc_day(T0)
        self.run_sync([t1.job(1)], ledger=lg)
        day = dict(self.c.q(wl.DB, "SELECT key, written FROM write_ledger WHERE day = ?", [lg.day]))
        self.assertEqual(day["stats:jobs"], ss.WRITE_COST + wl.SELF_COST)
        self.assertEqual(day["stats:internships"], ss.WRITE_COST + wl.SELF_COST)


if __name__ == "__main__":
    unittest.main()
