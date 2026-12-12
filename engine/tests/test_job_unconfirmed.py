"""A board-sweep posting not confirmed by a board read for 14+ days (core.retire.UNCONFIRMED_DAYS)
is unverified, never closed: one test per transition, plus serving and dedupe."""
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import dedupe, lifecycle, retire  # noqa: E402
from pipeline import export_d1, publish_supabase, rowshape, sweep  # noqa: E402
from tests.test_sweep_passthrough import TestSweepPassthrough  # noqa: E402

NOW = "2026-12-12T06:00:00+00:00"
BOARD = ("greenhouse", "acme")


def days_ago(n):
    return (datetime.fromisoformat(NOW) - timedelta(days=n)).isoformat()


def posting(url="https://boards.greenhouse.io/acme/jobs/1", seen=15, **kw):
    r = TestSweepPassthrough._job(url, "Software Engineer Intern")
    r.update({"is_internship": True, "first_seen": days_ago(seen), "last_seen": days_ago(seen),
              "hidden_reason": None})
    lifecycle.initial(r, lifecycle.OPEN, days_ago(seen))
    r.update(kw)
    return r


def board_failing(rows):
    """A sweep run whose read of the row's board failed (HTTP 429, blocked, partial)."""
    return retire.apply(rows, set(), set(), {BOARD}, {BOARD}, NOW)


class TransitionTest(unittest.TestCase):
    def test_live_seen_15_days_ago_board_failing_becomes_unverified(self):
        r = posting(seen=15)
        st = board_failing([r])
        self.assertEqual(r["lifecycle"], lifecycle.UNVERIFIED)
        self.assertEqual(r["lifecycle_reason"], "unconfirmed_14d")
        self.assertEqual(r["lifecycle_reason"], retire.UNCONFIRMED_REASON)
        self.assertEqual(r["lifecycle_at"], NOW)
        self.assertEqual(r["last_seen"], days_ago(15))  # the last confirmed sighting is kept
        self.assertEqual((st["unconfirmed"], st["blocked_failed_board"], st["absent_from_board"]), (1, 1, 0))

    def test_unverified_row_stays_unverified_without_churn(self):
        r = posting(seen=15)
        board_failing([r])
        at = r["lifecycle_at"]
        st = retire.apply([r], set(), set(), {BOARD}, {BOARD}, "2026-12-13T06:00:00+00:00")
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"], r["lifecycle_at"]),
                         (lifecycle.UNVERIFIED, "unconfirmed_14d", at))
        self.assertEqual(st["unconfirmed"], 0)

    def test_live_seen_13_days_ago_stays_open(self):
        r = posting(seen=13)
        st = board_failing([r])
        self.assertEqual(r["lifecycle"], lifecycle.OPEN)
        self.assertNotIn("lifecycle_reason", r)
        self.assertEqual(st["unconfirmed"], 0)

    def test_unverified_row_seen_again_on_clean_read_reopens(self):
        r = posting(seen=15)
        board_failing([r])
        fresh = TestSweepPassthrough._job(r["url"], r["title"])
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "o.json")
            json.dump([r], open(path, "w"))
            with redirect_stdout(StringIO()):
                sweep._merge_store(path, [fresh], {BOARD}, {BOARD}, {BOARD})
            merged = json.load(open(path))[0]
        self.assertEqual(merged["lifecycle"], lifecycle.OPEN)
        self.assertNotIn("lifecycle_reason", merged)
        self.assertGreater(merged["last_seen"], days_ago(1))

    def test_unverified_row_absent_from_clean_read_closes(self):
        r = posting(seen=15)
        board_failing([r])
        st = retire.apply([r], set(), {BOARD}, {BOARD}, {BOARD}, NOW)
        self.assertEqual(r["lifecycle"], lifecycle.CLOSED)
        self.assertEqual(r["lifecycle_reason"], "absent_from_board")
        self.assertEqual(st["absent_from_board"], 1)

    def test_live_row_absent_from_clean_read_closes_as_before(self):
        r = posting(seen=15)
        st = retire.apply([r], set(), {BOARD}, {BOARD}, {BOARD}, NOW)
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"]), (lifecycle.CLOSED, "absent_from_board"))
        self.assertEqual(st["unconfirmed"], 0)

    def test_unverified_row_of_a_removed_board_closes_after_21_days(self):
        r = posting(seen=22, token="gone")
        r["lifecycle"], r["lifecycle_reason"] = lifecycle.UNVERIFIED, retire.UNCONFIRMED_REASON
        retire.apply([r], set(), set(), set(), {BOARD}, NOW)
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"]),
                         (lifecycle.CLOSED, "board_gone_unconfirmed_21d"))

    def test_other_unverified_reasons_and_self_managed_rows_untouched(self):
        other = posting(seen=30)
        lifecycle.not_reconfirmed(other, NOW)  # some other writer's reason
        listed = posting(seen=30, platform="zshah101-list", token="list")
        retire.apply([other, listed], set(), {BOARD}, set(), {BOARD}, NOW)
        self.assertEqual((other["lifecycle"], other["lifecycle_reason"]), (lifecycle.UNVERIFIED, "not_reconfirmed"))
        self.assertEqual(listed["lifecycle"], lifecycle.OPEN)  # its own collector reconfirms it

    def test_programme_rows_unaffected(self):
        prog = {"record_type": "programme", "programme_id": "p1", "platform": BOARD[0], "token": BOARD[1],
                "last_seen": days_ago(60), "programme_status": "open"}
        lifecycle.initial(prog, lifecycle.OPEN, days_ago(60))
        before = dict(prog)
        st = board_failing([prog])
        self.assertEqual(prog, before)
        self.assertEqual(sum(st.values()), 0)
        with tempfile.TemporaryDirectory() as td:  # and through the sweep merge (passthrough)
            path = os.path.join(td, "o.json")
            json.dump([prog, posting(seen=15)], open(path, "w"))
            with redirect_stdout(StringIO()):
                out = sweep._merge_store(path, [], set(), {BOARD}, {BOARD})
        by_type = {bool(r.get("record_type")): r for r in out}
        self.assertEqual(by_type[True]["lifecycle"], lifecycle.OPEN)
        self.assertEqual(by_type[False]["lifecycle"], lifecycle.UNVERIFIED)


class ServingTest(unittest.TestCase):
    def setUp(self):
        self.r = posting(seen=15)
        board_failing([self.r])

    def test_rowshape_serves_unverified(self):
        s = rowshape.to_standard(self.r)
        self.assertEqual(s["status"], "unverified")
        self.assertEqual(s["last_checked"], days_ago(15))

    def test_still_served_not_withheld(self):
        self.assertTrue(publish_supabase.is_serving(self.r))
        self.assertIsNone(publish_supabase.unserved_reason(self.r))
        report = {}
        routed = export_d1.route([self.r], report)
        self.assertEqual([rec["status"] for rec in routed["internships"]], ["unverified"])
        self.assertEqual(report["internships"]["served"], 1)
        cols = lifecycle.legacy_columns(self.r)  # Supabase: shown as "check the source"
        self.assertEqual((cols.is_live, cols.needs_confirmation), (False, True))

    def test_live_twin_wins_dedupe_over_unverified(self):
        twin = posting(url="https://boards.greenhouse.io/acme/jobs/1?src=x", seen=0)
        self.r["last_seen"] = days_ago(0)  # even when as fresh, live wins
        dedupe.mark_duplicates([self.r, twin])
        self.assertTrue(self.r["is_duplicate"])
        self.assertFalse(twin["is_duplicate"])


if __name__ == "__main__":
    unittest.main()
