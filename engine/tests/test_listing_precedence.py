"""A hand-verification record and an official listing row of the same scheme are ONE row.

Dates and status come from the newer evidence (``core/date_source``); the listing keeps the
row's identity; the record adds the facts it backs and is never deleted."""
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
from core import date_source as DS  # noqa: E402
from core import lifecycle as L  # noqa: E402
from categories import official_listings as OL  # noqa: E402
from categories import programme_core as core  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "listings", "nsp_central.html")
SPECS = {s["listing_id"]: s for s in OL.load_specs("scholarship")}
LISTING_URL = "https://scholarships.gov.in/All-Scholarships"
NAME = "AICTE - Pragati Scholarship Scheme For Girl Students ( Technical Degree)"
LISTING_PID = "scholarship-nsp-aicte-pragati-scholarship-scheme-for-girl-students-technical-degree"
RECORD_PID = "scholarship-nsp-aicte-pragati-degree"
DAY = lambda d: datetime(2026, 12, d, 12, tzinfo=timezone.utc)  # noqa: E731


def page(url):
    with open(FIX, encoding="utf-8") as fh:
        return fh.read(), url


def record(deadline, verified_at, quote_date, **extra):
    quote = NAME + " --> Scheme Open from : 01-06-2026 Student Application Open till : " + quote_date
    rec = {"programme_id": RECORD_PID, "verified_at": verified_at, "verified_by": "manual",
           "recheck_after": "2027-03-01", "official_url": LISTING_URL, "title": NAME,
           "organizer": "All India Council For Technical Education", "programme_status": "open",
           "opening_date": "2026-06-01", "deadline": deadline, "application_url": "https://scholarships.gov.in/",
           "eligibility": "Girl students in technical degree courses.",
           "official_evidence": {"status": {"quote": quote, "url": LISTING_URL},
                                 "deadline": {"quote": quote, "url": LISTING_URL},
                                 "eligibility": {"quote": NAME, "url": LISTING_URL}}}
    rec.update(extra)
    return rec


class Transitions(unittest.TestCase):
    """One test per (state, event) of core.date_source."""

    def check(self, start, event, expected):
        row = {} if start is None else {DS.FIELD: start}
        self.assertEqual(DS.transition(row, event), expected)
        self.assertEqual(row[DS.FIELD], expected)

    def test_none_listing_newer(self):
        self.check(None, DS.LISTING_NEWER, DS.LISTING)

    def test_none_record_newer(self):
        self.check(None, DS.RECORD_NEWER, DS.HAND_RECORD)

    def test_listing_listing_newer(self):
        self.check(DS.LISTING, DS.LISTING_NEWER, DS.LISTING)

    def test_listing_record_newer(self):
        self.check(DS.LISTING, DS.RECORD_NEWER, DS.HAND_RECORD)

    def test_hand_record_listing_newer(self):
        self.check(DS.HAND_RECORD, DS.LISTING_NEWER, DS.LISTING)

    def test_hand_record_record_newer(self):
        self.check(DS.HAND_RECORD, DS.RECORD_NEWER, DS.HAND_RECORD)

    def test_unknown_event_raises(self):
        with self.assertRaises(ValueError):
            DS.transition({}, "seen_open")

    def test_judge(self):
        read = "2026-12-08T21:17:32+00:00"
        self.assertEqual(DS.judge(read, "2026-10-19T00:00:00Z"), DS.LISTING_NEWER)
        self.assertEqual(DS.judge(read, "2026-12-09"), DS.RECORD_NEWER)
        self.assertEqual(DS.judge(read, read), DS.LISTING_NEWER)  # a tie goes to the listing
        self.assertEqual(DS.judge(read, None), DS.LISTING_NEWER)  # an undated record is oldest
        self.assertEqual(DS.judge(None, "2026-10-19"), DS.RECORD_NEWER)


class Linking(unittest.TestCase):
    rows = [{"record_type": "programme", "listing_id": "nsp-central-sector", "listing_url": LISTING_URL,
             "programme_id": LISTING_PID, "programme_name": NAME},
            {"record_type": "programme", "programme_id": RECORD_PID, "programme_name": NAME,
             "official_url": LISTING_URL}]

    def test_same_page_and_name(self):
        self.assertIs(OL.linked_row(record(None, None, "x"), self.rows), self.rows[0])

    def test_explicit_link(self):
        rec = record(None, None, "x", title="UGC National Scholarship", listing_programme_id=LISTING_PID)
        self.assertIs(OL.linked_row(rec, self.rows), self.rows[0])
        self.assertIsNone(OL.linked_row(dict(rec, listing_programme_id="nope"), self.rows))

    def test_other_page_other_name_or_two_matches_is_no_link(self):
        self.assertIsNone(OL.linked_row(record(None, None, "x", official_url="https://scholarships.gov.in/"), self.rows))
        self.assertIsNone(OL.linked_row(record(None, None, "x", title="Other scheme"), self.rows))
        twin = dict(self.rows[0], programme_id=LISTING_PID + "-2")
        self.assertIsNone(OL.linked_row(record(None, None, "x"), self.rows + [twin]))

    def test_unlinked_fallbacks_never_pick_a_listing_row(self):
        twin = dict(self.rows[0], programme_id=LISTING_PID + "-2")
        rec = record(None, None, "x", programme_id="other-id")
        self.assertIsNone(core._find_verification_row([self.rows[0], twin], rec, "scholarship"))


class Runs(unittest.TestCase):
    """Through programme_core.collect: listing read, merge, then the hand records."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        d = self.td.name
        self.lake = os.path.join(d, "lake.json")
        self.ver = os.path.join(d, "ver.json")
        self.cfg = core.ProgrammeConfig(
            category="scholarship", opportunity_type="scholarship", source_registry=(),
            observations_path=os.path.join(d, "obs.json"), verifications_path=self.ver,
            needs_confirmation_floor=True, next_cycle=True, listings=(SPECS["nsp-central-sector"],))
        self.env = mock.patch.dict(os.environ, {"XLAKE_GENERATED_SEEDS_DIR": d})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    def run_with(self, fetch, when, records, flags=None):
        with open(self.ver, "w") as fh:
            json.dump(records, fh)
        recheck = core.RecheckResult(flags=flags or {}, reconfirmed={})
        with redirect_stdout(io.StringIO()), mock.patch.object(core, "recheck_and_report",
                                                               return_value=(recheck, {})):
            core.collect(self.cfg, fetch=fetch, checked_at=when, lake_path=self.lake)
        with open(self.lake) as fh:
            return {r["programme_id"]: r for r in json.load(fh)}

    def seed_own_row(self, rec, when):
        """The record's own row from before the listing existed (as in the lake today)."""
        now = when.isoformat(timespec="seconds")
        rows = core.apply_verifications([], [rec], now, config=self.cfg)
        with open(self.lake, "w") as fh:
            json.dump(rows, fh)
        return rows[0]

    @staticmethod
    def failed(url):
        raise RuntimeError("TimeoutError: timed out")

    def test_older_record_never_overrides_a_newer_good_read(self):
        old = record("2026-10-31", "2026-10-19T00:00:00Z", "31-10-2026")
        own = self.seed_own_row(old, datetime(2026, 11, 2, 12, tzinfo=timezone.utc))
        self.assertEqual(L.infer(own), L.CLOSED)
        rows = self.run_with(page, DAY(7), [old])
        row = rows[LISTING_PID]
        self.assertEqual((row["deadline"], L.infer(row), row[DS.FIELD]), ("2026-12-31", L.OPEN, DS.LISTING))
        self.assertIn("31-12-2026", row["official_evidence"]["deadline"]["quote"])
        # The record still adds what the listing does not state.
        self.assertEqual(row["eligibility"], "Girl students in technical degree courses.")
        self.assertEqual(row["application_url"], "https://scholarships.gov.in/")
        self.assertEqual(row["hand_record"], {"programme_id": RECORD_PID, "verified_at": "2026-10-19T00:00:00Z"})
        self.assertEqual((row["programme_name"], row["source_mechanism"]), (NAME, "official_listing"))
        self.assertTrue(row["manually_verified"])
        # ONE served row: the record's own row is withdrawn as a duplicate, not deleted.
        own = rows[RECORD_PID]
        self.assertEqual((own["hidden_reason"], own["duplicate_of"]), ("duplicate_same_category", LISTING_PID))
        self.assertFalse(L.servable(own))
        served = [r for r in rows.values() if r.get("programme_name") == NAME and not r.get("hidden_reason")]
        self.assertEqual([r["programme_id"] for r in served], [LISTING_PID])

    def test_newer_record_wins_until_a_newer_good_read_and_failed_reads_change_nothing(self):
        self.run_with(page, DAY(7), [])
        newer = record("2027-01-15", "2026-12-08T06:00:00Z", "15-01-2027")
        rows = self.run_with(self.failed, DAY(8), [newer])  # failed read: record is newer
        row = rows[LISTING_PID]
        self.assertEqual((row["deadline"], L.infer(row), row[DS.FIELD]), ("2027-01-15", L.OPEN, DS.HAND_RECORD))
        self.assertNotIn(RECORD_PID, rows)  # never a second row
        again = self.run_with(self.failed, DAY(9), [newer])[LISTING_PID]
        self.assertEqual((again["deadline"], again[DS.FIELD]), ("2027-01-15", DS.HAND_RECORD))
        good = self.run_with(page, DAY(10), [newer])[LISTING_PID]  # a newer good read
        self.assertEqual((good["deadline"], good[DS.FIELD]), ("2026-12-31", DS.LISTING))
        self.assertIn("31-12-2026", good["official_evidence"]["deadline"]["quote"])

    def test_expired_older_record_leaves_the_listing_state(self):
        rec = record("2026-10-31", "2026-10-19T00:00:00Z", "31-10-2026", recheck_after="2026-11-01")
        row = self.run_with(page, DAY(7), [rec])[LISTING_PID]
        self.assertEqual((row["deadline"], L.infer(row), row[DS.FIELD]), ("2026-12-31", L.OPEN, DS.LISTING))
        self.assertEqual(row["verification_flag"], "verification_expired")

    def test_flagged_older_record_leaves_the_listing_state(self):
        rec = record("2026-10-31", "2026-10-19T00:00:00Z", "31-10-2026")
        row = self.run_with(page, DAY(7), [rec], flags={RECORD_PID: "http_404"})[LISTING_PID]
        self.assertEqual((row["deadline"], L.infer(row), row[DS.FIELD]), ("2026-12-31", L.OPEN, DS.LISTING))

    def test_expired_newer_record_needs_confirmation(self):
        self.run_with(page, DAY(7), [])
        rec = record("2027-01-15", "2026-12-08T06:00:00Z", "15-01-2027", recheck_after="2026-12-08")
        row = self.run_with(self.failed, DAY(9), [rec])[LISTING_PID]
        self.assertEqual((L.infer(row), row[DS.FIELD], row["verification_flag"]),
                         (L.RECHECK_DUE, DS.HAND_RECORD, "verification_expired"))

    def test_listing_row_without_record_says_listing(self):
        rows = self.run_with(page, DAY(7), [])
        self.assertTrue(all(r[DS.FIELD] == DS.LISTING for r in rows.values()))
        self.assertFalse(any("hand_record" in r for r in rows.values()))

    def test_dropped_row_stays_withdrawn_for_an_older_record(self):
        html, _ = page(LISTING_URL)
        start = html.index(NAME)
        block = html.rindex('<div class="row mb-4', 0, start)
        end = html.index('<div class="row mb-4', start)
        self.run_with(page, DAY(7), [])
        old = record("2026-12-31", "2026-12-07T06:00:00Z", "31-12-2026")
        rows = self.run_with(lambda u: (html[:block] + html[end:], u), DAY(8), [old])
        self.assertEqual(rows[LISTING_PID]["hidden_reason"], "source_removed")
        self.assertEqual(rows[LISTING_PID][DS.FIELD], DS.LISTING)


if __name__ == "__main__":
    unittest.main()
