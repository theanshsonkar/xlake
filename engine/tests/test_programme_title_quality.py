"""A programme title must name a programme: not only its organisation ("Cornell", a hub's
link text for cs.cornell.edu) and not a navigation / index page title ("Careers",
"Fellowship Opportunities"). Fixed from the official page's own headings when they name
the programme, else withheld (the row stays in the lake)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import page_subject, serving_quality as sq  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402
from pipeline.rowshape import to_standard  # noqa: E402
from test_sync_d1 import prog  # noqa: E402

HUB = "https://www.cs.cornell.edu/phd/current-students/fellowship-opportunities"


def cornell(**kw):
    """The served row of 2026-12-13: hub seed named by its link text, organiser = host."""
    r = prog("hub-cornell", programme_name="Cornell", organizer="cs.cornell.edu", official_url=HUB,
             application_url="https://gradschool.cornell.edu/admissions/apply-now/")
    r.update(kw)
    return r


class OrgNameTitleTest(unittest.TestCase):
    def test_org_only_titles(self):
        self.assertTrue(sq.org_name_title("Cornell", "cs.cornell.edu", HUB))
        self.assertTrue(sq.org_name_title("Cornell University", "Cornell University"))
        self.assertTrue(sq.org_name_title("Cornell University", None, "https://www.cornell.edu/"))
        self.assertTrue(sq.org_name_title("Stanford", "Stanford University", "https://stanford.edu"))
        self.assertTrue(sq.org_name_title("KAUST", "admissions.kaust.edu.sa"))
        self.assertTrue(sq.org_name_title("Microsoft", "microsoft.com"))

    def test_programme_names_kept(self):
        self.assertFalse(sq.org_name_title("Cornell Tech Fellowship", "cs.cornell.edu", HUB))
        self.assertFalse(sq.org_name_title("Echoing Green", "Echoing Green", "https://echoinggreen.org"))
        self.assertFalse(sq.org_name_title("Chevening", "Chevening", "https://www.chevening.org"))
        self.assertFalse(sq.org_name_title("Season of KDE", "season.kde.org", "https://season.kde.org"))
        self.assertFalse(sq.org_name_title("Meta University", "Meta", "https://meta.com"))
        self.assertFalse(sq.org_name_title("Rhodes Trust", None, "https://rhodeshouse.ox.ac.uk"))
        self.assertFalse(sq.org_name_title("", "cs.cornell.edu"))


class GenericTitleTest(unittest.TestCase):
    def test_navigation_and_index_titles(self):
        for t in ("Home", "Apply", "Overview", "Opportunities", "Careers", "Jobs", "News", "How to Apply",
                  "Admissions", "Page not found", "Just a moment...", "Scholarships", "Fellowship Opportunities",
                  "Fellowships & Funding", "Graduate Fellowships", "Student Opportunities"):
            self.assertEqual(sq.title_gate(t), "generic_title", t)

    def test_real_names_kept(self):
        for t in ("Research Fellowship", "Rhodes Scholarship", "Summer Research Program",
                  "Knight-Hennessy Scholars", "Google PhD Fellowship", "Research Experience for Undergraduates"):
            self.assertIsNone(sq.title_gate(t), t)


class ServingTest(unittest.TestCase):
    def test_withheld_without_a_better_name(self):
        self.assertEqual(ps.quality_reason(cornell()), sq.ORG_NAME_TITLE)

    def test_fixed_from_the_stored_page_headings(self):
        r = cornell(page_subject={"title": "Fellowships | Cornell Computer Science",
                                  "h1": "Cornell CS Graduate Fellowship"})
        self.assertIsNone(ps.quality_reason(r))
        self.assertEqual(to_standard(r)["title"], "Cornell CS Graduate Fellowship")

    def test_index_heading_is_no_name(self):
        r = cornell(page_subject={"title": "Fellowship Opportunities | Cornell", "h1": "Fellowship Opportunities"})
        self.assertEqual(ps.quality_reason(r), sq.ORG_NAME_TITLE)

    def test_redirected_page_headings_are_not_used(self):
        r = cornell(page_subject={"title": "", "h1": "Other Fellowship", "final_url": "https://other.org/x"})
        self.assertIsNone(page_subject.stored_name(r))
        self.assertEqual(ps.quality_reason(r), sq.ORG_NAME_TITLE)

    def test_generic_title_fixed_from_headings(self):
        r = prog("g", programme_name="Overview", page_subject={"title": "", "h1": "Horizon Fellowship"})
        self.assertIsNone(ps.quality_reason(r))
        self.assertEqual(to_standard(r)["title"], "Horizon Fellowship")
        self.assertEqual(ps.quality_reason(prog("g2", programme_name="Careers")), "generic_title")

    def test_url_title_named_from_stored_headings(self):
        r = prog("u", programme_name="www.example.org/programs/ugsp",
                 page_subject={"title": "", "h1": "Undergraduate Scholarship Program"})
        self.assertIsNone(ps.quality_reason(r))
        self.assertEqual(to_standard(r)["title"], "Undergraduate Scholarship Program")
        self.assertEqual(ps.quality_reason(prog("u2", programme_name="www.example.org/programs/ugsp")), "title_is_url")

    def test_org_named_startup_programme_kept(self):
        r = prog("s", category="startup-founder", opportunity_type="programme", programme_name="Startl",
                 organizer="startl.org", official_url="https://startl.org/")
        self.assertNotEqual(ps.quality_reason(r), sq.ORG_NAME_TITLE)

    def test_a_named_row_is_unchanged(self):
        r = prog("n", programme_name="Cornell Tech Fellowship", organizer="cs.cornell.edu", official_url=HUB,
                 page_subject={"title": "", "h1": "Something Else Fellowship"})
        self.assertEqual(to_standard(r)["title"], "Cornell Tech Fellowship")


class ReadTimeNameTest(unittest.TestCase):
    def test_seed_name_replaced_from_the_page(self):
        html = "<title>Fellowships | Cornell CS</title><h1>Cornell CS Graduate Fellowship</h1>"
        self.assertEqual(page_subject.name_for_generic_seed("Cornell", html, "cs.cornell.edu", HUB),
                         "Cornell CS Graduate Fellowship")

    def test_no_heading_name_keeps_the_seed_name(self):
        html = "<title>Cornell University</title><h1>Welcome</h1>"
        self.assertEqual(page_subject.name_for_generic_seed("Cornell", html, "cs.cornell.edu", HUB), "Cornell")

    def test_url_link_text_replaced_from_the_page(self):
        html = "<title>UGSP | NIH</title><h1>Undergraduate Scholarship Program (UGSP)</h1>"
        self.assertEqual(page_subject.name_for_generic_seed("www.training.nih.gov/programs/ugsp", html, "nih.gov"),
                         "Undergraduate Scholarship Program (UGSP)")
        # a bare domain is a site's brand, not link text: left to the serving gate
        self.assertEqual(page_subject.name_for_generic_seed("Research.gov", "<h1>Grants Management Program</h1>", "nsf"),
                         "Research.gov")
        self.assertFalse(page_subject.needs_name("100X.VC"))

    def test_named_seed_untouched(self):
        html = "<h1>Other Fellowship</h1>"
        self.assertEqual(page_subject.name_for_generic_seed("Horizon Fellowship", html, "x.org"),
                         "Horizon Fellowship")


if __name__ == "__main__":
    unittest.main()
