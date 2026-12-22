"""A programme that is over, and a selected applicant's answer date, never give an applicant deadline."""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import opportunity_text as ot  # noqa: E402

TODAY = date(2026, 12, 22)


class Ended(unittest.TestCase):
    def test_a_banner_date_does_not_reopen_a_programme_that_is_over(self):
        for over in ("The eighth and final call of NGI Zero Core closed on October 1st 2024 12:00 CEST.",
                     "No more new aplications are sought for this fund, but we have other programmes running.",
                     "It is no longer possible to submit new proposals."):
            text = "Next deadline January 3, 2027.\n" + over + "\nApply for funding."
            self.assertEqual(ot.detect_applicant_windows(text, TODAY), [], over)
            self.assertEqual(ot._lexical_status(text, TODAY)[0], "closed", over)

    def test_a_programme_on_hiatus_is_not_rolling(self):
        text = ("The MOSS program is on indefinite hiatus and is not currently accepting applications. "
                "MOSS applications are accepted on a rolling basis and are reviewed monthly by an expert selection panel.")
        self.assertEqual(ot.classify_status(text, [], TODAY, True, "https://example.org/apply"), "closed")
        self.assertIsNone(ot.ended_quote("Our newsletter is on hiatus. The grant is open."))

    def test_one_closed_round_does_not_end_the_programme(self):
        text = "It is no longer possible to submit for the 2026 round. Application deadline: 3 March 2027."
        self.assertEqual([w["end"] for w in ot.detect_applicant_windows(text, TODAY)], [date(2027, 3, 3)])

    def test_the_date_to_accept_a_grant_is_not_the_deadline(self):
        text = ("November 15, 2026: Travel grant applications open. "
                "February 19, 2027: Travel grant applications close at 23:59:59 on February 19th US Eastern. "
                "February 26, 2027: Travel grants awarded. "
                "March 11, 2027: Deadline to accept/decline travel grants: May 12 - May 16, 2027: PyCon US in Long Beach, California.")
        ends = {w["end"] for w in ot.detect_applicant_windows(text, TODAY) if not w.get("opening_only")}
        self.assertIn(date(2027, 2, 19), ends)
        self.assertFalse(ends & {date(2027, 3, 11), date(2027, 5, 16)}, ends)


if __name__ == "__main__":
    unittest.main()
