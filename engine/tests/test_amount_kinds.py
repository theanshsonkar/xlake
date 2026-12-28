import unittest
from datetime import date, datetime, timezone

from categories import programme_enrich as enrich
from categories.research import research
from core import fact_quotes, level_proof, levels


def funding(text):
    return enrich.extract_funding(text)[0]


class TotalTest(unittest.TestCase):
    def test_a_total_is_no_award(self):
        for text in ("Each District has a pool of $15,000 to award to students.",
                     "Awarding over $30,000 in Scholarships.",
                     "$266,625 Awarded in Scholarships."):
            self.assertIsNone(funding(text), text)

    def test_one_award_is(self):
        self.assertEqual(funding("Each student receives a $15,000 award."), "$15,000 award")


class ConditionTest(unittest.TestCase):
    def test_a_condition_is_no_award(self):
        for text in ("Students with funding greater than $1000 will not get this funding.",
                     "Students with family income between $0 and $65,000 pay no tuition.",
                     "The lifetime funding limit is $30,000 per individual."):
            self.assertTrue(fact_quotes.is_condition(text), text)
            self.assertIsNone(funding(text), text)

    def test_an_award_beside_a_rule_is(self):
        self.assertEqual(funding("The scholarship of $2,000 goes to students with financial need."), "$2,000 scholarship")


class EuropeanThousandsTest(unittest.TestCase):
    def test_spaces_and_dots_group_thousands(self):
        for text, want in (("Per-project funding: €100\u202f000 (software) \u2013 €200\u202f000 (hardware)", "€100,000\u2013€200,000 funding"),
                           ("Each team receives a grant of €100.000.", "€100,000 grant"),
                           ("Grant of up to 12 500 EUR for each team.", "Up to €12,500 grant"),
                           ("A grant of €2 500 000 is available.", "€2,500,000 grant"),
                           ("A grant of €2.5 million is available.", "€2.5M grant"),
                           ("A grant of $500 200 students can use.", "$500 grant")):
            self.assertEqual(funding(text), want, text)


class RangeTest(unittest.TestCase):
    def test_a_range_keeps_both_ends(self):
        for text in ("Stipend amounts vary from $5,000 to $26,000.",
                     "Stipend amounts generally range between $5,000 and $26,000.",
                     "Stipend amounts are $26,000, $10,000 and $5,000."):
            self.assertEqual(funding(text), "$5,000\u2013$26,000 stipend", text)
        fields = enrich.normalise_funding("$5,000\u2013$26,000 stipend")
        self.assertEqual((fields["funding_amount"], fields["funding_amount_max"]), (5000, 26000))

    def test_two_different_amounts_are_not_a_range(self):
        self.assertEqual(funding("A $5,000 stipend and $500 for travel."), "$5,000 stipend")


def page(body):
    return "<html><body><h1>Summer Research Program</h1>{}</body></html>".format(body)


class StaleDeadlineTest(unittest.TestCase):
    NOW = datetime(2026, 10, 19, tzinfo=timezone.utc)

    def test_more_than_two_years_old_expects_no_cycle(self):
        self.assertFalse(enrich.is_recurring_programme("Apply every year.", date(2014, 6, 1), date(2026, 10, 19)))
        self.assertTrue(enrich.is_recurring_programme("Apply every year.", date(2025, 6, 1), date(2026, 10, 19)))

    def test_old_year_not_stated_in_the_sentence_is_listed_without_hint(self):
        record, _ = research.parse_programme(research.SEEDS[0], page(
            "<p>Summer 2014.</p><p>Applications are open until June 1! Program applications.</p>"), self.NOW)
        self.assertNotIn(record["programme_status"], ("closed", "upcoming"))
        self.assertFalse(record.get("next_cycle_hint"))
        self.assertFalse(record.get("last_deadline"))


class DegreeListTest(unittest.TestCase):
    def test_a_list_of_degrees(self):
        self.assertEqual(levels.named("Enrolled in Associate, Bachelor, Master, or Doctorate degree programs."),
                         [levels.UNDERGRAD, levels.GRAD, levels.PHD])
        self.assertEqual(levels.named("Ask an associate, bachelor parties are not our business."), [])

    def test_a_list_of_degrees_ending_in_doctorate(self):
        self.assertIn(levels.PHD, levels.named("Enrolled in Master, Doctorate, or other courses for a degree program."))

    def test_graduates_enrolled_for_hours(self):
        self.assertIn("grad", level_proof.of_sentence("Graduates must be enrolled in 6 semester hours per term.").all)
        self.assertNotIn("grad", level_proof.of_sentence("Graduates must be enrolled with the alumni office.").all)


if __name__ == "__main__":
    unittest.main()
