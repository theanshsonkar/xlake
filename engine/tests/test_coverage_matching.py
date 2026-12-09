"""Coverage name matching on shared domains, and honest "next cycle, no date yet" hand records (offline)."""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import lifecycle  # noqa: E402
from pipeline import benchmark_seeds, coverage  # noqa: E402
from tests.liveness import lake  # noqa: E402

TODAY = date(2026, 12, 9)
RECENT = "2026-12-08T00:00:00+00:00"
CSC = "https://cscuk.fcdo.gov.uk/scholarships/"
MSCA = "https://marie-sklodowska-curie-actions.ec.europa.eu/actions/"


def item(name, domain, aliases=(), **kw):
    base = {"name": name, "domain": domain, "extra_domains": [], "aliases": list(aliases),
            "category": "scholarships", "region": "international", "organiser": "",
            "opens_month": None, "closes_month": None, "cycle_basis": "unknown"}
    base.update(kw)
    return base


def row(name, url, **kw):
    r = {"record_type": "programme", "category": "scholarship", "programme_name": name,
         "official_url": url, "programme_status": "open", "deadline": "2027-01-20",
         "last_checked_at": RECENT, "is_live": True}
    r.update(kw)
    return lake(r)


def closed(name, url):
    return lake(dict(row(name, url), lifecycle="closed", lifecycle_reason="deadline_passed",
                     programme_status="closed", deadline="2026-10-20", hidden_reason="closed_deadline_passed"))


def names(rows):
    return sorted(coverage.row_name(r) for r in rows)


class CommonwealthTest(unittest.TestCase):
    """Five Commonwealth scholarships on one site: each is judged by its own row only."""

    def setUp(self):
        self.masters = item("Commonwealth Master's Scholarships", "cscuk.fcdo.gov.uk",
                            ["Commonwealth Scholarships", "Commonwealth Scholarship"], closes_month=10)
        self.phd = item("Commonwealth PhD Scholarships", "cscuk.fcdo.gov.uk", closes_month=10)
        self.shared = item("Commonwealth Shared Scholarships", "cscuk.fcdo.gov.uk")
        self.distance = item("Commonwealth Distance Learning Scholarships", "cscuk.fcdo.gov.uk")
        coverage.mark_shared_domains([self.masters, self.phd, self.shared, self.distance])
        self.rows = [closed("Commonwealth Master's Scholarships", CSC + "commonwealth-masters-scholarships/"),
                     row("Commonwealth Shared Scholarships", CSC + "commonwealth-shared-scholarships/"),
                     row("Commonwealth Scholarships for Indian candidates", "https://cscuk.fcdo.gov.uk/apply/",
                         deadline=None)]

    def test_sibling_word_is_marked(self):
        self.assertIn("commonwealth", self.masters["domain_common"])

    def test_generic_alias_never_stands_in(self):
        # "Commonwealth Scholarships" sits inside every sibling's name: it is not distinctive.
        self.assertEqual(names(coverage.match(self.masters, self.rows)), ["Commonwealth Master's Scholarships"])

    def test_masters_judged_by_its_own_closed_row(self):
        res = coverage.classify(self.masters, self.rows, TODAY)
        self.assertEqual(res["gap"], "closed")

    def test_phd_without_its_own_row_is_missing(self):
        self.assertEqual(coverage.match(self.phd, self.rows), [])
        self.assertEqual(coverage.classify(self.phd, self.rows, TODAY)["gap"], "missing")

    def test_shared_is_served_by_its_row(self):
        self.assertEqual(coverage.classify(self.shared, self.rows, TODAY)["gap"], "served")
        self.assertEqual(coverage.classify(self.distance, self.rows, TODAY)["gap"], "missing")

    def test_phd_gets_a_seed(self):
        seeds = [{"official_url": r["official_url"], "programme_name": coverage.row_name(r)} for r in self.rows]
        self.phd["official_url"] = CSC + "commonwealth-phd-scholarships/"
        self.assertFalse(benchmark_seeds.covered_by(self.phd, seeds))
        self.masters["official_url"] = CSC + "commonwealth-masters/"
        self.assertTrue(benchmark_seeds.covered_by(self.masters, seeds))


class MscaTest(unittest.TestCase):
    def setUp(self):
        self.pf = item("Marie Sklodowska-Curie Postdoctoral Fellowships", "marie-sklodowska-curie-actions.ec.europa.eu",
                       ["MSCA Postdoctoral Fellowships"], category="fellowships")
        self.dn = item("Marie Sklodowska-Curie Doctoral Networks", "marie-sklodowska-curie-actions.ec.europa.eu",
                       ["MSCA Doctoral Networks", "MSCA DN"], category="fellowships")
        coverage.mark_shared_domains([self.pf, self.dn])
        self.dn_row = row("Marie Sklodowska-Curie Doctoral Networks", MSCA + "doctoral-networks", deadline=None)
        self.pf_row = row("Marie Skłodowska-Curie Postdoctoral Fellowships", MSCA + "postdoctoral-fellowships")

    def test_doctoral_networks_row_never_judges_postdoctoral(self):
        self.assertEqual(coverage.match(self.pf, [self.dn_row]), [])
        self.assertEqual(coverage.classify(self.pf, [self.dn_row], TODAY)["gap"], "missing")

    def test_own_row_matches_with_accented_name(self):
        self.assertEqual(names(coverage.match(self.pf, [self.dn_row, self.pf_row])),
                         ["Marie Skłodowska-Curie Postdoctoral Fellowships"])
        self.assertEqual(names(coverage.match(self.dn, [self.dn_row, self.pf_row])),
                         ["Marie Sklodowska-Curie Doctoral Networks"])


class ClarendonTest(unittest.TestCase):
    def setUp(self):
        self.clarendon = item("Clarendon Scholarships", "ox.ac.uk", ["Clarendon Scholarship", "Oxford Clarendon Fund"])
        self.rhodes = item("Rhodes Scholarship", "ox.ac.uk")
        coverage.mark_shared_domains([self.clarendon, self.rhodes])

    def test_shared_programme_noun_is_not_a_match(self):
        r = row("Weidenfeld-Hoffmann Scholarships", "https://www.law.ox.ac.uk/weidenfeld-hoffmann")
        self.assertEqual(coverage.match(self.clarendon, [r]), [])

    def test_own_row_matches(self):
        r = row("Clarendon Fund Scholarships", "https://www.ox.ac.uk/admissions/graduate/fees-and-funding/clarendon")
        self.assertEqual(len(coverage.match(self.clarendon, [r])), 1)


class SpecificDomainTest(unittest.TestCase):
    def test_own_domain_still_matches_by_domain_alone(self):
        it = item("Stipendium Hungaricum", "stipendiumhungaricum.hu", ["Hungary Scholarship"])
        coverage.mark_shared_domains([it])
        r = row("Study in Hungary", "https://stipendiumhungaricum.hu/apply/")
        self.assertEqual(len(coverage.match(it, [r])), 1)
        self.assertEqual(coverage.classify(it, [r], TODAY)["gap"], "served")

    def test_best_match_prefers_the_row_naming_the_item(self):
        it = item("Gates Cambridge Scholarship", "gatescambridge.org")
        coverage.mark_shared_domains([it])
        own = closed("Gates Cambridge Scholarship", "https://www.gatescambridge.org/apply/")
        other = row("Alumni Events", "https://www.gatescambridge.org/events/")
        self.assertEqual(len(coverage.match(it, [own, other])), 2)
        self.assertEqual(names(coverage.best_match(it, [own, other])), ["Gates Cambridge Scholarship"])
        self.assertEqual(coverage.classify(it, [own, other], TODAY)["gap"], "closed")

    def test_no_row_naming_the_item_keeps_every_domain_match(self):
        it = item("Gates Cambridge Scholarship", "gatescambridge.org")
        coverage.mark_shared_domains([it])
        rows = [row("Apply", "https://www.gatescambridge.org/apply/"),
                row("Eligibility", "https://www.gatescambridge.org/eligibility/")]
        self.assertEqual(len(coverage.best_match(it, rows)), 2)


class SameProgrammeTwiceTest(unittest.TestCase):
    """One programme listed in two regions under different names is one programme: its words
    are not sibling words, so its short alias still matches."""

    def test_mext_alias_still_matches(self):
        a = item("MEXT Japanese Government Scholarship", "studyinjapan.go.jp", ["MEXT", "Monbukagakusho"],
                 region="india")
        b = item("MEXT Scholarship", "studyinjapan.go.jp", ["MEXT", "Japanese Government Scholarship"])
        coverage.mark_shared_domains([a, b])
        self.assertEqual(a["domain_common"], [])
        r = row("MEXT Scholarship", "https://www.studyinjapan.go.jp/en/planning/scholarships/")
        self.assertEqual(len(coverage.match(a, [r])), 1)

    def test_phrase_alias_with_only_sibling_words(self):
        lab = item("EPFL Summer in the Lab", "epfl.ch", ["EPFL Summer Research"])
        exc = item("EPFL Excellence Fellowships", "epfl.ch", ["EPFL Excellence"])
        coverage.mark_shared_domains([lab, exc])
        r = row("Summer@EPFL Research Fellowship", "https://summer.epfl.ch/")
        self.assertEqual(len(coverage.match(lab, [r])), 1)
        self.assertEqual(coverage.match(exc, [r]), [])

    def test_initials_are_one_word(self):
        it = item("JN Tata Endowment Loan Scholarship", "jntataendowment.org", region="india")
        twin = dict(it, region="international")
        coverage.mark_shared_domains([it, twin])
        r = row("J N Tata Endowment Loan Scholarship", "https://www.jntataendowment.org/")
        self.assertEqual(coverage.name_score(it, coverage.row_name(r)), 1.0)


class OwnerSamePageTest(unittest.TestCase):
    """The owner category's row for the duplicate's own page is the same programme, whatever its name."""

    def test_owner_row_found_by_page(self):
        url = "https://inf.ethz.ch/studies/summer-research-fellowship.html"
        it = item("ETH Student Summer Research Fellowship (SSRF)", "ethz.ch",
                  ["ETH SSRF", "ETH Student Summer Research Fellowship"], category="research")
        esop = item("ETH Excellence Scholarship and Opportunity Programme (ESOP)", "ethz.ch")
        coverage.mark_shared_domains([it, esop])
        dup = row("ETH Zurich Student Summer Research Fellowship", url, category="research",
                  duplicate_of_category="fellowship")
        lifecycle.transition(dup, lifecycle.HIDDEN, RECENT, reason="duplicate_other_category")
        owner = row("Research fellowship at ETH Zurich", "https://www.inf.ethz.ch/studies/summer-research-fellowship.html",
                    category="fellowship")
        other = row("ETH AI Center Doctoral Fellowship", "https://ai.ethz.ch/education.html", category="fellowship")
        res = coverage.evaluate([it], {"research": [dup], "fellowships": [owner, other]}, TODAY)[0]
        self.assertEqual(res["gap"], "served")
        self.assertIn("as fellowships", res["reason"])


class VerifiedNextCycleTest(unittest.TestCase):
    """A served row whose status is a valid hand record quoting "closed now, opens next cycle" is
    judged like a next-cycle row, never wrong:no_deadline."""
    URL = "https://www.akdn.org/isp"

    def setUp(self):
        self.it = item("Aga Khan Foundation International Scholarship", "akdn.org", closes_month=3)
        coverage.mark_shared_domains([self.it])

    def hand(self, status="upcoming", **kw):
        r = row("Aga Khan Foundation International Scholarship Programme", self.URL, programme_status=status,
                deadline=None, manually_verified=True, verification_basis="manual",
                official_evidence={"status": {"quote": "The next cycle will open in early 2027.", "url": self.URL}})
        r.update(kw)
        return r

    def test_valid_upcoming_record_is_served_next_cycle(self):
        res = coverage.classify(self.it, [self.hand()], TODAY)
        self.assertEqual(res["gap"], "served")
        self.assertEqual(coverage.no_deadline_basis(self.hand()), "next_cycle")

    def test_valid_opening_soon_record_is_served(self):
        self.assertEqual(coverage.classify(self.it, [self.hand("opening_soon")], TODAY)["gap"], "served")

    def test_reconfirmed_record_counts_too(self):
        r = self.hand(verification_basis="auto_reconfirmed")
        self.assertEqual(coverage.no_deadline_basis(r), "next_cycle")

    def test_expired_record_is_not_a_basis(self):
        r = self.hand()
        r.pop("verification_basis")
        r["verification_flag"] = "verification_expired"
        self.assertEqual(coverage.no_deadline_basis(r), "")

    def test_listing_owned_dates_are_not_the_record(self):
        self.assertEqual(coverage.no_deadline_basis(self.hand(date_source="listing")), "")

    def test_needs_a_status_quote(self):
        self.assertEqual(coverage.no_deadline_basis(self.hand(official_evidence={})), "")

    def test_open_record_without_deadline_is_still_wrong(self):
        r = self.hand("open")
        self.assertEqual(coverage.classify(self.it, [r], TODAY)["gap"], "wrong")

    def test_unverified_row_is_still_wrong(self):
        r = row("Aga Khan Foundation International Scholarship Programme", self.URL, programme_status="upcoming",
                deadline=None)
        self.assertEqual(coverage.no_deadline_basis(r), "")


if __name__ == "__main__":
    unittest.main()
