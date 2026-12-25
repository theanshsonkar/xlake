import unittest
from datetime import date, datetime, timezone

from categories.fellowships import fellowships
from pipeline import rowshape
from core.opportunity_text import classify_status, detect_applicant_windows, not_yet_open_statement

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


if __name__ == "__main__":
    unittest.main()
