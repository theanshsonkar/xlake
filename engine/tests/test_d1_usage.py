import os
import unittest
from unittest import mock

from pipeline import d1_usage


DATA = {"data": {"viewer": {"accounts": [{
    "perDb": [
        {"sum": {"readQueries": 10, "writeQueries": 2, "rowsRead": 4_000_000, "rowsWritten": 50},
         "dimensions": {"date": "2026-12-06", "databaseId": "id-jobs"}},
        {"sum": {"readQueries": 5, "writeQueries": 0, "rowsRead": 1_000_000, "rowsWritten": 0},
         "dimensions": {"date": "2026-12-06", "databaseId": "id-x"}}],
    "topQueries": [
        {"count": 100, "sum": {"rowsRead": 3_500_000, "rowsWritten": 0},
         "dimensions": {"query": "SELECT  *\n FROM opportunities | x", "databaseId": "id-jobs"}}]}]}}}


class Names:
    def db_id(self, title):
        if title == "xlake-jobs":
            return "id-jobs"
        raise RuntimeError("not found")


class D1UsageTest(unittest.TestCase):
    def test_render_totals_per_db_and_top_queries(self):
        text = d1_usage.render(DATA["data"]["viewer"]["accounts"][0], {"id-jobs": "xlake-jobs"})
        self.assertIn("2026-12-06: 5,000,000 rows read (100% of the free limit)", text)
        self.assertIn("| 2026-12-06 | xlake-jobs | 4,000,000 | 50 | 12 |", text)
        self.assertIn("| 2026-12-06 | id-x | 1,000,000 |", text)  # unknown id still shown
        self.assertIn("| xlake-jobs | 100 | 3,500,000 | 35,000 | `SELECT * FROM opportunities \\| x` |", text)

    def test_main_ok_and_graphql_error_is_failure(self):
        env = {"CLOUDFLARE_API_TOKEN": "t" * 40, "CLOUDFLARE_ACCOUNT_ID": "acct", "GITHUB_STEP_SUMMARY": ""}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(d1_usage.main([], post=lambda t, b: DATA, client=Names()), 0)
            self.assertEqual(d1_usage.main([], post=lambda t, b: {"errors": [{"message": "no access"}]},
                                           client=Names()), 1)

    def test_missing_token_is_failure(self):
        with mock.patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": "", "CLOUDFLARE_ACCOUNT_ID": ""}):
            self.assertEqual(d1_usage.main([]), 1)


if __name__ == "__main__":
    unittest.main()
