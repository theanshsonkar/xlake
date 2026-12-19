"""core.board_access: a board's read access state (readable / blocked / unknown), one test per
transition, the run-log seeding, the sweep recording refusals and the merge of leg copies."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters.boards import BoardResult  # noqa: E402
from core import board_access as ba, pacing, tiering  # noqa: E402
from pipeline import sweep  # noqa: E402

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
TOKEN = "acme.wd5.myworkdayjobs.com|acme|Ext"


def hist(**kw):
    return tiering.BoardHistory(platform="workday", token=TOKEN, **kw)


def ago(days=0, hours=0):
    return (NOW - timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


class TransitionTest(unittest.TestCase):
    def test_no_evidence_is_unknown(self):
        self.assertEqual(ba.state(hist(), NOW), ba.UNKNOWN)
        self.assertEqual(ba.state(None, NOW), ba.UNKNOWN)

    def test_unknown_served_becomes_readable(self):
        h = hist()
        ba.served(h, ago(hours=1))
        self.assertEqual(ba.state(h, NOW), ba.READABLE)

    def test_unknown_refused_once_stays_unknown(self):
        h = hist()
        ba.refused(h, ago(hours=1), "bot_challenge")
        self.assertEqual(ba.state(h, NOW), ba.UNKNOWN)

    def test_unknown_refused_for_d_days_becomes_blocked(self):
        h = hist()
        ba.refused(h, ago(days=ba.BLOCK_AFTER_DAYS), "bot_challenge")
        ba.refused(h, ago(hours=1), "bot_challenge")
        self.assertEqual(ba.state(h, NOW), ba.BLOCKED)

    def test_readable_refused_briefly_stays_readable(self):
        h = hist(last_served_at=ago(days=1))
        ba.refused(h, ago(hours=2), "http_429")
        ba.refused(h, ago(hours=1), "http_429")
        self.assertEqual(ba.state(h, NOW), ba.READABLE)

    def test_readable_refused_n_times_becomes_blocked(self):
        h = hist(last_served_at=ago(days=1))
        for i in range(ba.BLOCK_AFTER_REFUSALS):
            ba.refused(h, ago(hours=3 - i), "bot_challenge")
        self.assertEqual(ba.state(h, NOW), ba.BLOCKED)
        self.assertEqual((h.refused_streak, h.last_refusal), (3, "bot_challenge"))

    def test_readable_refused_after_d_days_without_an_answer_becomes_blocked(self):
        h = hist(last_served_at=ago(days=ba.BLOCK_AFTER_DAYS + 1))
        ba.refused(h, ago(hours=1), "bot_challenge")
        self.assertEqual(ba.state(h, NOW), ba.BLOCKED)

    def test_blocked_served_becomes_readable(self):
        h = hist(last_served_at=ago(days=20))
        for _ in range(4):
            ba.refused(h, ago(hours=1), "bot_challenge")
        ba.served(h, ago(hours=0))
        self.assertEqual(ba.state(h, NOW), ba.READABLE)
        self.assertEqual((h.refused_streak, h.refused_since), (0, None))

    def test_blocked_refused_stays_blocked(self):
        h = hist(refused_streak=5, refused_since=ago(days=9), last_served_at=ago(days=12))
        ba.refused(h, ago(hours=1), "bot_challenge")
        self.assertEqual(ba.state(h, NOW), ba.BLOCKED)

    def test_legacy_record_counts_its_last_sweep_as_the_last_answer(self):
        h = hist(last_swept_at=ago(days=1))
        self.assertEqual(ba.state(h, NOW), ba.READABLE)
        ba.refused(h, ago(hours=1), "bot_challenge")
        self.assertEqual(ba.state(h, NOW), ba.READABLE)

    def test_record_sweep_is_a_served_read(self):
        state = {"workday|" + TOKEN: hist(refused_streak=4, refused_since=ago(days=9))}
        tiering.record_sweep(state, "workday", TOKEN, 0, swept_at=NOW)
        self.assertEqual(ba.state(state["workday|" + TOKEN], NOW), ba.READABLE)

    def test_record_refusal_is_not_a_sweep(self):
        state = {"workday|" + TOKEN: hist(sweeps_run=3, last_swept_at=ago(days=10))}
        tiering.record_refusal(state, "workday", TOKEN, "bot_challenge", at=NOW)
        h = state["workday|" + TOKEN]
        self.assertEqual((h.sweeps_run, h.last_swept_at, h.refused_streak), (3, ago(days=10), 1))
        self.assertEqual(ba.state(h, NOW), ba.BLOCKED)

    def test_by_board_is_case_folded(self):
        h = hist(refused_streak=3)
        self.assertEqual(ba.by_board({"k": h}, NOW), {"workday:" + TOKEN.lower(): ba.BLOCKED})
        self.assertEqual(ba.blocked_boards({"k": h}, NOW), {("workday", TOKEN)})


def run(ts, seconds, **clusters):
    return {"ts": ts, "seconds": seconds,
            "pacing": {k: {"state": s, "reason": r} for k, (s, r) in clusters.items()}}


class SeedTest(unittest.TestCase):
    lane = staticmethod(lambda p, t: "wd5.myworkdayjobs.com" if ".wd5." in t else None)

    def test_challenged_cluster_runs_are_refusals_of_due_unread_boards(self):
        h = hist(last_swept_at=ago(days=12), sweeps_run=4, clean_sweeps=4)
        runs = [run(ago(days=3), 600, **{"wd5.myworkdayjobs.com": ("exhausted", "challenge")}),
                run(ago(days=2), 600, **{"wd5.myworkdayjobs.com": ("exhausted", "challenge")}),
                run(ago(days=1), 600, **{"wd5.myworkdayjobs.com": ("ok", None)})]
        n = ba.seed_from_runs({"k": h}, runs, self.lane, lambda _h, _t: True, ["k"])
        self.assertEqual((n, h.refused_streak, h.refused_since), (2, 2, ago(days=3)))
        self.assertEqual(ba.state(h, NOW), ba.BLOCKED)  # refused, no answer for 12 days

    def test_board_read_during_or_after_the_run_is_not_refused(self):
        h = hist(last_swept_at=ago(days=1))
        runs = [run(ago(days=2), 600, **{"wd5.myworkdayjobs.com": ("exhausted", "challenge")})]
        self.assertEqual(ba.seed_from_runs({"k": h}, runs, self.lane, lambda _h, _t: True, ["k"]), 0)

    def test_board_not_due_or_budget_ended_is_not_refused(self):
        h = hist(last_swept_at=ago(days=12))
        runs = [run(ago(days=2), 600, **{"wd5.myworkdayjobs.com": ("exhausted", "challenge")})]
        self.assertEqual(ba.seed_from_runs({"k": h}, runs, self.lane, lambda _h, _t: False, ["k"]), 0)
        runs = [run(ago(days=2), 600, **{"wd5.myworkdayjobs.com": ("exhausted", "budget")})]
        self.assertEqual(ba.seed_from_runs({"k": h}, runs, self.lane, lambda _h, _t: True, ["k"]), 0)

    def test_load_seeds_only_records_saved_before_access_was_recorded(self):
        with tempfile.TemporaryDirectory() as td:
            tier = os.path.join(td, "tier.json")
            runs = os.path.join(td, "runs.jsonl")
            old = {"platform": "workday", "token": TOKEN, "last_swept_at": ago(days=12),
                   "sweeps_run": 1}
            new_tok = TOKEN.replace("acme", "beta")
            new = dict(old, token=new_tok, refused_streak=0, last_served_at=ago(days=12))
            with open(tier, "w") as fh:
                json.dump({"workday|" + TOKEN: old, "workday|" + new_tok: new}, fh)
            with open(runs, "w") as fh:
                fh.write(json.dumps(run(ago(days=2), 60, **{
                    "wd5.myworkdayjobs.com": ("exhausted", "challenge")})) + "\n")
            hs = ba.load(tier, runs, lane_of=self.lane)
        self.assertEqual(hs["workday|" + TOKEN].refused_streak, 1)
        self.assertEqual(hs["workday|" + new_tok].refused_streak, 0)
        self.assertTrue(all(h.access_recorded for h in hs.values()))


class MergeStampTest(unittest.TestCase):
    def test_a_refusal_makes_a_record_newer_than_an_unchanged_copy(self):
        committed = {"last_swept_at": ago(days=12)}
        refused = dict(committed, last_refused_at=ago(hours=1))
        self.assertGreater(tiering.record_stamp(refused), tiering.record_stamp(committed))
        self.assertEqual(tiering.record_stamp({}), "")

    def test_access_fields_survive_save_and_load(self):
        h = hist(last_served_at=ago(days=1))
        ba.refused(h, ago(hours=1), "http_429")
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "t.json")
            tiering.save_tier_state({"workday|" + TOKEN: h}, p)
            back = tiering.load_tier_state(p)["workday|" + TOKEN]
        self.assertEqual((back.refused_streak, back.last_refusal, back.last_served_at),
                         (1, "http_429", ago(days=1)))
        self.assertTrue(back.access_recorded)


class SweepRecordsRefusalsTest(unittest.TestCase):
    def test_challenged_and_refused_boards_record_refusals_others_do_not(self):
        a, b = TOKEN, TOKEN.replace("acme", "beta")
        c = "gamma.wd1.myworkdayjobs.com|gamma|Ext"
        d = "delta.wd1.myworkdayjobs.com|delta|Ext"

        def list_board(platform, token):
            if ".wd5." in token:
                pacing.PACER.on_429("wd5.myworkdayjobs.com", challenge=True)
                return BoardResult("workday", token, status=429, error="workday_bot_challenge_429")
            if token == d:
                return BoardResult("workday", token, error="timeout")
            return BoardResult("workday", token, reported_total=0)

        entries = [{"platform": "workday", "token": t, "company": "x"} for t in (a, b, c, d)]
        state = {}
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(sweep, "DATA", td), \
                    mock.patch.object(sweep, "OUT_JOBS", os.path.join(td, "jobs.json")), \
                    mock.patch.object(sweep, "OUT_HIDDEN", os.path.join(td, "hidden.json")), \
                    mock.patch.object(sweep, "OUT_RUNS", os.path.join(td, "runs.jsonl")), \
                    mock.patch.object(sweep, "list_board", side_effect=list_board), \
                    mock.patch.object(sweep, "load_registry", return_value=entries), \
                    mock.patch.object(sweep.tiering, "load_tier_state", return_value=state), \
                    mock.patch.object(sweep.tiering, "save_tier_state"):
                report = sweep.sweep(entries, workers=1, budget_seconds=3600)
        self.addCleanup(pacing.reset_for_tests)
        streak = {k.split("|", 1)[1]: h.refused_streak for k, h in state.items()}
        self.assertEqual(streak[a], 1)          # refused (bot challenge)
        self.assertEqual(streak[b], 1)          # deferred by the challenged cluster's pacer
        self.assertEqual(streak[c], 0)          # answered: readable
        self.assertNotIn(d, streak)             # a timeout says nothing about access
        self.assertIn("board_access", report)


if __name__ == "__main__":
    unittest.main()
