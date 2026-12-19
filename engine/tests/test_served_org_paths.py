"""Every path that writes a served ``org`` gives an organiser's name, never a board key, a bare ATS or site
host, or a board's page title with no name in it (rows served on 2026-12-19 named in comments)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import jobmeta  # noqa: E402
from core import org_names as on  # noqa: E402
from crawler import pagerow  # noqa: E402
from pipeline import org_names as org_names_pipe  # noqa: E402
from pipeline import rowshape  # noqa: E402
from tests.liveness import lake  # noqa: E402

BOARD_KEYS = ("amadeus.wd502.myworkdayjobs.com|amadeus|jobs", "fa-evlj-saasfaprod1.fa.ocs.oraclecloud.com|CX_1001",
              "albemarle|albemarle.com", "acme.wd5.myworkdayjobs.com")


class BoardTitleNameTest(unittest.TestCase):
    def test_board_titles_served_as_employers(self):
        cases = {
            "Rubrik Job Board": "Rubrik", "ATOMS Careers page": "ATOMS", "Careers at Eucalyptus": "Eucalyptus",
            "Careers at Enpro Industries": "Enpro Industries", "TPG Careers Page": "TPG", "Kaseya Careers": "Kaseya",
            "Admios Jobs": "Admios", "Five Rings LLC - Careers": "Five Rings LLC", "Careers at Tide": "Tide",
            "CarGurus Early Careers": "CarGurus", "DRW - University Jobs": "DRW", "AON3D Careers": "AON3D",
            "Businessolver - Invitation Only Job Board": "Businessolver",
        }
        for raw, name in cases.items():
            self.assertEqual(jobmeta.board_title_name(raw), name, raw)
            self.assertEqual(jobmeta.real_company(raw), name, raw)

    def test_title_with_no_employer_is_empty(self):
        for raw in ("Student Program Job Board", "Careers", "Job Board", "University Jobs"):
            self.assertEqual(jobmeta.real_company(raw), "", raw)

    def test_real_names_with_board_words_are_kept(self):
        for raw in ("Singapore Tourism Board", "Ministry of Jobs", "Jobs for the Future", "Steve Jobs Archive",
                    "National Careers Service", "AB InBev | Growth Group", "U.S. Bank", "Hearst"):
            self.assertEqual(jobmeta.real_company(raw), raw, raw)

    def test_a_name_that_is_the_board_tenant_or_domain_is_the_employers_own(self):
        self.assertEqual(jobmeta.real_company("Ace IT Careers", labels=("aceitcareers",)), "Ace IT Careers")
        self.assertEqual(jobmeta.real_company("Ace IT Careers"), "Ace IT")


class JobOrgTest(unittest.TestCase):
    def job(self, **kw):
        r = {"title": "Software Engineer Intern", "url": "https://job-boards.greenhouse.io/rubrik/jobs/8345283",
             "platform": "greenhouse", "token": "rubrik", "lifecycle": "live"}
        r.update(kw)
        return rowshape.map_job(r)

    def test_board_key_or_ats_host_is_never_the_employer(self):
        for key in BOARD_KEYS:
            self.assertIsNone(self.job(company_display_name=key, company_name=key)["org"], key)

    def test_board_page_title_gives_the_employer(self):
        self.assertEqual(self.job(company_name="Rubrik Job Board")["org"], "Rubrik")
        self.assertEqual(self.job(company_display_name="Careers at Tide", token="tide")["org"], "Tide")
        self.assertIsNone(self.job(company_name="Student Program Job Board", token="studentprogram")["org"])

    def test_name_equal_to_tenant_or_domain_kept(self):
        got = self.job(company_display_name="Ace IT Careers", token="ace-it", company_domain="aceitcareers.com")
        self.assertEqual(got["org"], "Ace IT Careers")


class ProgrammeOrgTest(unittest.TestCase):
    def prog(self, **kw):
        r = {"record_type": "programme", "category": "fellowship", "programme_id": "fellowships-hub-x",
             "programme_name": "Hearst Journalism Fellowship", "official_url": "https://hearstfellowships.com/"}
        r.update(kw)
        return lake(r)

    def test_bare_host_is_never_served(self):
        # programme:fellowships-hub-hearstfellowships-com-586f92 was served with org "hearstfellowships.com"
        for host in ("hearstfellowships.com", "gcamerica.org", "landing.hostkey.com", "tigpsip.apps.sinica.edu.tw",
                     "connect.wooster.edu"):
            self.assertIsNone(rowshape.to_standard(self.prog(organizer=host))["org"], host)
            self.assertEqual(rowshape.programme_org_or_host(self.prog(organizer=host)), host)

    def test_org_names_still_asks_the_host(self):
        self.assertEqual(org_names_pipe.needs_name(self.prog(organizer="gcamerica.org",
                                                             official_url="https://www.gcamerica.org/x")),
                         "gcamerica.org")

    def test_stated_name_served(self):
        r = self.prog(organizer="gcamerica.org", official_url="https://www.gcamerica.org/x",
                      organizer_name={"name": "The Garden Club of America", "source": "home_title"})
        self.assertEqual(rowshape.to_standard(r)["org"], "The Garden Club of America")

    def test_board_key_and_board_title_never_served(self):
        self.assertIsNone(rowshape.to_standard(self.prog(organizer=BOARD_KEYS[0]))["org"])
        self.assertEqual(rowshape.to_standard(self.prog(organizer="Careers at Acme"))["org"], "Acme")


class HackathonOrgTest(unittest.TestCase):
    def hack(self, **kw):
        r = {"record_type": "hackathon", "hackathon_id": "hackathon:https://almadenhacks.com", "title": "Almaden Hacks",
             "url": "https://almadenhacks.com", "official_url": "https://almadenhacks.com", "lifecycle": "live"}
        r.update(kw)
        return r

    def test_source_stated_organiser_fills_org(self):
        # MLH runs Global Hack Week itself: on its own host its name is the organiser; on an event's own
        # site an MLH listing states no organiser, so the event's site names it (``organizer_name``)
        ghw = self.hack(organizer="Major League Hacking", url="https://ghw.mlh.io/", official_url="https://ghw.mlh.io/")
        self.assertEqual(rowshape.hackathon_org(ghw), "Major League Hacking")
        self.assertIsNone(rowshape.hackathon_org(self.hack(organizer="Major League Hacking")))
        self.assertEqual(rowshape.hackathon_org(self.hack(organizer="UofT Hacks")), "UofT Hacks")

    def test_own_site_name_fills_org(self):
        # hackathon:https://almadenhacks.com: its own site states "Almaden Hacks" (og:site_name)
        r = self.hack(organizer_name={"name": "Almaden Hacks", "source": "home_og_site_name"})
        self.assertEqual(rowshape.hackathon_org(r), "Almaden Hacks")
        self.assertEqual(org_names_pipe.needs_name(self.hack()), "almadenhacks.com")
        self.assertEqual(org_names_pipe.needs_name(self.hack(organizer="UofT Hacks")), "")

    def test_host_or_board_key_is_never_org(self):
        for raw in ("almadenhacks.com", BOARD_KEYS[0], "Devpost"):
            self.assertIsNone(rowshape.hackathon_org(self.hack(organizer=raw)), raw)


class OtherPathsTest(unittest.TestCase):
    def test_contribution_org(self):
        r = {"record_type": "contribution", "organizer": BOARD_KEYS[0], "url": "https://github.com/a/b/issues/1"}
        self.assertIsNone(rowshape.map_contribution(r)["org"])
        r["organizer"] = "matrix-org/matrix.org"  # a repository name, not a host
        self.assertEqual(rowshape.map_contribution(r)["org"], "matrix-org/matrix.org")

    def test_crawler_page_org(self):
        rec = {"final_url": "https://example.org/fellowship", "outcome": "ok", "type_guess": "fellowship",
               "title": "Example Fellowship", "organiser": "example.org"}
        self.assertIsNone(pagerow.to_row(rec)["org"])
        rec["organiser"] = "Careers at Example"
        self.assertEqual(pagerow.to_row(rec)["org"], "Example")
        rec["organiser"] = "Example Foundation"
        self.assertEqual(pagerow.to_row(rec)["org"], "Example Foundation")


class HostNameRulesTest(unittest.TestCase):
    def test_leading_initials_then_words(self):
        # gcamerica.org's homepage title states "The Garden Club of America"
        self.assertEqual(on.accept("The Garden Club of America", "www.gcamerica.org"), "The Garden Club of America")
        self.assertIsNone(on.accept("The Garden Club of Europe", "www.gcamerica.org"))

    def test_whole_registrable_domain_run_together(self):
        self.assertEqual(on.accept("Bitcamp", "bit.camp"), "Bitcamp")

    def test_programme_name_is_not_the_organiser(self):
        # hearstfellowships.com's title is the programme's name: no organiser is stated, so org stays empty
        self.assertIsNone(on.accept("Hearst Journalism Fellowship | Register Today!", "hearstfellowships.com"))

    def test_no_name_judged_by_older_rules_is_due_again(self):
        from datetime import date
        old = {"state": "no_name", "checked_at": "2026-12-19", "retry_after": "2027-02-17", "logo": {"state": "none"}}
        self.assertTrue(on.due(old, date(2026, 12, 20)))
        new = on.next_record(None, "ok", date(2026, 12, 20), "https://x/", logo={"state": "none"})
        self.assertEqual(new["rules"], on.NAME_RULES)
        self.assertFalse(on.due(new, date(2026, 12, 21)))


if __name__ == "__main__":
    unittest.main()
