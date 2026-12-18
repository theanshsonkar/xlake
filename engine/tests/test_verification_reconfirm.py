"""Deterministic auto-reconfirmation of expired hand verifications (offline).

A record whose recheck_after has passed is served as verified again only when this
run read its official page and every evidence page (HTTP 2xx, text) and found every
evidence quote on the page it cites. Anything else leaves it expired; nothing carries
over to the next run.
"""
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
from categories import programme_core as core
from core import lifecycle as L
from tests.liveness import live, pending  # noqa: E402

CFG = core.ProgrammeConfig(category="research", opportunity_type="research", source_registry=(),
                           observations_path="", verifications_path="")
OFFICIAL = "https://official.example/programme"
DATES = "https://official.example/dates"
STATUS_EV = {"quote": "Applications are  OPEN", "url": OFFICIAL}
DEADLINE_EV = {"quote": "Deadline: 2027-03-01", "url": DATES}
CHECK = "2026-12-06T10:00:00+00:00"   # run clock: after recheck_after
PAGES = {
    OFFICIAL: (200, OFFICIAL, "<h1>Programme</h1><p>Applications are <b>open</b> now.</p>", None),
    DATES: (200, DATES, "<li>Deadline: 2027-03-01</li>", None),
}


def record(**kw):
    rec = {"programme_id": "rc-1", "title": "Reconfirm Programme", "organizer": "Org",
           "official_url": OFFICIAL, "verified_by": "manual", "verified_at": "2026-09-01T00:00:00Z",
           "recheck_after": "2026-11-01", "programme_status": "open", "deadline": "2027-03-01",
           "official_evidence": {"status": STATUS_EV, "deadline": DEADLINE_EV}}
    rec.update(kw)
    return rec


def fetcher(pages, calls=None):
    def fetch(url):
        if calls is not None:
            calls.append(url)
        return pages[url]
    return fetch


def with_page(url, response):
    pages = dict(PAGES)
    pages[url] = response
    return pages


class RecheckReconfirmTest(unittest.TestCase):
    def test_all_quotes_found_reconfirms_with_check_time_and_one_fetch_per_url(self):
        calls = []
        result = core.recheck_official_urls([record(), record(programme_id="rc-2")],
                                            fetch=fetcher(PAGES, calls), checked_at=CHECK)
        self.assertEqual(result.reconfirmed, {"rc-1": CHECK, "rc-2": CHECK})
        self.assertEqual(result.flags, {})
        self.assertEqual(sorted(calls), sorted([OFFICIAL, DATES]))

    def test_one_missing_quote_is_not_reconfirmed_nor_flagged(self):
        pages = with_page(DATES, (200, DATES, "<li>Deadline: to be announced</li>", None))
        result = core.recheck_official_urls([record()], fetch=fetcher(pages), checked_at=CHECK)
        self.assertEqual(result, core.RecheckResult(flags={}, reconfirmed={}))

    def test_quote_found_on_another_page_does_not_count(self):
        ev = {"status": STATUS_EV, "deadline": dict(DEADLINE_EV, url=OFFICIAL)}  # quote is on DATES only
        result = core.recheck_official_urls([record(official_evidence=ev)], fetch=fetcher(PAGES), checked_at=CHECK)
        self.assertEqual(result.reconfirmed, {})

    def test_failed_reads_never_reconfirm_or_flag(self):
        failures = {
            "official 403": with_page(OFFICIAL, (403, OFFICIAL, "<p>Applications are open</p>", None)),
            "official timeout": with_page(OFFICIAL, (None, OFFICIAL, "", "timeout")),
            "robots disallowed": with_page(OFFICIAL, (None, OFFICIAL, "", "robots_disallowed")),
            "evidence page blocked": with_page(DATES, (403, DATES, "", "blocked")),
            "evidence page empty": with_page(DATES, (200, DATES, "", None)),
            "redirect only": with_page(DATES, (301, DATES, "<li>Deadline: 2027-03-01</li>", None)),
        }
        for name, pages in failures.items():
            with self.subTest(name):
                result = core.recheck_official_urls([record()], fetch=fetcher(pages), checked_at=CHECK)
                self.assertEqual(result, core.RecheckResult(flags={}, reconfirmed={}))

    def test_fetch_exception_is_a_failed_read(self):
        def boom(url):
            raise OSError("network down")
        result = core.recheck_official_urls([record()], fetch=boom, checked_at=CHECK)
        self.assertEqual(result, core.RecheckResult(flags={}, reconfirmed={}))

    def test_404_still_flags_and_never_reconfirms(self):
        pages = with_page(OFFICIAL, (404, OFFICIAL, "", None))
        result = core.recheck_official_urls([record()], fetch=fetcher(pages), checked_at=CHECK)
        self.assertEqual(result.flags, {"rc-1": "official_url_http_404"})
        self.assertEqual(result.reconfirmed, {})

    def test_record_without_evidence_is_not_reconfirmed(self):
        result = core.recheck_official_urls([record(official_evidence={})], fetch=fetcher(PAGES), checked_at=CHECK)
        self.assertEqual(result.reconfirmed, {})

    def test_record_without_recheck_after_is_rechecked_too(self):
        # Every record expires (verified_at + DEFAULT_RECHECK_DAYS), so every record can re-earn itself.
        rec = record(programme_id="rc-2", recheck_after=None)
        result = core.recheck_official_urls([rec], fetch=fetcher(PAGES), checked_at=CHECK)
        self.assertEqual(result.reconfirmed, {"rc-2": CHECK})


def reconfirmed(*ids):
    return core.RecheckResult(flags={}, reconfirmed={i: CHECK for i in ids})


class ApplyReconfirmedTest(unittest.TestCase):
    def apply(self, rows, rec, recheck=None, now=CHECK):
        out = core.apply_verifications(rows, [rec], now, config=CFG, recheck=recheck)
        return next(r for r in out if r.get("programme_id") == rec["programme_id"])

    def test_expired_and_reconfirmed_is_served_open_with_auto_basis(self):
        rec = record()
        row = self.apply([], rec, reconfirmed("rc-1"))
        self.assertEqual(L.infer(row), L.OPEN)
        self.assertNotIn("verification_flag", row)
        self.assertEqual(row["programme_status"], "open")
        self.assertEqual(row["verification_basis"], "auto_reconfirmed")
        self.assertEqual(row["reconfirmed_at"], CHECK)
        self.assertEqual(row["verified_at"], "2026-09-01T00:00:00Z")
        self.assertEqual(row["verified_by"], "manual")
        self.assertEqual(row["official_evidence"]["status"], STATUS_EV)
        self.assertEqual(row["official_evidence"]["deadline"], DEADLINE_EV)
        self.assertEqual(rec["recheck_after"], "2026-11-01")  # the human record is untouched

    def test_expired_without_reconfirmation_needs_confirmation(self):
        row = self.apply([], record(), core.NO_RECHECK)
        self.assertEqual(L.infer(row), L.RECHECK_DUE)
        self.assertEqual(L.recheck_reason(row), L.DETAILS_UNCONFIRMED)
        self.assertEqual(row["verification_flag"], "verification_expired")
        self.assertNotIn("verification_basis", row)
        self.assertNotIn("reconfirmed_at", row)

    def test_fresh_record_is_manual_basis(self):
        row = self.apply([], record(recheck_after="2027-01-01"))
        self.assertEqual(L.infer(row), L.OPEN)
        self.assertEqual(row["verification_basis"], "manual")
        self.assertNotIn("reconfirmed_at", row)

    def test_flag_beats_reconfirmation(self):
        recheck = core.RecheckResult(flags={"rc-1": "official_url_http_404"}, reconfirmed={"rc-1": CHECK})
        row = self.apply([], record(), recheck)
        self.assertEqual(L.infer(row), L.RECHECK_DUE)
        self.assertEqual(L.recheck_reason(row), L.DETAILS_UNCONFIRMED)
        self.assertEqual(row["verification_flag"], "official_url_http_404")

    def test_reconfirmed_with_past_deadline_is_not_open(self):
        rec = record(deadline="2026-11-20", official_evidence={
            "status": STATUS_EV, "deadline": {"quote": "Deadline: 2026-11-20", "url": DATES}})
        row = self.apply([{"record_type": "programme", "category": "research", "programme_id": "rc-1",
                           "official_url": OFFICIAL, "is_live": True}], rec, reconfirmed("rc-1"))
        self.assertEqual(L.infer(row), L.CLOSED)
        self.assertNotEqual(row["programme_status"], "open")
        self.assertFalse(live(row))

    def test_reconfirmation_is_not_carried_to_a_run_that_cannot_read(self):
        first = self.apply([], record(), reconfirmed("rc-1"))
        self.assertEqual(L.infer(first), L.OPEN)
        second = self.apply([first], record(), core.NO_RECHECK, now="2026-12-07T10:00:00+00:00")
        self.assertEqual(L.infer(second), L.RECHECK_DUE)
        self.assertEqual(L.recheck_reason(second), L.DETAILS_UNCONFIRMED)
        self.assertEqual(second["verification_flag"], "verification_expired")
        self.assertNotIn("reconfirmed_at", second)
        self.assertNotIn("verification_basis", second)

    def test_end_to_end_recheck_then_apply(self):
        result = core.recheck_official_urls([record()], fetch=fetcher(PAGES), checked_at=CHECK)
        self.assertEqual(L.infer(self.apply([], record(), result)), L.OPEN)
        missing = with_page(DATES, (200, DATES, "<li>closed</li>", None))
        result = core.recheck_official_urls([record()], fetch=fetcher(missing), checked_at=CHECK)
        self.assertEqual(L.infer(self.apply([], record(), result)), L.RECHECK_DUE)
        self.assertEqual(L.recheck_reason(self.apply([], record(), result)), L.DETAILS_UNCONFIRMED)


class VerifiedStatusMappingTest(unittest.TestCase):
    """A fresh or reconfirmed verification's programme_status settles the row's lifecycle."""

    def live_row(self):
        return {"record_type": "programme", "category": "research", "programme_id": "rc-1",
                "official_url": OFFICIAL, "is_live": True}

    def unverified_row(self):
        return dict(self.live_row(), is_live=False, needs_confirmation=True)

    def apply(self, row, status, recheck=None, **kw):
        rec = record(programme_status=status, **kw)
        return core.apply_verifications([row], [rec], CHECK, config=CFG, recheck=recheck)[0]

    def test_rolling_is_open(self):
        for recheck, kw in ((None, {"recheck_after": "2027-01-01"}), (reconfirmed("rc-1"), {})):
            with self.subTest(reconfirmed=bool(recheck)):
                row = self.apply(self.unverified_row(), "rolling", recheck, **kw)
                self.assertEqual(L.infer(row), L.OPEN)
                self.assertTrue(live(row))

    def test_upcoming_is_live_upcoming(self):
        for recheck, kw in ((None, {"recheck_after": "2027-01-01"}), (reconfirmed("rc-1"), {})):
            with self.subTest(reconfirmed=bool(recheck)):
                row = self.apply(self.unverified_row(), "upcoming", recheck, **kw)
                self.assertEqual(L.infer(row), L.UPCOMING)
                self.assertTrue(live(row))

    def test_needs_confirmation_is_listed_or_recheck_due(self):
        # Re-read this run (reconfirmed): listed. Not re-read since the hand check months ago
        # (still within recheck_after): recheck_due, not confirmed recently.
        for recheck, kw, want in ((None, {"recheck_after": "2027-01-01"}, L.RECHECK_DUE),
                                  (reconfirmed("rc-1"), {}, L.LISTED)):
            with self.subTest(reconfirmed=bool(recheck)):
                row = self.apply(self.live_row(), "needs_confirmation", recheck, **kw)
                self.assertEqual(L.infer(row), want)
                self.assertNotIn("verification_flag", row)

    def test_rolling_with_past_deadline_is_closed(self):
        row = self.apply(self.live_row(), "rolling", recheck_after="2027-01-01", deadline="2026-11-01",
                         official_evidence={"status": STATUS_EV,
                                            "deadline": {"quote": "Deadline: 2026-11-01", "url": DATES}})
        self.assertEqual(L.infer(row), L.CLOSED)


class VerificationSummaryTest(unittest.TestCase):
    def test_counts_per_category(self):
        recs = [
            record(programme_id="fresh", recheck_after="2027-01-01"),
            record(programme_id="re"),
            record(programme_id="stale"),
            record(programme_id="gone", recheck_after="2027-01-01"),
            {"programme_id": "bad", "programme_status": "open"},  # no evidence: invalid
        ]
        recheck = core.RecheckResult(flags={"gone": "official_url_http_404"}, reconfirmed={"re": CHECK})
        counts = core.verification_counts(recs, CHECK, recheck)
        self.assertEqual(counts, {"total": 5, "invalid": 1, "valid": 2, "expired": 2, "reconfirmed": 1,
                                  "still_expired": 1, "flagged": 1})
        line = core.format_verification_counts("research", counts)
        self.assertEqual(line, "verification_summary category=research total=5 valid=2 expired=2 "
                               "reconfirmed=1 still_expired=1 flagged=1 invalid=1")

    def test_collect_logs_summary_and_threads_recheck_to_category_wrapper(self):
        from categories.scholarships import scholarships
        seed = scholarships.SOURCE_REGISTRY[0]
        url = seed["official_url"]
        ev = {"quote": "Applications are open", "url": url}
        rec = {"programme_id": seed["programme_id"], "title": seed.get("programme_name") or "Scholarship",
               "official_url": url, "verified_by": "manual", "verified_at": "2026-01-01T00:00:00Z",
               "recheck_after": "2026-06-01", "programme_status": "open", "official_evidence": {"status": ev}}
        checked_at = datetime(2026, 12, 6, 10, tzinfo=timezone.utc)

        def failed_fetch(_url):
            raise RuntimeError("fixture read failure")

        with tempfile.TemporaryDirectory() as td:
            ver_path = os.path.join(td, "ver.json")
            with open(ver_path, "w") as fh:
                json.dump([rec], fh)
            cfg = scholarships.SCHOLARSHIP_CONFIG.__class__(**dict(
                scholarships.SCHOLARSHIP_CONFIG.__dict__, source_registry=(seed,),
                observations_path=os.path.join(td, "obs.json"), verifications_path=ver_path))
            lake = os.path.join(td, "lake.json")
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"XLAKE_GENERATED_SEEDS_DIR": td}), \
                    mock.patch.object(scholarships, "SCHOLARSHIP_CONFIG", cfg), \
                    mock.patch("categories.guideline_funding.enrich_rows", side_effect=lambda rows: rows), \
                    redirect_stdout(out):
                result = scholarships.collect(
                    fetch=failed_fetch, checked_at=checked_at, lake_path=lake,
                    observations_path=os.path.join(td, "obs.json"),
                    recheck_fetch=lambda u: (200, u, "<p>Applications are open</p>", None))
            row = next(r for r in result["merged"] if r.get("programme_id") == seed["programme_id"])
        self.assertIn("verification_summary category=scholarship total=1 valid=0 expired=1 reconfirmed=1 "
                      "still_expired=0", out.getvalue())
        self.assertEqual(result["stats"]["verifications"]["reconfirmed"], 1)
        self.assertEqual(row["verification_basis"], "auto_reconfirmed")
        self.assertNotIn("verification_flag", row)
        self.assertEqual(L.infer(row), L.OPEN)


if __name__ == "__main__":
    unittest.main()


class DefaultExpiryTest(unittest.TestCase):
    """A record without recheck_after expires DEFAULT_RECHECK_DAYS after verified_at and then
    takes the same expired path as any other record (reconfirm, or needs confirmation)."""

    def apply(self, rec, recheck=None, now=CHECK):
        out = core.apply_verifications([], [rec], now, config=CFG, recheck=recheck)
        return next(r for r in out if r.get("programme_id") == rec["programme_id"])

    def test_due_is_recheck_after_when_set(self):
        self.assertEqual(core.verification_due(record()).date().isoformat(), "2026-11-01")

    def test_due_defaults_to_verified_at_plus_default_days(self):
        rec = record(recheck_after=None, verified_at="2026-10-01T00:00:00Z")
        self.assertEqual(core.DEFAULT_RECHECK_DAYS, 45)
        self.assertEqual(core.verification_due(rec).date().isoformat(), "2026-11-15")
        self.assertFalse(core.verification_expired(rec, "2026-11-14T00:00:00+00:00"))
        self.assertTrue(core.verification_expired(rec, "2026-11-16T00:00:00+00:00"))

    def test_record_with_neither_date_is_due_already(self):
        rec = record(recheck_after=None, verified_at=None)
        self.assertTrue(core.verification_expired(rec, "2026-01-01T00:00:00+00:00"))

    def test_undated_old_record_needs_confirmation_without_reconfirmation(self):
        row = self.apply(record(recheck_after=None), core.NO_RECHECK)  # verified 2026-09-01, run 2026-12-06
        self.assertEqual(L.infer(row), L.RECHECK_DUE)
        self.assertEqual(L.recheck_reason(row), L.DETAILS_UNCONFIRMED)
        self.assertEqual(row["verification_flag"], "verification_expired")
        self.assertNotIn("verification_basis", row)

    def test_undated_old_record_reconfirmed_is_served_with_auto_basis(self):
        row = self.apply(record(recheck_after=None), reconfirmed("rc-1"))
        self.assertEqual(L.infer(row), L.OPEN)
        self.assertEqual(row["verification_basis"], "auto_reconfirmed")

    def test_undated_recent_record_is_still_manual(self):
        row = self.apply(record(recheck_after=None, verified_at="2026-11-20T00:00:00Z"))
        self.assertEqual(L.infer(row), L.OPEN)
        self.assertEqual(row["verification_basis"], "manual")
        self.assertNotIn("verification_flag", row)

    def test_counts_include_undated_records(self):
        counts = core.verification_counts([record(recheck_after=None)], CHECK, core.NO_RECHECK)
        self.assertEqual((counts["expired"], counts["still_expired"], counts["valid"]), (1, 1, 0))
