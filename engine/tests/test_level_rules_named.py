"""Study-level and pot-total rules for programmes, one test per rule (offline)."""
import unittest

from categories import stored_facts
from core import fact_quotes, levels

URL = "https://example.org/award"


def named_row(name, **extra):
    return dict({"programme_id": "p", "programme_name": name, "official_url": URL, "official_evidence": {}}, **extra)


class NameLevel(unittest.TestCase):
    def test_row_with_no_level_takes_the_one_its_name_states(self):
        row = named_row("REU Site: Atmospheric Measurement")
        self.assertEqual(stored_facts.rejudge([row])["levels_named"], 1)
        self.assertEqual(row["levels"], ["undergraduate"])
        self.assertEqual(row["official_evidence"]["level"], {"quote": row["programme_name"], "url": URL})

    def test_stated_level_and_silent_name_are_left(self):
        kept, silent = named_row("PhD Scholarships", levels=["graduate"]), named_row("Example Award")
        self.assertEqual(stored_facts.rejudge([kept, silent])["levels_named"], 0)
        self.assertEqual(kept["levels"], ["graduate"])
        self.assertNotIn("levels", silent)

    def test_the_level_a_programme_leads_to_is_not_the_applicants(self):
        self.assertEqual(levels.of_name("Predoctoral to Postdoctoral Fellow Transition Award"), [])
        self.assertEqual(levels.of_name("Postbaccalaureate to PhD Program"), [])
        self.assertEqual(levels.of_name("MD-PhD Summer Undergraduate Research Fellowship"), ["undergraduate"])
        self.assertEqual(levels.of_name("Individual Predoctoral Fellowships for M.D./Ph.D. students"), ["phd"])


class SentenceRules(unittest.TestCase):
    def test_who_mentors_is_not_who_applies(self):
        self.assertEqual(levels.named("Interns receive day-to-day mentorship from a graduate student, postdoc, or other lab member."), [])

    def test_masters_by_research_and_ms_beside_phd(self):
        self.assertEqual(levels.named("Applications are invited from Masters by Research or PhD students."), ["graduate", "phd"])
        self.assertEqual(levels.named("Applications to our PhD and MS programs are accepted."), ["graduate", "phd"])

    def test_awarded_to_a_student_is_about_applying(self):
        quote = ("Awarded on the basis of financial need to a campus student who is a graduate of a local high school "
                 "and is beginning an undergraduate degree program.")
        self.assertEqual(levels.statement(quote)[0], ["undergraduate"])

    def test_type_of_course_box(self):
        self.assertEqual(levels.boxed("Type of Course: Undergraduate")[0], ["undergraduate"])


class SpreadSum(unittest.TestCase):
    def test_a_years_sum_over_many_awards_is_no_one_persons_amount(self):
        for quote in ("Each year, the society offers up to USD 40K in scholarships and awards to students.",
                      "The association offers scholarships and grants worth more than $20,000 every year."):
            self.assertTrue(fact_quotes.is_org_total(quote), quote)

    def test_one_recipients_amount_stays(self):
        for quote in ("International students can receive up to $70,000 in scholarships.",
                      "Two scholarships valued at $4,000 each are on offer every year."):
            self.assertFalse(fact_quotes.is_org_total(quote), quote)


if __name__ == "__main__":
    unittest.main()
