"""A served date is the programme's own: one test per rule (offline)."""
import unittest
from datetime import date

from core import fact_owner, deadline_proof as dp

PAGE = "https://example.org/scholarships/acme"
LIST = "https://example.org/apply-for-a-scholarship/"


class Foreign(unittest.TestCase):
    def test_a_country_track_dated_from_another_page(self):
        title = "Acme Scholarship (India)"
        self.assertEqual(fact_owner.foreign(title, PAGE, "Deadline: February 1, 2027.", LIST), fact_owner.OTHER_TRACK)
        self.assertIsNone(fact_owner.foreign(title, PAGE, "India deadline: March 31, 2027.", LIST))
        self.assertIsNone(fact_owner.foreign(title, PAGE, "Deadline: February 1, 2027.", PAGE + "/"))
        self.assertIsNone(fact_owner.foreign("Acme Scholarship", PAGE, "Deadline: February 1, 2027.", LIST))

    def test_a_job_list_page(self):
        args = ("Acme Fellowship", "https://acmefellows.org/", "Apply by January 3.")
        self.assertEqual(fact_owner.foreign(*args, "https://acme.org/careers"), fact_owner.JOB_LISTING)
        self.assertIsNone(fact_owner.foreign(*args, "https://acme.org/careers/fellowship-2027"))
        self.assertIsNone(fact_owner.foreign("Acme Fellowship", "https://acme.org/careers", "Apply by January 3.",
                                             "https://acme.org/careers"))

    def test_judge_serves_no_foreign_date(self):
        owner = ("Acme Scholarship (India)", PAGE)
        self.assertEqual(dp.judge(date(2027, 2, 1), "Deadline: February 1, 2027.", LIST, owner=owner), dp.NOT_OWN)

    def test_graduate_admissions_never_serve_an_undergraduate_programme(self):
        own, grad = "https://u.edu/physics/reu/", "https://u.edu/physics/apply/apply-graduate/index.php"
        self.assertEqual(fact_owner.foreign("REU Physics", own, "Apply by April 15.", grad), fact_owner.ADMISSIONS)
        self.assertTrue(fact_owner.admissions_page("Astronomy REU", own, "https://u.edu/graduate-how-to-apply"))
        self.assertFalse(fact_owner.admissions_page("Graduate Fellowships", own, "https://u.edu/graduate/admissions"))
        self.assertFalse(fact_owner.admissions_page("Acme Scholarship", own, "https://u.edu/graduate/admissions"))
        self.assertFalse(fact_owner.admissions_page("Summer REU", own, "https://u.edu/undergraduate/admissions"))
        self.assertFalse(fact_owner.admissions_page("Summer REU", own, "https://u.edu/admissions/graduate-education/summer-undergraduate"))

    def test_the_date_for_reference_letters(self):
        check = lambda quote: fact_owner.foreign("Acme Program", PAGE, quote, PAGE)
        self.assertEqual(check("March 1, 2027: Deadline for letters of recommendation submitted through the portal."),
                         fact_owner.LETTERS)
        self.assertIsNone(check("Applications and letters of recommendation are due March 1, 2027."))
        self.assertIsNone(check("Forward two letters of recommendation before the application deadline (March 1)."))

    def test_the_date_for_answering_an_offer(self):
        self.assertEqual(fact_owner.foreign("Acme REU", PAGE, "The deadline for accepting or declining our offer is April 15.",
                                            PAGE), fact_owner.OFFER_REPLY)
        self.assertIsNone(fact_owner.foreign("Acme REU", PAGE, "The deadline to apply for an offer is April 15.", PAGE))

    def test_a_call_for_proposals_on_a_student_programme(self):
        quote = "The call for proposal application opened, with a deadline of January 15, 2027."
        self.assertEqual(fact_owner.foreign("Acme Summer Research", PAGE, quote, PAGE), fact_owner.MENTOR_CALL)
        self.assertIsNone(fact_owner.foreign("Acme Research Grant", PAGE, quote, PAGE))


if __name__ == "__main__":
    unittest.main()
