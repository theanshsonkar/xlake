"""Tests for tiering.py — pure functions over synthetic sweep history.

No network, no registry.json dependency (state is constructed in-memory).
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.tiering import (  # noqa: E402
    BoardHistory,
    per_board_yield,
    tier_for,
    sweep_due,
    record_sweep,
    save_tier_state,
    load_tier_state,
    DORMANT_AFTER_CLEAN_SWEEPS,
    RECENT_WINDOW_DAYS,
)


class TestPerBoardYield(unittest.TestCase):
    def test_never_swept_is_none_not_zero(self):
        h = BoardHistory(platform="greenhouse", token="x", sweeps_run=0)
        self.assertIsNone(per_board_yield(h))

    def test_yield_is_total_over_sweeps(self):
        h = BoardHistory(platform="keka", token="x",
                          total_qualifying_ever=38, sweeps_run=1)
        self.assertAlmostEqual(per_board_yield(h), 38.0)

    def test_matches_readme_measured_keka_ratio(self):
        # README.md: 38 qualifying roles across the July sweep of 311 Keka
        # boards, i.e. a per-board average, not a per-sweep count for one
        # board. This test only checks the arithmetic primitive is sane; it
        # is NOT a claim that this new engine has reproduced that number.
        h = BoardHistory(platform="keka", token="aggregate",
                          total_qualifying_ever=38, sweeps_run=311)
        self.assertAlmostEqual(per_board_yield(h), 38 / 311, places=6)


class TestTierFor(unittest.TestCase):
    def test_unmeasured_board_is_cold_not_hot(self):
        h = BoardHistory(platform="workday", token="new", sweeps_run=0)
        self.assertEqual(tier_for(h), "cold")

    def test_recent_production_is_hot(self):
        h = BoardHistory(platform="keka", token="jupiter", sweeps_run=5,
                          total_qualifying_ever=3, qualifying_last_30d=1)
        self.assertEqual(tier_for(h), "hot")

    def test_recent_non_india_production_is_hot(self):
        # Hot is "qualifying early-career role anywhere", not India-only.
        h = BoardHistory(platform="greenhouse", token="us-co", sweeps_run=3,
                          total_qualifying_ever=4, qualifying_last_30d=4)
        self.assertEqual(tier_for(h), "hot")

    def test_unknown_last_swept_is_due(self):
        for bad in (None, "", "not-a-date"):
            h = BoardHistory(platform="keka", token="x", sweeps_run=5,
                              total_qualifying_ever=1, qualifying_last_30d=1,
                              last_swept_at=bad)
            self.assertTrue(sweep_due(h))

    def test_past_but_not_recent_production_is_warm(self):
        h = BoardHistory(platform="greenhouse", token="druva", sweeps_run=10,
                          total_qualifying_ever=2, qualifying_last_30d=0)
        self.assertEqual(tier_for(h), "warm")

    def test_verified_but_zero_ever_is_cold_not_dead(self):
        # This is the Citadel bug from REGISTRY-PLAN.md section 2.1: a board
        # that works and returns 0 qualifying roles is EMPTY, not DEAD.
        # Low yield alone never makes a board dead (resolve.py sets that).
        h = BoardHistory(platform="lever", token="citadel", sweeps_run=3,
                          clean_sweeps=3,
                          total_qualifying_ever=0, qualifying_last_30d=0)
        self.assertEqual(tier_for(h), "cold")
        h.clean_sweeps = h.sweeps_run = 50
        self.assertEqual(tier_for(h), "dormant")
        self.assertNotEqual(tier_for(h), "dead")


class TestSweepDue(unittest.TestCase):
    def test_never_swept_is_always_due(self):
        h = BoardHistory(platform="keka", token="x", sweeps_run=0)
        self.assertTrue(sweep_due(h))

    def test_hot_board_not_due_within_6_hours(self):
        now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
        h = BoardHistory(platform="keka", token="x", sweeps_run=5,
                          total_qualifying_ever=3, qualifying_last_30d=1,
                          last_swept_at=(now - timedelta(hours=2)).isoformat(
                              timespec="seconds"))
        self.assertFalse(sweep_due(h, now=now))

    def test_hot_board_due_after_6_hours(self):
        now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
        h = BoardHistory(platform="keka", token="x", sweeps_run=5,
                          total_qualifying_ever=3, qualifying_last_30d=1,
                          last_swept_at=(now - timedelta(hours=7)).isoformat(
                              timespec="seconds"))
        self.assertTrue(sweep_due(h, now=now))

    def test_cold_board_not_due_after_only_a_day(self):
        now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
        h = BoardHistory(platform="lever", token="citadel", sweeps_run=20,
                          total_qualifying_ever=0,
                          last_swept_at=(now - timedelta(hours=25)).isoformat(
                              timespec="seconds"))
        self.assertFalse(sweep_due(h, now=now))

    def test_cold_board_due_after_a_week(self):
        now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
        h = BoardHistory(platform="lever", token="citadel", sweeps_run=20,
                          total_qualifying_ever=0,
                          last_swept_at=(now - timedelta(days=8)).isoformat(
                              timespec="seconds"))
        self.assertTrue(sweep_due(h, now=now))


class TestRecordSweep(unittest.TestCase):
    def test_new_board_gets_created_on_first_record(self):
        state = {}
        record_sweep(state, "greenhouse", "vercel", qualifying_count=2)
        h = state["greenhouse|vercel"]
        self.assertEqual(h.sweeps_run, 1)
        self.assertEqual(h.total_qualifying_ever, 2)

    def test_repeated_sweeps_accumulate(self):
        state = {}
        record_sweep(state, "keka", "jupiter", qualifying_count=1)
        record_sweep(state, "keka", "jupiter", qualifying_count=3)
        h = state["keka|jupiter"]
        self.assertEqual(h.sweeps_run, 2)
        self.assertEqual(h.total_qualifying_ever, 4)


class TestHotDecays(unittest.TestCase):
    """'hot' must expire on its own: it is measured from a date, not a counter."""

    def test_old_qualifying_date_is_warm(self):
        now = datetime(2026, 11, 12, tzinfo=timezone.utc)
        h = BoardHistory(platform="p", token="t", total_qualifying_ever=9, sweeps_run=9,
                         last_swept_at=now.isoformat(),
                         last_qualifying_at=(now - timedelta(days=40)).isoformat())
        self.assertEqual(tier_for(h, now), "warm")

    def test_record_sweep_sets_date_and_zero_sweep_keeps_it(self):
        state = {}
        t1 = datetime(2026, 11, 1, tzinfo=timezone.utc)
        record_sweep(state, "p", "t", 2, swept_at=t1)
        record_sweep(state, "p", "t", 0, swept_at=t1 + timedelta(days=1))
        h = state["p|t"]
        self.assertEqual(h.last_qualifying_at, t1.isoformat(timespec="seconds"))
        self.assertEqual(h.qualifying_last_30d, 0)
        self.assertEqual(tier_for(h, t1 + timedelta(days=2)), "hot")
        self.assertEqual(tier_for(h, t1 + timedelta(days=31)), "warm")


if __name__ == "__main__":
    unittest.main()


class TestTierTransitions(unittest.TestCase):
    """One test per transition of the tier state machine (see core/tiering.py)."""

    NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def _h(self, **kw):
        return BoardHistory(platform="p", token="t", **kw)

    def test_unmeasured_to_cold(self):
        self.assertEqual(tier_for(self._h()), "cold")

    def test_cold_to_hot(self):
        h = self._h()
        record_sweep({"p|t": h}, "p", "t", 0, swept_at=self.NOW)
        self.assertEqual(tier_for(h, self.NOW), "cold")
        state = {"p|t": h}
        record_sweep(state, "p", "t", 2, swept_at=self.NOW)
        self.assertEqual(tier_for(state["p|t"], self.NOW), "hot")

    def test_hot_to_warm(self):
        state = {}
        record_sweep(state, "p", "t", 1, swept_at=self.NOW)
        later = self.NOW + timedelta(days=RECENT_WINDOW_DAYS + 1)
        self.assertEqual(tier_for(state["p|t"], later), "warm")

    def test_warm_to_hot(self):
        state = {}
        record_sweep(state, "p", "t", 1, swept_at=self.NOW)
        later = self.NOW + timedelta(days=RECENT_WINDOW_DAYS + 1)
        record_sweep(state, "p", "t", 1, swept_at=later)
        self.assertEqual(tier_for(state["p|t"], later), "hot")

    def test_cold_to_dormant_after_n_clean_sweeps(self):
        state = {}
        for i in range(DORMANT_AFTER_CLEAN_SWEEPS - 1):
            record_sweep(state, "p", "t", 0, swept_at=self.NOW)
        self.assertEqual(tier_for(state["p|t"], self.NOW), "cold")
        record_sweep(state, "p", "t", 0, swept_at=self.NOW)
        self.assertEqual(tier_for(state["p|t"], self.NOW), "dormant")

    def test_unclean_sweeps_do_not_count_toward_dormant(self):
        state = {}
        for i in range(DORMANT_AFTER_CLEAN_SWEEPS + 5):
            record_sweep(state, "p", "t", 0, swept_at=self.NOW, clean=False)
        self.assertEqual(tier_for(state["p|t"], self.NOW), "cold")

    def test_dormant_to_hot(self):
        state = {}
        for i in range(DORMANT_AFTER_CLEAN_SWEEPS):
            record_sweep(state, "p", "t", 0, swept_at=self.NOW)
        self.assertEqual(tier_for(state["p|t"], self.NOW), "dormant")
        record_sweep(state, "p", "t", 1, swept_at=self.NOW)
        self.assertEqual(tier_for(state["p|t"], self.NOW), "hot")

    def test_dead_stays_dead(self):
        h = self._h(sweeps_run=20, clean_sweeps=20, total_qualifying_ever=5,
                    last_qualifying_at=self.NOW.isoformat(), dead=True)
        self.assertEqual(tier_for(h, self.NOW), "dead")
        self.assertFalse(sweep_due(h, self.NOW))
        record_sweep({"p|t": h}, "p", "t", 3, swept_at=self.NOW)
        self.assertEqual(tier_for(h, self.NOW), "dead")

    def test_dormant_swept_monthly_and_state_roundtrips(self):
        h = self._h(sweeps_run=9, clean_sweeps=9,
                    last_swept_at=(self.NOW - timedelta(days=20)).isoformat())
        self.assertFalse(sweep_due(h, self.NOW))
        h.last_swept_at = (self.NOW - timedelta(days=31)).isoformat()
        self.assertTrue(sweep_due(h, self.NOW))
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        save_tier_state({"p|t": h}, path)
        back = load_tier_state(path)["p|t"]
        self.assertEqual((back.clean_sweeps, back.dead), (9, False))
        self.assertEqual(tier_for(back, self.NOW), "dormant")
