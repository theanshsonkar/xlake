"""The listed / recheck_due split (2026-12-18): the confirmation window applied by
core.lifecycle.reconcile (7 days for postings, 14 for everything else), the
conversion of stored ``unverified`` rows, the served recheck_reason, and the
projection columns that carry it (last_confirmed, recheck_reason)."""
import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import lifecycle as L  # noqa: E402
from core import serving_stats as ss  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import rowshape  # noqa: E402
from pipeline import sync_d1  # noqa: E402

NOW_DT = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
NOW = NOW_DT.isoformat()
TODAY = NOW_DT.date()


def ago(days):
    return (NOW_DT - timedelta(days=days)).isoformat()


def programme(state, confirmed_days=None, **kw):
    r = {"record_type": "programme", "programme_id": "p", "title": "t", "lifecycle": state,
         "lifecycle_at": ago(30), "programme_status": "open" if state == L.OPEN else None}
    if confirmed_days is not None:
        r["last_checked_at"] = ago(confirmed_days)
    r.update(kw)
    return r


def posting(state, seen_days=None, **kw):
    r = {"job_id": "j", "title": "Intern", "lifecycle": state, "lifecycle_at": ago(30)}
    if seen_days is not None:
        r["last_seen"] = ago(seen_days)
    r.update(kw)
    return r


class WindowTest(unittest.TestCase):
    def test_windows(self):
        self.assertEqual(L.confirm_window(posting(L.OPEN)), timedelta(days=L.POSTING_CONFIRM_DAYS))
        self.assertEqual(L.confirm_window(programme(L.OPEN)), timedelta(days=L.PROGRAMME_CONFIRM_DAYS))
        self.assertEqual((L.POSTING_CONFIRM_DAYS, L.PROGRAMME_CONFIRM_DAYS), (7, 14))

    def test_last_confirmed_reads_the_success_only_field(self):
        self.assertEqual(L.last_confirmed(programme(L.OPEN, 3, last_seen=ago(1))), ago(3))
        self.assertEqual(L.last_confirmed(posting(L.OPEN, 2, last_checked_at=ago(0))), ago(2))
        self.assertIsNone(L.last_confirmed(programme(L.OPEN)))


class ReconcileWindowTest(unittest.TestCase):
    def run_one(self, r):
        st = L.reconcile([r], TODAY, NOW)
        return L.state(r), L.reason(r), st

    def test_open_posting_expires_after_7_days(self):
        self.assertEqual(self.run_one(posting(L.OPEN, 6))[:2], (L.OPEN, None))
        s, why, st = self.run_one(posting(L.OPEN, 8))
        self.assertEqual((s, why, st["expired"]), (L.RECHECK_DUE, L.NOT_CONFIRMED_RECENTLY, 1))

    def test_open_programme_expires_after_14_days(self):
        self.assertEqual(self.run_one(programme(L.OPEN, 13))[:2], (L.OPEN, None))
        self.assertEqual(self.run_one(programme(L.OPEN, 15))[:2], (L.RECHECK_DUE, L.NOT_CONFIRMED_RECENTLY))

    def test_listed_expires_and_carries_the_read_failure(self):
        self.assertEqual(self.run_one(programme(L.LISTED, 10))[:2], (L.LISTED, None))
        self.assertEqual(self.run_one(programme(L.LISTED, 20, read_blocked="http_403"))[:2],
                         (L.RECHECK_DUE, L.BLOCKED))
        self.assertEqual(self.run_one(programme(L.LISTED, 20, link_fail_count=2))[:2],
                         (L.RECHECK_DUE, L.SITE_UNREACHABLE))

    def test_listed_without_confirmation_is_recheck_due(self):
        self.assertEqual(self.run_one(programme(L.LISTED))[:2], (L.RECHECK_DUE, L.NOT_CONFIRMED_RECENTLY))

    def test_open_without_confirmation_is_counted_and_left_open(self):
        s, _, st = self.run_one(programme(L.OPEN))
        self.assertEqual((s, st["no_confirmation"]), (L.OPEN, 1))

    def test_recheck_due_programme_confirmed_again_is_relisted(self):
        r = programme(L.RECHECK_DUE, 2, lifecycle_reason=L.NOT_CONFIRMED_RECENTLY)
        s, why, st = self.run_one(r)
        self.assertEqual((s, why, st["relisted"]), (L.LISTED, None, 1))

    def test_doubt_reason_is_not_relisted_by_time(self):
        r = programme(L.RECHECK_DUE, 2, lifecycle_reason="deadline_unbacked")
        self.assertEqual(self.run_one(r)[:2], (L.RECHECK_DUE, "deadline_unbacked"))

    def test_upcoming_never_expires(self):
        r = programme(L.UPCOMING, 60, programme_status="upcoming")
        self.assertEqual(self.run_one(r)[0], L.UPCOMING)

    def test_failed_read_does_not_move_last_confirmed(self):
        r = programme(L.LISTED, 3)
        L.transition(r, L.READ_FAILED, NOW, reason="http_429")
        self.assertEqual(L.last_confirmed(r), ago(3))

    def test_past_deadline_pending_closes(self):
        r = programme(L.LISTED, 1, deadline="2026-12-01")
        self.assertEqual(self.run_one(r)[0], L.CLOSED)


class UnverifiedConversionTest(unittest.TestCase):
    """Each stored ``unverified`` shape -> its new state and reason."""

    CASES = (
        # (row, (state, reason))
        (programme(L.UNVERIFIED, 3), (L.LISTED, None)),
        (programme(L.UNVERIFIED, 30), (L.RECHECK_DUE, L.NOT_CONFIRMED_RECENTLY)),
        (programme(L.UNVERIFIED), (L.RECHECK_DUE, L.NOT_CONFIRMED_RECENTLY)),
        (programme(L.UNVERIFIED, 30, read_blocked="bot_challenge"), (L.RECHECK_DUE, L.BLOCKED)),
        (programme(L.UNVERIFIED, 3, lifecycle_reason="deadline_unbacked"),
         (L.RECHECK_DUE, "deadline_unbacked")),
        (programme(L.UNVERIFIED, 3, verification_flag="stale"), (L.RECHECK_DUE, "verification_expired")),
        (programme(L.UNVERIFIED, 3, lifecycle_reason="not_reconfirmed"), (L.RECHECK_DUE, "not_reconfirmed")),
        (posting(L.UNVERIFIED, 20, lifecycle_reason="unconfirmed_14d"),
         (L.RECHECK_DUE, L.NOT_CONFIRMED_RECENTLY)),
        (posting(L.UNVERIFIED, 20, lifecycle_reason="unconfirmed_14d", read_blocked="http_429"),
         (L.RECHECK_DUE, L.BLOCKED)),
        (programme(L.UNVERIFIED, 3, lifecycle_reason="unconfirmed_14d"), (L.LISTED, None)),
    )

    def test_each_shape(self):
        for row, want in self.CASES:
            self.assertEqual(L.from_unverified(dict(row), NOW), want, row)

    def test_reader_sees_legacy_as_recheck_due(self):
        self.assertEqual(L.state(programme(L.UNVERIFIED, 1)), L.RECHECK_DUE)
        self.assertTrue(L.is_pending(programme(L.UNVERIFIED, 1)))

    def test_reconcile_converts_and_keeps_lifecycle_at(self):
        r = programme(L.UNVERIFIED, 3)
        L.reconcile([r], TODAY, NOW)
        self.assertEqual((r["lifecycle"], r["lifecycle_at"]), (L.LISTED, ago(30)))
        self.assertNotIn("lifecycle_reason", r)


class RecheckReasonTest(unittest.TestCase):
    def test_served_vocabulary(self):
        for stored, want in ((None, L.NOT_CONFIRMED_RECENTLY), ("not_reconfirmed", L.NOT_CONFIRMED_RECENTLY),
                             ("unconfirmed_14d", L.NOT_CONFIRMED_RECENTLY), (L.BLOCKED, L.BLOCKED),
                             (L.SITE_UNREACHABLE, L.SITE_UNREACHABLE),
                             ("deadline_unbacked", L.DETAILS_UNCONFIRMED),
                             ("verification_expired", L.DETAILS_UNCONFIRMED)):
            r = programme(L.RECHECK_DUE, 1, lifecycle_reason=stored)
            self.assertEqual(L.recheck_reason(r), want, stored)
            self.assertIn(want, L.RECHECK_REASONS)

    def test_none_unless_recheck_due(self):
        for s in (L.OPEN, L.LISTED, L.CLOSED):
            self.assertIsNone(L.recheck_reason(programme(s, 1, lifecycle_reason="x")))

    def test_legacy_supabase_columns(self):
        for s in (L.LISTED, L.RECHECK_DUE):
            self.assertTrue(L.legacy_columns(programme(s, 1)).needs_confirmation, s)
        self.assertFalse(L.legacy_columns(programme(L.OPEN, 1)).needs_confirmation)


class ProjectionTest(unittest.TestCase):
    def test_rowshape_carries_both(self):
        s = rowshape.to_standard(programme(L.RECHECK_DUE, 20, lifecycle_reason=L.BLOCKED))
        self.assertEqual((s["status"], s["recheck_reason"], s["last_confirmed"]),
                         ("recheck_due", L.BLOCKED, ago(20)))
        s = rowshape.to_standard(programme(L.LISTED, 2))
        self.assertEqual((s["status"], s["recheck_reason"]), ("listed", None))

    def test_new_columns_are_added_columns(self):
        for c in ("last_confirmed", "recheck_reason"):
            self.assertIn(c, ex.COLUMNS)
            self.assertIn(c, ex.ADDED_COLUMNS)
            self.assertIn(c, ex.TABLE_SCHEMA)

    def test_last_confirmed_is_outside_the_hash(self):
        rec = {c: None for c in ex.COLUMNS}
        rec.update(id="a", title="t", status="listed")
        moved = dict(rec, last_confirmed="2026-12-18T00:00:00+00:00")
        self.assertEqual(sync_d1.rec_hash(rec), sync_d1.rec_hash(moved))
        self.assertNotEqual(sync_d1.rec_hash(rec), sync_d1.rec_hash(dict(rec, recheck_reason="blocked")))
        self.assertNotEqual(sync_d1.rec_hash(rec), sync_d1.rec_hash(dict(rec, status="recheck_due")))

    def test_touch_writes_last_confirmed(self):
        self.assertEqual(sync_d1.TOUCH_COLUMNS, ("last_checked", "last_confirmed"))

    def test_serving_stats_alters_are_idempotent_sql(self):
        self.assertEqual(ss.ADDED_FIELDS, ("listed", "recheck_due"))
        for f, sql in zip(ss.ADDED_FIELDS, ss.ADD_COLUMNS):
            self.assertTrue(sql.startswith("ALTER TABLE serving_stats ADD COLUMN %s " % f))


if __name__ == "__main__":
    unittest.main()
