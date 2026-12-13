import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import d1_write_cost as wc  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import sync_d1  # noqa: E402

# The jobs DB's indexes on 2026-12-13 (sqlite_master), where the write costs were measured.
PROD_INDEXES = [
    "CREATE INDEX ix_status_deadline ON opportunities(status, deadline)",
    "CREATE INDEX ix_type_status ON opportunities(type, status)",
    "CREATE INDEX ix_country ON opportunities(country)",
    "CREATE INDEX ix_expected_opens ON opportunities(expected_opens)",
    "CREATE INDEX ix_first_seen ON opportunities(first_seen)",
    "CREATE INDEX ix_deadline_checked ON opportunities(deadline, last_checked DESC)",
    "CREATE INDEX ix_opens_coalesce ON opportunities(COALESCE(expected_opens, opens))",
    "CREATE INDEX ix_src_id ON opportunities(src, id)",
    "CREATE INDEX ix_country_deadline ON opportunities(country, deadline, last_checked DESC)",
]
COLS = ex.COLUMNS + sync_d1.SYNC_COLUMNS


def prod_rows():
    rows = [{"name": "sqlite_autoindex_opportunities_1", "sql": None}]
    return rows + [{"name": sql.split()[2], "sql": sql} for sql in PROD_INDEXES]


class MeasuredCostTest(unittest.TestCase):
    """The model reproduces what D1 reported for fake rows on the jobs DB (2026-12-13)."""

    def setUp(self):
        self.cost = wc.from_master(prod_rows(), COLS)

    def test_insert_counts_the_row_and_every_index(self):
        self.assertEqual(self.cost.insert(), 11)

    def test_update_counts_indexes_holding_a_set_column(self):
        self.assertEqual(self.cost.update(["proof_quote"]), 1)
        self.assertEqual(self.cost.update(["title", "proof_quote", "skills", "h"]), 1)
        self.assertEqual(self.cost.update(["last_checked"]), 3)
        self.assertEqual(self.cost.update(["deadline", "h"]), 4)
        self.assertEqual(self.cost.update(["src", "type", "status", "country", "first_seen", "h"]), 7)

    def test_full_row_update_is_an_upper_bound(self):
        # D1 reported 9 for SET every column; the model counts every non-key index (10).
        self.assertEqual(self.cost.update([c for c in COLS if c != "id"]), 10)

    def test_delete_counts_the_row_only(self):
        self.assertEqual(self.cost.delete(), 1)

    def test_dropping_the_unused_indexes(self):
        cost = wc.from_master(prod_rows(), COLS, skip=ex.UNUSED_INDEXES)
        self.assertEqual(cost.insert(), 6)  # row + key, deadline_checked, opens_coalesce, src_id, country_deadline
        self.assertEqual(cost.update(["last_checked"]), 3)
        self.assertEqual(cost.update(["status", "type", "first_seen"]), 1)


class FromMasterTest(unittest.TestCase):
    def test_expression_and_partial_indexes_name_their_columns(self):
        self.assertEqual(wc.index_columns("CREATE INDEX a ON opportunities(COALESCE(expected_opens, opens))", COLS),
                         {"expected_opens", "opens"})
        self.assertEqual(wc.index_columns("CREATE INDEX b ON opportunities(deadline) WHERE status = 'open'", COLS),
                         {"deadline", "status"})
        self.assertEqual(wc.index_columns("CREATE INDEX c ON opportunities (src, id)", COLS), {"src", "id"})

    def test_skip_and_extra(self):
        rows = [{"name": "sqlite_autoindex_opportunities_1", "sql": None},
                {"name": "ix_country", "sql": "CREATE INDEX ix_country ON opportunities(country)"}]
        cost = wc.from_master(rows, COLS, skip=["ix_country"], extra=[sync_d1.SRC_INDEX, sync_d1.SRC_INDEX])
        self.assertEqual(cost.indexes, (frozenset({"id"}), frozenset({"src", "id"})))
        self.assertEqual(cost.indexed_columns, {"id", "src"})

    def test_an_index_already_there_is_not_counted_twice(self):
        rows = [{"name": "ix_src_id", "sql": sync_d1.SRC_INDEX.rstrip(";")}]
        self.assertEqual(len(wc.from_master(rows, COLS, extra=[sync_d1.SRC_INDEX]).indexes), 1)

    def test_master_sql_reads_the_index_list(self):
        con = sqlite3.connect(":memory:")
        con.executescript(ex.SCHEMA)
        names = sorted(n for n, _ in con.execute(wc.MASTER_SQL, ["opportunities"]))
        self.assertEqual(names, ["ix_deadline_checked", "ix_opens_coalesce", "sqlite_autoindex_opportunities_1"])


class SchemaTest(unittest.TestCase):
    def test_export_schema_creates_no_unused_index(self):
        for name in ex.UNUSED_INDEXES:
            self.assertNotIn(name, ex.SCHEMA)
            self.assertIn("DROP INDEX IF EXISTS %s;" % name, ex.DROP_UNUSED_INDEXES)

    def test_offline_cost_is_the_export_schema_plus_src_index(self):
        cost = sync_d1.table_cost(None, "xlake-jobs")
        self.assertEqual(cost.insert(), 5)  # row + key, deadline_checked, opens_coalesce, src_id
        self.assertEqual(cost.update(["last_checked"]), 2)


if __name__ == "__main__":
    unittest.main()
