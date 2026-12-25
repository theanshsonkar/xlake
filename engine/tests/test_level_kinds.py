import unittest

from categories import programme_enrich
from core import fact_quotes, level_proof, levels


class LevelWordingTest(unittest.TestCase):
    def test_ba_and_ma_beside_students(self):
        self.assertEqual(levels.named("Open to final year BA students."), [levels.UNDERGRAD])
        self.assertEqual(levels.named("Open to MA or PhD students."), [levels.GRAD, levels.PHD])
        self.assertEqual(levels.named("Open to Boston, MA students."), [])

    def test_post_doctorate_is_postdoc(self):
        self.assertEqual(levels.named("Post-doctorate researchers may apply."), [levels.POSTDOC])
        self.assertEqual(levels.named("Applicants enrolled in a doctorate may apply."), [levels.PHD])

    def test_college_students_beside_high_school(self):
        self.assertEqual(levels.named("Open to high school and college students."),
                         [levels.HIGH_SCHOOL, levels.UNDERGRAD])
        self.assertEqual(levels.named("Open to college students."), [])

    def test_students_at_a_two_or_four_year_college(self):
        self.assertEqual(levels.named("Priority is given to students at a 2 or 4-year college."), [levels.UNDERGRAD])
        self.assertEqual(levels.named("Open to high school seniors who plan to attend a four-year college."), [levels.HIGH_SCHOOL])

    def test_applicant_wordings(self):
        for text in ("The stipend is available for students of Master's studies.",
                     "We offer three-month internships in 2027 for international Master's students."):
            self.assertEqual(level_proof.read_page(text)[0], [levels.GRAD], text)
        self.assertEqual(level_proof.read_page("The library is busy with Master's students.")[0], [])


class EveryNamedLevelTest(unittest.TestCase):
    def test_sentence_naming_more_levels_wins(self):
        page = ("To be eligible, applicants must be enrolled undergraduate students. "
                "Encouraged for undergraduate applicants and required for graduate applicants.")
        self.assertEqual(level_proof.read_page(page)[0], [levels.UNDERGRAD, levels.GRAD])

    def test_neighbouring_rules_are_joined(self):
        page = ("Applicants should be graduating high school seniors. "
                "Applicants should be enrolled in a 2 or 4-year college.")
        found, quote = level_proof.read_page(page)
        self.assertEqual(found, [levels.HIGH_SCHOOL, levels.UNDERGRAD])
        self.assertIn(quote.rstrip("."), fact_quotes.normalise(page))

    def test_refused_level_is_not_joined(self):
        page = ("Applicants should be graduating high school seniors. "
                "Applicants who are undergraduate students are not eligible to apply.")
        self.assertEqual(level_proof.read_page(page)[0], [levels.HIGH_SCHOOL])


def _list(rules):
    return " ".join("{} Scholarship Fund. {}".format(name, rules[i % len(rules)]) for i, name in enumerate(
        ["Adams Family", "Baker Family", "Clark Family", "Davis Family", "Evans Family", "Frank Family",
         "Green Family", "Hayes Family", "Irwin Family"]))


class ListOfAwardsTest(unittest.TestCase):
    RULES = ["Applicants must be graduating high school seniors.", "Applicants must be graduate students."]

    def test_disagreeing_awards_state_no_level_and_no_eligibility(self):
        page = _list(self.RULES)
        self.assertEqual(level_proof.read_page(page, "Town Scholarships")[0], [])
        out = programme_enrich.enrich_fields("", page, "https://example.org/list", name="Town Scholarships")
        self.assertNotIn("eligibility", out)

    def test_a_common_rule_keeps_the_levels(self):
        page = _list(self.RULES) + " Applicants must be high school seniors or graduate students."
        self.assertEqual(level_proof.read_page(page, "Town Scholarships")[0], [levels.HIGH_SCHOOL, levels.GRAD])

    def test_the_page_of_one_of_the_awards_keeps_its_level(self):
        self.assertFalse(level_proof.lists_awards(_list(self.RULES), "Adams Family Scholarship"))


class RangeReceivedTest(unittest.TestCase):
    def test_a_range_each_student_received_is_an_award(self):
        self.assertFalse(fact_quotes.is_org_total("Students have received from $1,000 to $5,000 in grants."))

    def test_what_an_organisation_received_is_not(self):
        self.assertTrue(fact_quotes.is_org_total("The fund has received $5,000 in grants."))


if __name__ == "__main__":
    unittest.main()
