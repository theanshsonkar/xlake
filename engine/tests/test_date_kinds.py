"""Rules for which date on a page is the applicant's, and which status it gives."""
import unittest
from datetime import date

from core import opportunity_text as rules

TODAY = date(2026, 12, 25)
URL = "https://example.org/apply"


def windows(text):
    return rules.detect_applicant_windows(text, TODAY)


def closes(text):
    return sorted({w["end"] for w in windows(text) if w.get("deadline_cue")})


def status(text):
    found = rules.classify_status(text, windows(text), TODAY, True, URL)
    return found if found != "non_actionable" else rules._lexical_status(text, TODAY)[0]


class OpensFromADayTest(unittest.TestCase):
    def test_open_beginning_a_day_ahead_is_opening_soon(self):
        self.assertEqual(status("Our scholarship application portal is open yearly beginning February 1."),
                         "opening_soon")

    def test_a_day_that_has_come_is_open(self):
        self.assertEqual(status("Applications are open starting August 20, 2026."), "open")

    def test_open_now_stays_open(self):
        self.assertEqual(status("Our scholarship application portal is now open."), "open")


class RangeWithTwoYearsTest(unittest.TestCase):
    def test_both_ends_are_read_as_one_window(self):
        text = "Application Period: December 1, 2026 - February 1, 2027."
        self.assertEqual([(w["start"], w["end"]) for w in windows(text)],
                         [(date(2026, 12, 1), date(2027, 2, 1))])
        self.assertEqual(status(text), "open")

    def test_a_range_ahead_is_opening_soon(self):
        self.assertEqual(status("Applications will be accepted January 18 through March 15, 2027."), "opening_soon")

    def test_a_past_range_stays_closed(self):
        self.assertEqual(status("Application Period: December 1, 2025 - February 1, 2026."), "closed")


class RollingWithItsOwnCloseTest(unittest.TestCase):
    def test_past_close_in_the_rolling_sentence_ends_it(self):
        self.assertEqual(status("Apply anytime now until October 31st."), "closed")

    def test_a_later_deadline_on_the_page_keeps_it_open(self):
        text = ("Application deadline: January 15, 2027. "
                "Early applications are read on a rolling basis until November 1, 2026.")
        self.assertEqual(status(text), "open")

    def test_rolling_without_a_close_stays_rolling(self):
        self.assertEqual(status("Apply anytime. Applications are reviewed monthly."), "rolling")


class DatesOfTheStayTest(unittest.TestCase):
    def test_residency_dates_are_not_the_deadline(self):
        self.assertEqual(closes("Applications Closed: Residency Dates: 5th June 2027 - 7th August 2027."), [])
        self.assertEqual(closes("The summer program will be from 5th June 2027 - 7th August 2027."), [])

    def test_deadline_beside_residency_stays(self):
        self.assertEqual(closes("Residency applications close on 5 January 2027."), [date(2027, 1, 5)])


class ActByAClockTimeTest(unittest.TestCase):
    def test_complete_by_time_on_day_is_the_deadline(self):
        text = "Complete both steps below by 11:59 p.m. on March 31, 2027:. Click the Apply Now button."
        self.assertEqual(closes(text), [date(2027, 3, 31)])
        self.assertEqual(status(text), "open")

    def test_a_choice_of_two_days_is_neither(self):
        self.assertEqual(closes("Submit your application by 4pm on 30 September or 30 April."), [])

    def test_results_by_a_time_are_not(self):
        self.assertEqual(closes("Winners hear from us by 5:00 p.m. on March 31, 2027."), [])


class SomeoneElsesDeadlineTest(unittest.TestCase):
    def test_selectors_sending_their_picks(self):
        self.assertEqual(closes("The national deadline for all states to submit their delegate selections is "
                                "December 1, 2026."), [])

    def test_a_document_got_elsewhere(self):
        self.assertEqual(closes("Join by the deadline of February 1, 2026, to obtain a visa."), [])

    def test_applicants_own_deadline_stays(self):
        self.assertEqual(closes("The deadline for students to submit their applications is February 1, 2027."),
                         [date(2027, 2, 1)])


class YearlyCyclesTest(unittest.TestCase):
    TEXT = ("1st funding cycle: The application opens on May 15 and closes on July 15. "
            "2nd funding cycle: The application opens on November 30 and closes on January 31.")

    def test_the_open_cycle_wins(self):
        window = rules.current_cycle(self.TEXT, TODAY)
        self.assertEqual((window["start"], window["end"]), (date(2026, 11, 30), date(2027, 1, 31)))

    def test_between_cycles_the_next_one_wins(self):
        self.assertEqual(rules.current_cycle(self.TEXT, date(2027, 3, 1))["start"], date(2027, 5, 15))

    def test_one_cycle_is_left_alone(self):
        self.assertIsNone(rules.current_cycle(self.TEXT.split(" 2nd ")[0], TODAY))


class ListOfDifferentDeadlinesTest(unittest.TestCase):
    def test_repeated_labels_over_different_days(self):
        self.assertTrue(rules.deadlines_of_different_items(
            windows("Deadline: May 3.\nApplication Deadline: March 15.\nApplication Deadline: April 15.")))

    def test_one_day_repeated(self):
        self.assertFalse(rules.deadlines_of_different_items(
            windows("Deadline: May 3.\nApplication Deadline: May 3.\nApplication Deadline: May 3.")))


if __name__ == "__main__":
    unittest.main()
