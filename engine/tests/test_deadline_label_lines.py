import unittest
from datetime import date, datetime, timezone

from categories.research import research
from core import lifecycle

NOW = datetime(2026, 11, 13, tzinfo=timezone.utc)
HTML = ("<html><body><h1>Scholarships</h1><p>Apply Now</p><p>Application Status</p>"
        "<p>Applications Open for 2027</p><p>Deadline:</p><p>15th November 2026, 11:59pm (IST)</p>"
        "<p>For any further questions, please reach out to</p></body></html>")


class DeadlineOnNextLineTests(unittest.TestCase):
    def setUp(self):
        self.record, _ = research.parse_programme(dict(research.SEEDS[0]), HTML, NOW)

    def test_deadline_extracted(self):
        self.assertEqual(self.record["deadline"], "2026-11-15")

    def test_open_before_and_closed_after(self):
        self.assertEqual(lifecycle.infer(self.record, date(2026, 11, 13)), "open")
        self.assertFalse(lifecycle.deadline_passed(self.record, date(2026, 11, 15)))
        self.assertTrue(lifecycle.deadline_passed(self.record, date(2026, 11, 16)))


class WindowQuoteStatesBothDatesTests(unittest.TestCase):
    """A long block before "Application opened: … Application closes: …" must not cut the
    quote mid-word or before the close (Rankin National Scholar Grant, 2026-12-09)."""

    TEXT = ("Learn more about the application process and timeline below?. 2026-2027 National Scholar "
            "Grant Application. Applying for a National Scholar Grant?. What you need to know: 2026-2027 "
            "Grant Cycle. Application period status: The Grant Cycle is now OPEN.. Application opened: "
            "Oct. 5, 2026. Application closes: Feb. 12, 2027. Applicants notified: Jul. 31, 2027.")

    def test_every_window_quote_states_its_close(self):
        from core.opportunity_text import detect_applicant_windows, quote_has_date
        windows = [w for w in detect_applicant_windows(self.TEXT, date(2026, 12, 9)) if not w.get("opening_only")]
        self.assertTrue(windows)
        for w in windows:
            self.assertEqual(w["end"], date(2027, 2, 12))
            self.assertTrue(quote_has_date(w["quote"], "2027-02-12"), w["quote"])
            self.assertFalse(w["quote"][0].islower(), w["quote"])


if __name__ == "__main__":
    unittest.main()


class DateAboveLabelQuoteTests(unittest.TestCase):
    """Dates above their labels ("January 14, 2027. Application Due."): the quote keeps the
    label after the date, so the close is not read as an opening (Jackie Robinson, 2026-12-09)."""

    TEXT = ("The next session is: Thursday, December 17, from 7:00-8:00 PM ET. Apply Now. September 1, 2026. "
            "Application Open. Application opens. January 14, 2027. Application Due. All materials must be "
            "submitted by the due date for an application to be complete.")

    def test_close_keeps_its_label(self):
        from core.opportunity_text import detect_applicant_windows
        windows = [w for w in detect_applicant_windows(self.TEXT, date(2026, 12, 9)) if not w.get("opening_only")]
        self.assertTrue(any(w["end"] == date(2027, 1, 14) and "Application Due" in w["quote"] for w in windows),
                        [w["quote"] for w in windows])

