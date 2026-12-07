"""pipeline.deadline_audit: one class per served deadline, shard failures, health snapshot."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline import deadline_audit as da  # noqa: E402
from pipeline import health_report as hr  # noqa: E402
from tests.liveness import lake  # noqa: E402
from tests.test_health_coverage import CovD1, bench  # noqa: E402
from tests.test_health_report import all_ok  # noqa: E402

TODAY = date(2026, 12, 7)


def row(deadline, quote, name="Alpha Fellowship", checked="2026-12-06T00:00:00+00:00", **extra):
    evidence = {"deadline": {"quote": quote, "url": "https://alpha.org/"}} if quote is not None else {}
    r = {"record_type": "programme", "category": "fellowship", "programme_name": name,
         "official_url": "https://alpha.org/", "programme_status": "open", "is_live": True,
         "deadline": deadline, "official_evidence": evidence, "last_checked_at": checked}
    r.update(extra)
    return lake(r)


def cls(deadline, quote, **extra):
    return da.classify(row(deadline, quote, **extra), TODAY)["cls"]


class ClassifyTests(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(cls("2027-01-29", "Application Deadline: January 29, 2027."), "ok")
        self.assertEqual(cls("2027-02-01", "Applications open: December 1, 2026 – February 1, 2027."), "ok")
        self.assertEqual(cls("2027-01-04", "Applications are open until 11:59 PM on 4 January."), "ok")

    def test_opening_date_as_deadline(self):
        self.assertEqual(cls("2027-01-25", "Terms and Deadlines: Spring 2027: Starts January 25th, 2027."),
                         "opening_date_as_deadline")
        self.assertEqual(cls("2027-01-07", "7th January 2027. Applications open. 15th February 2027. Deadline for applications."),
                         "opening_date_as_deadline")

    def test_event_date_as_deadline(self):
        self.assertEqual(cls("2026-12-10", "30th November 2026: Application last date: 10th December 2026: Screening Test."),
                         "event_date_as_deadline")
        self.assertEqual(cls("2027-03-20", "Applications due Jan 14 - Work: Jan 23 - Mar 20."), "event_date_as_deadline")

    def test_date_not_in_quote_and_no_quote(self):
        self.assertEqual(cls("2027-02-22", "SURF applications are due on March 1."), "date_not_in_quote")
        self.assertEqual(cls("2027-02-01", None), "no_quote")

    def test_range_start(self):
        self.assertEqual(cls("2026-12-01", "Applications open: December 1, 2026 – February 1, 2027."), "range_start")

    def test_ambiguous(self):
        self.assertEqual(cls("2027-01-20", "Boren Fellowships: January 20, 2027"), "ambiguous")

    def test_year_rolled(self):
        # yearless date that passed days before the check, served as next year's
        self.assertEqual(cls("2027-11-30", "Deadline: November 30."), "year_rolled")
        self.assertEqual(cls("2026-11-30", "Deadline: November 30."), "ok")
        # a yearless date long passed is next year's: a correct inference
        self.assertEqual(cls("2027-03-01", "Deadline: March 1."), "ok")
        # a stated year is never rolled
        self.assertEqual(cls("2027-11-30", "Deadline: November 30, 2027."), "ok")

    def test_source_fields(self):
        ev = {"source": "x", "start": "2027-01-08T22:00:00Z", "end": "2027-01-10T22:00:00Z"}
        r = lake({"record_type": "hackathon", "title": "H", "deadline": "2027-01-10", "official_evidence": ev})
        self.assertEqual(da.classify(r, TODAY)["cls"], "event_date_as_deadline")
        ev = {"source": "x", "start_regn_dt": "2026-11-01T00:00:00+05:30", "end_regn_dt": "2027-01-05T17:00:00+05:30"}
        r = lake({"record_type": "hackathon", "title": "H", "deadline": "2027-01-05", "official_evidence": ev})
        self.assertEqual(da.classify(r, TODAY)["cls"], "ok")


class RunTests(unittest.TestCase):
    def shards(self, rows_by_cat):
        d = tempfile.mkdtemp()
        for cat, rows in rows_by_cat.items():
            with open(os.path.join(d, cat + ".json"), "w") as handle:
                json.dump(rows, handle)
        return d

    def test_counts_examples_and_compact(self):
        d = self.shards({"fellowships": [row("2027-01-29", "Application Deadline: January 29, 2027."),
                                         row("2027-01-25", "Deadlines: Starts January 25th, 2027.", name="Beta")]})
        results, failed = da.run(d, TODAY, categories=("fellowships",), bench_dir=tempfile.mkdtemp())
        self.assertEqual(failed, {})
        r = results["fellowships"]
        self.assertEqual((r["n"], r["ok"], r["pct"]), (2, 1, 50.0))
        self.assertEqual(r["counts"]["opening_date_as_deadline"], 1)
        self.assertEqual(da.compact(results), {"fellowships": [1, 2]})
        self.assertIn("opening_date_as_deadline", da.render_markdown(results, failed))

    def test_missing_or_unreadable_shard_is_failed_not_100(self):
        d = self.shards({"fellowships": [row("2027-01-29", "Application Deadline: January 29, 2027.")]})
        with open(os.path.join(d, "grants.json"), "w") as handle:
            handle.write("{not json")
        results, failed = da.run(d, TODAY, categories=("fellowships", "grants", "research"), bench_dir=tempfile.mkdtemp())
        self.assertEqual(set(failed), {"grants", "research"})
        self.assertNotIn("grants", results)
        self.assertIn("FAILED", da.render_markdown(results, failed))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(da.main([d, "--today", "2026-12-07"]), 1)

    def test_unserved_rows_are_not_checked(self):
        closed = row("2026-01-07", "Applications open 7 January 2026.", lifecycle="closed")
        closed["lifecycle"] = "closed"
        d = self.shards({"fellowships": [closed]})
        results, _ = da.run(d, TODAY, categories=("fellowships",), bench_dir=tempfile.mkdtemp())
        self.assertEqual(results["fellowships"]["n"], 0)
        self.assertIsNone(results["fellowships"]["pct"])

    def test_benchmark_closes_month_report_only(self):
        b = tempfile.mkdtemp()
        json.dump({"region": "us", "updated": "2026-12-01", "items": [
            {"name": "Alpha Fellowship", "organiser": "A", "category": "fellowships", "domain": "alpha.org", "closes_month": 6}]},
            open(os.path.join(b, "us.json"), "w"))
        d = self.shards({"fellowships": [row("2027-01-29", "Application Deadline: January 29, 2027.")]})
        results, _ = da.run(d, TODAY, categories=("fellowships",), bench_dir=b)
        self.assertEqual(results["fellowships"]["bench"]["disagree"], 1)
        self.assertEqual(results["fellowships"]["ok"], 1)


class HealthReportTests(unittest.TestCase):
    def test_snapshot_field_and_failed_shards_are_problems(self):
        d, s, b = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        bench(b)
        json.dump([row("2027-01-29", "Application Deadline: January 29, 2027.")], open(os.path.join(s, "fellowships.json"), "w"))
        hist = os.path.join(d, "h.json")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = hr.main(["--json-out", os.path.join(d, "r.json"), "--summary-out", "", "--history", hist,
                            "--skip-workflows", "--shards-dir", s, "--bench-dir", b], client=CovD1(all_ok()))
        self.assertEqual(code, 1)
        report = json.load(open(os.path.join(d, "r.json")))
        self.assertTrue(any(p.startswith("deadline audit FAILED: shard grants") for p in report["problems"]))
        self.assertEqual(report["deadline_audit"]["categories"]["fellowships"]["ok"], 1)
        self.assertEqual(hr.load_history(hist)[-1]["deadline_audit"]["fellowships"], [1, 1])
        self.assertNotIn("grants", hr.load_history(hist)[-1]["deadline_audit"])


if __name__ == "__main__":
    unittest.main()
