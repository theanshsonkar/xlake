"""Numeric date order (core.opportunity_text.numeric_date_order): "05/04/2027" is 5 April on a UK page and
May 4 on a US page; with no evidence (a .com/.org page) it is not read. Fixtures: the University of Edinburgh
School of Informatics "Undergraduate Research Experience" page and Imperial / UTS award pages (served with the
month-first reading on 2026-12-20)."""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import date_rejudge  # noqa: E402
from core import opportunity_text as ot  # noqa: E402

TODAY = date(2026, 12, 20)
EDINBURGH = "Applications open: 22/02/2027. Applications deadline:: 05/04/2027 – 23:59."
DEADLINE_ONLY = "Application deadline: 05/04/2027."


def ends(text, url):
    order = ot.numeric_date_order(url, text)
    return [w["end"] for w in ot.detect_applicant_windows(text, TODAY, order=order) if not w.get("opening_only")]


class OrderTest(unittest.TestCase):
    def test_host_convention(self):
        self.assertEqual(ot.numeric_date_order("https://informatics.ed.ac.uk/x"), ot.DAY_FIRST)
        self.assertEqual(ot.numeric_date_order("https://www.uts.edu.au/a"), ot.DAY_FIRST)
        self.assertEqual(ot.numeric_date_order("https://scholarships.gov.in/"), ot.DAY_FIRST)
        self.assertEqual(ot.numeric_date_order("https://reu.neuroscience.gatech.edu/"), ot.MONTH_FIRST)
        self.assertEqual(ot.numeric_date_order("https://www.nsf.gov/x"), ot.MONTH_FIRST)
        for url in ("https://hertogfoundation.org/p", "https://grants.openai.com/", "https://x.ca/", None, ""):
            self.assertEqual(ot.numeric_date_order(url), ot.ORDER_UNKNOWN, url)

    def test_the_page_own_unambiguous_dates_win(self):
        self.assertEqual(ot.numeric_date_order("https://example.org", EDINBURGH), ot.DAY_FIRST)
        self.assertEqual(ot.numeric_date_order("https://x.edu", EDINBURGH), ot.DAY_FIRST)
        self.assertEqual(ot.numeric_date_order("https://x.ac.uk", "Deadline: 02/28/2027. Opens 01/11/2027."),
                         ot.MONTH_FIRST)
        # Both orders on one page prove nothing: the host decides.
        self.assertEqual(ot.numeric_date_order("https://x.ac.uk", "13/01/2027 and 01/13/2027"), ot.DAY_FIRST)


class ParseTest(unittest.TestCase):
    def test_edinburgh_on_an_ac_uk_host_is_5_april(self):
        self.assertEqual(ends(EDINBURGH, "https://informatics.ed.ac.uk/cdt/ure"), [date(2027, 4, 5)])
        self.assertEqual(ends(DEADLINE_ONLY, "https://informatics.ed.ac.uk/cdt/ure"), [date(2027, 4, 5)])

    def test_the_same_text_on_an_edu_host_is_may_4(self):
        self.assertEqual(ends(DEADLINE_ONLY, "https://cs.example.edu/reu"), [date(2027, 5, 4)])
        # ... unless the page itself writes day-first dates.
        self.assertEqual(ends(EDINBURGH, "https://cs.example.edu/reu"), [date(2027, 4, 5)])

    def test_no_evidence_no_date(self):
        self.assertEqual(ends(DEADLINE_ONLY, "https://hertogfoundation.org/programs"), [])
        self.assertEqual(ends("Application Deadline Final Deadline: 03/08/27.", "https://hertogfoundation.org/"), [])

    def test_unambiguous_dates_are_read_everywhere(self):
        for url in ("https://x.org", "https://x.ac.uk", "https://x.edu"):
            self.assertEqual(ends("Application deadline: 28/02/2027.", url), [date(2027, 2, 28)])
            self.assertEqual(ends("Application deadline: 02/28/2027.", url), [date(2027, 2, 28)])
            self.assertEqual(ends("Application deadline: 03/03/2027.", url), [date(2027, 3, 3)])

    def test_dot_and_dash_dates_stay_day_first(self):
        self.assertEqual(ends("Apply before 01-03-2026.", "https://www.universiteitleiden.nl/x"),
                         [date(2026, 3, 1)])
        self.assertEqual(ends("Application deadline: 01.03.2027.", "https://x.org"), [date(2027, 3, 1)])

    def test_default_keeps_month_first(self):
        self.assertEqual(ot.parse_dates("Deadline: 1/4/2027")[0]["start"], date(2027, 1, 4))

    def test_quote_has_date(self):
        self.assertTrue(ot.quote_has_date(DEADLINE_ONLY, "2027-04-05", ot.DAY_FIRST))
        self.assertFalse(ot.quote_has_date(DEADLINE_ONLY, "2027-05-04", ot.DAY_FIRST))
        # Unknown order: a stored date the quote can state either way is still stated.
        self.assertTrue(ot.quote_has_date(DEADLINE_ONLY, "2027-05-04", ot.ORDER_UNKNOWN))
        self.assertTrue(ot.quote_has_date(DEADLINE_ONLY, "2027-04-05", ot.ORDER_UNKNOWN))

    def test_opening_quote(self):
        q = "Application Open: 08/04/2026."
        self.assertTrue(ot.official_opening_quote(q, "2026-04-08", ot.DAY_FIRST))
        self.assertIsNone(ot.official_opening_quote(q, "2026-08-04", ot.DAY_FIRST))


def stored(quote, deadline, url, opening=None, read="2026-12-15T10:00:00+00:00"):
    return {"record_type": "programme", "source_mechanism": "official_html", "programme_name": "P",
            "programme_id": "p", "deadline": deadline, "opening_date": opening, "programme_status": "open",
            "deadline_basis": "applicant_deadline", "last_checked_at": read, "lifecycle": "open",
            "lifecycle_at": read, "official_url": url,
            "official_evidence": {"deadline": {"quote": quote, "url": url}}, "cycles": []}


class RejudgeTest(unittest.TestCase):
    def run_one(self, r):
        return date_rejudge.rejudge_dates([r], TODAY, "2026-12-20T00:00:00+00:00")

    def test_edinburgh_row_is_reordered(self):
        r = stored(EDINBURGH, "2027-05-04", "https://informatics.ed.ac.uk/cdt/ure", opening="2027-02-22")
        st = self.run_one(r)
        self.assertEqual(st["reordered"], 1)
        self.assertEqual((r["opening_date"], r["deadline"]), ("2027-02-22", "2027-04-05"))
        self.assertEqual(r["date_rejudged"]["was"]["deadline"], "2027-05-04")

    def test_imperial_row_is_reordered(self):
        r = stored("Application deadline: 11/01/2027.", "2027-11-01", "https://www.imperial.ac.uk/s/x")
        self.assertEqual(self.run_one(r)["reordered"], 1)
        self.assertEqual(r["deadline"], "2027-01-11")

    def test_a_us_row_is_unchanged(self):
        r = stored("Application deadline: 2/12/2027.", "2027-02-12", "https://www.union.edu/reu")
        before = dict(r)
        self.assertEqual(self.run_one(r)["unchanged"], 1)
        self.assertEqual(r, before)

    def test_an_unknown_order_row_is_left_alone(self):
        r = stored("Application Deadline Final Deadline: 03/08/27.", "2027-03-08", "https://hertogfoundation.org/p")
        before = dict(r)
        st = self.run_one(r)
        self.assertEqual(st["reordered"] + st["changed"] + st["not_deadline"], 0)
        self.assertEqual(r, before)


if __name__ == "__main__":
    unittest.main()
