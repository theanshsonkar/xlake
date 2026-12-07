"""core.opportunity_text.infer_year: a yearless date stays in the current cycle,
never pushed forward to look live (RECENT_PAST_DAYS = 120)."""
import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import opportunity_text as ot

TODAY = date(2026, 12, 7)


def ago(days):
    d = TODAY - timedelta(days=days)
    return ot.infer_year(d.month, d.day, TODAY)


class InferYearTests(unittest.TestCase):
    def test_today_and_coming_dates_are_this_year(self):
        self.assertEqual(ot.infer_year(12, 7, TODAY), date(2026, 12, 7))
        self.assertEqual(ot.infer_year(12, 31, TODAY), date(2026, 12, 31))

    def test_one_day_passed_is_past(self):
        self.assertEqual(ago(1), date(2026, 12, 6))
        self.assertEqual(ot.infer_year(11, 30, TODAY), date(2026, 11, 30))  # "Deadline: November 30."

    def test_boundary_119_120_121_days(self):
        self.assertEqual(ago(119), TODAY - timedelta(days=119))
        self.assertEqual(ago(120), TODAY - timedelta(days=120))
        d = TODAY - timedelta(days=121)
        self.assertEqual(ago(121), date(2027, d.month, d.day))

    def test_long_passed_date_is_next_year(self):
        self.assertEqual(ot.infer_year(1, 15, date(2026, 11, 14)), date(2027, 1, 15))

    def test_december_january_wrap(self):
        # "20 December" read on 5 January is last December (16 days ago).
        self.assertEqual(ot.infer_year(12, 20, date(2027, 1, 5)), date(2026, 12, 20))
        # "5 January" read on 20 December is the coming January.
        self.assertEqual(ot.infer_year(1, 5, date(2026, 12, 20)), date(2027, 1, 5))

    def test_past_hint_is_last_occurrence(self):
        self.assertEqual(ot.infer_year(1, 15, date(2026, 11, 14), past_hint=True), date(2026, 1, 15))
        self.assertEqual(ot.infer_year(12, 20, date(2026, 11, 14), past_hint=True), date(2025, 12, 20))

    def test_impossible_date_raises(self):
        with self.assertRaises(ValueError):
            ot.infer_year(2, 30, TODAY)

    def test_stated_year_wins(self):
        self.assertEqual(ot.parse_dates("Deadline: November 30, 2027", today=TODAY)[0]["start"], date(2027, 11, 30))
        self.assertEqual(ot.parse_dates("Deadline: November 30", nearby_year=2027, today=TODAY)[0]["start"], date(2027, 11, 30))


class RangeTests(unittest.TestCase):
    def range_of(self, text, today=TODAY):
        got = ot.parse_dates(text, None, today)[0]
        return got["start"], got["end"]

    def test_recently_closed_range_stays_past(self):
        self.assertEqual(self.range_of("Applications: November 1 – November 30"), (date(2026, 11, 1), date(2026, 11, 30)))

    def test_wrapping_range_open_now(self):
        self.assertEqual(self.range_of("Application Period: November 1 – February 10"), (date(2026, 11, 1), date(2027, 2, 10)))

    def test_long_closed_range_is_next_cycle(self):
        self.assertEqual(self.range_of("Applications: March 1 – April 15"), (date(2027, 3, 1), date(2027, 4, 15)))

    def test_range_across_new_year_read_in_january(self):
        self.assertEqual(self.range_of("Applications: December 1 – December 20", date(2027, 1, 5)),
                         (date(2026, 12, 1), date(2026, 12, 20)))


class WindowTests(unittest.TestCase):
    def test_recently_passed_deadline_closes(self):
        text = "Deadline: November 30."
        windows = ot.detect_applicant_windows(text, TODAY)
        self.assertEqual(windows[0]["end"], date(2026, 11, 30))
        self.assertEqual(ot.classify_status(text, windows, TODAY, True, None), "closed")

    def test_long_passed_deadline_is_next_cycle(self):
        windows = ot.detect_applicant_windows("Deadline: March 1.", TODAY)
        self.assertEqual(windows[0]["end"], date(2027, 3, 1))


if __name__ == "__main__":
    unittest.main()
