import os
import sys
import unittest
from datetime import date, datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as core
from categories import programme_enrich as enrich
from categories.scholarships import scholarships
from categories.fellowships import fellowships
from categories.open_source import contributions
from tests.liveness import live, pending  # noqa: E402

CFG = scholarships.SCHOLARSHIP_CONFIG
EV = {"quote": "Applications close on 2026-12-01", "url": "https://official.example/apply"}
NOW = "2026-10-20T00:00:00Z"


def record(**kw):
    rec = {
        "programme_id": "hand-1", "title": "Hand Programme", "organizer": "Org",
        "official_url": "https://official.example/prog", "verified_by": "manual",
        "verified_at": "2026-10-19T00:00:00Z", "recheck_after": "2026-11-18",
        "programme_status": "open", "deadline": "2026-12-01", "funding": "$1,000",
        "official_evidence": {"status": EV, "deadline": EV, "funding": EV},
    }
    rec.update(kw)
    return rec


class VerifiedCreateTests(unittest.TestCase):
    def test_creates_full_row(self):
        row = core.apply_verifications([], [record()], NOW, config=CFG)[0]
        self.assertEqual(row["programme_name"], "Hand Programme")
        self.assertEqual(row["category"], CFG.category)
        self.assertEqual(row["source_kind"], "official")
        self.assertIn("official.example", row["logo_url"])
        self.assertTrue(live(row))

    def test_matches_existing_by_url_no_duplicate(self):
        existing = {"record_type": "programme", "category": CFG.category, "programme_id": "seed-x",
                    "programme_name": "Hand Programme", "official_url": "https://www.official.example/prog/"}
        out = core.apply_verifications([existing], [record()], NOW, config=CFG)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["programme_id"], "seed-x")
        self.assertTrue(out[0]["manually_verified"])

    def test_matches_existing_by_title_and_org(self):
        existing = {"record_type": "programme", "category": CFG.category, "programme_id": "seed-y",
                    "programme_name": "Hand Programme", "organizer": "Org", "official_url": "https://elsewhere.example/"}
        out = core.apply_verifications([existing], [record(official_url="https://official.example/new")], NOW, config=CFG)
        self.assertEqual(len(out), 1)

    def test_unretires_and_stays_subject_to_expiry(self):
        existing = {"record_type": "programme", "category": CFG.category, "programme_id": "hand-1",
                    "official_url": "https://official.example/prog", "hidden_reason": "source_removed", "is_live": False}
        out = core.apply_verifications([existing], [record()], NOW, config=CFG)
        self.assertIsNone(out[0]["hidden_reason"])
        out = core.apply_verifications([existing], [record()], "2026-12-30T00:00:00Z", config=CFG)
        self.assertEqual(out[0]["programme_status"], "needs_confirmation")


class SharedUrlTests(unittest.TestCase):
    def test_distinct_schemes_sharing_url_not_merged(self):
        url = "https://scholarships.gov.in/All-Scholarships"
        recs = [record(programme_id="nsp-%d" % i, title="Scheme %d" % i, official_url=url) for i in range(3)]
        out = core.apply_verifications([], recs, NOW, config=CFG)
        self.assertEqual(sorted(r["programme_id"] for r in out), ["nsp-0", "nsp-1", "nsp-2"])

    def test_cross_category_dedupe_needs_title_match(self):
        a = {"record_type": "programme", "category": "fellowship", "programme_id": "a", "programme_name": "Scheme A",
             "official_url": "https://p.gov.in/all", "is_live": True}
        b = dict(a, category="scholarship", programme_id="b", programme_name="Scheme B")
        self.assertEqual(core.dedupe_across_categories([a, b], NOW), 0)

    def test_gender_overlay_fields(self):
        row = core.apply_verifications([], [record(gender="female", age_limit="18-25", underrepresented=True)], NOW, config=CFG)[0]
        self.assertEqual((row["gender"], row["age_limit"], row["underrepresented"]), ("female", "18-25", True))


class HackathonVerificationTests(unittest.TestCase):
    def test_creates_hackathon_row_and_loader(self):
        from categories.hackathons import hackathons
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(hackathons.load_verifications(os.path.join(td, "missing.json")), [])
        rec = record(programme_id="hack-sih", title="Smart India Hackathon", official_url="https://sih.gov.in/",
                     start_date="2026-12-10", end_date="2026-12-12", location="Pune", team_min=2, team_max=6,
                     prize="Rs 1 lakh", top_prize="Rs 50,000")
        out = hackathons.apply_verifications([], [rec], NOW)
        row = out[0]
        self.assertEqual((row["record_type"], row["category"], row["status"]), ("hackathon", "hackathons", "open"))
        self.assertEqual(row["hackathon_id"], "https://sih.gov.in/")
        self.assertEqual(row["registration_deadline"], "2026-12-01")
        self.assertEqual((row["start_date"], row["end_date"], row["location"], row["team_min"], row["team_max"]),
                         ("2026-12-10", "2026-12-12", "Pune", 2, 6))
        self.assertEqual((row["prize"], row["top_prize"]), ("Rs 1 lakh", "Rs 50,000"))
        self.assertEqual(row["application_url"], "https://sih.gov.in/")
        again = hackathons.apply_verifications(out, [rec], NOW)
        self.assertEqual(len(again), 1)


class RegionTests(unittest.TestCase):
    def test_tld_fallbacks(self):
        for url, region in (("https://x.ac.in/a", "India"), ("https://x.gov.in", "India"), ("https://x.res.in", "India"),
                            ("https://x.ac.uk", "UK"), ("https://x.edu", "US"), ("https://x.de", "Europe"),
                            ("https://x.ca", "Canada"), ("https://x.com.au", "Australia"), ("https://x.jp", "Asia")):
            self.assertEqual(enrich.fallback_region({"official_url": url}), region, url)

    def test_worldwide_and_country_text(self):
        self.assertEqual(enrich.fallback_region({"official_url": "https://x.org/", "description": "Open to applicants worldwide."}), "Global")
        self.assertEqual(enrich.fallback_region({"official_url": "https://x.org/", "eligibility": "Eligibility: applicants must live in Germany."}), "Europe")
        self.assertIsNone(enrich.fallback_region({"official_url": "https://x.org/", "description": "A fellowship."}))

    def test_known_org(self):
        self.assertEqual(enrich.fallback_region({"official_url": "https://fellowship.mlh.io/"}), "Global")


class FormalTokenTests(unittest.TestCase):
    def test_tokens_present(self):
        for token in ("scholarship", "grant", "fellowship", "award", "prize", "competition",
                      "accelerator", "incubator", "cohort", "ambassador"):
            self.assertIn(token, core.FORMAL_PROGRAMME_TOKENS)

    def test_junk_still_rejected(self):
        for title, url in (("How to win a scholarship", "https://x.org/s"),
                           ("Scholarship tips", "https://x.org/blog/tips"),
                           ("Software Engineer", "https://boards.greenhouse.io/x"),
                           ("Contact us", "https://x.org/contact"),
                           ("Scholarship Jobs | Apply", "https://x.org/j")):
            self.assertFalse(core.programme_title_ok(title, url, "scholarship")[0], title)

    def test_valid_scholarship_page_parses_as_formal(self):
        html = "<html><body><h1>Merit Scholarship</h1><p>Scholarship applications are accepted on a rolling basis.</p><a href='/apply'>Apply</a></body></html>"
        seed = {"source_id": "s", "programme_id": "s", "programme_name": "Merit Scholarship", "organizer": "O",
                "official_url": "https://o.example/s", "allowed_path_hints": [], "check_cadence": "daily"}
        rec, _obs = core.parse_programme(seed, html, datetime(2026, 10, 20, tzinfo=timezone.utc), config=CFG)
        self.assertEqual(rec["programme_status"], "rolling")

    def test_entrants_scope_reaches_the_row(self):
        html = "<html><body><h1>Merit Scholarship</h1><p>Scholarship applications are accepted on a rolling basis.</p><a href='/apply'>Apply</a></body></html>"
        seed = {"source_id": "s", "programme_id": "s", "programme_name": "Merit Scholarship", "organizer": "O",
                "official_url": "https://o.example/s", "allowed_path_hints": [], "check_cadence": "daily"}
        when = datetime(2026, 10, 20, tzinfo=timezone.utc)
        rec, _obs = core.parse_programme(dict(seed, scope="institution_entrants"), html, when, config=CFG)
        self.assertEqual(rec["scope"], "institution_entrants")
        rec, _obs = core.parse_programme(dict(seed, scope="open"), html, when, config=CFG)
        self.assertNotIn("scope", rec)


class RetireDedupeTests(unittest.TestCase):
    def test_stale_needs_confirmation_retired(self):
        old = {"record_type": "programme", "category": "grant", "programme_status": "needs_confirmation",
               "needs_confirmation": True, "first_seen": "2026-01-01T00:00:00+00:00", "official_evidence": {}}
        fresh = dict(old, first_seen="2026-10-01T00:00:00+00:00")
        evid = dict(old, official_evidence={"status": {"quote": "q", "url": "u"}})
        rows = [old, fresh, evid]
        self.assertEqual(core.retire_stale_needs_confirmation("grant", rows, date(2026, 10, 20), NOW), 1)
        self.assertEqual(old["hidden_reason"], "stale_needs_confirmation")
        self.assertNotIn("hidden_reason", fresh)
        self.assertNotIn("hidden_reason", evid)

    def test_cross_category_dedupe_keeps_primary(self):
        a = {"record_type": "programme", "category": "fellowship", "programme_id": "a", "programme_name": "X Fellowship",
             "official_url": "https://o.org/x", "is_live": True}
        b = {"record_type": "programme", "category": "scholarship", "programme_id": "b", "programme_name": "X Fellowship",
             "official_url": "https://www.o.org/x/", "is_live": True}
        self.assertEqual(core.dedupe_across_categories([a, b], NOW), 1)
        self.assertEqual(b["hidden_reason"], "duplicate_category")
        self.assertNotIn("hidden_reason", a)


class ConcurrencyTests(unittest.TestCase):
    def test_collect_order_deterministic_with_workers(self):
        import tempfile, time, random
        seeds = tuple({"source_id": "s%d" % i, "programme_id": "s%d" % i, "programme_name": "Prog %d Fellowship" % i,
                       "organizer": "O%d" % i, "official_url": "https://h%d.example/p" % i,
                       "allowed_path_hints": [], "check_cadence": "daily"} for i in range(12))
        cfg = core.ProgrammeConfig("fellowship", "fellowship", seeds, "", "")
        def fetch(url):
            time.sleep(random.random() * 0.02)
            return "<html><body>Fellowship applications are accepted on a rolling basis. <a href='/apply'>Apply</a></body></html>", url
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {core.WORKERS_ENV: "8"}), \
                mock.patch.object(core, "load_verifications", return_value=[]), \
                mock.patch.object(core, "recheck_official_urls", return_value=core.NO_RECHECK), \
                mock.patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            result = core.collect(cfg, fetch=fetch, lake_path=os.path.join(d, "l.json"),
                                  observations_path=os.path.join(d, "o.json"))
        self.assertEqual([o["programme_id"] for o in result["observations"]], ["s%d" % i for i in range(12)])


class GithubTokenTests(unittest.TestCase):
    def test_gh_pat_preferred(self):
        with mock.patch.dict(os.environ, {"GH_PAT": "pat", "GITHUB_TOKEN": "gt"}):
            self.assertEqual(contributions._github_token(), "pat")
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "gt"}, clear=True):
            self.assertEqual(contributions._github_token(), "gt")

    def test_search_error_logged(self):
        from urllib.error import HTTPError
        import io
        def boom(query, token):
            raise HTTPError("u", 403, "Forbidden", {"X-RateLimit-Remaining": "0"}, io.BytesIO(b'{"message":"API rate limit exceeded"}'))
        with mock.patch("builtins.print") as pr, mock.patch.object(contributions, "_discovery_sleep"):
            self.assertEqual(contributions.discover_repos("t", "2026-10-20T00:00:00+00:00", search_fetch=boom), [])
        self.assertIn("HTTP 403", str(pr.call_args_list[0]))


if __name__ == "__main__":
    unittest.main()


class OpeningQuoteTest(unittest.TestCase):
    def test_heading_joined_with_date_line(self):
        from datetime import date as d
        from categories import programme_core as pc
        for text, iso in (
            ("General Application Period.\nDecember 1, 2026 – February 3, 2027\nOther.", "2026-12-01"),
            ("Junior Application Period:.\nJanuary 10 – February 20, 2027.\nOther.", "2027-01-10"),
        ):
            w = pc.detect_applicant_windows(text, d(2026, 11, 13))
            w = [x for x in w if x["start"].isoformat() == iso][0]
            self.assertLessEqual(len(w["quote"]), 200)
            self.assertTrue(pc.quote_has_date(w["quote"], iso), w["quote"])
            self.assertIn("Application Period", w["quote"])

    def test_quote_has_date_forms(self):
        from categories.programme_core import quote_has_date as q
        self.assertTrue(q("Opens 10 January 2027", "2027-01-10"))
        self.assertTrue(q("Opens Jan 10", "2027-01-10"))
        self.assertTrue(q("Opens 2027-01-10", "2027-01-10"))
        self.assertTrue(q("Opens 1/10/2027", "2027-01-10"))
        self.assertFalse(q("General Application Period.", "2027-01-10"))
        self.assertFalse(q("Opens 11 January 2027", "2027-01-10"))


class OpensPatternTest(unittest.TestCase):
    def test_explicit_recurring_only(self):
        from categories.programme_core import detect_opens_pattern as d
        a = d("Applications open every September. Details follow.", "u")
        self.assertEqual((a["month"], a["day"], a["url"]), (9, None, "u"))
        self.assertEqual(d("The application portal opens in early December each year.", "u")["month"], 12)
        b = d("Applications open annually on 1 March.", "u")
        self.assertEqual((b["month"], b["day"]), (3, 1))
        self.assertIsNone(d("Applications opened on 1 March 2026.", "u"))
        self.assertIsNone(d("Applications open in September.", "u"))
        self.assertIsNone(d("The deadline is every March.", "u"))


class OfficialOpeningQuoteTest(unittest.TestCase):
    def test_real_cases(self):
        from categories.programme_core import official_opening_quote as q
        no = [("Applications Close: December 15, 2026", "2026-12-15"),
              ("Decisions will be notified by December 31, 2026", "2026-12-31"),
              ("Program dates: January 11 – February 19, 2027", "2027-01-11"),
              ("Application Period: December 1st, 2026 – February 3rd, 2027.", "2027-02-03"),
              ("Skip to main content. " + "Join a wonderful programme for talented people, " * 8 + "applications open on December 1, 2026.", "2026-12-01")]
        yes = [("Application Period: December 1st, 2026 – February 3rd, 2027.", "2026-12-01"),
               ("Online application: November 15, 2026 – February 15, 2027.", "2026-11-15"),
               ("The next call will open. on November 15, 2026. .", "2026-11-15"),
               ("Applications accepted between 12/01/2026 - 02/15/2027.", "2026-12-01")]
        for text, iso in no:
            self.assertIsNone(q(text, iso), text)
        for text, iso in yes:
            self.assertTrue(q(text, iso), text)

    def test_long_blob_trims_to_sentence(self):
        from categories.programme_core import official_opening_quote as q
        blob = "Great programme for talented people. " * 8 + "Applications open on December 1, 2026. " + "More blurb here. " * 8
        self.assertEqual(q(blob, "2026-12-01"), "Applications open on December 1, 2026.")

    def test_headingless_line_is_a_sentence(self):
        from datetime import date as d
        from categories import programme_core as pc
        w = pc.detect_applicant_windows("Junior Application Period:\nJanuary 10 – February 20, 2027\nOther.", d(2026, 11, 13))
        self.assertTrue(any(x["start"].isoformat() == "2027-01-10" for x in w))


class RunClockTests(unittest.TestCase):
    """Liveness and verification expiry follow the clock a run is given, never the wall clock."""

    def test_apply_verifications_judges_deadline_by_given_now(self):
        rec = record(verified_at="1999-12-20T00:00:00Z", recheck_after="2000-02-01", deadline="2000-01-10")
        before = core.apply_verifications([], [rec], "2000-01-01T00:00:00Z", config=CFG)[0]
        self.assertTrue(live(before))
        after = core.apply_verifications([], [rec], "2000-01-20T00:00:00Z", config=CFG)[0]
        self.assertNotEqual(live(after), True)

    def test_category_postprocess_judges_deadline_by_given_today(self):
        seed = scholarships.SOURCE_REGISTRY[0]
        row = {"record_type": "programme", "programme_id": seed["programme_id"], "programme_status": "open",
               "deadline": "2000-01-10", "lifecycle": "closed"}
        self.assertTrue(live(scholarships._postprocess([row], [], date(2000, 1, 1))[0]))
        self.assertFalse(live(scholarships._postprocess([row], [], date(2000, 1, 20))[0]))

    def _collect(self, td, checked_at, recheck_calls):
        import json
        url = "https://clock-test.example/programme"
        seed = {"source_id": "clock-test", "programme_id": "clock-test", "programme_name": "Clock Test Scholarship",
                "organizer": "Clock Org", "official_url": url, "allowed_path_hints": ["/programme"],
                "check_cadence": "daily"}
        ev = {"quote": "Applications are open until 2000-06-01", "url": url}
        verification = {"programme_id": "clock-test", "title": "Clock Test Scholarship", "organizer": "Clock Org",
                        "official_url": url, "verified_by": "manual", "verified_at": "2000-01-01T00:00:00Z",
                        "recheck_after": "2000-02-01", "programme_status": "open", "deadline": "2000-06-01",
                        "official_evidence": {"status": ev, "deadline": ev}}
        verifications_path = os.path.join(td, "verifications.json")
        with open(verifications_path, "w") as fh:
            json.dump([verification], fh)
        cfg = core.ProgrammeConfig(category="scholarship", opportunity_type="scholarship", source_registry=(seed,),
                                   observations_path=os.path.join(td, "obs.json"), verifications_path=verifications_path)

        def failed_fetch(_url):
            raise RuntimeError("fixture read failure")

        def recheck_fetch(u):
            recheck_calls.append(u)
            return 200, u, "<html></html>", None

        lake = os.path.join(td, "lake-{}.json".format(checked_at.date()))
        with mock.patch.dict(os.environ, {"XLAKE_GENERATED_SEEDS_DIR": td}):
            core.collect(cfg, fetch=failed_fetch, checked_at=checked_at, lake_path=lake, recheck_fetch=recheck_fetch)
        with open(lake) as fh:
            return next(r for r in json.load(fh) if r.get("programme_id") == "clock-test")

    def test_collect_uses_checked_at_for_verification_expiry(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            calls = []
            fresh = self._collect(td, datetime(2000, 1, 15, tzinfo=timezone.utc), calls)
            self.assertTrue(live(fresh))
            self.assertNotIn("verification_flag", fresh)
            self.assertEqual(calls, ["https://clock-test.example/programme"])  # injected, never the network
            expired = self._collect(td, datetime(2000, 3, 1, tzinfo=timezone.utc), [])
            self.assertFalse(live(expired))
            self.assertEqual(expired["verification_flag"], "verification_expired")
