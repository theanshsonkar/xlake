import unittest
from datetime import date, datetime, timezone

from categories.fellowships import fellowships
from pipeline import rowshape
from core import opportunity_text
from core import main_content, opportunity_text
from core.opportunity_text import classify_status, detect_applicant_windows, final_date, not_yet_open_statement, soonest_of_groups

TODAY = date(2026, 12, 25)


def read(text):
    windows = detect_applicant_windows(text, TODAY)
    return (windows[0]["end"] if windows else None), classify_status(text, windows, TODAY, True, None)


class NotYetOpenTest(unittest.TestCase):
    def test_a_later_opening_month_is_opening_soon(self):
        text = "The call will be open in January 2027. Deadline: 31 January 2027."
        self.assertEqual(read(text), (date(2027, 1, 31), "opening_soon"))

    def test_a_month_already_reached_is_not(self):
        self.assertIsNone(not_yet_open_statement("The call will be open in December 2026.", TODAY))
        self.assertEqual(read("Deadline: 31 January 2027.")[1], "open")

    def test_under_review_until_later_is_not_open(self):
        text = "Entry Deadline: March 15, 2027. The 2027 process is in review, check back in late January."
        self.assertEqual(read(text)[1], "opening_soon")
        self.assertIsNone(not_yet_open_statement("Your proposal is under review by the panel.", TODAY))


class GroupPeriodsTest(unittest.TestCase):
    """Each group of applicants has its own period: the page's date is the one no group can miss."""
    JUNIOR, SENIOR = "Junior Application Period: December 1 - March 1.", "Senior Application Period: December 1 - February 15."

    def soonest(self, text):
        window = soonest_of_groups(detect_applicant_windows(text, TODAY), TODAY)
        return window and window["end"]

    def test_the_first_to_end_whatever_the_order(self):
        for text in (self.JUNIOR + " " + self.SENIOR, self.SENIOR + " " + self.JUNIOR):
            self.assertEqual(self.soonest(text), date(2027, 2, 15))

    def test_one_period_or_one_group_stands(self):
        self.assertIsNone(self.soonest(self.JUNIOR))
        self.assertIsNone(self.soonest("Application Period: December 1 - March 1."))

    def test_a_period_not_open_today_is_not_taken(self):
        self.assertIsNone(self.soonest(self.JUNIOR + " Senior Application Period: March 15 - June 15."))


class ServedStatusTest(unittest.TestCase):
    def test_a_row_the_page_says_is_not_open_is_served_upcoming(self):
        html = ("<html><head><title>Example Fellowship</title></head><body><h1>Example Fellowship</h1>"
                "<p>The call will be open in January 2098.</p><p>Application deadline: 31 January 2098.</p>"
                "<a href='/fellowship/apply'>Apply now</a></body></html>")
        seed = {"source_id": "f", "programme_id": "f", "programme_name": "Example Fellowship", "organizer": "Example",
                "official_url": "https://example.org/fellowship", "allowed_path_hints": ["fellowship"],
                "check_cadence": "monthly"}
        row = fellowships.parse_programme(seed, html, datetime(2097, 12, 25, tzinfo=timezone.utc))[0]
        self.assertEqual(row["programme_status"], "opening_soon")
        self.assertEqual(rowshape.to_standard(row)["status"], "upcoming")


class YearlyOpeningTest(unittest.TestCase):
    YEARLY = "Applications open in early April and close June 1."

    def test_an_opening_month_still_to_come_is_not_open(self):
        self.assertEqual(not_yet_open_statement(self.YEARLY, date(2026, 12, 25)), self.YEARLY)
        self.assertIsNone(not_yet_open_statement(self.YEARLY, date(2027, 4, 20)))

    def test_a_window_over_new_year(self):
        text = "Applications open in November and close February 15."
        self.assertIsNone(not_yet_open_statement(text, date(2026, 12, 25)))
        self.assertEqual(not_yet_open_statement(text, date(2026, 9, 1)), text)

    def test_the_day_a_window_or_portal_closes(self):
        for text in ("The application window will close September 1, 2026.", "The portal closes September 1, 2026."):
            self.assertEqual([w["end"] for w in detect_applicant_windows(text, date(2026, 12, 25))], [date(2026, 9, 1)])

    def test_a_start_day_without_a_year(self):
        for text in ("Apply Starting January 15.", "Applications can be completed online beginning mid-January."):
            self.assertEqual(not_yet_open_statement(text, date(2026, 12, 25)), text)
            self.assertIsNone(not_yet_open_statement(text, date(2027, 2, 1)))

    def test_deadline_extended_label(self):
        text = "Deadline Extended: November 30th. Application timeline. Deadline: October 31st, 2026."
        self.assertEqual(final_date(text, date(2026, 10, 31))[0], date(2026, 11, 30))
        far = text.replace("Application timeline.", "About the award. " * 40)
        self.assertEqual(final_date(far, date(2026, 10, 31))[0], date(2026, 11, 30))


class NewsCardsTest(unittest.TestCase):
    def test_teasers_of_other_pages_are_not_the_page(self):
        html = ("<html><body><h1>Example Fellowship</h1><p>" + "Open throughout the year. " * 30 + "</p>"
                "<div class='elementor-posts-container elementor-posts'><p>Submit by January 6, 2027</p></div>"
                "<div class='elementor-post__text'><p>Own text</p></div></body></html>")
        kept = main_content.of(html)
        self.assertNotIn("January 6", kept)
        self.assertIn("Own text", kept)


class LabelledWindowTest(unittest.TestCase):
    def test_from_and_to_fields_end_on_the_to_date(self):
        text = ("Application Period:. For 2027 Enrollment.. From: 13:00 JST, October 1, 2026. "
                "To: 13:00 JST, October 31, 2026.")
        self.assertEqual(read(text), (date(2026, 10, 31), "closed"))

    def test_from_to_outside_an_application_field_is_not_read(self):
        text = "Travel. From: October 1, 2026. To: October 31, 2026."
        self.assertNotEqual(read(text)[0], date(2026, 10, 31))

    def test_of_two_windows_today_is_in_the_second(self):
        text = "Application Windows: April 1 - June 30 and October 1 - December 31."
        self.assertEqual(read(text), (date(2026, 12, 31), "open"))

    def test_between_two_windows_the_next_one(self):
        text = "Application Windows: April 1 - June 30 and October 1 - December 31."
        window = detect_applicant_windows(text, date(2026, 8, 1))[0]
        self.assertEqual((window["start"], window["end"]), (date(2026, 10, 1), date(2026, 12, 31)))


class NotADateNotOpen(unittest.TestCase):
    def test_day_in_a_picture_name(self):
        text = "/as/home-banner-25-Sep-2026.jpg?height=1333&width=750 Apply now"
        self.assertEqual(opportunity_text.parse_dates(text), [])
        found = opportunity_text.parse_dates(text + " by 3 March 2027")
        self.assertEqual([d["start"].isoformat() for d in found], ["2027-03-03"])
        self.assertEqual((text + " by 3 March 2027")[slice(*found[0]["span"])].strip(), "3 March 2027")

    def test_a_round_that_opens_later_is_not_open(self):
        text = ("Round 29 opens at 9:00am on Wednesday 17th February 2027 and applications close at 2:00pm on "
                "Wednesday 17th March 2027.")
        today = date(2026, 12, 28)
        windows = detect_applicant_windows(text, today)
        self.assertEqual(classify_status(text, windows, today, True, "https://x.example"), "opening_soon")
        later = date(2027, 2, 20)
        self.assertEqual(classify_status(text, detect_applicant_windows(text, later), later, True, "https://x.example"), "open")

    def windows(self, text):
        return [(w["start"].isoformat(), w["end"].isoformat(), bool(w.get("deadline_cue")))
                for w in detect_applicant_windows(text, date(2026, 12, 28))]

    def test_apply_for_a_long_name_by_a_day_is_the_deadline(self):
        text = "Apply now. Applications are open. Apply for the founding cohort of the North Star Project by January 6th at 11:59pm PST."
        self.assertEqual({w for w in self.windows(text)}, {("2027-01-06", "2027-01-06", True)})

    def test_list_with_labels_after_the_dates(self):
        text = "16 Nov 2026 Registration opens. 15 Jan 2027 Level 0 opens. 26 Feb Registration closes."
        self.assertIn(("2026-11-16", "2027-02-26", True), self.windows(text))

    def test_open_to_whom_is_not_open_now(self):
        self.assertFalse(opportunity_text._open_now_sentence("For individuals, the application is open to Malaysians."))
        self.assertTrue(opportunity_text._open_now_sentence("The application is open until 5 March."))

    def test_old_news_is_not_open_now(self):
        said = "The programme is now accepting applications for Batch 2."
        for text, state in ((said, "open"), ("Extended until July 18. 2025-07-11. " + said, None),
                            ("News. 2026-12-01. " + said, "open"),
                            ("Batch 2 of the 2025 Soft Landing Program is now accepting applications!", None),
                            ("The 2027 Soft Landing Program is now accepting applications!", "open")):
            self.assertEqual(opportunity_text._lexical_status(text, date(2026, 12, 28))[0], state, text)

    def test_not_accepting_for_this_program_beats_a_rolling_placeholder(self):
        text = "Application Deadline. TBD (Rolling Applications). We are not currently accepting applications for this program.. Stay tuned."
        self.assertEqual(opportunity_text.classify_status(text, [], date(2026, 12, 28), True, "https://x.org/apply"), "closed")
        self.assertIsNone(opportunity_text.ended_quote("If we are not currently accepting applications for this program, sign up."))

    def test_far_yearless_deadline_was_last_years(self):
        today = date(2026, 12, 28)
        for text, want in (("Applications close: 14 June.", "2026-06-14"), ("Applications close: 14 March.", "2027-03-14"),
                           ("Applications close: 14 June 2027.", "2027-06-14")):
            got = opportunity_text.last_occurrence(detect_applicant_windows(text, today)[0], today, 150)
            self.assertEqual(got["end"].isoformat(), want, text)
        self.assertFalse(opportunity_text.says_open("Key dates. Applications open. 20 May.", today))
        self.assertTrue(opportunity_text.says_open("Applications are now open.", today))
        self.assertFalse(opportunity_text.says_open("Apply Now for MSVF.", today))
        self.assertTrue(opportunity_text.says_open("Apply now for the 2027 Seed Grant.", today))

    def test_korean_dates(self):
        found = opportunity_text.parse_dates("2026. 12. 7. ~ 2027. 1. 5. 23:59", None, date(2026, 12, 28))
        self.assertEqual([d["start"].isoformat() for d in found], ["2026-12-07", "2027-01-05"])

    def test_a_deadline_is_one_day(self):
        self.assertEqual(self.windows("Collegiate Awards Deadline: October 24-27, 2027."), [])
        self.assertEqual(self.windows("Collegiate Awards Deadline: October 24, 2027."), [("2027-10-24", "2027-10-24", True)])

    def test_days_of_an_event_are_not_days_to_apply(self):
        for text in ("Applications opening December 2026. Program Starts: April 1st 2027. Immersive one. April 1st-3rd 2027.",
                     "April 12-16, 2027, online. April 26-30, 2027, Luxembourg. The LHoFT. House of Financial Technology. Applications open! Apply now!"):
            self.assertFalse([w for w in self.windows(text) if w[1] > "2027-03"], text)
        self.assertEqual(self.windows("Applications are accepted April 1-5, 2027."), [("2027-04-01", "2027-04-05", False)])

    def test_opening_with_each_cohort_is_not_open_now(self):
        self.assertFalse(opportunity_text._open_now("Applications open with each new cohort through our website."))
        self.assertTrue(opportunity_text._open_now("Applications are open for the spring cohort."))


if __name__ == "__main__":
    unittest.main()
