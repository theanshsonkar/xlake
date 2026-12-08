import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import check_verifications as cv  # noqa: E402

URL = "https://www.example-inst.res.in/summer"
ITEMS = [{"name": "Example Summer Training", "domain": "example-inst.res.in", "aliases": [], "category": "research",
          "region": "india", "shared_domain": False, "portal_domains": [], "extra_domains": []}]


def rec(**kw):
    r = {"programme_id": "research-example", "programme_name": "Example Summer Training", "recheck_after": "2027-01-07",
         "official_url": URL, "programme_status": "needs_confirmation",
         "official_evidence": {"status": {"quote": "Summer Training Programme", "url": URL}}}
    r.update(kw)
    return r


def fake(html, status=200):
    return lambda url: (status, url, html, None)


class CheckVerificationsTest(unittest.TestCase):
    def test_ok(self):
        [rep] = cv.check([rec()], fake("<p>Summer   Training <b>Programme</b></p>"), ITEMS)
        self.assertTrue(rep["valid"] and rep["reconfirmed"])
        self.assertEqual(rep["missing"], [])
        self.assertEqual(rep["matches"], ["Example Summer Training"])

    def test_missing_quote(self):
        [rep] = cv.check([rec()], fake("<p>Something else</p>"), ITEMS)
        self.assertFalse(rep["reconfirmed"])
        self.assertEqual(rep["missing"][0][0], "status")

    def test_invalid_record(self):
        bad = rec(deadline="2027-01-01")
        [rep] = cv.check([bad], fake("x"), ITEMS)
        self.assertFalse(rep["valid"])
        self.assertIn("deadline", rep["reason"])

    def test_blocked_page_and_flag(self):
        [rep] = cv.check([rec()], fake("", 403), ITEMS)
        self.assertFalse(rep["reconfirmed"])
        self.assertIn("page not read", rep["missing"][0][2])
        [rep] = cv.check([rec()], fake("gone", 404), ITEMS)
        self.assertEqual(rep["flag"], "official_url_http_404")

    def test_no_benchmark_match_and_select(self):
        [rep] = cv.check([rec(programme_name="Unrelated", official_url="https://other.org/x",
                              official_evidence={"status": {"quote": "a", "url": "https://other.org/x"}})],
                         fake("a"), ITEMS)
        self.assertEqual(rep["matches"], [])
        self.assertEqual(len(cv.select([rec(), rec(programme_id="b")], ["b"])), 1)
        self.assertIn("NONE", cv.render(rep))


if __name__ == "__main__":
    unittest.main()
