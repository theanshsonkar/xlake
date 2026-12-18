"""pipeline.discovery_stats: counts per category, seed origins, unread shards, trend printer, health wiring."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline import discovery_stats as ds  # noqa: E402
from pipeline import health_report as hr  # noqa: E402
from tests.liveness import lake  # noqa: E402
from tests.test_health_coverage import CovD1, bench  # noqa: E402
from tests.test_health_report import all_ok  # noqa: E402

TODAY = date(2098, 12, 18)


def row(name="Alpha Fellowship", deadline="2099-02-01", status="open", seen="2098-12-15T10:00:00+00:00",
        pid=None, **extra):
    r = {"record_type": "programme", "category": "fellowship", "programme_name": name,
         "programme_id": pid or name.lower().replace(" ", "-"), "official_url": "https://alpha.org/",
         "programme_status": status, "is_live": status in ("open", "upcoming"), "deadline": deadline,
         "first_seen": seen, "last_checked_at": "2026-12-17T00:00:00+00:00"}
    r.update(extra)
    return lake(r)


TECH = dict(name="Machine Learning Research Fellowship", summary="Artificial intelligence and software research.")


class CountTests(unittest.TestCase):
    def test_served_excludes_closed_past_and_contribution(self):
        rows = [row("Alpha One"),
                row("Past Two", deadline="2020-11-01"),
                row("Closed Three", status="closed", deadline=None),
                row("Issue Four", record_type="contribution")]
        c = ds.count_rows(rows, TODAY)
        self.assertEqual(c["served"], 1)

    def test_tech_uses_row_tech(self):
        rows = [row(TECH["name"], summary=TECH["summary"]), row("Garden Poetry Prize")]
        c = ds.count_rows(rows, TODAY)
        self.assertEqual((c["served"], c["tech"]), (2, 1))

    def test_confirmed_needs_open_and_future_deadline(self):
        rows = [row("Open Dated", deadline="2099-01-10"),
                row("Open Today", deadline="2098-12-18"),
                row("Open Rolling", deadline=None)]
        c = ds.count_rows(rows, TODAY)
        self.assertEqual(c["served"], 3)
        self.assertEqual(c["confirmed"], 2)

    def test_unverified_is_served_but_not_confirmed(self):
        r = row("Unverified One", deadline="2099-01-10")
        r["lifecycle"] = "unverified"
        c = ds.count_rows([r], TODAY)
        self.assertEqual((c["served"], c["confirmed"]), (1, 0))

    def test_new_7d_window(self):
        rows = [row("Seen Today", seen="2098-12-18T01:00:00+00:00"),
                row("Seen Edge", seen="2098-12-11T23:00:00+00:00"),
                row("Seen Old", seen="2098-12-10T23:00:00+00:00"),
                row("Seen Never", seen=None),
                row(TECH["name"], summary=TECH["summary"], seen="2098-12-16")]
        c = ds.count_rows(rows, TODAY)
        self.assertEqual((c["served"], c["new_7d"], c["new_7d_tech"]), (5, 3, 1))

    def test_new_row_that_is_not_served_is_not_counted(self):
        c = ds.count_rows([row("Old Closed", status="closed", deadline=None)], TODAY)
        self.assertEqual((c["served"], c["new_7d"]), (0, 0))

    def test_origin_join_by_programme_id(self):
        origins = ds.seed_origins({
            "fellowships": [{"programme_id": "a-1"}],
            "finder_fellowships": [{"programme_id": "b-2", "seed_origin": "award_database"}, {"programme_id": "a-1"}],
            "cc_fellowships": [{"programme_id": "c-3"}],
            "list_fellowships": [{"programme_id": "d-4"}]})
        self.assertEqual(origins, {"a-1": "hub", "b-2": "award_database", "c-3": "cc", "d-4": "list"})
        rows = [row("One", pid="a-1"), row("Two", pid="b-2"), row("Three", pid="c-3"), row("Four", pid="zzz")]
        c = ds.count_rows(rows, TODAY, origins)
        self.assertEqual(c["origin"], {"hub": 1, "award_database": 1, "cc": 1, "unmatched": 1})

    def test_load_seed_origins_skips_bad_files(self):
        d = tempfile.mkdtemp()
        json.dump([{"programme_id": "x-1"}], open(os.path.join(d, "reu_research.json"), "w"))
        open(os.path.join(d, "broken.json"), "w").write("{nope")
        json.dump({"not": "a list"}, open(os.path.join(d, "dict.json"), "w"))
        self.assertEqual(ds.load_seed_origins(d), {"x-1": "reu"})
        self.assertEqual(ds.load_seed_origins(os.path.join(d, "missing")), {})


def reader(shards):
    def read(_dir, name):
        return (shards[name], "") if name in shards else ([], "shard {} not found".format(name))
    return read


class RunTests(unittest.TestCase):
    def test_unread_shard_is_not_zero(self):
        results, unread = ds.run("x", TODAY, {}, reader({"fellowships": [row()]}))
        self.assertEqual(list(results), ["fellowships"])
        self.assertIn("grants", unread)
        snap = ds.compact(results, unread)
        self.assertEqual(snap["cats"], {"fellowships": [1, 0, 1, 1, 0]})
        self.assertIn("grants", snap["unread"])
        self.assertNotIn("grants", snap["cats"])
        md = ds.render_markdown(results, unread)
        self.assertIn("| grants | unread |", md)
        self.assertIn("| fellowships | 1 | 0% | 1 | 1 (0) |", md)

    def test_compact_origin_totals(self):
        r1, _ = ds.run("x", TODAY, {"a": "hub"}, reader({"fellowships": [row(pid="a")], "grants": [row("G", pid="a")]}),
                       categories=("fellowships", "grants"))
        self.assertEqual(ds.compact(r1)["origin"], {"hub": 2})


def entry(ts, cats, unread=()):
    return {"ts": ts, "live": {}, "discovery": {"cats": cats, "origin": {}, "unread": list(unread)}}


class TrendTests(unittest.TestCase):
    def test_no_discovery_history(self):
        self.assertEqual(ds.render_trend([{"ts": "2098-12-18T07:00:00+00:00", "live": {}}]),
                         "no discovery data in the health history yet\n")
        self.assertEqual(ds.render_trend([]), "no discovery data in the health history yet\n")

    def test_today_without_week_ago_says_no_data(self):
        out = ds.render_trend([entry("2098-12-18T07:00:00+00:00", {"fellowships": [10, 5, 4, 3, 1]})])
        self.assertIn("2098-12-11 (no data)", out)
        self.assertIn("| fellowships | 10 (was no data) | 50% (was no data) | 4 (was no data) | 3 (1) (was no data) |", out)

    def test_compares_exactly_seven_days(self):
        hist = [entry("2098-12-11T07:00:00+00:00", {"fellowships": [8, 2, 1, 0, 0]}),
                entry("2098-12-12T07:00:00+00:00", {"fellowships": [9, 3, 2, 1, 0]}),
                entry("2098-12-18T07:00:00+00:00", {"fellowships": [10, 5, 4, 3, 1]})]
        out = ds.render_trend(hist)
        self.assertIn("| fellowships | 10 (was 8) | 50% (was 25%) | 4 (was 1) | 3 (1) (was 0 (0)) |", out)

    def test_last_entry_of_day_wins_and_unread_is_not_zero(self):
        hist = [entry("2098-12-11T07:00:00+00:00", {"grants": [4, 1, 1, 0, 0]}),
                entry("2098-12-18T07:00:00+00:00", {"grants": [1, 0, 0, 0, 0]}),
                entry("2098-12-18T14:00:00+00:00", {}, unread=["grants"])]
        out = ds.render_trend(hist)
        self.assertIn("| grants | unread (was 4) | unread (was 25%) | unread (was 1) | unread (was 0 (0)) |", out)

    def test_cli_flag_needs_no_client(self):
        d = tempfile.mkdtemp()
        hist = os.path.join(d, "h.json")
        json.dump([entry("2098-12-18T07:00:00+00:00", {"fellowships": [10, 5, 4, 3, 1]})], open(hist, "w"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = hr.main(["--discovery-trend", "--history", hist])
        self.assertEqual(code, 0)
        self.assertIn("Programme discovery trend", buf.getvalue())


class HealthReportTests(unittest.TestCase):
    def test_snapshot_key_and_unread_is_not_a_problem(self):
        d, s, b = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        bench(b)
        json.dump([row(TECH["name"], summary=TECH["summary"], seen="2098-12-18")],
                  open(os.path.join(s, "fellowships.json"), "w"))
        hist = os.path.join(d, "h.json")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            hr.main(["--json-out", os.path.join(d, "r.json"), "--summary-out", "", "--history", hist,
                     "--skip-workflows", "--shards-dir", s, "--bench-dir", b], client=CovD1(all_ok()))
        snap = hr.load_history(hist)[-1]["discovery"]
        self.assertEqual(snap["cats"]["fellowships"][:3], [1, 1, 1])
        self.assertIn("grants", snap["unread"])
        self.assertNotIn("grants", snap["cats"])
        report = json.load(open(os.path.join(d, "r.json")))
        self.assertIn("grants", report["discovery"]["unread"])
        self.assertFalse(any("discovery" in p for p in report["problems"]))


if __name__ == "__main__":
    unittest.main()
