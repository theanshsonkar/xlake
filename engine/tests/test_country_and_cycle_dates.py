"""Programme country (stored evidence only) and stale cycle dates (opens / last_deadline / proof)."""
import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as pc  # noqa: E402
from categories import programme_enrich as enrich  # noqa: E402
from core import cycles, lifecycle  # noqa: E402
from core.opportunity_text import (  # noqa: E402
    date_roles, detect_applicant_windows, official_opening_quote, unbacked_deadline)
from pipeline import rowshape  # noqa: E402
from pipeline.rowshape import to_standard  # noqa: E402
from tests.liveness import lake  # noqa: E402

TODAY = date.today()
GSOC_QUOTE = ("Read More. Open Source, Open Doors, Apply Now for Google Summer of Code!. "
              "By Google Open Source, Mar 16, 2026.")
SWE_URL = "https://swe.org/scholarships/jabil-cares-foundation-women-in-engineering-scholarship/"


def iso(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


def prog(**kw):
    r = {"record_type": "programme", "category": "scholarship", "programme_id": "p1",
         "programme_name": "Test Scholarship", "organizer": "Test Foundation",
         "official_url": "https://test.org/p", "application_url": "https://test.org/apply",
         "programme_status": "open", "is_live": True, "last_checked_at": TODAY.isoformat() + "T08:00:00+00:00",
         "official_evidence": {"status": {"quote": "Applications are open.", "url": "https://test.org/p"}}}
    r.update(kw)
    return lake(r)


class PublicationDateIsNoApplicantDate(unittest.TestCase):
    def test_gsoc_byline_is_no_window_and_no_opening(self):
        self.assertEqual(detect_applicant_windows(GSOC_QUOTE, date(2026, 12, 16)), [])
        self.assertIsNone(official_opening_quote(GSOC_QUOTE, "2026-03-16"))
        self.assertIsNone(official_opening_quote("By Google Open Source, Mar 16, 2026.", "2026-03-16"))
        # a stored deadline on that quote is no longer backed (date_rejudge clears it)
        self.assertTrue(unbacked_deadline(GSOC_QUOTE, date(2026, 3, 16), date(2026, 12, 16)))

    def test_open_source_is_not_an_opening_cue(self):
        self.assertIsNone(official_opening_quote("Open Source Week, March 3, 2027.", "2027-03-03"))
        roles = date_roles("Open-source programme applications open on 5 January 2027.", 2027)
        self.assertEqual(roles[0]["role"], "opening")

    def test_posted_and_byline_dates_are_events(self):
        self.assertEqual(date_roles("Posted on March 3, 2026. Applications close April 1, 2026.", 2026)[0]["role"],
                         "event")
        self.assertEqual(date_roles("Published 3 March 2026.", 2026)[0]["role"], "event")
        self.assertEqual(date_roles("By Jane Doe, March 3, 2026.", 2026)[0]["role"], "event")

    def test_by_a_date_is_still_a_deadline(self):
        self.assertEqual(date_roles("By March 1, 2027, submit your form.", 2027)[0]["role"], "deadline")
        self.assertEqual(date_roles("Apply by Friday, March 16, 2027.", 2027)[0]["role"], "deadline")
        self.assertNotEqual(date_roles("Applications are accepted. By Monday, March 1, 2027 submit.", 2027)[0]["role"],
                            "event")


class ServedOpeningDate(unittest.TestCase):
    def gsoc(self, **kw):
        base = {"programme_status": "needs_confirmation", "opening_date": "2026-03-16", "opens_quote_dated": True,
                "deadline": None, "cycles": [{"opens": "2026-03-16", "deadline": "2026-03-16", "first_seen": "2026-03-01"}],
                "official_evidence": {
                    "status": {"quote": "The timeline for Google Summer of Code can shift a bit each year.",
                               "url": "https://developers.google.com/open-source/gsoc/timeline"},
                    "opening_date": {"quote": "By Google Open Source, Mar 16, 2026.",
                                     "url": "https://summerofcode.withgoogle.com/"}}}
        base.update(kw)
        return prog(**base)

    def test_gsoc_shape_serves_no_stale_opening_or_last_deadline(self):
        s = to_standard(self.gsoc())
        self.assertIsNone(s["opens"])
        self.assertIsNone(s["last_deadline"])
        self.assertIsNone(lifecycle._opening(self.gsoc()))

    def test_a_stored_flag_is_rejudged_with_todays_rule(self):
        row = self.gsoc(official_evidence={"opening_date": {
            "quote": "Applications open " + date.fromisoformat(iso(20)).strftime("%B %d, %Y") + ".",
            "url": "https://test.org/p"}}, opening_date=iso(20), cycles=[])
        self.assertEqual(rowshape._dated_opens(row), iso(20))

    def test_past_opening_is_history_unless_the_row_is_open(self):
        quote = {"quote": "Applications open " + date.fromisoformat(iso(-30)).strftime("%B %d, %Y") + ".",
                 "url": "https://test.org/p"}
        live = prog(opening_date=iso(-30), opens_quote_dated=True, deadline=iso(40),
                    official_evidence={"opening_date": quote})
        self.assertEqual(to_standard(live)["status"], "open")
        self.assertEqual(to_standard(live)["opens"], iso(-30))  # the open window's opening
        listed = prog(opening_date=iso(-30), opens_quote_dated=True, deadline=None, programme_status="needs_confirmation",
                      official_evidence={"opening_date": quote})
        listed["lifecycle"] = lifecycle.LISTED
        self.assertNotEqual(to_standard(listed)["status"], "open")
        self.assertIsNone(to_standard(listed)["opens"])


class ServedLastDeadline(unittest.TestCase):
    def test_opening_stored_as_last_deadline_on_an_open_row(self):
        # "Application Period: December 1st, 2026 - February 3rd, 2027" with last_deadline 2026-12-01
        row = prog(opening_date=iso(-18), deadline=iso(46), last_deadline=iso(-18),
                   next_cycle_hint="Last deadline %s; next cycle expected around December 2027" % iso(-18))
        s = to_standard(row)
        self.assertIsNone(s["last_deadline"])
        self.assertIsNone(s["next_cycle"])

    def test_extended_or_earlier_round_deadline_is_not_the_last_cycle(self):
        row = prog(opening_date=iso(-200), deadline=iso(5), last_deadline=iso(-20))
        self.assertIsNone(to_standard(row)["last_deadline"])
        row = prog(deadline=iso(20), last_deadline=iso(-70))  # no opening: one cycle a year
        self.assertIsNone(to_standard(row)["last_deadline"])

    def test_a_real_last_cycle_stays(self):
        row = prog(deadline=iso(40), last_deadline=iso(-330))
        self.assertEqual(to_standard(row)["last_deadline"], iso(-330))
        closed = {"opening_date": iso(-120), "last_deadline": iso(-30), "deadline": None}
        self.assertEqual(rowshape.last_cycle_deadline(lake(dict(prog(), **closed, programme_status="closed",
                                                                 lifecycle="closed")), TODAY)[0], iso(-30))

    def test_cycle_with_one_date_for_opening_and_deadline_is_skipped(self):
        row = prog(deadline=None, programme_status="needs_confirmation",
                   cycles=[{"opens": iso(-100), "deadline": iso(-100)}, {"opens": None, "deadline": iso(-400)}])
        self.assertEqual(rowshape.last_cycle_deadline(row, TODAY)[0], iso(-400))

    def test_merge_cycle_keeps_no_opening_equal_to_its_deadline(self):
        found = []
        cycles.merge_cycle(found, "2026-03-16", "2026-03-16", "2026-03-20", "By Google Open Source, Mar 16, 2026.", "u")
        self.assertIsNone(found[0]["opens"])
        self.assertNotIn("opens_quote", found[0])


class ProofStatesTheDate(unittest.TestCase):
    def test_proof_is_the_quote_that_writes_the_served_deadline(self):
        day = date.fromisoformat(iso(30))
        row = prog(deadline=day.isoformat(), official_evidence={
            "status": {"quote": "Applications are open for the 2027 cohort.", "url": "https://test.org/p"},
            "deadline": {"quote": "Deadline: %s." % day.strftime("%B %d, %Y"), "url": "https://test.org/p"}})
        self.assertTrue(to_standard(row)["proof"]["quote"].startswith("Deadline:"))

    def test_status_quote_stays_when_no_quote_states_the_date(self):
        row = prog(deadline=iso(30), official_evidence={
            "status": {"quote": "Applications are open for the 2027 cohort.", "url": "https://test.org/p"}})
        self.assertEqual(to_standard(row)["proof"]["quote"], "Applications are open for the 2027 cohort.")


class SeedRegion(unittest.TestCase):
    def test_rule(self):
        self.assertEqual(pc.seed_region("India", "text", "US"), ("US", pc.REGION_SEED))
        self.assertEqual(pc.seed_region("India", None, "US"), ("US", pc.REGION_SEED))  # read before bases were kept
        self.assertEqual(pc.seed_region("India", "restricted", "US"), ("India", "restricted"))
        self.assertEqual(pc.seed_region("UK", "host", "Global"), ("UK", "host"))  # Global is no country
        self.assertEqual(pc.seed_region(None, None, "Global"), ("Global", pc.REGION_SEED))
        self.assertEqual(pc.seed_region("US", "host", None), ("US", "host"))

    def test_stored_rows_are_settled_without_a_reread(self):
        swe = {"record_type": "programme", "programme_id": "swe-jabil", "region": "India", "official_url": SWE_URL}
        stated = {"record_type": "programme", "programme_id": "stated", "region": "India", "region_basis": "restricted"}
        nehru = {"record_type": "programme", "programme_id": "nehru", "region": "India",
                 "official_evidence": {"eligibility": {"quote": "Applicants must be Indian citizens.",
                                                       "url": "https://usief.org.in/f"}}}
        other = {"record_type": "programme", "programme_id": "no-seed", "region": "India"}
        seeds = [{"programme_id": "swe-jabil", "region_hint": "US"}, {"programme_id": "stated", "region_hint": "US"},
                 {"programme_id": "nehru", "region_hint": "US"}]
        self.assertEqual(pc.settle_seed_regions([swe, stated, nehru, other], seeds), 1)
        self.assertEqual((swe["region"], swe["region_basis"]), ("US", pc.REGION_SEED))
        self.assertEqual(stated["region"], "India")
        self.assertEqual((nehru["region"], nehru["region_basis"]), ("India", "restricted"))
        self.assertEqual(other["region"], "India")
        self.assertEqual(to_standard(prog(**{k: v for k, v in swe.items() if k != "record_type"}))["country"], "US")


class ProgrammeCountry(unittest.TestCase):
    def country(self, **kw):
        return rowshape.programme_country(dict({"official_url": "https://test.org/p"}, **kw))

    def test_stated_location_first(self):
        self.assertEqual(self.country(location="Berlin, Germany", region="US"), "DE")

    def test_continent_region_takes_the_official_sites_national_domain(self):
        self.assertEqual(self.country(region="Europe", official_url="https://www.daad.de/en/x"), "DE")
        self.assertEqual(self.country(region="Europe", official_url="https://www.aka.fi/en/postdoc"), "FI")
        self.assertEqual(self.country(region="Asia", official_url="https://www.a-star.edu.sg/x"), "SG")

    def test_no_country_without_evidence(self):
        self.assertIsNone(self.country(region="Global", official_url="https://www.daad.de/x"))  # page: open to all
        self.assertIsNone(self.country(region="Europe", official_url="https://erasmus-plus.example.eu/x"))
        self.assertIsNone(self.country(region="Latin America", official_url="https://startup.co/x"))
        self.assertIsNone(self.country(region=None, official_url="https://foundation.org/x"))
        self.assertIsNone(self.country(region="Europe", official_url="https://foo.org/x"))

    def test_guessed_region_gives_way_to_the_national_domain(self):
        self.assertEqual(self.country(region="Canada", region_basis="text",
                                      official_url="https://www.nzscholarships.govt.nz/x"), "NZ")
        self.assertEqual(self.country(region="India", region_basis="restricted",
                                      official_url="https://cscuk.fcdo.gov.uk/apply/"), "IN")
        self.assertEqual(self.country(region="US", region_basis=pc.REGION_SEED,
                                      official_url="https://www.usief.org.in/x"), "US")

    def test_country_from_host(self):
        self.assertEqual(enrich.country_from_host("https://www.ox.ac.uk/x"), "GB")
        self.assertEqual(enrich.country_from_host("https://www.iitb.ac.in/x"), "IN")
        for url in ("https://isb.edu/x", "https://foo.io/", "https://foo.co/", "https://x.eu/", "https://mlh.io/",
                    "https://summerofcode.withgoogle.com/", "not a url"):
            self.assertIsNone(enrich.country_from_host(url), url)

    def test_remote_programme_is_served_remote(self):
        s = to_standard(prog(remote=True, location="Remote"))
        self.assertEqual(s["workplace"], "remote")
        self.assertIsNone(s["country"])


class ApplicantStatement(unittest.TestCase):
    def test_one_sentence_states_who_may_apply(self):
        self.assertEqual(enrich.applicants_quote("About us. The fellowship is open to applicants of any nationality. "
                                                 "The deadline is 1 May."),
                         "The fellowship is open to applicants of any nationality.")
        self.assertEqual(enrich.applicants_quote("Applicants must be U.S. citizens or permanent residents."),
                         "Applicants must be U.S. citizens or permanent residents.")

    def test_disagreeing_sentences_give_none(self):
        self.assertIsNone(enrich.applicants_quote("Applicants must be U.S. citizens or permanent residents. "
                                                  "International students are eligible to apply."))
        self.assertIsNone(enrich.applicants_quote("We fund research in many countries."))

    def test_quote_reaches_the_served_eligibility(self):
        row = prog(official_evidence={"applicants": {"quote": "Open to applicants of any nationality.",
                                                     "url": "https://test.org/p"}})
        self.assertEqual(to_standard(row)["eligibility"]["countries_mode"], "open")

    def test_online_delivery(self):
        r = enrich._REMOTE_PROGRAMME
        self.assertTrue(r.search("The programme is held entirely online over 8 weeks"))
        self.assertTrue(r.search("The internship is remote."))
        self.assertFalse(r.search("The webinar will be held online"))
        self.assertFalse(r.search("Use our online application portal"))


if __name__ == "__main__":
    unittest.main()
