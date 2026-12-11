import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline import health_report as hr  # noqa: E402
from pipeline import sync_d1  # noqa: E402
from tests.liveness import lake  # noqa: E402
from tests.test_health_report import agg, all_ok, FakeD1  # noqa: E402

TODAY = date(2026, 12, 6)


class CovD1(FakeD1):
    def query(self, title, sql, params=None):
        if sql.startswith("SELECT title, org, url"):
            self.calls.append((title, sql))
            if isinstance(self.dbs.get("intern_rows"), Exception):
                raise self.dbs["intern_rows"]
            return [{"title": "Intern", "url": "https://co.com/j"}], 0
        return super().query(title, sql, params)


def bench(d):
    json.dump({"region": "us", "updated": "2026-12-01", "items": [
        {"name": "Alpha Fellowship", "organiser": "A", "category": "fellowships", "domain": "alpha.org"},
        {"name": "Intern Co", "organiser": "C", "category": "internships", "domain": "co.com"}]},
        open(os.path.join(d, "us.json"), "w"))


def shard(d):
    r = lake({"record_type": "programme", "category": "fellowship", "programme_name": "Alpha Fellowship",
              "official_url": "https://alpha.org/", "programme_status": "open", "is_live": True,
              "last_checked_at": "2026-12-05T00:00:00+00:00"})
    json.dump([r], open(os.path.join(d, "fellowships.json"), "w"))
    intern_shard(d)


def intern_shard(d, rows=None):
    """The internship programmes shard: explains D1 misses of internship items."""
    rows = rows if rows is not None else [lake({
        "record_type": "programme", "category": "internship", "opportunity_type": "internship_programme",
        "programme_name": "Other Internship Scheme", "official_url": "https://other.gov.in/internship",
        "programme_status": "open", "is_live": True, "last_checked_at": "2026-12-05T00:00:00+00:00"})]
    json.dump(rows, open(os.path.join(d, "internship_programmes.json"), "w"))


class HealthCoverageTest(unittest.TestCase):
    def test_collect_and_one_internships_select(self):
        b, s = tempfile.mkdtemp(), tempfile.mkdtemp()
        bench(b)
        shard(s)
        client = CovD1(all_ok())
        results, pcts, failed = hr.collect_coverage(client, s, TODAY, b)
        self.assertEqual(failed, {})
        self.assertEqual(pcts["us"]["fellowships"]["pct"], 100.0)
        self.assertEqual(pcts["us"]["internships"]["pct"], 100.0)
        self.assertEqual(len(client.calls), 1)
        self.assertIn("status IN", client.calls[0][1])

    def test_missing_shard_is_failure_not_zero(self):
        b, s = tempfile.mkdtemp(), tempfile.mkdtemp()
        bench(b)
        # fellowships shard missing: that category fails, internships (D1) still measured
        results, pcts, failed = hr.collect_coverage(CovD1(all_ok()), s, TODAY, b)
        self.assertIn("fellowships", failed)
        self.assertNotIn("fellowships", pcts.get("us", {}))
        self.assertIn("internships", pcts["us"])

    def test_failed_d1_read_fails_only_internships(self):
        b, s = tempfile.mkdtemp(), tempfile.mkdtemp()
        bench(b)
        shard(s)

        class Broken(CovD1):
            def query(self, *a, **k):
                raise RuntimeError("D1 read limit")
        results, pcts, failed = hr.collect_coverage(Broken(all_ok()), s, TODAY, b)
        self.assertEqual(set(failed), {"internships"})
        self.assertEqual(pcts["us"]["fellowships"]["pct"], 100.0)

    def test_unreadable_internship_shard_is_failed_d1_still_measured(self):
        b, s = tempfile.mkdtemp(), tempfile.mkdtemp()
        bench(b)
        shard(s)
        os.remove(os.path.join(s, "internship_programmes.json"))
        results, pcts, failed = hr.collect_coverage(CovD1(all_ok()), s, TODAY, b)
        self.assertEqual(set(failed), {"internship_programmes"})
        self.assertEqual(pcts["us"]["internships"]["pct"], 100.0)  # D1 decides; never 0%
        intern_shard(s, rows=[])
        _, _, failed = hr.collect_coverage(CovD1(all_ok()), s, TODAY, b)
        self.assertEqual(failed, {"internship_programmes": "shard internship_programmes has 0 rows"})

    def test_nothing_readable_raises(self):
        b, s = tempfile.mkdtemp(), tempfile.mkdtemp()
        bench(b)

        class Broken(CovD1):
            def query(self, *a, **k):
                raise RuntimeError("D1 read limit")
        with self.assertRaises(hr.CoverageFailed):
            hr.collect_coverage(Broken(all_ok()), s, TODAY, b)

    def test_main_snapshot_and_non_failing_low_coverage(self):
        d, s, b = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        shard(s)
        bench(b)
        hist = os.path.join(d, "h.json")
        code = hr.main(["--json-out", os.path.join(d, "r.json"), "--summary-out", "", "--history", hist,
                        "--skip-workflows", "--shards-dir", s, "--bench-dir", b], client=CovD1(all_ok()))
        snap = hr.load_history(hist)[-1]
        self.assertIn("coverage", snap)
        self.assertEqual(snap["live"]["grants"], 100)  # served baseline recorded
        # legacy readers still work
        self.assertEqual(hr.previous_live([snap])["grants"], 100)
        self.assertIsInstance(code, int)

    def test_main_missing_shards_fails_check_and_skips_coverage_snapshot(self):
        d, s, b = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        bench(b)
        hist = os.path.join(d, "h.json")
        code = hr.main(["--json-out", os.path.join(d, "r.json"), "--summary-out", "", "--history", hist,
                        "--skip-workflows", "--shards-dir", s, "--bench-dir", b], client=CovD1(all_ok()))
        self.assertEqual(code, 1)
        report = json.load(open(os.path.join(d, "r.json")))
        self.assertTrue(any("coverage check FAILED" in p for p in report["problems"]))
        # internships (read from D1) were still measured; the missing shard is named as failed
        self.assertNotIn("fellowships", hr.load_history(hist)[-1].get("coverage", {}).get("us", {}))


if __name__ == "__main__":
    unittest.main()
