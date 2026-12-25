"""A stated close proves neither an open status nor a later year's deadline: one test per rule (offline)."""
import unittest
from datetime import date

from core import deadline_proof as dp, stated_close
from pipeline import rowshape

URL = "https://example.org/award"
TODAY = date(2026, 12, 25)
CLOSED = "The application period for the 2027-28 fellowships is closed. The deadline was Dec 2 at 1:00 p.m."
PASSED = "Application deadline. Wednesday 14th October 2026."


def shows(*quotes, **kw):
    return stated_close.shows_closed(quotes, URL, TODAY, **kw)


class Deadline(unittest.TestCase):
    def test_a_past_close_dates_no_later_year(self):
        for quote in (CLOSED, "The deadline was December 2.", "Applications closed on December 2.",
                      "Applications are closed. Deadline: December 2."):
            self.assertEqual(dp.judge(date(2027, 12, 2), quote, today=TODAY), dp.PAST_CLOSE, quote)

    def test_the_opposites_still_prove(self):
        for quote in ("The deadline was extended to December 2.", "Applications closed: December 2, 2027.",
                      "Round 1 applications are closed. Apply by December 2.",
                      "Applications are closed. The next deadline is December 2, 2027."):
            self.assertEqual(dp.judge(date(2027, 12, 2), quote, today=TODAY), dp.PROVEN, quote)
        self.assertEqual(dp.judge(date(2026, 12, 2), "The deadline was December 2.", today=TODAY), dp.PROVEN)


class Status(unittest.TestCase):
    def test_closed_sentence_or_passed_deadline(self):
        for quote in (CLOSED, PASSED, "The scholarship application period is closed, it will open in February."):
            self.assertTrue(shows(quote), quote)

    def test_the_opposites_stay(self):
        for quote in ("Priority applications are now closed. Rolling applications are open!",
                      "Round 1 applications are closed.",
                      "Once applications are closed, we review them.",
                      "For full consideration, apply by December 1st, 2026.",
                      "Application deadline: March 1, 2027."):
            self.assertFalse(shows(quote), quote)
        self.assertFalse(shows(PASSED, "Application deadline: March 1, 2027."))
        self.assertFalse(shows(PASSED, opened=date(2026, 11, 1)))
        self.assertTrue(shows(PASSED, opened=date(2026, 9, 1)))

    def test_served_row_is_not_confirmed(self):
        row = {"record_type": "programme", "category": "fellowship", "programme_name": "Example Fellowship",
               "official_url": URL, "lifecycle": "open", "programme_status": "open",
               "official_evidence": {"programme_status": {"quote": PASSED, "url": URL}}}
        out = rowshape.to_standard(row)
        self.assertEqual((out["status"], out["recheck_reason"], out["deadline"]),
                         ("recheck_due", "details_unconfirmed", None))
        row["official_evidence"] = {"programme_status": {"quote": "Apply anytime.", "url": URL}}
        self.assertEqual(rowshape.to_standard(row)["status"], "open")


if __name__ == "__main__":
    unittest.main()
