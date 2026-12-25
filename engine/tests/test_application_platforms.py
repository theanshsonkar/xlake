"""Application platforms (AcademicWorks, SurveyMonkey Apply, Submittable, ...): an apply link only,
never the official page, organisation or logo; underscore login paths (offline)."""
import os
import sys
import unittest
from collections import Counter
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators as A, jobmeta, seed_filters, serving_quality as Q  # noqa: E402
from pipeline import export_d1 as ex, publish_supabase as ps, reference_doc as rd, rowshape, sync_d1  # noqa: E402
from tests.liveness import lake  # noqa: E402

TODAY = date(2026, 12, 8)
CBCF_PAGE = "https://www.cbcfinc.org/scholarships/example-scholarship/"
CBCF_APPLY = "https://cbcfinc.academicworks.com/opportunities/1234"


def seed_row(name, url, organizer=None):
    """A lake row as a hub seed on a platform host produces it (organizer = the portal host)."""
    host = A.host_of(url)
    return lake({"record_type": "programme", "category": "fellowship", "programme_id": "hub-" + name[:20],
                 "programme_name": name, "title": name, "organizer": organizer or host,
                 "official_url": url, "lifecycle": "open", "programme_status": "open",
                 "deadline": "2027-02-01", "last_checked_at": "2026-12-06T00:00:00+00:00"})


# The five rows served live from *.academicworks.com hub seeds (fellowships, 2026-12-13).
SIGN_IN_ROWS = [
    ("June Roberts Theater & Dale/Cathryn Cates Biology - Freshman/Sophomore Awards",
     "https://bgsu.academicworks.com/users/sign_in"),
    ("Bill and Geri Harbeke Agricultural Scholarship - Sophomore Award",
     "https://colostate.academicworks.com/users/sign_in"),
    ("J. D. and Marge Vance Scholarship - Initial Sophomore Marketing Award, 2027-2028",
     "https://ucmo.academicworks.com/users/sign_in"),
]
FLORIDA = ("Florida Department of Education / OSFA - Bright Futures FAS/FMS - Initial Award for 2027 High School "
           "Graduates", "https://montana.academicworks.com/opportunities/30740")
JMU = ("IDEA Photography Scholarship for Excellence - Incoming First-Year, 2027",
       "https://jmu.academicworks.com/opportunities/18388")


def cbcf_row(**kw):
    """An organiser's official page with its AcademicWorks application portal as the apply link."""
    r = {"record_type": "programme", "category": "scholarship", "opportunity_type": "scholarship",
         "programme_id": "cbcf-example", "programme_name": "CBCF Example Scholarship 2027",
         "organizer": "Congressional Black Caucus Foundation", "official_url": CBCF_PAGE,
         "application_url": CBCF_APPLY, "programme_status": "open", "deadline": "2027-03-01",
         "eligibility": "Open to undergraduate students.", "funding": "$5,000", "levels": ["undergraduate"],
         "official_evidence": {
             "deadline": {"quote": "Applications close on March 1, 2027.", "url": CBCF_PAGE},
             "eligibility": {"quote": "Open to undergraduate students.", "url": CBCF_PAGE},
             "funding": {"quote": "Recipients receive $5,000.", "url": CBCF_PAGE}},
         "last_checked_at": "2026-12-06T10:00:00+00:00", "first_seen": "2026-01-01T00:00:00+00:00",
         "lifecycle": "open", "lifecycle_at": "2026-01-01T00:00:00+00:00",
         "source_kind": "official", "link_quality": "ok"}
    r.update(kw)
    return lake(r)


class AuthPathTest(unittest.TestCase):
    def test_underscore_login_paths(self):
        for u in ("https://bgsu.academicworks.com/users/sign_in", "https://x.org/log_in",
                  "https://x.org/account/sign_on", "https://x.org/users/sign_in?return=/opportunities/1",
                  "https://x.org/Log_In.aspx"):
            self.assertTrue(Q.is_auth_url(u), u)

    def test_token_boundaries_kept(self):
        for u in ("https://x.org/design_info", "https://x.org/signing-day", "https://x.org/blogin/x",
                  "https://x.org/designing", "https://x.org/fellowships/apply"):
            self.assertFalse(Q.is_auth_url(u), u)
        # unchanged: a "login-..." path segment was and is a login token
        self.assertTrue(Q.is_auth_url("https://x.org/login-help-center"))
        self.assertTrue(Q.is_auth_url("https://x.org/sign-in"))


class PlatformHostTest(unittest.TestCase):
    def test_platform_hosts_and_subdomains(self):
        for u in (CBCF_APPLY, "https://www.academicworks.com/", "https://acme.smapply.io/prog/x",
                  "https://acme.smapply.org/", "https://acme.submittable.com/submit", "https://u.awardspring.com/",
                  "https://apply.mykaleidoscope.com/x", "https://acme.fluxx.io/", "https://u.slideroom.com/",
                  "https://www.grantinterface.com/Home/Logon?urlkey=x"):
            self.assertTrue(A.is_platform_url(u), u)
            self.assertFalse(A.is_aggregator_url(u), u)  # a separate list: platforms are not aggregators
            self.assertFalse(A.is_official_url(u), u)
        for u in (CBCF_PAGE, "https://notacademicworks.com/", "https://academicworks.com.evil.org/"):
            self.assertFalse(A.is_platform_url(u), u)
        self.assertTrue(A.is_official_url(CBCF_PAGE))
        self.assertFalse(A.is_official_url("https://unstop.com/o/1"))

    def test_withheld_reason(self):
        self.assertEqual(A.withheld_reason({"official_url": FLORIDA[1]}), "platform_only")
        self.assertEqual(A.withheld_reason({"official_url": FLORIDA[1], "url": "https://unstop.com/o/1"}),
                         "platform_only")
        self.assertEqual(A.withheld_reason({"official_url": "https://unstop.com/o/1"}), "aggregator_only")
        self.assertIsNone(A.withheld_reason({"official_url": CBCF_PAGE, "application_url": CBCF_APPLY}))
        self.assertIsNone(A.withheld_reason({}))
        self.assertIsNone(A.withheld_reason({"official_url": "/relative/page"}))  # not a platform link
        self.assertTrue(A.platform_only({"official_url": JMU[1]}))
        self.assertFalse(A.aggregator_only({"official_url": JMU[1]}))
        self.assertEqual(A.RULE_WITHHELD_REASONS, ("aggregator_only", "platform_only", "source_terms"))
        self.assertEqual(sync_d1.RULE_REASONS, A.RULE_WITHHELD_REASONS)

    def test_official_first(self):
        # organiser page + portal apply link: both kept
        self.assertEqual(A.official_first(CBCF_PAGE, CBCF_APPLY), (CBCF_PAGE, CBCF_APPLY))
        # a platform url is never the official page; it stays the apply link
        self.assertEqual(A.official_first(CBCF_APPLY, None, [CBCF_PAGE]), (CBCF_PAGE, CBCF_APPLY))
        self.assertEqual(A.official_first(CBCF_APPLY, CBCF_PAGE), (CBCF_PAGE, CBCF_PAGE))
        # an aggregator apply link falls back to the portal, never the aggregator
        self.assertEqual(A.official_first(CBCF_APPLY, "https://unstop.com/o/1", [CBCF_PAGE]),
                         (CBCF_PAGE, CBCF_APPLY))
        # platform only (or platform + aggregator): no official link at all
        self.assertEqual(A.official_first(FLORIDA[1], FLORIDA[1]), (None, None))
        self.assertEqual(A.official_first(JMU[1], "https://unstop.com/o/1"), (None, None))

    def test_org_names(self):
        self.assertTrue(A.is_unofficial_org("montana.academicworks.com"))
        self.assertTrue(A.is_unofficial_org("Unstop"))
        self.assertFalse(A.is_unofficial_org("Congressional Black Caucus Foundation"))
        self.assertFalse(A.is_unofficial_org("Submittable"))  # a company name is not a platform host
        self.assertEqual(jobmeta.real_company("jmu.academicworks.com"), "")


class LiveExamplesTest(unittest.TestCase):
    def test_sign_in_rows_withheld_as_login_links(self):
        for name, url in SIGN_IN_ROWS:
            self.assertEqual(ps.quality_reason(seed_row(name, url)), "link_login", url)

    def test_portal_relisting_and_internal_award_withheld_as_platform_only(self):
        for name, url in (FLORIDA, JMU):
            r = seed_row(name, url)
            self.assertEqual(ps.quality_reason(r), "platform_only", url)
            s = rowshape.to_standard(r)
            self.assertIsNone(s["url"])
            self.assertIsNone(s["org"])  # the portal host is never the organiser
            self.assertIsNone(s["logo"])

    def test_live_rows_reported_withheld(self):
        cbcf = cbcf_row(category="fellowship", opportunity_type="fellowship")
        rows = [seed_row(n, u) for n, u in SIGN_IN_ROWS + [FLORIDA, JMU]] + [cbcf]
        report = {}
        routed = ex.route(rows, report=report)
        self.assertEqual([(r["url"], r["apply_url"]) for r in routed["fellowships"]], [(CBCF_PAGE, CBCF_APPLY)])
        got = report["fellowships"]
        self.assertEqual((got["platform_only"], got["link_login"], got["served"]), (2, 3, 1))
        self.assertTrue(any("platform_only=2" in line for line in ex.format_report(report)))
        self.assertEqual([r["id"] for r in ps.build_serving(rows)], [ps.stable_id(cbcf)])


class OrganiserPortalTest(unittest.TestCase):
    def test_cbcf_row_served_with_portal_apply_link(self):
        r = cbcf_row()
        self.assertIsNone(ps.quality_reason(r))
        s = rowshape.to_standard(r)
        self.assertEqual((s["url"], s["apply_url"]), (CBCF_PAGE, CBCF_APPLY))
        self.assertEqual(s["org"], "Congressional Black Caucus Foundation")
        self.assertEqual(ps.map_row(r)["extra"].get("application_url"), CBCF_APPLY)

    def test_platform_official_url_with_organiser_link(self):
        r = cbcf_row(official_url=CBCF_APPLY, application_url=None, url=CBCF_PAGE,
                     organizer="cbcfinc.academicworks.com", site_name="CBCF")
        s = rowshape.to_standard(r)
        self.assertEqual((s["url"], s["apply_url"]), (CBCF_PAGE, CBCF_APPLY))
        self.assertEqual(s["org"], "CBCF")
        self.assertNotIn("official_url", ps.map_row(r)["extra"])


class LogoTest(unittest.TestCase):
    def test_platform_logos_dropped(self):
        self.assertIsNone(rowshape.clean_logo("https://cbcfinc.academicworks.com/logo.png"))
        self.assertIsNone(jobmeta.favicon_logo("montana.academicworks.com"))
        self.assertIsNone(jobmeta.favicon_logo("acme.smapply.io"))
        self.assertIsNotNone(jobmeta.favicon_logo("cbcfinc.org"))
        r = cbcf_row(logo_url="https://cbcfinc.academicworks.com/logo.png")
        self.assertIsNone(rowshape.programme_logo(r, CBCF_APPLY))
        self.assertIn("cbcfinc.org", rowshape.programme_logo(r, CBCF_PAGE))


class ReferenceDocTest(unittest.TestCase):
    def test_platform_only_row_gets_no_doc(self):
        for name, url in (FLORIDA, JMU):
            r = seed_row(name, url)
            self.assertIsNone(rd.reference_doc(r, TODAY))
            self.assertEqual(rd.slugs_for([r]), {})

    def test_organiser_row_with_portal_gets_doc(self):
        d = rd.reference_doc(cbcf_row(), TODAY)
        self.assertIsNotNone(d)
        self.assertIsNone(d["noindex_reason"])

    def test_platform_official_url_not_indexed(self):
        d = rd.reference_doc(cbcf_row(official_url=CBCF_APPLY, application_url=CBCF_PAGE), TODAY)
        self.assertIsNotNone(d)
        self.assertEqual(d["noindex_reason"], "no_official_url")


class CoverageTest(unittest.TestCase):
    def test_platform_only_is_hidden(self):
        from pipeline import coverage  # imported late, as hub_seeds below
        it = {"name": "IDEA Photography Scholarship for Excellence", "organiser": "JMU", "category": "scholarships",
              "domain": "jmu.academicworks.com", "extra_domains": [], "aliases": [],
              "cycle_basis": "official_page", "region": "us"}
        r = seed_row("IDEA Photography Scholarship for Excellence", JMU[1])
        got = coverage.classify(it, [r], TODAY)
        self.assertEqual(got["gap"], "hidden")
        self.assertIn("platform_only", got["reason"])


class HubSeedTest(unittest.TestCase):
    # Imported late: importing hub_seeds at module load fixes category registries before
    # test_category_programmes sets XLAKE_GENERATED_SEEDS_DIR.
    def setUp(self):
        from categories import hub_seeds
        self.hub_seeds = hub_seeds

    def test_platform_and_login_seed_urls_rejected(self):
        for fn in (self.hub_seeds._seed_filter_reason, seed_filters._merge_seed_filter_reason):
            for name, url in SIGN_IN_ROWS:
                self.assertEqual(fn("fellowships", name, url), "platform", url)  # platform wins over login
            self.assertEqual(fn("fellowships", "Example Fellowship", "https://x.org/users/sign_in"), "login")
            self.assertEqual(fn("fellowships", FLORIDA[0], FLORIDA[1]), "platform")
            self.assertEqual(fn("fellowships", JMU[0], JMU[1]), "platform")
            self.assertEqual(fn("fellowships", "Example Fellowship", "https://unstop.com/o/1"), "aggregator")

    def test_stored_platform_seeds_dropped_on_merge(self):
        stored = [{"programme_name": n, "official_url": u, "organizer": A.host_of(u)}
                  for n, u in SIGN_IN_ROWS + [FLORIDA, JMU]]
        stored.append({"programme_name": "Example Research Fellowship", "official_url": "https://example.org/f",
                       "organizer": "Example"})
        drops: dict = {}
        kept = self.hub_seeds._dedupe_seed_entries("fellowships", stored, drops, merge_filter=True)
        self.assertEqual([s["official_url"] for s in kept], ["https://example.org/f"])
        self.assertEqual(Counter(drops), Counter(platform=5))


if __name__ == "__main__":
    unittest.main()
