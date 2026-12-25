import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_enrich as enrich  # noqa: E402
from core import apply_label  # noqa: E402
from core.apply_label import foreign, names_other, site_apply  # noqa: E402
from pipeline import rowshape  # noqa: E402
from tests.liveness import lake  # noqa: E402

BIG = ("Global Talent Fund BIG Scholarships", "University of Edinburgh")
PAGE = "https://registryservices.ed.ac.uk/scholarships-and-student-funding/prospective-undergraduates/international-and-eu-students/global"
OTHER = "https://registryservices.ed.ac.uk/scholarships-and-student-funding/current-students/travel-funds/university-travel-funds/aranmore-0"


class NamesOther(unittest.TestCase):
    def test_label_naming_another_programme(self):
        self.assertTrue(names_other("Aranmore Memorial Travelling Scholarships - Application form", BIG))
        self.assertTrue(names_other("Apply for a Federal loan", BIG))

    def test_apply_vocabulary_names_nothing(self):
        for label in ("Apply now", "Application form", "Apply online for the 2027 scholarship", "Start your application"):
            self.assertFalse(names_other(label, BIG), label)

    def test_label_naming_this_programme_or_organiser(self):
        self.assertFalse(names_other("Apply for the Global Talent Fund", BIG))
        self.assertFalse(names_other("Apply to Edinburgh", BIG))
        self.assertFalse(names_other("Apply for BIG Scholarships", BIG))

    def test_initials_and_platform_host(self):
        self.assertFalse(names_other("Apply to RFG", ("Robertson Foundation for Government",)))
        self.assertFalse(names_other("Apply via Handshake", ("Test Fellowship",), "https://app.joinhandshake.com/x"))

    def test_no_subject_cannot_judge(self):
        self.assertFalse(names_other("Aranmore Application form", ()))


class SiteApply(unittest.TestCase):
    def test_university_admissions_page_is_not_the_programme_application(self):
        reu = "https://www.csi.cuny.edu/academics-and-research/departments-programs/computer-science/reu"
        self.assertTrue(site_apply("https://www.csi.cuny.edu/admissions/applying-csi", reu, "REU Computer Science"))
        self.assertTrue(site_apply("https://grad.illinois.edu/admissions/apply-now", "https://grad.illinois.edu/diversity/isrp",
                                   "Illinois Summer Research Program (ISRP)"))
        self.assertTrue(site_apply("https://www.utc.edu/apply", "https://www.utc.edu/arts-and-sciences/reu", "REU Site: Computational Biology"))
        self.assertTrue(site_apply("https://www.unipi.it/index.php/how-to-apply", "https://www.unipi.it/index.php/summer-schools/robotics", "Field Robotics Summer School"))
        self.assertEqual(foreign("Apply to CSI", "https://www.csi.cuny.edu/admissions/applying-csi", reu,
                                 "REU Computer Science", "CUNY College of Staten Island"), "site_apply")

    def test_study_section_apply_page_is_general(self):
        self.assertTrue(site_apply("https://www.imperial.ac.uk/study/apply/",
                                   "https://www.imperial.ac.uk/computing/prospective-students/deepmind-scholars/",
                                   "Imperial Computing DeepMind Scholarships"))
        self.assertFalse(site_apply("https://example.org/fellows/apply", "https://example.org/fellows/about", "Example Fellows"))
        # a study section's apply pages at any depth, on a postgraduate award
        self.assertTrue(site_apply("https://www.imperial.ac.uk/study/apply/undergraduate/process/",
                                   "https://www.imperial.ac.uk/study/fees-and-funding/scholarships-search/msc-x/",
                                   "MSc Computational Biomedicine Bursary"))

    def test_programme_own_apply_pages_kept(self):
        self.assertFalse(site_apply("https://fellowship.mlh.com/apply", "https://fellowship.mlh.com/", "MLH Fellowship"))
        self.assertFalse(site_apply("https://mathreu.uconn.edu/apply/", "https://mathreu.uconn.edu/", "REU Mathematics"))
        self.assertFalse(site_apply("https://www.lancaster.ac.uk/stor-i/apply/", "https://www.lancaster.ac.uk/stor-i/s",
                                    "STOR-i Summer Research Projects"))
        self.assertFalse(site_apply("https://icahn.mssm.edu/education/admissions/graduate-education/summer-undergraduate",
                                    "https://icahn.mssm.edu/x", "Mount Sinai Summer Undergraduate Research Program"))

    def test_programme_own_site(self):
        self.assertFalse(site_apply("https://pdsoros.org/apply", "https://pdsoros.org/fellowship",
                                    "Paul & Daisy Soros Fellowships for New Americans"))
        self.assertFalse(site_apply("https://www.msc-waves.eu/admissions/how-to-apply", "https://www.msc-waves.eu/",
                                    "Erasmus Mundus scholarships: Joint MSc Water Vulnerability"))

    def test_form_link_with_query_and_links_under_the_official_page_kept(self):
        self.assertFalse(site_apply("https://apply.scripps.edu/apply/?sr=d7", "https://education.scripps.edu/surf", "Scripps SURF"))
        self.assertFalse(site_apply("https://x.edu/admissions/summer/apply", "https://x.edu/admissions/summer", "Summer Thing"))

    def test_deep_programme_path_is_not_site_wide(self):
        self.assertFalse(site_apply("https://science.osti.gov/wdts/cci/How-to-Apply", "https://science.osti.gov/wdts/cci",
                                    "DOE Community College Internships"))


class Extraction(unittest.TestCase):
    def test_menu_link_to_other_scheme_is_not_the_application(self):
        links = [("Aranmore Memorial Travelling Scholarships - Application form", OTHER)]
        self.assertIsNone(enrich.find_application_link(links, PAGE, name=BIG[0], org=BIG[1]))
        # Without a subject the old behaviour stays.
        self.assertEqual(enrich.find_application_link(links, PAGE)[1], OTHER)

    def test_own_apply_link_kept(self):
        links = [("Aranmore Memorial Travelling Scholarships - Application form", OTHER),
                 ("Apply now", "https://registryservices.ed.ac.uk/apply-big")]
        self.assertEqual(enrich.find_application_link(links, PAGE, name=BIG[0], org=BIG[1])[1],
                         "https://registryservices.ed.ac.uk/apply-big")


class Serving(unittest.TestCase):
    def row(self, label):
        return lake({"record_type": "programme", "category": "scholarship", "programme_id": "big",
                     "programme_name": BIG[0], "title": BIG[0], "organizer": BIG[1],
                     "official_url": PAGE, "application_url": OTHER, "deadline": "2027-03-31",
                     "is_live": True, "programme_status": "open",
                     "last_checked_at": "2026-12-16T09:11:21+00:00",
                     "official_evidence": {"application_url": {"quote": label, "url": OTHER}}})

    def test_stored_link_whose_label_names_another_programme_falls_back_to_official_page(self):
        std = rowshape.to_standard(self.row("Aranmore Memorial Travelling Scholarships - Application form"))
        self.assertEqual(std["apply_url"], PAGE)

    def test_proof_never_quotes_a_refused_apply_link(self):
        row = self.row("Aranmore Memorial Travelling Scholarships - Application form")
        row["official_evidence"]["application"] = {"quote": "Aranmore Memorial Travelling Scholarships - Application form",
                                                   "url": OTHER}
        row["official_evidence"]["official_page"] = {"quote": "Global Talent Fund BIG Scholarships are open.", "url": PAGE}
        std = rowshape.to_standard(row)
        self.assertEqual(std["proof"]["url"], PAGE)
        self.assertNotIn("Aranmore", std["proof"]["quote"])

    def test_stored_link_with_plain_label_kept(self):
        std = rowshape.to_standard(self.row("Apply now"))
        self.assertEqual(std["apply_url"], OTHER)

    def test_function_keeps_old_behaviour_without_name(self):
        self.assertEqual(rowshape.programme_apply_url(OTHER, PAGE), OTHER)

    def test_site_admissions_link_falls_back_without_a_label(self):
        reu = "https://www.csi.cuny.edu/x/reu"
        self.assertEqual(rowshape.programme_apply_url("https://www.csi.cuny.edu/admissions/applying-csi", reu, None,
                                                      "REU Computer Science", "CUNY"), reu)


class ForeignAddress(unittest.TestCase):
    PAGE = "https://mila.example/en/education/summer-school-in-responsible-ai"

    def test_an_address_naming_another_programme(self):
        self.assertEqual(apply_label.foreign("Apply now", "https://mila.example/en/ventures/venture-scientist-bootcamp",
                                             self.PAGE, "Summer School in Responsible AI", "Mila"), "names_other_address")

    def test_own_pages_forms_and_portals_are_kept(self):
        for href in ("https://mila.example/en/apply/responsible-ai-scholarship",
                     "https://mila.example/online-fellowship-administration-portals/",
                     "https://forms.example/venture-scientist-bootcamp"):
            self.assertFalse(apply_label.names_other_address(href, self.PAGE, "Summer School in Responsible AI", "Mila"),
                             href)
        self.assertFalse(apply_label.names_other_address("https://mila.example/en/domestic-undergraduate-scholarships",
                                                         self.PAGE, "Summer School in Responsible AI", "Mila"))

    def test_graduate_admissions_for_an_undergraduate_programme(self):
        page = "https://x.example/academics/undergraduate/sure/"
        self.assertEqual(apply_label.foreign("Apply", "https://x.example/robotics/graduate-how-to-apply", page,
                                             "Robotics SURE", "X"), "admissions")


if __name__ == "__main__":
    unittest.main()


class SiteName(unittest.TestCase):
    """An organiser stored as a hostname takes the site's own og:site_name."""

    def test_site_name_from_official_page(self):
        meta = {"meta": {"og:site_name": "Amazon Science"}}
        self.assertEqual(enrich.page_site_name(meta, "https://www.amazon.science/x"), "Amazon Science")

    def test_never_from_platform_or_generic(self):
        self.assertIsNone(enrich.page_site_name({"meta": {"og:site_name": "Google Docs"}}, "https://docs.google.com/x"))
        self.assertIsNone(enrich.page_site_name({"meta": {"og:site_name": "Home"}}, "https://x.org/"))
        self.assertIsNone(enrich.page_site_name({"meta": {"og:site_name": "x.org"}}, "https://x.org/"))
        self.assertIsNone(enrich.page_site_name({"meta": {"og:site_name": "Unstop"}}, "https://x.org/"))

    def test_served_org_prefers_site_name_over_hostname(self):
        row = lake({"record_type": "programme", "category": "fellowship", "programme_id": "a",
                    "programme_name": "Amazon AI PhD Fellowship", "organizer": "amazon.science",
                    "site_name": "Amazon Science", "official_url": "https://www.amazon.science/x",
                    "is_live": True, "programme_status": "open", "last_checked_at": "2026-12-16T09:11:21+00:00"})
        self.assertEqual(rowshape.to_standard(row)["org"], "Amazon Science")
