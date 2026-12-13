import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import admit_boards
from pipeline.admit_boards import is_early_career_posting, is_tech_early_career_posting


def P(title, **meta):
    return SimpleNamespace(title=title, meta=meta)


class EarlyCareerAdmissionTest(unittest.TestCase):
    def test_early_titles(self):
        for t in ("Associate Software Engineer", "Graduate Engineer Trainee",
                  "Analyst - Freshers", "Software Engineering Intern", "Associate",
                  "Apprentice Electrician", "Management Trainee"):
            self.assertTrue(is_early_career_posting(P(t)), t)

    def test_senior_associate_titles_are_not_early(self):
        for t in ("Associate Director", "FSP Associate Director", "Senior Associate",
                  "Principal Site Payments Associate", "Associate Vice President"):
            self.assertFalse(is_early_career_posting(P(t)), t)

    def test_board_level_counts(self):
        self.assertTrue(is_early_career_posting(P("Analyst", level="new_grad")))


class TechEarlyCareerAdmissionTest(unittest.TestCase):
    def test_tech_intern_counts(self):
        for t in ("Software Engineer Intern", "Machine Learning Intern",
                  "Data Engineering Intern", "Graduate Software Engineer"):
            self.assertTrue(is_tech_early_career_posting(P(t)), t)

    def test_non_tech_early_career_does_not_count(self):
        for t in ("Sales Intern", "Marketing Intern", "HR Intern", "Finance Intern"):
            self.assertTrue(is_early_career_posting(P(t)), t)
            self.assertFalse(is_tech_early_career_posting(P(t)), t)

    def test_senior_tech_does_not_count(self):
        self.assertFalse(is_tech_early_career_posting(P("Senior Software Engineer")))

    def test_team_names_the_family_when_title_does_not(self):
        self.assertTrue(is_tech_early_career_posting(P("Summer Intern", team="Software Engineering")))
        self.assertFalse(is_tech_early_career_posting(P("Summer Intern", team="Sales")))

    def test_family_set_is_tech_only(self):
        fams = admit_boards.tech_families()
        for f in ("sde_backend", "ml_ai", "security", "design", "core_engineering"):
            self.assertIn(f, fams)
        for f in ("sales", "finance", "hr_people", "marketing_growth", "other"):
            self.assertNotIn(f, fams)


if __name__ == "__main__":
    unittest.main()
