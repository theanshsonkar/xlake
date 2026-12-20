"""core.org_names NAME_RULES 3: the homepage's own copyright line owner, a subdomain label that names a unit of
the organisation, and "Accueil"/"Startseite" as generic title words. Fixtures are the homepages of hosts judged
"no_name" under rules 2 (read 2026-12-20), cut to the parts the rules read."""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import org_names as on  # noqa: E402


def page(title="", og=None, footer="", ld=None):
    head = "<title>%s</title>" % title
    if og:
        head += '<meta property="og:site_name" content="%s">' % og
    if ld:
        head += '<script type="application/ld+json">%s</script>' % ld
    return "<html><head>%s</head><body><main><p>Intro</p></main><footer>%s</footer></body></html>" % (head, footer)


class CopyrightOwnerTest(unittest.TestCase):
    def test_owner_text(self):
        cases = {
            "<p>© 2026 Wyoming Department of Education</p>": "Wyoming Department of Education",
            "<p>Copyright © 2026 Congressional Black Caucus Foundation, Inc</p>": "Congressional Black Caucus Foundation",
            "<p>© 2026 Amgen Foundation, Inc. All rights reserved.</p>": "Amgen Foundation",
            "<p>© 2026 Indian Institute of Technology Hyderabad, Kandi, Sangareddy, Telangana, India</p>":
                "Indian Institute of Technology Hyderabad",
            "<p>© 2026, Max-Planck-Gesellschaft</p>": "Max-Planck-Gesellschaft",
            "<p>© 2026 Herbert Scoville Jr. Peace Fellowship</p>": "Herbert Scoville Jr. Peace Fellowship",
            "<p>Copyright 2026 ASHINAGA</p>": "ASHINAGA",
            "<p>© 2003-2026 Example Society | Privacy</p>": "Example Society",
        }
        for footer, owner in cases.items():
            self.assertEqual(on.copyright_owner(page(footer=footer)), owner, footer)

    def test_not_a_copyright_line(self):
        for footer in ('<a href="/c">Copyright Issues</a>', "<p>Photo © Jane Doe</p>", "<p>©2026</p><a>Web Accessibility</a>",
                       "<p>© 2026</p>", "<p>©2026 All Rights Reserved Alpha Kappa Alpha Foundation</p>"):
            self.assertEqual(on.copyright_owner(page(footer=footer)), "", footer)


class CopyrightNameTest(unittest.TestCase):
    def test_programme_microsite_names_its_organiser(self):
        p = page("Home - Hathaway Scholarship", "Hathaway Scholarship", "<p>© 2026 Wyoming Department of Education</p>")
        self.assertEqual(on.home_name(p, "hathawayscholarship.org"), ("Wyoming Department of Education", "copyright"))

    def test_an_organisation_word_or_the_host(self):
        self.assertEqual(on.home_name(page("Home", footer="<p>© 2026 Amgen Foundation, Inc</p>"), "amgenscholars.com"),
                         ("Amgen Foundation", "copyright"))
        self.assertEqual(on.home_name(page("Home | IIT Hyderabad", footer="<p>© 2026 Indian Institute of Technology "
                                           "Hyderabad, Kandi</p>"), "iith.ac.in"),
                         ("Indian Institute of Technology Hyderabad", "copyright"))
        self.assertEqual(on.home_name(page("あしなが育英会", footer="<p>Copyright 2026 ASHINAGA</p>"), "ashinaga.org"),
                         ("ASHINAGA", "copyright"))

    def test_a_person_brand_or_programme_is_no_organiser(self):
        for footer, host in (("<p>© 2026 Herbert Scoville Jr. Peace Fellowship</p>", "scoville.org"),
                             ("<p>Copyright ©2026 UC Regents</p>", "amgenscholars.berkeley.edu"),
                             ("<p>Copyright 2026 Pickering Foreign Affairs Program</p>", "apply.pickeringfellowship.org"),
                             ("<p>© BIOS Hackathon • Made with love</p>", "bios.notyouraverage.xyz"),
                             ("<p>© 2026 Jane Smith</p>", "examplescholars.org")):
            self.assertIsNone(on.home_name(page("Home", footer=footer), host), footer)

    def test_the_name_another_source_states(self):
        p = page("Home", "Acme Widgets", "<p>© 2026 Acme Widgets</p>")
        self.assertEqual(on.home_name(p, "widgetprize.org"), ("Acme Widgets", "copyright"))

    def test_a_programme_page_never_reads_its_copyright(self):
        p = page("Fellowship", footer="<p>© 2026 Wyoming Department of Education</p>")
        self.assertIsNone(on.page_name(p, "https://hathawayscholarship.org/apply"))


class SubdomainLabelTest(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(on.subdomain_labels("cisl.ucar.edu"), ["cisl"])
        self.assertEqual(on.subdomain_labels("apply.pickeringfellowship.org"), [])
        self.assertEqual(on.subdomain_labels("www.ucar.edu"), [])
        self.assertEqual(on.subdomain_labels("ucar.edu"), [])

    def test_a_unit_named_by_its_subdomain(self):
        self.assertEqual(on.home_name(page("Home | Computational and Information Systems Lab"), "cisl.ucar.edu"),
                         ("Computational and Information Systems Lab", "title"))
        self.assertEqual(on.home_name(page("Homepage | NIAS", "NIAS"), "nias.knaw.nl"), ("NIAS", "og_site_name"))
        self.assertEqual(on.home_name(page("Accueil | ENS"), "ens.psl.eu"), ("ENS", "title"))
        self.assertEqual(on.home_name(page("University of Hawaiʻi Community Colleges"), "uhcc.hawaii.edu"),
                         ("University of Hawaiʻi Community Colleges", "title"))

    def test_a_slogan_or_edition_is_not_a_unit(self):
        self.assertIsNone(on.home_name(page("BIOS Hackathon - Bringing Innovation On-Stage"), "bios.notyouraverage.xyz"))
        self.assertIsNone(on.home_name(page("Mango Hacks 2027"), "mangohacks.ecily.org"))

    def test_generic_home_words(self):
        self.assertIsNone(on.accept("Accueil", "ens.psl.eu"))
        self.assertIsNone(on.accept("Startseite", "kyb.tuebingen.mpg.de"))


class RulesVersionTest(unittest.TestCase):
    def test_no_name_records_of_rules_2_are_due_again(self):
        logo = {"state": "none", "checked_at": "2026-12-19"}
        old = {"state": "no_name", "rules": 2, "retry_after": "2027-02-17", "logo": logo}
        self.assertTrue(on.due(old, date(2026, 12, 20)))
        new = on.next_record(old, "ok", date(2026, 12, 20), "https://x.org/", None, logo)
        self.assertEqual(new["rules"], on.NAME_RULES)
        self.assertFalse(on.due(new, date(2026, 12, 21)))


if __name__ == "__main__":
    unittest.main()
