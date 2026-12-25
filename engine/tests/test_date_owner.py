"""A served date is the programme's own: one test per rule (offline)."""
import unittest
from datetime import date

from core import date_owner, deadline_proof as dp

PAGE = "https://example.org/scholarships/acme"
LIST = "https://example.org/apply-for-a-scholarship/"


class Foreign(unittest.TestCase):
    def test_a_country_track_dated_from_another_page(self):
        title = "Acme Scholarship (India)"
        self.assertEqual(date_owner.foreign(title, PAGE, "Deadline: February 1, 2027.", LIST), date_owner.OTHER_TRACK)
        self.assertIsNone(date_owner.foreign(title, PAGE, "India deadline: March 31, 2027.", LIST))
        self.assertIsNone(date_owner.foreign(title, PAGE, "Deadline: February 1, 2027.", PAGE + "/"))
        self.assertIsNone(date_owner.foreign("Acme Scholarship", PAGE, "Deadline: February 1, 2027.", LIST))

    def test_a_job_list_page(self):
        args = ("Acme Fellowship", "https://acmefellows.org/", "Apply by January 3.")
        self.assertEqual(date_owner.foreign(*args, "https://acme.org/careers"), date_owner.JOB_LISTING)
        self.assertIsNone(date_owner.foreign(*args, "https://acme.org/careers/fellowship-2027"))
        self.assertIsNone(date_owner.foreign("Acme Fellowship", "https://acme.org/careers", "Apply by January 3.",
                                             "https://acme.org/careers"))

    def test_an_entrance_test_date(self):
        title = "Acme University Scholarships"
        self.assertEqual(date_owner.foreign(title, PAGE, "Design Entrance Test deadline: 1 January 2027", PAGE),
                         date_owner.ENTRANCE_TEST)
        self.assertIsNone(date_owner.foreign("Acme Research Fellowships", PAGE,
                                             "Fellowship Entrance Examination last date 30.12.2026", PAGE))

    def test_judge_serves_no_foreign_date(self):
        owner = ("Acme Scholarship (India)", PAGE)
        self.assertEqual(dp.judge(date(2027, 2, 1), "Deadline: February 1, 2027.", LIST, owner=owner), dp.NOT_OWN)


if __name__ == "__main__":
    unittest.main()
