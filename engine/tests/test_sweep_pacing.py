"""The sweep with paced Workday lanes: deferred boards are neither read nor failed, and never
retire or close anything; lanes put the board read longest ago first."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters.boards import BoardResult  # noqa: E402
from core import pacing, tiering  # noqa: E402
from pipeline import sweep  # noqa: E402
from tests.liveness import live  # noqa: E402

A = "acme.wd5.myworkdayjobs.com|acme|Ext"
B = "beta.wd5.myworkdayjobs.com|beta|Ext"
C = "gamma.wd1.myworkdayjobs.com|gamma|Ext"


def row(token, job_id):
    return {
        "platform": "workday", "token": token, "job_id": job_id,
        "title": "Software Engineer", "location": "Remote",
        "url": "https://example.com/{}/{}".format(token.split(".")[0], job_id),
        "posted_on": "", "description": None, "stage": "early-career",
        "stage_resolved": "early-career", "technical": True, "discipline": "software",
        "location_bucket": "remote", "experience_min": None, "experience_max": None,
        "experience_conflict": False, "eligibility_status": "rules_unclear",
        "hidden_reason": None, "is_live": True,
    }


class SweepPacingTest(unittest.TestCase):
    def run_sweep(self, tokens, list_board, budget_seconds=3600, tier_state=None):
        known = [row(t, "old") for t in tokens]
        entries = [{"platform": "workday", "token": t, "company": t.split(".")[0]}
                   for t in tokens]
        with tempfile.TemporaryDirectory() as td:
            jobs_path = os.path.join(td, "jobs.json")
            with open(jobs_path, "w") as fh:
                json.dump(known, fh)
            with mock.patch.object(sweep, "DATA", td), \
                    mock.patch.object(sweep, "OUT_JOBS", jobs_path), \
                    mock.patch.object(sweep, "OUT_HIDDEN", os.path.join(td, "hidden.json")), \
                    mock.patch.object(sweep, "OUT_RUNS", os.path.join(td, "runs.jsonl")), \
                    mock.patch.object(sweep, "list_board", side_effect=list_board), \
                    mock.patch.object(sweep, "load_registry", return_value=entries), \
                    mock.patch.object(sweep.tiering, "load_tier_state",
                                      return_value=tier_state or {}), \
                    mock.patch.object(sweep.tiering, "save_tier_state"):
                report = sweep.sweep(entries, workers=2, budget_seconds=budget_seconds)
            with open(jobs_path) as fh:
                rows = {r["token"]: r for r in json.load(fh)}
        self.addCleanup(pacing.reset_for_tests)
        return report, rows

    def test_challenged_cluster_defers_the_rest_of_its_lane(self):
        called = []

        def list_board(platform, token):
            called.append(token)
            if ".wd5." in token:
                pacing.PACER.on_429("wd5.myworkdayjobs.com", challenge=True)
                return BoardResult("workday", token, status=429, error="workday_bot_challenge_429")
            return BoardResult("workday", token, reported_total=0)  # clean, empty

        report, rows = self.run_sweep([A, B, C], list_board)
        self.assertEqual(len([t for t in called if ".wd5." in t]), 1)  # one board, then left alone
        t = report["totals"]
        self.assertEqual((t["boards"], t["failed"], t["deferred"]), (2, 1, 1))
        self.assertEqual(report["deferred"], {"cluster_exhausted_challenge": 1})
        self.assertEqual(report["pacing"]["wd5.myworkdayjobs.com"]["state"], "exhausted")
        # Retire safety: the failed board and the deferred board keep their rows live; only
        # the cleanly read wd1 board closes its absent row.
        self.assertTrue(live(rows[A]))
        self.assertTrue(live(rows[B]))
        self.assertFalse(live(rows[C]))

    def test_budget_spent_defers_every_board_and_retires_nothing(self):
        called = []
        report, rows = self.run_sweep(
            [A, B, C], lambda p, t: called.append(t) or BoardResult(p, t, reported_total=0),
            budget_seconds=1e-9)
        self.assertEqual(called, [])
        t = report["totals"]
        self.assertEqual((t["boards"], t["failed"], t["deferred"]), (0, 0, 3))
        self.assertEqual(report["deferred"], {"budget": 3})
        self.assertTrue(all(live(r) for r in rows.values()))

    def test_first_request_refused_by_the_pacer_counts_as_deferred(self):
        def list_board(platform, token):
            return BoardResult(platform, token, error="workday_paced_deferred_exhausted_budget")

        report, rows = self.run_sweep([C], list_board)
        t = report["totals"]
        self.assertEqual((t["boards"], t["failed"], t["deferred"]), (0, 0, 1))
        self.assertTrue(live(rows[C]))


class PlanLanesTest(unittest.TestCase):
    def test_one_lane_per_cluster_oldest_read_first(self):
        state = {
            "workday|" + A: tiering.BoardHistory("workday", A, last_swept_at="2026-12-10T00:00:00+00:00"),
            "workday|" + B: tiering.BoardHistory("workday", B, last_swept_at="2026-11-01T00:00:00+00:00"),
        }
        entries = [{"platform": "workday", "token": t} for t in (A, B, C)] + [
            {"platform": "greenhouse", "token": "g1"}, {"platform": "greenhouse", "token": "g2"}]
        lanes = sweep.plan_lanes(entries, state)
        self.assertEqual(lanes[0][0], "wd5.myworkdayjobs.com")
        self.assertEqual([e["token"] for e in lanes[0][1]], [B, A])  # older read first
        keys = [k for k, _ in lanes]
        self.assertIn("wd1.myworkdayjobs.com", keys)
        self.assertEqual(keys.count(None), 2)  # unpaced boards: a lane each
        self.assertEqual(sum(len(items) for _, items in lanes), 5)

    def test_never_read_board_leads_its_lane(self):
        state = {"workday|" + A: tiering.BoardHistory(
            "workday", A, last_swept_at="2026-11-01T00:00:00+00:00")}
        lanes = sweep.plan_lanes([{"platform": "workday", "token": t} for t in (A, B)], state)
        self.assertEqual([e["token"] for e in lanes[0][1]], [B, A])


if __name__ == "__main__":
    unittest.main()
