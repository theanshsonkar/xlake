import unittest
from datetime import date

from categories import programme_enrich as enrich
from core import fact_quotes, level_proof, levels
from core.opportunity_text import detect_applicant_windows, states_rolling

UG, HS = levels.UNDERGRAD, levels.HIGH_SCHOOL


def read(text):
    return level_proof.read_page(text)[0]


class OneGroupTest(unittest.TestCase):
    def test_one_groups_opening_is_not_rolling(self):
        self.assertFalse(states_rolling("All other students can apply throughout the year until mid-December."))
        self.assertTrue(states_rolling("Students can apply throughout the year."))

    def test_one_groups_paperwork_or_closing_day_names_no_level(self):
        for text in ("High School Senior transcript must include 9th through 11th grade.",
                     "All graduate students must apply by the mid-April deadline."):
            self.assertEqual(read(text), [], text)
        self.assertEqual(read("Applicants must be graduate students."), [levels.GRAD])


class OpenEndedAmountTest(unittest.TestCase):
    def test_open_ended_range_is_no_amount(self):
        self.assertIsNone(enrich.extract_funding("Award amounts range from $1,000 or less to several thousand dollars.")[0])

    def test_a_minimum_is_from_and_no_number(self):
        for text in ("The minimum individual award per semester is $500.", "Scholarships are a minimum of $500."):
            shown, usd, _ = enrich.extract_funding(text)
            self.assertTrue(shown.startswith("From $500"), shown)
            self.assertIsNone(usd)
            self.assertEqual(enrich.normalise_funding(shown), {})
            self.assertTrue(fact_quotes.states_minimum(text))

    def test_a_minimum_grade_is_not_a_minimum_award(self):
        shown, usd, _ = enrich.extract_funding("Students with a minimum GPA of 3.0 receive a $500 scholarship.")
        self.assertEqual((shown, usd), ("$500 scholarship", 500))


class OpenHalfTest(unittest.TestCase):
    def test_a_half_with_no_level_leaves_none(self):
        for text in ("Applicants must be graduating high school seniors or past graduates of a county school.",
                     "Open to students enrolled in a degree-seeking program or individuals who are within one year of graduation.",
                     "Applicants can be graduating from high school, or just pursuing professional development."):
            self.assertEqual(read(text), [], text)

    def test_both_halves_named(self):
        self.assertCountEqual(read("Applicants can be graduating from high school or in college."), [HS, UG])
        self.assertCountEqual(read("Open to Colorado high school seniors or college students."), [HS, UG])


class StudentTypeFieldTest(unittest.TestCase):
    def test_the_field_is_the_answer(self):
        page = ("Type of Student Current High School Senior. Selection: Graduating high school seniors. "
                "Pursuing an undergraduate degree.")
        self.assertEqual(read(page), [HS])

    def test_a_kind_with_no_level_leaves_none(self):
        self.assertEqual(read("Type of Student Current High School Senior, Adult Learner. Apply."), [])

    def test_a_seniors_rule_needs_no_apply_word(self):
        self.assertEqual(read("Graduating high school seniors who live in the region."), [HS])


class EntryRuleTest(unittest.TestCase):
    def test_stories_renewals_and_pointers_are_no_rule(self):
        for text in ("Kapala, who died in 1995, was a resident.", "Mari Merwin is a believer in education.",
                     "To remain eligible for subsequent years, recipients must be enrolled.",
                     "Recipients are encouraged to apply for renewal consideration in graduate education."):
            self.assertTrue(fact_quotes.not_an_entry_rule(text), text)
            self.assertFalse(level_proof.of_sentence(text).all, text)

    def test_a_rule_is(self):
        self.assertFalse(fact_quotes.not_an_entry_rule("Applicants must be residents of the county."))


class LinkDeadlineTest(unittest.TestCase):
    def test_apply_here_by(self):
        windows = detect_applicant_windows("Apply Here By January 20, 2027.", today=date(2026, 12, 25))
        self.assertEqual([w["end"] for w in windows], [date(2027, 1, 20)])


if __name__ == "__main__":
    unittest.main()


class ManyAwardsPageTest(unittest.TestCase):
    PAGE = ("You will be considered for all scholarships for which you may be eligible. "
            "Applicants must be graduate students. Awards are $500.")

    def test_one_application_for_many_has_no_one_level_or_amount(self):
        self.assertTrue(level_proof.lists_awards(self.PAGE))
        self.assertEqual(read(self.PAGE), [])
        self.assertIsNone(enrich.extract_funding(self.PAGE)[0])
        one = "Applicants must be graduate students. Awards are $500."
        self.assertEqual(read(one), [levels.GRAD])
        self.assertIsNotNone(enrich.extract_funding(one)[0])

    def test_group_deadlines_are_not_the_programmes(self):
        text = ("Deadlines: For students under 24, the deadline is April 16, 2027. "
                "Deadline: For students over 24, the deadline is December 10, 2027.")
        self.assertEqual(detect_applicant_windows(text, today=date(2026, 12, 25)), [])
        self.assertTrue(detect_applicant_windows("Application deadline: April 16, 2027.", today=date(2026, 12, 25)))

    def test_an_average_is_no_amount_and_notice_is_not_rolling(self):
        self.assertIsNone(enrich.extract_funding("The average award amount per recipient was $7,230.")[0])
        self.assertFalse(states_rolling("Awardees are selected and notified on a rolling basis."))


class PaidOutTest(unittest.TestCase):
    def test_history_is_no_amount(self):
        for text in ("This year the Foundation awarded $148,000 in scholarships.",
                     "Eligible students have received from $1,000 to $15,350 in grants.",
                     "The award sanctioned was $5,000 for her project."):
            self.assertTrue(fact_quotes.not_an_award(text), text)
            self.assertIsNone(enrich.extract_funding(text)[0], text)
        self.assertFalse(fact_quotes.not_an_award("Winners are awarded a $5,000 scholarship."))

    def test_headings_and_pointers_are_no_rule(self):
        for text in ("Eligibility and How To Apply.", "Eligible Colleges and Universities.",
                     "Initial Eligibility and Middle School Application Procedure."):
            self.assertTrue(fact_quotes.not_an_entry_rule(text), text)
        self.assertFalse(fact_quotes.not_an_entry_rule("Eligible colleges must be attended full-time: apply by May."))
