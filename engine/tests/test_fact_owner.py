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



class OtherSteps(unittest.TestCase):
    def other(self, quote, day, title="Summer Undergraduate Research Program"):
        return fact_owner.after_applying(quote, day, None, title)

    def test_team_leaders_and_staff(self):
        self.assertTrue(self.other("Team Leader applications are due on 12 January 2027.", date(2027, 1, 12), "Student Volunteers"))
        self.assertTrue(self.other("After the 12 January 2027 Team Leader application deadline, we review.", date(2027, 1, 12),
                                   "Student Volunteers"))
        self.assertFalse(self.other("Team Leader applications are due on 12 January 2027.", date(2027, 1, 12), "Team Leader Award"))
        self.assertFalse(self.other("Student applications are due on 9 February 2027.", date(2027, 2, 9)))

    def test_faculty_openings_beside_internships(self):
        quote = "Faculty positions close on 3 March 2027."
        self.assertFalse(self.other(quote, date(2027, 3, 3), "Visiting Faculty Fellowship"))
        self.assertTrue(self.other("Faculty applications are due 3 March 2027.", date(2027, 3, 3)))

    def test_non_binding_steps(self):
        self.assertTrue(self.other("Pre-registration closes: March 23, 2027.", date(2027, 3, 23)))
        self.assertFalse(self.other("Registration closes: March 23, 2027.", date(2027, 3, 23)))

    def test_the_day_the_money_must_be_spent(self):
        day = date(2027, 4, 23)
        self.assertTrue(self.other("All grant funds must be spent and documentation submitted before April 23, 2027.", day))
        self.assertFalse(self.other("Apply for grant funds before April 23, 2027.", day))
        self.assertFalse(self.other("Funds are spent on travel. Apply by April 23, 2027.", day))



class LaterPhase(unittest.TestCase):
    def test_a_later_phase_is_for_those_already_in(self):
        for quote, title, want in (("Jan 21, 2027. Deadline for Phase II.", "Tools Competition", True),
                                   ("Phase 2 deadline: Jan 21, 2027.", "Tools Competition", True),
                                   ("Phase II deadline: Jan 21, 2027.", "SBIR Phase II Matching Grant", False),
                                   ("Phase 1 deadline: Jan 21, 2027.", "Tools Competition", False)):
            self.assertEqual(fact_owner.after_applying(quote, date(2027, 1, 21), "https://x.org/", title), want, quote)


class SiteBanner(unittest.TestCase):
    QUOTE = "Round 2 deadline: January 6."
    PAGE = "Applications for the Rice MBA are open. " + QUOTE + " Apply Today. Veterans Business Battle."

    def test_banner_of_another_programme(self):
        self.assertTrue(fact_owner.other_programmes_banner(self.PAGE, self.QUOTE, "Veterans Business Battle"))
        self.assertFalse(fact_owner.other_programmes_banner(self.PAGE, self.QUOTE, "Rice MBA Scholarship"))

    def test_said_again_in_the_page_itself(self):
        self.assertFalse(fact_owner.other_programmes_banner(self.PAGE + " Our dates. " + self.QUOTE, self.QUOTE, "Veterans Business Battle"))
        self.assertFalse(fact_owner.other_programmes_banner("Applications for the fellowship are open. " + self.QUOTE, self.QUOTE, "Veterans Battle"))

    def test_a_sibling_programme_is_open(self):
        for quote, want in (("Applications are open for the second edition of Fit 4 Scale.", True),
                            ("Applications are open for the second edition of Fit 4 Start.", False),
                            ("Applications are open for Fit 4 2027.", False), ("Applications are open for the spring cohort.", False)):
            self.assertEqual(fact_owner.opens_sibling("Fit 4 Start", quote), want, quote)


if __name__ == "__main__":
    unittest.main()
