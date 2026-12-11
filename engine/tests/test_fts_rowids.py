import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import fts_rowids  # noqa: E402


class PagedFts:
    """An FTS table as (rowid, id) pairs; answers the keyset query like SQLite."""

    def __init__(self, pairs):
        self.pairs = sorted(pairs)
        self.calls = []

    def __call__(self, sql, params):
        self.calls.append((sql, params))
        limit = int(sql.rsplit("LIMIT", 1)[1])
        return [{"rid": r, "fid": i} for r, i in self.pairs if r > params[0]][:limit]


class ReadMapTest(unittest.TestCase):
    def test_keyset_pages_until_a_short_page(self):
        q = PagedFts([(1, "a"), (2, "b"), (5, "a"), (7, "c"), (9, "d")])
        got = fts_rowids.read_map(q, "opportunities_fts", page=2)
        self.assertEqual(got, {"a": [1, 5], "b": [2], "c": [7], "d": [9]})
        self.assertEqual([p[0] for _, p in q.calls], [fts_rowids._MIN_ROWID, 2, 7])
        self.assertTrue(all("_content WHERE id > ? ORDER BY id LIMIT 2" in s for s, _ in q.calls))

    def test_exact_multiple_of_page_ends_on_an_empty_page(self):
        q = PagedFts([(1, "a"), (2, "b"), (3, "c"), (4, "d")])
        self.assertEqual(len(fts_rowids.read_map(q, "t", page=2)), 4)
        self.assertEqual([p[0] for _, p in q.calls], [fts_rowids._MIN_ROWID, 2, 4])

    def test_empty_table_is_one_query(self):
        q = PagedFts([])
        self.assertEqual(fts_rowids.read_map(q, "t"), {})
        self.assertEqual(len(q.calls), 1)


class DeleteSqlTest(unittest.TestCase):
    def test_deletes_every_rowid_of_the_id(self):
        self.assertEqual(fts_rowids.delete_sql("pages_fts", "'p:1'", [9, 3, 9]),
                         ["DELETE FROM pages_fts WHERE rowid = 3 AND id = 'p:1';",
                      "DELETE FROM pages_fts WHERE rowid = 9 AND id = 'p:1';"])

    def test_no_fts_row_no_statement(self):
        self.assertEqual(fts_rowids.delete_sql("pages_fts", "'p:1'", []), [])


class RealFts5Test(unittest.TestCase):
    """The keyset query against a real SQLite FTS5 table: rowid order, not id order."""

    def test_pages_in_rowid_order_and_reads_every_row_once(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute("CREATE VIRTUAL TABLE t USING fts5(id UNINDEXED, title)")
        # Text ids in the reverse of rowid order, plus a duplicate id, so a sort by id
        # (the alias trap) would page wrongly.
        for i, title in [("z", "a"), ("y", "b"), ("x", "c"), ("z", "d"), ("w", "e")]:
            con.execute("INSERT INTO t (id, title) VALUES (?, ?)", (i, title))
        calls = []

        def query(sql, params):
            calls.append(params[0])
            return [dict(r) for r in con.execute(sql, params)]
        got = fts_rowids.read_map(query, "t", page=2)
        self.assertEqual(got, {"z": [1, 4], "y": [2], "x": [3], "w": [5]})
        self.assertEqual(calls, [fts_rowids._MIN_ROWID, 2, 4])


if __name__ == "__main__":
    unittest.main()
