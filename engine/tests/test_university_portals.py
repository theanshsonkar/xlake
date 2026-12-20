"""University scholarship portals (owner 2026-12-20): a university's own portal is official for its own awards only.

The rule (core.university_portals + core.aggregators), the AcademicWorks list reader on a saved real list page
(two pages of Montana State University's portal, read 2026-12-20, trimmed), scope labels, serving and twins."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import aggregators as A  # noqa: E402
from core import audience  # noqa: E402
from core import file_owners  # noqa: E402
from core import lifecycle as L  # noqa: E402
from core import listing_reader as LR  # noqa: E402
from core import serving_quality as Q  # noqa: E402
from core import university_portals as U  # noqa: E402
from categories import official_listings as OL  # noqa: E402
from categories import programme_core as core  # noqa: E402
from categories.scholarships import scholarships  # noqa: E402
from pipeline import publish_supabase as ps, reference_doc as rd, rowshape  # noqa: E402
from tests.liveness import lake  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "listings")
NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
HOST = "montana.academicworks.com"
P2 = "https://montana.academicworks.com/?page=2"
WUE = "https://montana.academicworks.com/opportunities/30740"


def page(n):
    with open(os.path.join(FIX, "academicworks_montana_p{}.html".format(n)), encoding="utf-8") as fh:
        return fh.read()


def spec(**kw):
    out = next(s for s in U.listing_specs() if s["university_portal"] == HOST)
    out = dict(out, **kw)
    return out


def fetch_pages(pages):
    """A fetch serving page 1 at the list URL and page 2 at ?page=2; any other page fails."""
    def fetch(url):
        if url == spec()["official_url"]:
            return pages[0], url
        if url == P2 and len(pages) > 1:
            return pages[1], url
        raise RuntimeError("TimeoutError: timed out")
    return fetch


def read(max_pages=2, pages=None, lake_rows=()):
    return OL.read_listings([spec(max_pages=max_pages, min_rows=1)], scholarships.SCHOLARSHIP_CONFIG,
                            fetch_pages(pages or [page(1), page(2)]), NOW, list(lake_rows))


class Registry(unittest.TestCase):
    def test_registry_is_valid_and_us(self):
        portals = U.portals()
        self.assertGreaterEqual(len(portals), 15)
        for e in portals:
            self.assertTrue(e["host"].endswith(".academicworks.com"), e)
            self.assertEqual((e["country"], e["region"]), ("US", "United States"))
            self.assertNotIn("academicworks", e["university"].lower())
            self.assertTrue(e["stated"] and e["evidence_url"].startswith("http"))

    def test_bad_entries_refused(self):
        good = dict(U.portals()[0])
        for bad in (dict(good, platform="nope"), dict(good, host="evil.org"), dict(good, university=""),
                    dict(good, host="academicworks.com")):
            with self.assertRaises(ValueError):
                U.validate_registry([bad])
        with self.assertRaises(ValueError):
            U.validate_registry([good, good])

    def test_spec_reads_only_the_own_awards_list(self):
        s = spec()
        self.assertEqual(s["official_url"], "https://montana.academicworks.com/opportunities")
        self.assertNotIn("external", s["official_url"])
        self.assertEqual(s["organiser"], "Montana State University")
        self.assertEqual(LR.validate_spec(s), [])
        self.assertIn(s["listing_id"], {x["listing_id"] for x in OL.load_specs("scholarship")})
        self.assertEqual(s["check_cadence"], "weekly")


class ListParser(unittest.TestCase):
    def test_rows_of_a_real_list_page(self):
        rows = LR.parse_listing(page(1), spec(), today=NOW.date())
        self.assertEqual(len(rows), 30)
        wue = rows[0]
        self.assertEqual((wue["name"], wue["deadline"], wue["deadline_quote"], wue["amount"], wue["scheme_url"]),
                         ("Western Undergraduate Exchange (WUE)", "2027-01-07", "Deadline 01/07/2027", "Varies", WUE))
        self.assertTrue(all(r["scheme_url"].startswith("https://montana.academicworks.com/opportunities/")
                            for r in rows))
        self.assertTrue(all(len(r["text"]) <= 300 for r in rows))

    def test_page_count_and_cap(self):
        urls, total = LR.page_urls(page(1), spec(max_pages=3))
        self.assertEqual(total, 26)
        self.assertEqual(urls, [P2, "https://montana.academicworks.com/?page=3"])
        self.assertEqual(LR.page_urls(page(1), dict(spec(), pagination=None)), ([], 1))

    def test_a_row_without_a_date_cell_has_no_deadline(self):
        html = page(1).replace('<span class="mq-no-bp-only clr block">01/07/2027</span>', "")
        self.assertIsNone(LR.parse_listing(html, spec(), today=NOW.date())[0]["deadline"])
        html = page(1).replace(">01/07/2027<", ">Rolling 2027<")
        self.assertIsNone(LR.parse_listing(html, spec(), today=NOW.date())[0]["deadline"])


class Records(unittest.TestCase):
    def setUp(self):
        self.run = read()
        self.recs = {r["programme_name"]: r for r in self.run.records}

    def test_two_pages_read_complete_list_in_part(self):
        r = self.run.reads[0]
        self.assertEqual((r.outcome, r.pages, r.page_count, r.complete, r.rows), ("ok", 2, 26, False, 42))
        self.assertIn("pages=2/26", OL.log_line("scholarship", r))

    def test_record_facts_and_provenance(self):
        wue = self.recs["Western Undergraduate Exchange (WUE)"]
        self.assertEqual(wue["official_url"], WUE)
        self.assertEqual(wue["organizer"], "Montana State University")
        self.assertEqual(wue["source_mechanism"], U.SOURCE_MECHANISM)
        self.assertEqual((wue["lifecycle"], wue["deadline"]), ("open", "2027-01-07"))
        self.assertEqual(wue["official_evidence"]["organizer"]["quote"], "Montana State University-Bozeman Homepage")
        p2 = self.recs["Angie and James Anderson Memorial Music Scholarship"]
        self.assertEqual(p2["official_evidence"]["programme_name"]["url"], P2)  # evidence: the page that showed it

    def test_scope_labels(self):
        # Every award of a university's own portal carries an institution scope (never open): the list snippet
        # decides only between entrants and students.
        self.assertTrue(all(r["scope"] in audience.INSTITUTION_SCOPES for r in self.recs.values()))
        self.assertEqual(self.recs["45 Architecture Scholarship"]["scope"], audience.SCOPE_INSTITUTION_STUDENTS)
        html = page(1).replace("MSU will be offering a limited number of Western Undergraduate Exchange",
                               "For incoming freshmen: MSU will be offering Western Undergraduate Exchange")
        wue = next(r for r in read(pages=[html, page(2)]).records if r["official_url"] == WUE)
        self.assertEqual(wue["scope"], audience.SCOPE_INSTITUTION_ENTRANTS)
        self.assertEqual(audience.scope_of({"scope": "institution_students"}), "institution_students")
        self.assertEqual(U.award_scope("Entering Freshman Scholarship", "For incoming first-year students."),
                         audience.SCOPE_INSTITUTION_ENTRANTS)
        self.assertEqual(U.award_scope("Smith Scholarship", "Pursuing a degree in Nursing"),
                         audience.SCOPE_INSTITUTION_STUDENTS)

    def test_amount_as_stated(self):
        html = page(1).replace("Varies", "$1,500.00", 1)
        run = read(pages=[html, page(2)])
        wue = next(r for r in run.records if r["programme_name"].startswith("Western Undergraduate"))
        self.assertEqual(wue["funding"], "$1,500.00")
        self.assertEqual(wue["official_evidence"]["funding"]["quote"], "$1,500.00")
        self.assertEqual(self.recs["45 Architecture Scholarship"]["funding"], "not_stated")  # "Varies"

    def test_a_failed_page_fails_the_whole_read(self):
        run = read(pages=[page(1)])  # page 2 times out
        self.assertEqual((run.reads[0].outcome, run.records), ("failed", []))


class Rule(unittest.TestCase):
    """Own award official; the same URL without the portal's list provenance stays platform_only."""

    def portal_row(self):
        rec = next(r for r in read().records if r["official_url"] == WUE)
        return lake(dict(rec, last_checked_at="2026-12-20T12:00:00+00:00"))

    def test_own_award_is_official_and_served(self):
        r = self.portal_row()
        self.assertEqual(U.own_award_urls(r), frozenset({WUE}))
        self.assertIsNone(A.withheld_reason(r))
        self.assertIsNone(ps.quality_reason(r))
        s = rowshape.to_standard(r)
        self.assertEqual((s["url"], s["apply_url"]), (WUE, WUE))
        self.assertEqual(s["org"], "Montana State University")
        self.assertIsNone(s["logo"])  # never the platform's logo
        self.assertEqual(ps.map_row(r)["extra"].get("official_url"), WUE)
        self.assertTrue(A.is_official_link(r, WUE))
        self.assertIsNone(rd.reference_doc(r, NOW.date()))  # served by the API; no site page for list-only facts

    def test_hub_seed_or_external_award_on_the_same_portal_stays_platform_only(self):
        hub = lake({"record_type": "programme", "category": "scholarship", "programme_id": "hub-wue",
                    "programme_name": "Western Undergraduate Exchange (WUE)", "organizer": HOST,
                    "official_url": WUE, "lifecycle": "open", "programme_status": "open",
                    "deadline": "2027-01-07", "last_checked_at": "2026-12-20T00:00:00+00:00"})
        self.assertEqual(A.withheld_reason(hub), "platform_only")
        self.assertEqual(U.own_award_urls(hub), frozenset())
        self.assertIsNone(rowshape.to_standard(hub)["url"])
        # A listing id alone, or the mechanism alone, proves nothing.
        r = self.portal_row()
        self.assertEqual(A.withheld_reason(dict(r, source_mechanism="official_listing")), "platform_only")
        self.assertEqual(A.withheld_reason(dict(r, listing_id="portal-unknown-academicworks")), "platform_only")

    def test_unconfirmed_tenant_is_not_official(self):
        r = self.portal_row()
        other = "https://ucf.academicworks.com/opportunities/123"
        self.assertEqual(A.withheld_reason(dict(r, official_url=other, url=None)), "platform_only")
        with mock.patch.object(U, "portals", return_value=()):  # tenant removed from the registry
            self.assertEqual(A.withheld_reason(r), "platform_only")

    def test_only_award_pages_count(self):
        r = self.portal_row()
        for url in ("https://montana.academicworks.com/users/sign_in",
                    "https://montana.academicworks.com/opportunities/external",
                    "https://montana.academicworks.com/opportunities"):
            self.assertEqual(A.withheld_reason(dict(r, official_url=url)), "platform_only", url)

    def test_organiser_is_never_the_platform(self):
        self.assertTrue(A.is_unofficial_org(HOST))
        self.assertFalse(A.is_unofficial_org("Montana State University"))
        self.assertFalse(any("academicworks" in s["organiser"].lower() for s in U.listing_specs()))


class Twins(unittest.TestCase):
    def cand(self, row_id, title, org, url):
        return Q.candidate({"organizer": org, "source_kind": "official"}, row_id, title, org, url)

    def test_same_award_on_the_universitys_own_page_folds(self):
        portal = self.cand("p", "Smith Memorial Scholarship", "Montana State University", WUE)
        edu = self.cand("e", "Smith Memorial Scholarship", "Montana State University",
                        "https://www.montana.edu/scholarships/smith")
        self.assertTrue(Q.same_programme(portal, edu))
        self.assertEqual(len(Q.dedupe([portal, edu])), 1)

    def test_same_name_at_two_universities_never_folds(self):
        a = self.cand("a", "Alumni Association Scholarship", "Montana State University", WUE)
        b = self.cand("b", "Alumni Association Scholarship", "Boise State University",
                      "https://boisestate.academicworks.com/opportunities/9")
        self.assertNotEqual(a["host"], b["host"])
        self.assertFalse(Q.same_programme(a, b))
        self.assertEqual(Q.host_key("https://fellowship.mlh.io/x"), "mlh")  # other hosts unchanged


class Collect(unittest.TestCase):
    """Through programme_core.collect: a read in part never withdraws; a complete read does."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        d = self.td.name
        self.lake = os.path.join(d, "lake.json")
        self.env = mock.patch.dict(os.environ, {"XLAKE_GENERATED_SEEDS_DIR": d})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    def run_with(self, pages, max_pages, when):
        cfg = core.ProgrammeConfig(
            category="scholarship", opportunity_type="scholarship", source_registry=(),
            observations_path=os.path.join(self.td.name, "obs.json"),
            verifications_path=os.path.join(self.td.name, "ver.json"),
            needs_confirmation_floor=True, next_cycle=True,
            listings=(spec(max_pages=max_pages, min_rows=1, check_cadence="daily"),))
        out = io.StringIO()
        with redirect_stdout(out):
            core.collect(cfg, fetch=fetch_pages(pages), checked_at=when, lake_path=self.lake,
                         recheck_fetch=lambda u: (200, u, "", None))
        with open(self.lake) as fh:
            return {r["programme_id"]: r for r in json.load(fh)}, out.getvalue()

    def test_partial_read_withdraws_nothing_complete_read_does(self):
        rows, log = self.run_with([page(1), page(2)], 2, NOW)
        self.assertEqual(len(rows), 42)
        self.assertIn("outcome=ok", log)
        self.assertFalse([r for r in rows.values() if r.get("hidden_reason")])
        later = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
        rows, log = self.run_with([page(1)], 1, later)  # page 1 only (cap 1): a read in part
        self.assertIn("withdrawn=0", log)
        self.assertFalse([r for r in rows.values() if r.get("hidden_reason") == "source_removed"])
        single = page(1).replace('data-direct-url="/?page=', 'data-x="')  # the list now states one page
        rows, log = self.run_with([single], 1, datetime(2026, 12, 22, 12, tzinfo=timezone.utc))
        self.assertIn("withdrawn=12", log)


class Ownership(unittest.TestCase):
    def test_registry_file_is_hand_edited(self):
        # Hand-listed (like data/official_listings.json): read by the scholarships run, written by no workflow.
        self.assertEqual(file_owners.owners_of("engine/data/university_portals.json"), [])


if __name__ == "__main__":
    unittest.main()


class TwoPortalsAreTwoSitesTest(unittest.TestCase):
    def test_same_award_name_at_two_universities_is_two_programmes(self):
        from categories import programme_core as core
        self.assertNotEqual(core.registrable_host("montana.academicworks.com/opportunities/1"),
                            core.registrable_host("wku.academicworks.com/opportunities/1"))
        self.assertEqual(core.registrable_host("www.daad.de/en/x"), "daad.de")


class PortalAwardsGetNoReferencePageTest(unittest.TestCase):
    def test_a_portal_award_is_served_but_gets_no_reference_doc(self):
        from datetime import date
        from core import university_portals
        from pipeline import reference_doc
        row = {"record_type": "programme", "category": "scholarship", "programme_name": "Jane Doe Memorial Scholarship",
               "organizer": "Montana State University", "official_url": "https://montana.academicworks.com/opportunities/1",
               "source_mechanism": university_portals.SOURCE_MECHANISM, "listing_id": "portal-montana-academicworks"}
        self.assertIsNone(reference_doc.reference_doc(row, date(2026, 12, 20)))
