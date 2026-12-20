"""The open-walk indexes of the scholarships DB (export_d1.OPEN_INDEXES): partial copies of the
API's three walk indexes that hold only rows open to everyone (``scope IS NULL``). Declared
once, only for scholarships, built once on a live DB under their own ledger keys over the open
rows only, and costed per row (an institution-only row writes no entry in them)."""
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import d1_write_cost as wc, index_migrate as im, write_ledger as wl  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import sync_d1  # noqa: E402
from tests import test_sync_d1 as t1  # noqa: E402
from tests.test_write_ledger import SqliteLedger  # noqa: E402

SDB = "xlake-scholarships"
COLS = ex.COLUMNS + sync_d1.SYNC_COLUMNS
NAMES = ("ix_open_country_deadline", "ix_open_deadline_checked", "ix_open_opens_coalesce")
quiet = lambda *_: None  # noqa: E731


def master(con):
    return [{"name": n, "sql": q} for n, q in con.execute(wc.MASTER_SQL, ["opportunities"])]


def old_scholarships_db(n_open, n_inst):
    """A live scholarships DB from before the open-walk indexes: base schema plus the API's
    ix_country_deadline, ``n_open`` open rows and ``n_inst`` institution-only rows."""
    con = sqlite3.connect(":memory:")
    con.executescript(ex.SCHEMA)
    con.execute("CREATE INDEX ix_country_deadline ON opportunities(country, deadline, last_checked DESC)")
    for i in range(n_open + n_inst):
        con.execute("INSERT INTO opportunities (id, type, title, url, status, country, deadline, scope) "
                    "VALUES (?, 'scholarship', 't', 'u', 'open', 'US', ?, ?)",
                    ["s%d" % i, "2027-01-%02d" % (1 + i % 28), None if i < n_open else "institution_students"])
    con.commit()
    return con


class BuildClient(t1.FakeClient):
    """FakeClient whose CREATE INDEX of a missing index reports the rows it indexes as written
    (one per row its WHERE clause holds), and which serves the ledger DB from its own SQLite."""

    def __init__(self, ledger_db):
        super().__init__()
        self.ledger_db = ledger_db
        self.written = {}

    def query(self, title, sql, params=None):
        if title == wl.DB:
            return self.ledger_db.query(sql, params or []), 0
        if sql.startswith("CREATE INDEX"):
            c = self.con(title)
            name = sql.split()[5]
            existed = bool(c.execute("SELECT 1 FROM sqlite_master WHERE name = ?", [name]).fetchone())
            n = c.execute(im.count_sql(sql)).fetchone()[0]
            super().query(title, sql, params)
            if not existed:
                self.written[name] = n
                return [], n
            return [], 0
        return super().query(title, sql, params)


class DeclarationTest(unittest.TestCase):
    def test_definitions_mirror_the_walk_indexes_with_scope_null(self):
        self.assertEqual(dict(ex.extra_indexes("scholarships")), {
            "ix_open_country_deadline": "CREATE INDEX IF NOT EXISTS ix_open_country_deadline "
                                        "ON opportunities(country, deadline, last_checked DESC) WHERE scope IS NULL;",
            "ix_open_deadline_checked": "CREATE INDEX IF NOT EXISTS ix_open_deadline_checked "
                                        "ON opportunities(deadline, last_checked DESC) WHERE scope IS NULL;",
            "ix_open_opens_coalesce": "CREATE INDEX IF NOT EXISTS ix_open_opens_coalesce "
                                      "ON opportunities(COALESCE(expected_opens, opens)) WHERE scope IS NULL;",
        })
        # the full indexes they mirror (ix_country_deadline is the API's, mcp/schema)
        self.assertIn("ix_deadline_checked ON opportunities(deadline, last_checked DESC);", ex.TABLE_SCHEMA)
        self.assertIn("ix_opens_coalesce ON opportunities(COALESCE(expected_opens, opens));", ex.TABLE_SCHEMA)

    def test_only_the_scholarships_db(self):
        for db in ex.DB_NAMES:
            names = [n for n, _ in ex.extra_indexes(db)]
            for n in NAMES:
                self.assertEqual(n in names, db == "scholarships", (db, n))
                self.assertEqual(n in ex.schema_for(db), db == "scholarships", (db, n))
        for n in NAMES:
            self.assertNotIn(n, ex.SCHEMA)

    def test_a_new_scholarships_db_gets_them_and_they_hold_open_rows_only(self):
        con = sqlite3.connect(":memory:")
        con.executescript(ex.schema_for("scholarships"))
        con.execute("INSERT INTO opportunities (id, type, title, url, status, deadline, scope) "
                    "VALUES ('a', 'scholarship', 't', 'u', 'open', '2027-01-01', NULL), "
                    "('b', 'scholarship', 't', 'u', 'open', '2027-01-01', 'institution_students')")
        plan = " ".join(r[3] for r in con.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM opportunities WHERE deadline >= '2026' AND scope IS NULL "
            "ORDER BY deadline, last_checked DESC"))
        self.assertIn("ix_open_deadline_checked", plan)
        self.assertEqual(con.execute("SELECT id FROM opportunities INDEXED BY ix_open_deadline_checked "
                                     "WHERE deadline >= '2026' AND scope IS NULL").fetchall(), [("a",)])


class CountSqlTest(unittest.TestCase):
    def test_partial_counts_its_rows_full_counts_every_row(self):
        self.assertEqual(im.partial_where(ex.OPEN_INDEXES[2][1]), "scope IS NULL")
        self.assertEqual(im.count_sql(ex.OPEN_INDEXES[0][1]), "SELECT count(*) AS n FROM opportunities WHERE scope IS NULL")
        self.assertIsNone(im.partial_where(ex._FAMILY_INDEX_SQL))
        self.assertEqual(im.count_sql(ex._FAMILY_INDEX_SQL), "SELECT count(*) AS n FROM opportunities")


class CostModelTest(unittest.TestCase):
    """An open row writes one entry in each open-walk index; an institution-only row none."""

    def setUp(self):
        con = sqlite3.connect(":memory:")
        con.executescript(ex.SCHEMA)
        self.base = wc.from_master(master(con), COLS)
        con.executescript(ex.schema_for("scholarships"))
        self.cost = wc.from_master(master(con), COLS)
        self.open, self.inst = {"scope": None}, {"scope": "institution_students"}

    def test_partial_where_column_is_read(self):
        self.assertEqual(wc.null_only_column(ex.OPEN_INDEXES[0][1]), "scope")
        self.assertIsNone(wc.null_only_column("CREATE INDEX b ON opportunities(deadline) WHERE status = 'open'"))
        self.assertIsNone(wc.null_only_column(ex._FAMILY_INDEX_SQL))
        self.assertEqual(sorted(c for c in self.cost.null_only if c), ["scope"] * 3)

    def test_insert(self):
        self.assertEqual(self.cost.insert(self.open), self.base.insert() + 3)
        self.assertEqual(self.cost.insert(self.inst), self.base.insert())
        self.assertEqual(self.cost.insert(), self.base.insert() + 3)  # row unknown: upper bound

    def test_update_and_touch(self):
        touch = sync_d1.TOUCH_COLUMNS
        self.assertEqual(self.cost.update(touch, self.open), self.base.update(touch) + 2)  # 2 of 3 hold last_checked
        self.assertEqual(self.cost.update(touch, self.inst), self.base.update(touch))
        self.assertEqual(self.cost.update(["opens"], self.open), self.base.update(["opens"]) + 1)
        self.assertEqual(self.cost.update(["title"], self.open), 1)
        self.assertEqual(self.cost.update(["scope"], self.open), 4)  # SETting the WHERE column re-inserts all three

    def test_op_cost_uses_the_record(self):
        self.assertEqual(sync_d1.op_cost("insert", {}, self.cost, row=self.inst),
                         sync_d1.op_cost("insert", {}, self.cost, row=self.open) - 3)
        self.assertEqual(sync_d1.op_cost("touch", {}, self.cost, row=self.inst), self.base.update(sync_d1.TOUCH_COLUMNS))

    def test_scope_is_indexed_and_read_so_an_unchanged_scope_is_not_set(self):
        self.assertIn("scope", self.cost.indexed_columns)
        self.assertIn("scope", sync_d1.OPTIONAL_READ_COLS)
        item = {c: None for c in ex.COLUMNS}
        item.update(id="x", title="t", last_checked="2026-12-20T00:00:00+00:00")
        old = dict(item)
        cols = sync_d1.set_columns("scholarships", "scholarships", item, old, self.cost)
        self.assertNotIn("scope", cols)
        cols = sync_d1.set_columns("scholarships", "scholarships", dict(item, scope="institution_students"), old, self.cost)
        self.assertIn("scope", cols)


class MigrateTest(unittest.TestCase):
    """migrate_indexes builds each open-walk index once, over and charged for the open rows only."""
    N_OPEN, N_INST = 12, 30

    def setUp(self):
        self.led = SqliteLedger()
        self.led.con.execute(wl.SCHEMA)
        self.c = BuildClient(self.led)
        self.c.dbs[SDB] = old_scholarships_db(self.N_OPEN, self.N_INST)

    def run_once(self, dry=False, home=True):
        st = sync_d1.Stats()
        led = sync_d1.open_ledger(self.c, dry, log=quiet)
        states = sync_d1.migrate_indexes(self.c, st, "scholarships", SDB, home=home, frozen=False, dry_run=dry,
                                         ledger=led, log=quiet)
        return st, states

    def test_build_counts_open_rows_and_charges_own_keys(self):
        st, states = self.run_once()
        self.assertEqual(states, [im.BUILT] * 3)
        self.assertEqual(self.c.written, {n: self.N_OPEN for n in NAMES})
        for n in NAMES:
            self.assertIn("scholarships.%s:built/%d" % (n, self.N_OPEN), st.index_build)
            self.assertIn("ix:scholarships:%s" % n, self.led.day(wl.utc_day()))
        _, again = self.run_once()
        self.assertEqual(again, [im.CURRENT] * 3)

    def test_dry_run_plans_over_open_rows(self):
        st, states = self.run_once(dry=True)
        self.assertEqual(states, [im.PLANNED] * 3)
        self.assertEqual(self.c.written, {})
        self.assertIn("scholarships.ix_open_deadline_checked:planned/%d" % self.N_OPEN, st.index_build)

    def test_guest_shard_never_builds(self):
        _, states = self.run_once(home=False)
        self.assertEqual(states, [im.GUEST] * 3)


if __name__ == "__main__":
    unittest.main()
