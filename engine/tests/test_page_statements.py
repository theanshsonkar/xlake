"""What one official sentence does and does not say: closed, open, who, funding."""
import unittest
from datetime import date, datetime, timezone

from categories import programme_core as pc
from categories import programme_enrich as enrich
from categories.scholarships.scholarships import SCHOLARSHIP_CONFIG
from core import levels
from core.opportunity_text import _lexical_status, classify_status, detect_applicant_windows

TODAY = date(2026, 12, 22)


def status(text):
    return classify_status(text, detect_applicant_windows(text, today=TODAY), TODAY, True, None)


class ClosedStatements(unittest.TestCase):
    def test_closed(self):
        for text in (
            "The scholarship application portal for the 2026/2027 academic year has closed for this cycle.",
            "Important notice: the programme will not open for the 2027 call.",
            "The Research Scholarship Programme is now closed and has been integrated into a new programme.",
        ):
            self.assertEqual(_lexical_status(text, TODAY)[0], "closed", text)

    def test_not_closed(self):
        self.assertIsNone(_lexical_status("Once the application window has closed, we review every entry.", TODAY)[0])
        self.assertEqual(_lexical_status(
            "The scholarship application period is closed, it will open in early February 2027.", TODAY)[0], "opening_soon")


class LoneDeadline(unittest.TestCase):
    def test_a_deadline_ahead_is_open(self):
        self.assertEqual(status("Application Deadline: February 1, 2027."), "open")

    def test_a_stated_later_opening_is_not(self):
        self.assertEqual(status("Applications will open in January 2027. Application deadline: March 1, 2027."), "opening_soon")


class LongPastCycle(unittest.TestCase):
    def test_two_missed_cycles_are_not_expected_again(self):
        text = "An annual award."
        self.assertTrue(enrich.is_recurring_programme(text, date(2025, 3, 1), TODAY))
        self.assertFalse(enrich.is_recurring_programme(text, date(2024, 7, 17), TODAY))


class International(unittest.TestCase):
    def parse(self, sentence):
        seed = {"source_id": "s", "programme_id": "p", "programme_name": "River Scholarship",
                "organizer": "River Foundation", "official_url": "https://river.example.edu/scholarship"}
        html = "<h1>River Scholarship</h1><p>{}</p><p>Application deadline: March 1, 2027.</p>".format(sentence)
        record, _ = pc.parse_programme(seed, html, datetime(2026, 12, 22, tzinfo=timezone.utc), config=SCHOLARSHIP_CONFIG)
        return record["international_eligibility"]

    def test_only_a_statement_about_applicants_confirms(self):
        self.assertEqual(self.parse("Students work in a truly international environment."), "needs_confirmation")
        self.assertEqual(self.parse("International students are eligible for this scholarship."), "confirmed")


class Levels(unittest.TestCase):
    def test_biography_and_signature_lines_state_no_level(self):
        for text in ("He is currently pursuing a combined M.S. and Ph.D. degree.", "Doctoral Candidate, History of Health Science."):
            self.assertEqual(levels.statement(text), ([], None), text)

    def test_later_study_is_not_who_may_apply(self):
        self.assertNotIn("phd", levels.named(
            "Undergraduate students apply here, a stepping stone towards pursuing a master's or Ph.D."))
        self.assertEqual(levels.named("Open to master's students considering pursuing a doctorate."), ["graduate"])

    def test_named_applicants(self):
        self.assertEqual(levels.statement(
            "The program offers internships for 3rd and 4th-year bachelor's and master's students in science.")[0],
            ["undergraduate", "graduate"])
        self.assertEqual(levels.statement(
            "These are two-year mentored grants supporting postdoctoral fellows who conduct laboratory research.")[0], ["postdoc"])


class Funding(unittest.TestCase):
    def test_negated_fully_funded(self):
        self.assertIsNone(enrich.extract_funding("The offered topics are not fully funded positions.")[0])
        self.assertEqual(enrich.extract_funding("This is a fully funded position.")[0], "Fully funded")


if __name__ == "__main__":
    unittest.main()


class MoreWordings(unittest.TestCase):
    def test_closed_and_open(self):
        self.assertEqual(_lexical_status("The application deadline has passed.", TODAY)[0], "closed")
        self.assertEqual(_lexical_status("We are no longer accepting new applications.", TODAY)[0], "closed")
        self.assertIsNone(_lexical_status("If the application deadline has passed, contact the office.", TODAY)[0])
        self.assertEqual(_lexical_status("The application portal is now open.", TODAY)[0], "open")

    def test_no_later_than_is_a_deadline(self):
        windows = detect_applicant_windows("Applications must be submitted no later than March 1, 2027.", today=TODAY)
        self.assertEqual([w["end"] for w in windows], [date(2027, 3, 1)])

    def test_a_guessed_year_never_retires_a_recurring_programme(self):
        self.assertTrue(enrich.is_recurring_programme("An annual award.", date(2024, 2, 1), TODAY, year_stated=False))
