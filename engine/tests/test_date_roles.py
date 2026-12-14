"""Date roles and the window fixes built on them: an opening date or an event date
never becomes a deadline (core.opportunity_text.date_roles / detect_applicant_windows)."""
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import opportunity_text as ot
from categories.research import research

TODAY = date(2026, 12, 7)


def roles(text, today=TODAY):
    return [(d["start"].isoformat(), d["end"].isoformat(), d["role"]) for d in ot.date_roles(text, None, today)]


def windows(text, today=TODAY):
    return [(w["start"].isoformat(), w["end"].isoformat(), bool(w.get("opening_only")))
            for w in ot.detect_applicant_windows(text, today)]


class DateRoleTests(unittest.TestCase):
    def test_label_before_date(self):
        self.assertEqual(roles("Application deadline: 1 March 2027."), [("2027-03-01", "2027-03-01", "deadline")])
        self.assertEqual(roles("Applications open on 15 January 2027."), [("2027-01-15", "2027-01-15", "opening")])
        self.assertEqual(roles("Results announced on 15 April 2027."), [("2027-04-15", "2027-04-15", "event")])

    def test_two_labels_in_one_sentence(self):
        self.assertEqual(roles("The portal opens on January 15, 2027, and closes on March 1, 2027."),
                         [("2027-01-15", "2027-01-15", "opening"), ("2027-03-01", "2027-03-01", "deadline")])

    def test_label_after_date_timeline(self):
        self.assertEqual(roles("7th January 2026. Applications open. 15th February 2026. Deadline for applications."),
                         [("2026-01-07", "2026-01-07", "opening"), ("2026-02-15", "2026-02-15", "deadline")])
        self.assertEqual(roles("30th November 2026: Application last date: 10th December 2026: Screening Test."),
                         [("2026-11-30", "2026-11-30", "deadline"), ("2026-12-10", "2026-12-10", "event")])

    def test_nearest_cue_wins(self):
        self.assertEqual(roles("Applications are open until 11:59 PM on 4 January 2027."),
                         [("2027-01-04", "2027-01-04", "deadline")])
        self.assertEqual(roles("Deadline: applications are due on 1 September 2027 for fellowships starting on 1 July 2028."),
                         [("2027-09-01", "2027-09-01", "deadline"), ("2028-07-01", "2028-07-01", "event")])

    def test_window_label_names_the_deadline(self):
        self.assertEqual(roles("Deadline for the contributors applications: 2027-01-14."),
                         [("2027-01-14", "2027-01-14", "deadline")])

    def test_joined_dates_are_one_range(self):
        got = ot.date_roles("Event: 2027-01-08 – 2027-01-10", None, TODAY)
        self.assertEqual([(d["role"], d["range"]) for d in got], [("event", "start"), ("event", "end")])

    def test_opens_in_new_tab_is_not_an_opening(self):
        self.assertEqual(roles("Apply by December 4, 2027. Apply Now (Opens in a new tab)."),
                         [("2027-12-04", "2027-12-04", "deadline")])

    def test_between_date_and_words_is_an_opening(self):
        # DAAD: "possible between 1 June and the stated application deadline" -> 1 June opens.
        text = "Applications for this scholarship programme are possible between 1 June and the stated application deadline."
        self.assertEqual(roles(text), [("2027-06-01", "2027-06-01", "opening")])
        self.assertEqual(windows(text), [])
        self.assertEqual(roles("Apply between 1 June and the end of the month; the application deadline is 30 June 2027."),
                         [("2027-06-01", "2027-06-01", "opening"), ("2027-06-30", "2027-06-30", "deadline")])

    def test_between_two_dates_is_unchanged(self):
        got = roles("Applications are accepted between 1 June 2027 and 30 September 2027.")
        self.assertNotIn("opening", [role for _, _, role in got[1:]])

    def test_no_cue(self):
        self.assertEqual(roles("Boren Fellowships: January 20, 2027"), [("2027-01-20", "2027-01-20", None)])


class OpeningDateNeverDeadlineTests(unittest.TestCase):
    def test_opening_only_date_is_not_a_close(self):
        self.assertEqual(windows("Applications open on September 15, 2026."), [("2026-09-15", "2026-09-15", True)])
        text = "Applications open on September 15, 2026."
        self.assertEqual(ot.classify_status(text, ot.detect_applicant_windows(text, TODAY), TODAY, True, None), "non_actionable")

    def test_future_opening_only_date_is_opening_soon(self):
        text = "Applications open on January 15, 2027."
        self.assertEqual(ot.classify_status(text, ot.detect_applicant_windows(text, TODAY), TODAY, True, None), "opening_soon")

    def test_opening_and_later_deadline(self):
        text = "Important dates. 7th January 2026. Applications open. 15th February 2026. Deadline for applications. Interviews in March."
        got = windows(text)
        self.assertEqual(got[0], ("2026-01-07", "2026-02-15", False))
        self.assertNotIn(("2026-01-07", "2026-01-07", False), got)

    def test_opening_and_close_merge_into_one_window(self):
        self.assertEqual(windows("The application period starts 2 November 2026 and ends on 24 January 2027."),
                         [("2026-11-02", "2027-01-24", False)])

    def test_bare_date_before_deadline_label(self):
        text = "Important dates. Interviews: 3 March 2026. 15th February 2026. Deadline for applications."
        self.assertIn(("2026-02-15", "2026-02-15", False), windows(text))

    def test_bare_date_owned_by_opening_label(self):
        # The date belongs to "Applications Open:", not to the deadline cell after it.
        text = "Important Dates. Applications Open:. February 9, 2026. Application Deadline. Screening begins March 1."
        self.assertEqual(windows(text), [("2026-02-09", "2026-02-09", True)])

    def test_plain_deadline_unchanged(self):
        self.assertEqual(windows("Application deadline: January 29, 2027."), [("2027-01-29", "2027-01-29", False)])
        self.assertEqual(windows("Applications open: December 1, 2026 – February 1, 2027."),
                         [("2026-12-01", "2027-02-01", False)])


class EventDateNeverDeadlineTests(unittest.TestCase):
    def test_date_first_timeline_uses_the_cued_date(self):
        self.assertEqual(windows("30th November 2026: Application last date: 10th December 2026: Screening Test."),
                         [("2026-11-30", "2026-11-30", False)])
        self.assertEqual(windows("January 15, 2027: Application deadline: February 19, 2027: Acceptance decision."),
                         [("2027-01-15", "2027-01-15", False)])

    def test_programme_start_after_deadline_heading(self):
        self.assertEqual(windows("Upcoming Terms and Deadlines: Spring 2027: Starts January 25th, 2027."), [])

    def test_review_start_is_not_a_deadline(self):
        self.assertEqual(windows("Application Deadline: Application review for the program will begin on November 1."), [])

    def test_event_date_in_action_sentence_dropped(self):
        self.assertEqual(windows("Letters of intent will be accepted on a rolling basis starting on April 29, 2026."), [])

    def test_deadline_next_to_event_kept(self):
        self.assertEqual(windows("Applications are due January 6, 2027. Interviews take place in March."),
                         [("2027-01-06", "2027-01-06", False)])


class InferredRangeYearTests(unittest.TestCase):
    def test_wrapping_range_starts_the_year_before(self):
        got = ot.parse_dates("Application Period: November 1 – February 10", None, TODAY)
        self.assertEqual((got[0]["start"], got[0]["end"]), (date(2026, 11, 1), date(2027, 2, 10)))

    def test_range_in_one_year_unchanged(self):
        got = ot.parse_dates("Application Period: January 10 – February 20", None, TODAY)
        self.assertEqual((got[0]["start"], got[0]["end"]), (date(2027, 1, 10), date(2027, 2, 20)))


class ParseProgrammeTests(unittest.TestCase):
    NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)

    def parse(self, body):
        html = "<html><body><h1>Research Fellows Program</h1>{}</body></html>".format(body)
        return research.parse_programme(dict(research.SEEDS[0]), html, self.NOW)

    def test_open_date_never_last_deadline(self):
        record, _ = self.parse("<p>Important dates</p><p>7th January 2026</p><p>Applications open</p>"
                               "<p>15th February 2026</p><p>Deadline for applications</p>"
                               "<p>March – May 2026</p><p>Interviews</p>")
        self.assertEqual(record["last_deadline"], "2026-02-15")

    def test_only_opening_date_gives_no_deadline(self):
        record, _ = self.parse("<p>The research internship programme applications open on September 15, 2026.</p>")
        if record is not None:
            self.assertIsNone(record.get("deadline"))
            self.assertIsNone(record.get("last_deadline"))

    def test_future_opening_has_opening_date_not_deadline(self):
        record, _ = self.parse("<p>The research internship programme applications open on January 15, 2027.</p>"
                               "<p>Apply here: <a href='/apply'>Apply</a></p>")
        if record is not None:
            self.assertIsNone(record.get("deadline"))


if __name__ == "__main__":
    unittest.main()
