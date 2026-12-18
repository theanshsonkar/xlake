import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline import health_report as hr
from pipeline import sync_d1

TODAY = date(2026, 12, 6)
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def agg(served=100, **kw):
    base = {"served": served, "open_n": served, "listed_n": 0, "recheck_due_n": 0, "upcoming_n": 0, "with_deadline": served,
            "with_logo": served, "closing_7d": 0, "past_deadline_pending": 0, "stale": 0}
    base.update(kw)
    return base


class FakeD1:
    """Fake of sync_d1.Client.query. ``dbs``: db title -> aggregate row | Exception; ``links``: title -> rows."""

    def __init__(self, dbs, links=None):
        self.dbs, self.links, self.calls = dbs, links or {}, []

    def query(self, title, sql, params=None):
        self.calls.append((title, sql))
        spec = self.dbs[title]
        if isinstance(spec, Exception):
            raise spec
        if sql.startswith("SELECT url, apply_url"):
            return self.links.get(title, []), 0
        return [spec], 0


def all_ok(**overrides):
    dbs = {sync_d1.db_title(n): agg() for n in hr.CATEGORY_WORKFLOWS}
    dbs.update(overrides)
    return dbs


class TestReads(unittest.TestCase):
    def test_counts_parsed(self):
        client = FakeD1(all_ok(**{"xlake-grants": agg(20, open_n=15, listed_n=2, recheck_due_n=1, upcoming_n=2,
                                                      closing_7d=4, with_deadline=10, stale=1)}))
        metrics, failures = hr.collect(client, TODAY, NOW)
        self.assertEqual(failures, {})
        g = metrics["grants"]
        self.assertEqual((g["served"], g["live"], g["open"], g["listed"], g["recheck_due"], g["upcoming"]),
                         (20, 20, 15, 2, 1, 2))
        self.assertEqual((g["closing_7d"], g["stale_last_checked"], g["pct"]["deadline"]), (4, 1, 50.0))
        self.assertIsNone(metrics["jobs"]["pct"]["deadline"])

    def test_null_sums_become_zero(self):
        m = hr.category_metrics("grants", {"served": None}, [])
        self.assertEqual((m["served"], m["open"], m["pct"]["logo"]), (0, 0, 0.0))

    def test_failed_db_marked_failed_not_zero(self):
        client = FakeD1(all_ok(**{"xlake-jobs": sync_d1.D1Error("HTTP 500")}))
        metrics, failures = hr.collect(client, TODAY, NOW)
        self.assertNotIn("jobs", metrics)
        self.assertIn("HTTP 500", failures["jobs"])
        problems = hr.evaluate(metrics, {"jobs": 25000}, {}, NOW, failures)
        self.assertTrue(any("D1 read FAILED for jobs" in p for p in problems))
        self.assertFalse(any("drop" in p for p in problems))  # reported as failure, not as a drop

    def test_sql_is_aggregate_and_uses_served_filter(self):
        sql = hr.metrics_sql(TODAY, NOW)
        self.assertIn("status IN ('open','upcoming','listed','recheck_due','unverified')", sql)
        self.assertIn("deadline >= '2026-12-06'", sql)
        self.assertNotIn("SELECT *", sql)


class TestChecks(unittest.TestCase):
    def test_zero_rows_is_failure(self):
        metrics = {"grants": hr.category_metrics("grants", agg(0), [])}
        self.assertTrue(any("serves 0 rows" in p for p in hr.evaluate(metrics, {}, {}, NOW)))

    def test_drop_over_30_percent(self):
        cur = {"a": {"live": 69}, "b": {"live": 70}, "tiny": {"live": 0}}
        drops = hr.detect_drops(cur, {"a": 100, "b": 100, "tiny": 5, "gone": 50})
        self.assertEqual({d["category"] for d in drops}, {"a", "gone"})

    def test_no_previous_value_is_not_a_drop(self):
        cur = {"jobs": {"live": 1}}
        self.assertEqual(hr.detect_drops(cur, {}), [])
        self.assertEqual(hr.detect_drops(cur, {"other": 100}, skip=("other",)), [])

    def test_legacy_history_keys_mapped(self):
        prev = hr.normalize_live({"job": 100, "contribution": 40, "open-source-programmes": 10,
                                  "startup-founder": 8, "jobs": 7})
        self.assertEqual(prev["open_source"], 50)
        self.assertEqual((prev["startup"], prev["jobs"] - 7), (8, 100))
        history = [{"live": {"fellowship": 133}}, {"live": {"fellowships": 90, "grants": 20}}]
        self.assertEqual(hr.previous_live(history), {"fellowships": 90, "grants": 20})

    def test_past_deadline_pending_is_reported_not_a_problem(self):
        # The API hides deadline < today on every read path; such rows close on the next sync.
        metrics = {"grants": hr.category_metrics("grants", agg(past_deadline_pending=2), [])}
        self.assertEqual(metrics["grants"]["past_deadline_pending"], 2)
        self.assertFalse(any("past-deadline" in p for p in hr.evaluate(metrics, {}, {}, NOW)))

    def test_aggregator_sql_stays_under_d1_depth_limit(self):
        sqls = hr.aggregator_sqls(TODAY)
        self.assertGreater(len(sqls), 1)
        for sql in sqls:
            self.assertLess(sql.count(" LIKE "), 100)  # D1: "Expression tree is too large (maximum depth 100)"
        hosts = [h for sql in sqls for h in hr.AGGREGATOR_HOSTS if "LOWER(url) LIKE '%{}%'".format(h) in sql]
        self.assertEqual(set(hosts), set(hr.AGGREGATOR_HOSTS))

    def test_aggregator_rows_matching_two_chunks_count_once(self):
        row = {"id": "a", "url": "https://unstop.com/o/1", "apply_url": "https://devpost.com/x"}
        client = FakeD1(all_ok(), links={"xlake-hackathons": [row]})
        metrics, _ = hr.collect(client, TODAY, NOW)
        self.assertEqual(metrics["hackathons"]["aggregator_links"], 1)

    def test_aggregator_check(self):
        rows = [{"url": "https://unstop.com/o/1", "apply_url": None},
                {"url": "https://a.org/x", "apply_url": "https://www.unstop.com/apply"},
                {"url": "https://a.org/notunstop.com.evil", "apply_url": "https://a.org/y"},
                {"url": "https://a.org/z", "apply_url": None},
                {"url": "https://fellowship.mlh.io/", "apply_url": "https://ghw.mlh.io/"}]  # organiser-run
        self.assertEqual(hr.count_aggregator_rows(rows), 2)
        client = FakeD1(all_ok(), links={"xlake-hackathons": rows})
        metrics, _ = hr.collect(client, TODAY, NOW)
        self.assertEqual(metrics["hackathons"]["aggregator_links"], 2)
        self.assertEqual(metrics["jobs"]["aggregator_links"], 0)
        problems = hr.evaluate(metrics, {}, {}, NOW)
        self.assertEqual([p for p in problems if "aggregator" in p],
                         ["served rows linking to an aggregator host in hackathons: 2"])

    def test_clean_run_has_no_problems(self):
        metrics, failures = hr.collect(FakeD1(all_ok()), TODAY, NOW)
        self.assertEqual(hr.evaluate(metrics, {"jobs": 100}, {"ok.yml": "2026-12-05T13:00:00Z"}, NOW, failures), [])

    def test_unreadable_runs_are_a_failed_check_not_a_stale_workflow(self):
        def fetch(url, headers):
            raise RuntimeError("HTTP Error 403")
        runs = hr.fetch_workflow_runs("o/r", "t", ["a.yml"], fetch=fetch, now=NOW)
        self.assertEqual(hr.check_workflow_freshness(runs, NOW), [])
        problems = hr.evaluate({}, {}, runs, NOW)
        self.assertEqual(problems, ["workflow run check FAILED for a.yml: HTTP Error 403"])

    def test_one_listing_serves_every_workflow(self):
        calls = []

        def fetch(url, headers):
            calls.append(url)
            return {"workflow_runs": [
                {"path": ".github/workflows/a.yml", "updated_at": "2026-12-06T10:00:00Z"},
                {"path": ".github/workflows/a.yml", "updated_at": "2026-12-05T10:00:00Z"},
                {"path": ".github/workflows/other.yml", "updated_at": "2026-12-06T09:00:00Z"}]}
        runs = hr.fetch_workflow_runs("o/r", "t", ["a.yml", "b.yml"], fetch=fetch, now=NOW)
        self.assertEqual(runs, {"a.yml": "2026-12-06T10:00:00Z", "b.yml": None})
        self.assertEqual(len(calls), 1)
        self.assertIn("created=%3E%3D2026-12-04T12:00:00Z", calls[0])

    def test_workflow_freshness(self):
        runs = {"ok.yml": "2026-12-05T13:00:00Z", "old.yml": "2026-12-03T11:00:00Z", "never.yml": None}
        stale = {s["workflow"] for s in hr.check_workflow_freshness(runs, NOW)}
        self.assertEqual(stale, {"old.yml", "never.yml"})


class TestMainAndHistory(unittest.TestCase):
    def run_main(self, dbs, history=None):
        d = tempfile.mkdtemp()
        hist = os.path.join(d, "h.json")
        if history is not None:
            json.dump(history, open(hist, "w"))
        code = hr.main(["--json-out", os.path.join(d, "r.json"), "--summary-out", "", "--history", hist,
                        "--skip-workflows"], client=FakeD1(dbs))
        return code, hr.load_history(hist), json.load(open(os.path.join(d, "r.json")))

    def test_history_appended_compatible_format(self):
        code, hist, _ = self.run_main(all_ok(), [{"ts": "old", "live": {"job": 100}}])
        self.assertEqual(code, 0)
        self.assertEqual(len(hist), 2)
        self.assertEqual(set(hist[-1]), {"ts", "live"})
        self.assertEqual(hist[-1]["live"]["jobs"], 100)

    def test_failed_db_still_writes_history_for_others_and_fails(self):
        code, hist, report = self.run_main(all_ok(**{"xlake-jobs": sync_d1.D1Error("boom")}))
        self.assertEqual(code, 1)
        self.assertNotIn("jobs", hist[-1]["live"])
        self.assertIn("grants", hist[-1]["live"])
        self.assertIn("jobs", report["failed_reads"])

    def test_drop_detected_end_to_end(self):
        code, _, report = self.run_main(all_ok(**{"xlake-jobs": agg(50)}), [{"ts": "o", "live": {"job": 100}}])
        self.assertEqual(code, 1)
        self.assertTrue(any("drop" in p for p in report["problems"]))

    def test_history_roundtrip_and_cap(self):
        path = os.path.join(tempfile.mkdtemp(), "h.json")
        for i in range(hr.HISTORY_KEEP + 5):
            hr.save_history(hr.load_history(path), {"ts": str(i), "live": {"a": i}}, path)
        self.assertEqual(len(hr.load_history(path)), hr.HISTORY_KEEP)


if __name__ == "__main__":
    unittest.main()
