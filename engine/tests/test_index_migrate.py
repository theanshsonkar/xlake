"""The family read index of the jobs and internships DBs (export_d1.EXTRA_INDEXES): declared
once, built once on a live DB under its own ledger key (core.index_migrate,
sync_d1.migrate_indexes), refused when the day cannot hold it, never on other DBs."""
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import d1_write_cost, index_migrate as im, write_ledger as wl  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import sync_d1  # noqa: E402
from tests import test_sync_d1 as t1  # noqa: E402
from tests.test_write_ledger import SqliteLedger  # noqa: E402

NAME = ex.FAMILY_INDEX
SENIOR = ex.SENIOR_INDEX
JDB = "xlake-jobs"
quiet = lambda *_: None  # noqa: E731


class IndexClient(t1.FakeClient):
    """FakeClient whose CREATE INDEX reports one row written per table row (what D1 and Turso
    count for a build), and which serves the ledger DB from its own SQLite."""

    def __init__(self, ledger_db=None):
        super().__init__()
        self.ledger_db = ledger_db
        self.builds = []

    def query(self, title, sql, params=None):
        if title == wl.DB and self.ledger_db is not None:
            return self.ledger_db.query(sql, params or []), 0
        if sql.startswith("CREATE INDEX") and NAME in sql:
            c = self.con(title)
            existed = bool(c.execute("SELECT 1 FROM sqlite_master WHERE name = ?", [NAME]).fetchone())
            n = c.execute("SELECT count(*) FROM opportunities").fetchone()[0]
            super().query(title, sql, params)
            if not existed:
                self.builds.append(title)
                return [], n
            return [], 0
        return super().query(title, sql, params)

    def has_index(self, title):
        return bool(self.q(title, "SELECT 1 FROM sqlite_master WHERE name = ?", [NAME]))


def old_jobs_db(client, n):
    """A live jobs DB from before the index: base schema, ``n`` rows."""
    con = sqlite3.connect(":memory:")
    con.executescript(ex.SCHEMA)
    for i in range(n):
        con.execute("INSERT INTO opportunities (id, type, title, url, status, family, country) "
                    "VALUES (?, 'job', 't', 'u', 'open', 'software', 'IN')", ["j%d" % i])
    con.commit()
    client.dbs[JDB] = con
    return con


class DeclarationTest(unittest.TestCase):
    def test_index_is_exactly_the_owner_spec_and_only_jobs_and_internships(self):
        family = (NAME, "CREATE INDEX IF NOT EXISTS ix_family_country_deadline "
                        "ON opportunities(family, country, deadline, last_checked DESC);")
        self.assertEqual(ex.extra_indexes("internships"), (family,))
        # pinned text: the API repeats this WHERE to use the index; changing it needs a new index name
        self.assertEqual(ex.extra_indexes("jobs"), (family, (SENIOR, (
            "CREATE INDEX IF NOT EXISTS ix_senior_country_deadline ON opportunities(country, deadline, last_checked DESC) "
            "WHERE instr(level, '\"senior\"') > 0 OR instr(level, '\"lead_staff\"') > 0 "
            "OR instr(level, '\"manager\"') > 0 OR instr(level, '\"director_plus\"') > 0;"))))
        for db in ex.DB_NAMES:
            if db not in ("jobs", "internships"):
                self.assertEqual(ex.extra_indexes(db), (), db)
                self.assertNotIn(NAME, ex.schema_for(db))
        self.assertIn(NAME, ex.schema_for("jobs"))
        self.assertNotIn(NAME, ex.SCHEMA)

    def test_a_new_jobs_db_has_it_and_the_cost_model_sees_it(self):
        con = sqlite3.connect(":memory:")
        con.executescript(ex.schema_for("jobs"))
        rows = [{"name": n, "sql": q} for n, q in con.execute(d1_write_cost.MASTER_SQL, ["opportunities"])]
        with_ix = d1_write_cost.from_master(rows, ex.COLUMNS + sync_d1.SYNC_COLUMNS)
        base = sqlite3.connect(":memory:")
        base.executescript(ex.SCHEMA)
        rows0 = [{"name": n, "sql": q} for n, q in base.execute(d1_write_cost.MASTER_SQL, ["opportunities"])]
        without = d1_write_cost.from_master(rows0, ex.COLUMNS + sync_d1.SYNC_COLUMNS)
        self.assertEqual(with_ix.insert(), without.insert() + 2)
        # a freshness touch (last_checked) now also re-inserts both extra index entries
        self.assertEqual(with_ix.update(sync_d1.TOUCH_COLUMNS), without.update(sync_d1.TOUCH_COLUMNS) + 2)
        self.assertIn("family", with_ix.indexed_columns)


class SeniorIndexTest(unittest.TestCase):
    """The partial index holds senior-and-above rows only, and is charged only for them."""

    LEVELS = ([], ["intern"], ["entry", "early_career"], ["mid"], ["senior"], ["mid", "senior"],
              ["lead_staff"], ["manager"], ["director_plus"])

    def con(self):
        con = sqlite3.connect(":memory:")
        con.executescript(ex.schema_for("jobs"))
        for i, lv in enumerate(self.LEVELS):
            con.execute("INSERT INTO opportunities (id, type, title, url, status, level) VALUES (?, 'job', 't', 'u', 'open', ?)",
                        ["j%d" % i, ex._json(lv)])
        return con

    def test_the_python_test_is_the_sql_where(self):
        held = {i for (i,) in self.con().execute("SELECT id FROM opportunities WHERE " + ex.SENIOR_WHERE)}
        self.assertEqual(held, {"j%d" % i for i, lv in enumerate(self.LEVELS) if ex.holds_senior({"level": ex._json(lv)})})
        self.assertEqual(len(held), 5)

    def test_a_query_repeating_the_where_can_use_it(self):
        plan = self.con().execute("EXPLAIN QUERY PLAN SELECT id FROM opportunities INDEXED BY %s WHERE (%s) AND country = 'IN' "
                                  "ORDER BY deadline, last_checked DESC" % (SENIOR, ex.SENIOR_WHERE)).fetchall()
        self.assertIn(SENIOR + " (country=?)", plan[0][-1])

    def test_cost_counts_it_only_for_held_rows(self):
        con = self.con()
        rows = [{"name": n, "sql": q} for n, q in con.execute(d1_write_cost.MASTER_SQL, ["opportunities"])]
        cost = d1_write_cost.from_master(rows, ex.COLUMNS + sync_d1.SYNC_COLUMNS, holds=ex.PARTIAL_ROWS)
        senior, mid = {"level": ex._json(["senior"])}, {"level": ex._json(["mid"])}
        self.assertEqual(cost.insert(senior), cost.insert(mid) + 1)
        self.assertEqual(cost.update(sync_d1.TOUCH_COLUMNS, senior), cost.update(sync_d1.TOUCH_COLUMNS, mid) + 1)
        self.assertEqual(cost.update(["title"], senior), cost.update(["title"], mid))
        self.assertEqual(cost.insert(), cost.insert(senior))  # row unknown: upper bound
        self.assertEqual(sync_d1.op_cost("insert", {}, cost, row=mid) + 1, sync_d1.op_cost("insert", {}, cost, row=senior))
        self.assertIn("level", cost.indexed_columns)  # SET only when it changes
        self.assertIn("level", sync_d1.READ_COLS)

    def test_build_counts_held_rows_only(self):
        con = self.con()
        for name, sql in ex.extra_indexes("jobs"):
            n = con.execute(im.held_rows_sql(sql)).fetchone()[0]
            self.assertEqual(n, 5 if name == SENIOR else len(self.LEVELS), name)


class DecideTest(unittest.TestCase):
    """One test per state of core.index_migrate.decide."""

    def d(self, present=False, **kw):
        args = dict(table=True, home=True, frozen=False, dry=False)
        args.update(kw)
        return im.decide(present, **args)

    def test_no_table(self):
        self.assertEqual(self.d(table=False), im.NO_TABLE)

    def test_current(self):
        self.assertEqual(self.d(present=True), im.CURRENT)

    def test_guest(self):
        self.assertEqual(self.d(home=False), im.GUEST)

    def test_frozen(self):
        self.assertEqual(self.d(frozen=True), im.FROZEN)

    def test_dry_plans(self):
        self.assertEqual(self.d(dry=True), im.PLANNED)

    def test_live_builds(self):
        self.assertEqual(self.d(), im.BUILD)

    def test_cost_has_a_margin_over_the_row_count(self):
        self.assertGreater(im.build_cost(56_000), 56_000)
        self.assertLess(im.build_cost(56_000), 62_000)


class MigrateSyncTest(unittest.TestCase):
    N = 40

    def setUp(self):
        self.led = SqliteLedger()
        self.led.con.execute(wl.SCHEMA)
        self.c = IndexClient(self.led)
        old_jobs_db(self.c, self.N)

    def sync(self, shard="jobs-greenhouse", rows=None, dry=False, **kw):
        logs = []
        led = sync_d1.open_ledger(self.c, dry, log=quiet)
        st = sync_d1.sync(shard, self.c, dry_run=dry, rows=rows if rows is not None else [t1.job(1)],
                          now=t1.T0, log=logs.append, ledger=led, **kw)
        st.logs = logs
        return st

    def day(self):
        return self.led.day(wl.utc_day())

    def test_live_run_builds_once_and_charges_its_own_key(self):
        st = self.sync()
        self.assertTrue(self.c.has_index(JDB))
        self.assertIn("jobs.%s:built/%d" % (NAME, self.N + 1), st.line("jobs-greenhouse"))
        key = "ix:jobs:%s" % NAME
        self.assertGreaterEqual(self.day()[key], self.N + 1)  # one row per table row (+ the ledger's own write)
        # the leg's own budget pool is untouched by the build
        self.assertNotIn(key, [m.key for m in st.meters.values()])
        again = self.sync()
        self.assertEqual(self.c.builds, [JDB])  # built once
        self.assertIn("index_build=none", again.line("jobs-greenhouse"))

    def test_live_run_builds_the_senior_index_over_held_rows_only(self):
        self.c.con(JDB).execute("UPDATE opportunities SET level = '[\"senior\"]' WHERE id IN ('j1', 'j2', 'j3')")
        st = self.sync()
        self.assertIn("jobs.%s:built/3" % SENIOR, st.line("jobs-greenhouse"))
        self.assertIn("ix:jobs:%s" % SENIOR, self.day())
        self.assertIn("index_build=none", self.sync().line("jobs-greenhouse"))

    def test_new_internships_db_has_it_from_its_schema_and_programme_dbs_never(self):
        st = self.sync(rows=[t1.job(1, intern=True)])
        self.assertTrue(self.c.has_index("xlake-internships"))  # created with the index: nothing to build
        self.assertFalse(any("internships." in x for x in st.index_build))
        st2 = self.sync("fellowships", rows=[t1.prog("f1")])
        self.assertEqual(st2.index_build, [])
        self.assertFalse(self.c.has_index("xlake-fellowships"))

    def test_dry_run_plans_and_writes_nothing(self):
        self.c.chunks = []
        st = self.sync(dry=True)
        self.assertFalse(self.c.has_index(JDB))
        self.assertEqual(self.c.builds, [])
        self.assertIn("jobs.%s:planned/%d" % (NAME, self.N), st.line("jobs-greenhouse"))
        self.assertEqual(self.day(), {})

    def test_refused_when_the_day_cannot_hold_it(self):
        wl.add(self.led.query, wl.utc_day(), "d1:other:main", wl.ACCOUNT_DAILY_CAP - 10)
        st = self.sync()
        self.assertFalse(self.c.has_index(JDB))
        self.assertIn("jobs.%s:skipped_budget/%d" % (NAME, self.N + 1), st.line("jobs-greenhouse"))
        self.assertTrue(any("not built, retried next run" in str(x) for x in st.logs))
        self.assertEqual(self.day()["d1:other:main"], wl.ACCOUNT_DAILY_CAP - 10)  # nothing recorded for it

    def test_build_ceiling(self):
        from unittest import mock
        with mock.patch.object(im, "BUILD_MAX", 5):
            st = self.sync()
        self.assertFalse(self.c.has_index(JDB))
        self.assertIn(":skipped_budget/", st.line("jobs-greenhouse"))

    def test_frozen_db_is_not_built(self):
        st = self.sync(max_writes=0)
        self.assertFalse(self.c.has_index(JDB))
        self.assertIn(":skipped_frozen", st.line("jobs-greenhouse"))

    def test_store_failure_is_a_state_not_a_crash(self):
        orig = self.c.query

        def boom(title, sql, params=None):
            if sql.startswith("CREATE INDEX") and NAME in sql:
                raise sync_d1.D1Error("boom")
            return orig(title, sql, params)
        self.c.query = boom
        st = self.sync()
        self.assertIn(":failed/", st.line("jobs-greenhouse"))
        self.assertFalse(self.c.has_index(JDB))
        self.c.query = orig
        self.sync()
        self.assertTrue(self.c.has_index(JDB))  # the next run builds it

    def test_turso_key_and_cap(self):
        from core import backends
        self.c.backend = lambda title: backends.TURSO
        st = self.sync()
        key = "turso:ix:jobs:%s" % NAME
        self.assertIn(key, self.day())
        self.assertIn(":built/", st.line("jobs-greenhouse"))
        self.assertTrue(self.c.has_index(JDB))


if __name__ == "__main__":
    unittest.main()
