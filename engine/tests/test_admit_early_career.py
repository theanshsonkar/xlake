import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.admit_boards import is_early_career_posting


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


if __name__ == "__main__":
    unittest.main()
