import os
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
        return [{"rid": r, "id": i} for r, i in self.pairs if r > params[0]][:limit]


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


if __name__ == "__main__":
    unittest.main()
