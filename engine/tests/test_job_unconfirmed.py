"""A board-sweep posting not confirmed by a board read within its window (7 days,
core.lifecycle.POSTING_CONFIRM_DAYS) becomes recheck_due at finalize (lifecycle.reconcile),
never closed: one test per transition, plus the read_blocked label of a board that refused us,
serving and dedupe."""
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


def posting(url="https://boards.greenhouse.io/acme/jobs/1", seen=8, **kw):
    r = TestSweepPassthrough._job(url, "Software Engineer Intern")
    r.update({"is_internship": True, "first_seen": days_ago(seen), "last_seen": days_ago(seen),
              "hidden_reason": None})
    lifecycle.initial(r, lifecycle.OPEN, days_ago(seen))
    r.update(kw)
    return r


def finalize(rows, now=NOW):
    return lifecycle.reconcile(rows, datetime.fromisoformat(now).date(), now)


def board_failing(rows, failure=None, now=NOW):
    """A sweep run whose read of the row's board failed (HTTP 429, blocked, partial), then finalize."""
    st = retire.apply(rows, set(), set(), {BOARD}, {BOARD}, now,
                      failures={BOARD: failure} if failure else None)
    st.update(finalize(rows, now))
    return st


class TransitionTest(unittest.TestCase):
    def test_live_seen_8_days_ago_board_failing_becomes_recheck_due(self):
        r = posting(seen=8)
        st = board_failing([r])
        self.assertEqual(r["lifecycle"], lifecycle.RECHECK_DUE)
        self.assertEqual(r["lifecycle_reason"], lifecycle.NOT_CONFIRMED_RECENTLY)
        self.assertEqual(lifecycle.recheck_reason(r), lifecycle.NOT_CONFIRMED_RECENTLY)
        self.assertEqual(r["lifecycle_at"], NOW)
        self.assertEqual(r["last_seen"], days_ago(8))  # the last confirmed sighting is kept
        self.assertEqual(lifecycle.last_confirmed(r), days_ago(8))
        self.assertEqual((st["expired"], st["blocked_failed_board"], st["absent_from_board"]), (1, 1, 0))

    def test_board_that_refused_us_carries_blocked(self):
        for failure in ("HTTP Error 429: Too Many Requests", "bot_challenge", "deferred_exhausted_challenge"):
            r = posting(seen=8)
            st = board_failing([r], failure)
            self.assertEqual(st["read_blocked"], 1, failure)
            self.assertTrue(r["read_blocked"], failure)
            self.assertEqual((r["lifecycle"], r["lifecycle_reason"]), (lifecycle.RECHECK_DUE, lifecycle.BLOCKED))

    def test_other_board_failure_is_not_a_block(self):
        r = posting(seen=8)
        st = board_failing([r], "URLError: timed out")
        self.assertEqual(st["read_blocked"], 0)
        self.assertNotIn("read_blocked", r)
        self.assertEqual(r["lifecycle_reason"], lifecycle.NOT_CONFIRMED_RECENTLY)

    def test_failed_read_never_moves_last_confirmed(self):
        r = posting(seen=3)
        board_failing([r], "http_403")
        self.assertEqual(lifecycle.last_confirmed(r), days_ago(3))
        self.assertEqual(r["lifecycle"], lifecycle.OPEN)  # inside the window: still open
        self.assertEqual(r["read_blocked"], "http_403")

    def test_recheck_due_row_stays_without_churn(self):
        r = posting(seen=8)
        board_failing([r])
        at = r["lifecycle_at"]
        st = board_failing([r], now="2026-12-13T06:00:00+00:00")
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"], r["lifecycle_at"]),
                         (lifecycle.RECHECK_DUE, lifecycle.NOT_CONFIRMED_RECENTLY, at))
        self.assertEqual(st["expired"], 0)

    def test_live_seen_6_days_ago_stays_open(self):
        r = posting(seen=6)
        st = board_failing([r])
        self.assertEqual(r["lifecycle"], lifecycle.OPEN)
        self.assertNotIn("lifecycle_reason", r)
        self.assertEqual(st["expired"], 0)

    def test_recheck_due_row_seen_again_on_clean_read_reopens(self):
        r = posting(seen=8)
        board_failing([r], "http_429")
        fresh = TestSweepPassthrough._job(r["url"], r["title"])
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "o.json")
            json.dump([r], open(path, "w"))
            with redirect_stdout(StringIO()):
                sweep._merge_store(path, [fresh], {BOARD}, {BOARD}, {BOARD})
            merged = json.load(open(path))[0]
        self.assertEqual(merged["lifecycle"], lifecycle.OPEN)
        self.assertNotIn("lifecycle_reason", merged)
        self.assertNotIn("read_blocked", merged)  # the read listed it: not refused any more
        self.assertGreater(merged["last_seen"], days_ago(1))

    def test_recheck_due_posting_is_not_relisted_by_finalize(self):
        r = posting(seen=8)
        board_failing([r])
        r["last_seen"] = days_ago(0)  # only a board read (SEEN_OPEN) reopens a posting
        finalize([r])
        self.assertEqual(r["lifecycle"], lifecycle.RECHECK_DUE)

    def test_recheck_due_row_absent_from_clean_read_closes(self):
        r = posting(seen=8)
        board_failing([r])
        st = retire.apply([r], set(), {BOARD}, {BOARD}, {BOARD}, NOW)
        self.assertEqual(r["lifecycle"], lifecycle.CLOSED)
        self.assertEqual(r["lifecycle_reason"], "absent_from_board")
        self.assertEqual(st["absent_from_board"], 1)

    def test_legacy_unconfirmed_row_absent_from_clean_read_closes(self):
        r = posting(seen=20, lifecycle="unverified", lifecycle_reason="unconfirmed_14d")
        lifecycle.migrate(r)
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"]),
                         (lifecycle.RECHECK_DUE, lifecycle.NOT_CONFIRMED_RECENTLY))
        retire.apply([r], set(), {BOARD}, {BOARD}, {BOARD}, NOW)
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"]), (lifecycle.CLOSED, "absent_from_board"))

    def test_live_row_absent_from_clean_read_closes_as_before(self):
        r = posting(seen=8)
        retire.apply([r], set(), {BOARD}, {BOARD}, {BOARD}, NOW)
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"]), (lifecycle.CLOSED, "absent_from_board"))

    def test_recheck_due_row_of_a_removed_board_closes_after_21_days(self):
        r = posting(seen=22, token="gone")
        r["lifecycle"], r["lifecycle_reason"] = lifecycle.RECHECK_DUE, lifecycle.NOT_CONFIRMED_RECENTLY
        retire.apply([r], set(), set(), set(), {BOARD}, NOW)
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"]),
                         (lifecycle.CLOSED, "board_gone_unconfirmed_21d"))

    def test_doubt_reasons_untouched_by_retire_and_list_rows_expire_too(self):
        other = posting(seen=30)
        lifecycle.not_reconfirmed(other, NOW)  # some other writer's reason
        listed = posting(seen=30, platform="zshah101-list", token="list")
        retire.apply([other, listed], set(), {BOARD}, set(), {BOARD}, NOW)
        self.assertEqual((other["lifecycle"], other["lifecycle_reason"]), (lifecycle.RECHECK_DUE, "not_reconfirmed"))
        self.assertEqual(listed["lifecycle"], lifecycle.OPEN)  # retire leaves list rows to their collector
        finalize([listed])  # ...but the posting window applies to every posting
        self.assertEqual(listed["lifecycle"], lifecycle.RECHECK_DUE)

    def test_programme_rows_unaffected(self):
        prog = {"record_type": "programme", "programme_id": "p1", "platform": BOARD[0], "token": BOARD[1],
                "last_seen": days_ago(60), "programme_status": "open"}
        lifecycle.initial(prog, lifecycle.OPEN, days_ago(60))
        before = dict(prog)
        st = retire.apply([prog], set(), set(), {BOARD}, {BOARD}, NOW, failures={BOARD: "http_403"})
        self.assertEqual(prog, before)
        self.assertEqual(sum(st.values()), 0)
        with tempfile.TemporaryDirectory() as td:  # and through the sweep merge (passthrough)
            path = os.path.join(td, "o.json")
            json.dump([prog, posting(seen=8)], open(path, "w"))
            with redirect_stdout(StringIO()):
                out = sweep._merge_store(path, [], set(), {BOARD}, {BOARD})
        by_type = {bool(r.get("record_type")): r for r in out}
        self.assertEqual(by_type[True]["lifecycle"], lifecycle.OPEN)
        self.assertEqual(by_type[False]["lifecycle"], lifecycle.OPEN)  # the window is finalize's
        finalize(out)
        self.assertEqual(by_type[False]["lifecycle"], lifecycle.RECHECK_DUE)


class ServingTest(unittest.TestCase):
    def setUp(self):
        self.r = posting(seen=8)
        board_failing([self.r])

    def test_rowshape_serves_recheck_due(self):
        s = rowshape.to_standard(self.r)
        self.assertEqual(s["status"], "recheck_due")
        self.assertEqual(s["last_checked"], days_ago(8))
        self.assertEqual(s["last_confirmed"], days_ago(8))
        self.assertEqual(s["recheck_reason"], lifecycle.NOT_CONFIRMED_RECENTLY)

    def test_still_served_not_withheld(self):
        self.assertTrue(publish_supabase.is_serving(self.r))
        self.assertIsNone(publish_supabase.unserved_reason(self.r))
        report = {}
        routed = export_d1.route([self.r], report)
        self.assertEqual([rec["status"] for rec in routed["internships"]], ["recheck_due"])
        self.assertEqual([rec["recheck_reason"] for rec in routed["internships"]], ["not_confirmed_recently"])
        self.assertEqual(report["internships"]["served"], 1)
        cols = lifecycle.legacy_columns(self.r)  # Supabase: shown as "check the source"
        self.assertEqual((cols.is_live, cols.needs_confirmation), (False, True))

    def test_live_twin_wins_dedupe_over_recheck_due(self):
        twin = posting(url="https://boards.greenhouse.io/acme/jobs/1?src=x", seen=0)
        self.r["last_seen"] = days_ago(0)  # even when as fresh, live wins
        dedupe.mark_duplicates([self.r, twin])
        self.assertTrue(self.r["is_duplicate"])
        self.assertFalse(twin["is_duplicate"])


if __name__ == "__main__":
    unittest.main()
