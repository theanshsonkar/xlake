"""Internship benchmark items: D1 decides served; the internship programmes shard explains a miss."""
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from io import StringIO

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import coverage  # noqa: E402
from tests.liveness import lake  # noqa: E402

TODAY = date(2026, 12, 6)
RECENT = "2026-12-01T00:00:00+00:00"
URL = "https://www.niti.gov.in/internship"


def item(**kw):
    base = {"name": "NITI Aayog Internship Scheme", "organiser": "NITI Aayog", "category": "internships",
            "domain": "niti.gov.in", "extra_domains": [], "aliases": ["NITI Internship"], "opens_month": None,
            "closes_month": None, "cycle_basis": "unknown", "region": "india"}
    base.update(kw)
    return base


def shard_row(**kw):
    r = {"record_type": "programme", "category": "internship", "opportunity_type": "internship_programme",
         "programme_name": "NITI Aayog Internship Scheme", "official_url": URL, "application_url": URL,
         "programme_status": "open", "last_checked_at": RECENT, "is_live": True}
    r.update(kw)
    return lake(r)


def d1_row():
    return {"title": "NITI Aayog Internship Scheme", "org": "NITI Aayog", "url": URL}


def judge(d1, shard_rows=None, reads=None):
    rows = {"internships": d1}
    if shard_rows is not None:
        rows["internship_programmes"] = shard_rows
    return coverage.evaluate([item()], rows, TODAY, reads)[0]


class InternshipCoverageTest(unittest.TestCase):
    def test_d1_row_is_served_whatever_the_shard_says(self):
        self.assertEqual(judge([d1_row()])["gap"], "served")
        closed = lake(dict(shard_row(), lifecycle="closed", programme_status="closed"))
        self.assertEqual(judge([d1_row()], [closed])["gap"], "served")

    def test_served_in_shard_not_yet_in_d1_is_missing(self):
        res = judge([], [shard_row()])
        self.assertEqual(res["gap"], "missing")
        self.assertIn("served in shard internship_programmes", res["reason"])
        self.assertIn("not yet in D1", res["reason"])
        self.assertTrue(res["tracked"])
        self.assertEqual(res["category"], "internships")

    def test_blocked_in_shard(self):
        r = lake(dict(shard_row(is_live=False, read_blocked="http_403"), lifecycle="closed",
                      lifecycle_reason="source_removed"))
        res = judge([], [r])
        self.assertEqual(res["gap"], "blocked")
        self.assertIn("shard internship_programmes", res["reason"])

    def test_closed_in_shard(self):
        r = lake(dict(shard_row(), lifecycle="closed", lifecycle_reason="deadline_passed",
                      programme_status="closed", deadline="2026-11-20", hidden_reason="closed_deadline_passed"))
        res = judge([], [r])
        self.assertEqual(res["gap"], "closed")

    def test_withheld_in_shard(self):
        res = judge([], [shard_row(link_quality=["link_dead"])])
        self.assertEqual(res["gap"], "withheld")

    def test_failed_read_without_row_explains_the_miss(self):
        read = {"state": "blocked", "reason": "http_403", "checked_at": "2026-12-05T00:00:00+00:00"}
        res = judge([], [], reads=lambda it: read)
        self.assertEqual(res["gap"], "blocked")
        self.assertIn("http_403", res["reason"])

    def test_no_shard_rows_given_stays_plain_missing(self):
        self.assertEqual(judge([])["reason"], "no matching lake row")
        self.assertEqual(judge([], [])["reason"], "no matching lake row")

    def test_run_reads_the_explanation_shard(self):
        b, s = tempfile.mkdtemp(), tempfile.mkdtemp()
        json.dump({"region": "india", "items": [dict(item(), official_url=URL)]}, open(os.path.join(b, "india.json"), "w"))
        json.dump([shard_row()], open(os.path.join(s, "internship_programmes.json"), "w"))
        results, _ = coverage.run(s, bench_dir=b, extra_rows={"internships": []}, today=TODAY)
        self.assertEqual(results[0]["gap"], "missing")
        self.assertIn("not yet in D1", results[0]["reason"])

    def test_cli_fails_when_the_explanation_shard_is_absent(self):
        s = tempfile.mkdtemp()
        for name in set(coverage.CATEGORIES) - {"internship_programmes"}:
            with open(os.path.join(s, name + ".json"), "w") as handle:
                json.dump([], handle)
        err = StringIO()
        with redirect_stderr(err), redirect_stdout(StringIO()):
            self.assertEqual(coverage.main([s]), 2)
        self.assertIn("internship_programmes", err.getvalue())


if __name__ == "__main__":
    unittest.main()
