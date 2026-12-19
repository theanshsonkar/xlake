"""The daily programme report: new rows per country, lifecycle counts, per-source yield, ledger writes
(pipeline.discovery_stats additions, core.ledger_report, pipeline.daily_report, health_report.collect_ledger)."""
import os
import sqlite3
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import ledger_report as lr  # noqa: E402
from core import write_ledger as wl  # noqa: E402
from pipeline import daily_report as dr  # noqa: E402
from pipeline import discovery_stats as ds  # noqa: E402
from pipeline import health_report as hr  # noqa: E402
from tests.test_discovery_stats import TODAY, row  # noqa: E402


class CountingTest(unittest.TestCase):
    def test_new_rows_by_country_and_by_day(self):
        rows = [row("US One", seen="2098-12-18T08:00:00+00:00", location="Boston, USA"),
                row("US Two", seen="2098-12-17T08:00:00+00:00", location="Austin, USA"),
                row("Old Three", seen="2098-12-01T08:00:00+00:00", location="Boston, USA"),
                row("No Place Four", seen="2098-12-16T08:00:00+00:00")]
        c = ds.count_rows(rows, TODAY)
        self.assertEqual(c["new_1d"], 2)  # today and yesterday
        self.assertEqual(c["new_7d"], 3)
        us = c["new_cc"]["US"]
        self.assertEqual(us, [2, 2])
        self.assertEqual(c["new_cc"][ds.NO_COUNTRY], [0, 1])

    def test_lifecycle_counts(self):
        rows = [row("Open One"), row("Open Two"), row("Upcoming Three", status="upcoming", deadline=None)]
        c = ds.count_rows(rows, TODAY)
        self.assertEqual(sum(c["life"].values()), c["served"])
        self.assertEqual(c["life"]["open"], 2)

    def test_snapshot_carries_the_new_keys_and_old_keys_stay(self):
        c = ds.compact({"fellowships": ds.count_rows([row("Alpha One", location="Boston, USA")], TODAY)})
        self.assertEqual(c["cats"]["fellowships"][0], 1)
        self.assertEqual(c["new_1d"]["fellowships"], 0)
        self.assertEqual(c["life"]["fellowships"]["open"], 1)
        self.assertIn("US", c["new_cc"]["fellowships"])


def hist(origin_series, start=date(2098, 12, 10)):
    out = []
    for i, counts in enumerate(origin_series):
        day = date.fromordinal(start.toordinal() + i)
        out.append({"ts": day.isoformat() + "T07:00:00+00:00", "live": {},
                    "discovery": {"cats": {}, "origin": counts, "unread": []}})
    return out


class SourceGainsTest(unittest.TestCase):
    def verdicts(self, series):
        return {o: (g, v) for o, _, g, v in ds.source_gains(hist(series))}

    def test_three_small_gains_stop_a_source(self):
        v = self.verdicts([{"hub": 100, "cc": 10}, {"hub": 101, "cc": 30}, {"hub": 103, "cc": 60},
                           {"hub": 103, "cc": 100}])
        self.assertEqual(v["hub"], ([1, 2, 0], "stop"))
        self.assertEqual(v["cc"][1], "working")

    def test_a_drop_is_a_small_gain(self):
        self.assertEqual(self.verdicts([{"x": 50}, {"x": 40}, {"x": 40}, {"x": 39}])["x"][1], "stop")

    def test_one_big_day_keeps_it_working(self):
        self.assertEqual(self.verdicts([{"x": 1}, {"x": 2}, {"x": 50}, {"x": 51}])["x"][1], "working")

    def test_fewer_than_three_gains_is_new_and_unmatched_is_not_a_source(self):
        v = self.verdicts([{"x": 1, "unmatched": 9}, {"x": 2, "unmatched": 9}])
        self.assertEqual(v["x"][1], "new")
        self.assertNotIn("unmatched", v)

    def test_a_source_missing_from_older_snapshots_is_new(self):
        v = self.verdicts([{"a": 1}, {"a": 1}, {"a": 1, "b": 3}, {"a": 1, "b": 4}])
        self.assertEqual(v["b"][1], "new")

    def test_no_history(self):
        self.assertEqual(ds.source_gains([]), [])
        self.assertIn("no per-source history", ds.render_sources([]))

    def test_trend_text_includes_the_sources(self):
        h = hist([{"hub": 1}, {"hub": 2}, {"hub": 3}, {"hub": 4}])
        self.assertIn("| hub | 4 |", ds.render_trend(h))


class LedgerReportTest(unittest.TestCase):
    def test_kinds(self):
        k = lr.kind_of
        self.assertEqual(k("turso:jobs-workday:main"), lr.SWEEP)
        self.assertEqual(k("d1:jobs-workday:internships"), lr.SWEEP)
        self.assertEqual(k("turso:fellowships:main"), lr.CATEGORY)
        self.assertEqual(k("d1:community:main"), lr.CATEGORY)
        self.assertEqual(k("turso:ref:fellowships"), lr.REF)
        self.assertEqual(k("ref:community"), lr.REF)
        self.assertEqual(k("pages:xlake-community"), lr.PAGES)
        self.assertEqual(k("turso:ix:jobs:ix_family_country_deadline"), lr.MIGRATION)
        self.assertEqual(k("fts:scholarships"), lr.MIGRATION)
        self.assertEqual(k("stats:jobs"), lr.STATS)
        self.assertEqual(k(wl.SELF_KEY_TURSO), lr.OTHER)

    def test_summary_splits_the_stores_and_sums_kinds(self):
        s = lr.summarize({"turso:jobs-workday:main": 1000, "turso:fellowships:main": 200,
                          "turso:ref:fellowships": 30, "pages:xlake-community": 70, wl.SELF_KEY_TURSO: 4})
        self.assertEqual(s["turso"]["written"], 1230)
        self.assertEqual(s["turso"]["kinds"], {"sweep": 1000, "category": 200, "ref": 30})
        self.assertEqual(s["d1"]["written"], 74)
        self.assertEqual(s["turso"]["cap"], wl.TURSO_DAILY_CAP)

    def test_compact_expand_round_trip_and_render(self):
        s = lr.summarize({"turso:fellowships:main": 15000})
        self.assertEqual(lr.expand(lr.compact(s)), {k: dict(v, kinds={a: b for a, b in v["kinds"].items() if b})
                                                    for k, v in s.items()})
        text = lr.render([("2098-12-18", s)])
        self.assertIn("| 2098-12-18 | turso | 15000 | 300000 | 5% | category 15000 |", text)
        self.assertEqual(lr.expand({}), {"turso": {"written": 0, "cap": 0, "kinds": {}},
                                         "d1": {"written": 0, "cap": 0, "kinds": {}}})


class FakeLedgerClient:
    def __init__(self, rows=None, fail=None):
        self.con = sqlite3.connect(":memory:")
        if rows is not None:
            self.con.execute(wl.SCHEMA)
            self.con.executemany("INSERT INTO write_ledger VALUES (?, ?, ?)", rows)
        self.fail = fail

    def query(self, db, sql, params=None):
        assert db == wl.DB
        if self.fail:
            raise RuntimeError(self.fail)
        cur = self.con.execute(sql, params or [])
        cols = [d[0] for d in cur.description or []]
        return [dict(zip(cols, r)) for r in cur.fetchall()], 0


NOW = datetime(2098, 12, 19, 7, 37, tzinfo=timezone.utc)


class CollectLedgerTest(unittest.TestCase):
    def test_reads_today_and_yesterday(self):
        c = FakeLedgerClient([("2098-12-18", "turso:fellowships:main", 9000),
                              ("2098-12-19", "turso:fellowships:main", 100)])
        days, why = hr.collect_ledger(c, NOW)
        self.assertIsNone(why)
        self.assertEqual([d for d, _ in days], ["2098-12-18", "2098-12-19"])
        self.assertEqual([s["turso"]["written"] for _, s in days], [9000, 100])

    def test_missing_table_is_an_empty_ledger_and_other_errors_are_reported(self):
        days, why = hr.collect_ledger(FakeLedgerClient(), NOW)
        self.assertEqual((len(days), why), (2, None))
        self.assertEqual(days[0][1]["turso"]["written"], 0)
        days, why = hr.collect_ledger(FakeLedgerClient([], fail="boom"), NOW)
        self.assertEqual((days, why), ([], "boom"))


class DailyReportTest(unittest.TestCase):
    def snap(self, day, served, new1, ledger=None, origin=None):
        d = {"cats": {"fellowships": [served, 4, 3, 5, 2]}, "origin": origin or {}, "unread": [],
             "life": {"fellowships": {"open": served - 3, "listed": 2, "recheck_due": 1}},
             "new_1d": {"fellowships": new1}, "new_cc": {"fellowships": {"US": [new1, new1 + 1]}}}
        e = {"ts": day + "T07:37:00+00:00", "live": {}, "discovery": d}
        if ledger:
            e["ledger"] = ledger
        return e

    def test_report_has_all_five_pieces(self):
        led = {"2098-12-19": lr.compact(lr.summarize({"turso:fellowships:main": 12000, "turso:ref:fellowships": 800}))}
        text = dr.render([self.snap("2098-12-18", 10, 1), self.snap("2098-12-19", 15, 4, led, {"hub": 9})])
        self.assertIn("| fellowships | 15 | +5 | 27% | 4 | 5 | 12 | 0 | 2 | 1 |", text)  # change, tech, new, life
        self.assertIn("- fellowships US: 4/5", text)  # new by country
        self.assertIn("| hub | 9 |", text)  # source yield
        self.assertIn("| 2098-12-19 | turso | 12800 | 300000 | 4% |", text)  # ledger
        self.assertIn("All programme categories: 15 served, 4 tech (27%)", text)

    def test_old_snapshots_say_no_data(self):
        old = {"ts": "2098-12-18T07:37:00+00:00", "live": {},
               "discovery": {"cats": {"fellowships": [10, 4, 3, 5, 2]}, "origin": {}, "unread": []}}
        text = dr.render([old])
        self.assertIn("no data", text)
        self.assertIn("no ledger data", text)
        self.assertEqual(dr.render([]), "no discovery data in the health history yet\n")


if __name__ == "__main__":
    unittest.main()
