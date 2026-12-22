"""A "developer" of food, courses or land is not a software role (core.roles)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import roles  # noqa: E402


class NotCodeDeveloper(unittest.TestCase):
    def test_other_developers(self):
        for t in ("Food Developer (f/m/d)", "Courseware Developer", "Relationship Developer", "Real Estate Developer",
                  "Formulation Developer", "Senior Instructional Developer"):
            self.assertNotIn(roles.family_of(t), ("sde_general", "sde_backend", "sde_frontend"), t)

    def test_software_developers_keep_their_family(self):
        for t in ("Developer", "Junior Developer", "Salesforce Developer", "Software Developer - Food Delivery", "ABAP Developer",
                  "Training Platform Software Developer"):
            self.assertEqual(roles.family_of(t), "sde_general", t)


if __name__ == "__main__":
    unittest.main()
