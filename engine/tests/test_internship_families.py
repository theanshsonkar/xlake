"""Internships are served in every role family; full-time jobs stay tech-only."""

import unittest

from core import roles, serving_stats
from pipeline import publish_supabase as ps


def _row(title, **over):
    row = {"title": title, "company": "Acme", "platform": "lever", "company_slug": "acme",
           "url": "https://jobs.lever.co/acme/1", "status": "open"}
    row.update(over)
    return row


class ServedFamilyTest(unittest.TestCase):
    def test_one_rule(self):
        for fam in ("marketing_growth", "finance", "design_ux", "operations_supply", "sales"):
            self.assertTrue(roles.served_family(fam, internship=True, title="Summer Intern"), fam)
            self.assertFalse(roles.served_family(fam), fam)
        for fam in (None, "other", "sde_backend"):
            self.assertTrue(roles.served_family(fam), fam)

    def test_gate(self):
        for title in ("Marketing Intern", "Finance Intern", "Program Manager Intern", "Sales Engineer Intern"):
            self.assertFalse(ps._non_tech_job(_row(title, is_internship=True)), title)
        self.assertTrue(ps._non_tech_job(_row("Marketing Manager")))

    def test_no_internship(self):
        for title in ("Internship Talent Community", "Summer Internship - General Application",
                      "Manager, Intern Programs", "Internship Program Coordinator", "Supervisor of Interns",
                      "Early Careers Recruiter (Internships)"):
            self.assertTrue(ps._non_tech_job(_row(title, is_internship=True)), title)


class SolutionsTest(unittest.TestCase):
    def test_solutions_architects_and_engineers_are_technical(self):
        for title in ("Solutions Architect Intern", "Solutions Engineer Intern", "Solution Architect",
                      "Associate Solutions Engineer"):
            self.assertIn(roles.family_of(title), roles.TECH_FAMILIES, title)

    def test_sales_titles_stay_sales(self):
        for title in ("Sales Engineer Intern", "Presales Solutions Engineer", "Solutions Consultant"):
            self.assertEqual(roles.family_of(title), "sales", title)


class StatsTest(unittest.TestCase):
    def test_only_the_jobs_db_is_counted_tech_only(self):
        self.assertIn("family IN", serving_stats.count_sql("jobs"))
        self.assertNotIn("family IN", serving_stats.count_sql("internships"))


if __name__ == "__main__":
    unittest.main()
