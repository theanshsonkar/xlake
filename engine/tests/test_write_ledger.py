"""The daily D1 write ledger (core.write_ledger) and how the syncs use it."""
import io
import os
import sqlite3
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import write_budget, write_ledger as wl  # noqa: E402
from pipeline import sync_d1, sync_pages_d1 as sp, sync_ref_d1 as sr  # noqa: E402
from tests import test_sync_d1 as t1  # noqa: E402
from tests import test_sync_pages_d1 as tp  # noqa: E402
from tests import test_sync_ref_d1 as tr  # noqa: E402

T0 = t1.T0
DAY = "2026-11-12"
quiet = lambda *_: None  # noqa: E731


class SqliteLedger:
    """A ledger DB on SQLite: query(sql, params) -> rows; ``fail`` makes every call raise."""

    def __init__(self):
        self.con = sqlite3.connect(":memory:")
        self.fail = None
        self.calls = []

    def query(self, sql, params):
        self.calls.append(sql)
        if self.fail:
            raise sync_d1.D1Error(self.fail)
        try:
            cur = self.con.execute(sql, params)
        except sqlite3.OperationalError as e:
            raise sync_d1.D1Error(str(e))
        cols = [d[0] for d in cur.description or []]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def day(self, day=DAY):
        return dict(self.con.execute("SELECT key, written FROM write_ledger WHERE day = ?", [day]).fetchall())

    def writes(self):
        return [c for c in self.calls if c.startswith(("INSERT", "CREATE"))]


def ledger(db, dry=False, cap=wl.ACCOUNT_DAILY_CAP, now=T0):
    return wl.Ledger(db.query, dry=dry, account_cap=cap, now=now, log=quiet)


class EffectiveBudgetTest(unittest.TestCase):
    def test_per_run_budget_binds(self):
        self.assertEqual(wl.effective(1000, 4000, 95000, wl.Spent(500, 20000)), 1000)

    def test_key_daily_cap_binds(self):
        self.assertEqual(wl.effective(1000, 4000, 95000, wl.Spent(3400, 20000)), 600)

    def test_account_cap_binds(self):
        self.assertEqual(wl.effective(1000, 4000, 95000, wl.Spent(0, 94800)), 200)

    def test_floored_at_zero(self):
        self.assertEqual(wl.effective(1000, 1000, 95000, wl.Spent(1200, 1200)), 0)
        self.assertEqual(wl.effective(1000, 4000, 95000, wl.Spent(0, 99000)), 0)

    def test_daily_cap_is_budget_times_runs_per_day(self):
        db = SqliteLedger()
        m = ledger(db).meter("d1:hackathons:main", 1000, runs_per_day=4)
        self.assertEqual((m.daily_cap, m.budget), (4000, 1000))

    def test_utc_day(self):
        ist = timezone(timedelta(hours=5, minutes=30))
        self.assertEqual(wl.utc_day(datetime(2026, 11, 13, 2, 0, tzinfo=ist)), "2026-11-12")

    def test_account_cap_from_env(self):
        with mock.patch.dict(os.environ, {wl.ACCOUNT_CAP_ENV: "50000"}):
            self.assertEqual(wl.account_cap_from_env(), 50000)
        for bad in ("", "x", "-5"):
            with mock.patch.dict(os.environ, {wl.ACCOUNT_CAP_ENV: bad}):
                self.assertEqual(wl.account_cap_from_env(), wl.ACCOUNT_DAILY_CAP)


class LedgerStateTest(unittest.TestCase):
    def test_off_without_a_ledger(self):
        m = wl.unmetered("pages:x", 800)
        self.assertEqual((m.state, m.budget, m.written(50)), (wl.OFF, 800, None))

    def test_ok_reads_the_day_and_upserts(self):
        db = SqliteLedger()
        lg = ledger(db)
        m = lg.meter("k", 1000)  # no table yet: a live run creates it, nothing spent
        self.assertEqual((m.state, m.spent, m.budget), (wl.OK, wl.Spent(0, 0), 1000))
        self.assertEqual(m.written(100), 1000 - 100 - wl.SELF_COST)
        m.written(50)
        self.assertEqual(db.day(), {"k": 150 + 2 * wl.SELF_COST})  # one row per key and day
        self.assertEqual(m.recorded, 150 + 2 * wl.SELF_COST)

    def test_unreadable_ledger_falls_back_to_the_per_run_budget(self):
        db = SqliteLedger()
        db.fail = "HTTP 500 boom"
        logs = []
        lg = wl.Ledger(db.query, now=T0, log=logs.append)
        m = lg.meter("k", 1000)
        self.assertEqual((m.state, m.budget, lg.state), (wl.UNAVAILABLE, 1000, wl.UNAVAILABLE))
        self.assertEqual(m.written(10), None)  # never retried, never raises
        self.assertEqual(len(logs), 1)
        self.assertIn("ledger=unavailable", logs[0])

    def test_ok_to_unavailable_when_a_record_fails(self):
        db = SqliteLedger()
        lg = ledger(db)
        m = lg.meter("k", 1000)
        db.fail = "network error"
        self.assertIsNone(m.written(10))
        self.assertEqual((m.state, lg.state), (wl.UNAVAILABLE, wl.UNAVAILABLE))
        db.fail = None
        self.assertIsNone(m.written(10))  # stays unavailable: no partial records later in the run
        self.assertEqual(lg.meter("k2", 500).state, wl.UNAVAILABLE)

    def test_dry_run_reads_and_never_writes(self):
        db = SqliteLedger()
        self.assertEqual(ledger(db, dry=True).meter("k", 1000).budget, 1000)  # no table: empty day
        self.assertEqual(db.writes(), [])  # not even the table
        db.con.execute(wl.SCHEMA)
        db.con.execute("INSERT INTO write_ledger VALUES (?, 'k', 700)", [DAY])
        db.calls = []
        m = ledger(db, dry=True).meter("k", 1000)
        self.assertEqual(m.budget, 300)
        self.assertIsNone(m.written(100))
        self.assertEqual(db.writes(), [])
        self.assertEqual(db.day(), {"k": 700})


class RunRecordsChunksTest(unittest.TestCase):
    def test_each_sent_chunk_is_recorded_before_the_next(self):
        db = SqliteLedger()
        m = ledger(db).meter("k", 10000)
        seen = []

        def send(sql):
            seen.append(db.day().get("k", 0))
            return 3 * (sql.count("\n") + 1)
        pool = write_budget.Pool(m.budget, meter=m)
        write_budget.run([(1, ["s%d;" % i]) for i in range(400)], pool, send, 200)
        self.assertGreater(len(seen), 3)
        self.assertEqual(seen[0], 0)
        self.assertTrue(all(b > a for a, b in zip(seen, seen[1:])))  # grows chunk by chunk
        chunks = len(seen)
        self.assertEqual(db.day()["k"], pool.written + chunks * wl.SELF_COST)

    def test_another_leg_spending_the_day_stops_the_pool(self):
        db = SqliteLedger()
        m = ledger(db, cap=1000).meter("k", 1000)
        sent = []

        def send(sql):
            sent.append(sql)
            if len(sent) == 1:  # a leg running at the same time spends the rest of the day
                wl.add(db.query, DAY, "other", 900)
            return 3 * (sql.count("\n") + 1)
        pool = write_budget.Pool(m.budget, meter=m)
        done = write_budget.run([(1, ["s%d;" % i]) for i in range(300)], pool, send, 10 ** 6)
        self.assertEqual(len(sent), 1)
        self.assertTrue(pool.stopped)
        self.assertLess(done, 300)

    def test_dry_run_pool_never_calls_the_meter(self):
        db = SqliteLedger()
        m = ledger(db).meter("k", 1000)
        db.calls = []
        write_budget.run([(1, ["s;"])] * 5, write_budget.Pool(m.budget, dry=True, meter=m), None, 10 ** 6)
        self.assertEqual(db.calls, [])


class SyncD1LedgerTest(unittest.TestCase):
    """sync_d1 with a ledger in xlake-community (the same fake client)."""

    def sync(self, c, rows, now=T0, dry=False, cap=wl.ACCOUNT_DAILY_CAP, **kw):
        lg = sync_d1.open_ledger(c, dry, cap, log=quiet)
        lg.day = wl.utc_day(now)
        return sync_d1.sync(t1.JSHARD, c, dry_run=dry, rows=rows, now=now, log=quiet, ledger=lg, **kw)

    def day(self, c, day=DAY):
        return dict(c.q(wl.DB, "SELECT key, written FROM write_ledger WHERE day = ?", [day]))

    @staticmethod
    def opp_chunks(c):
        """Write chunks of the opportunity pools (the serving_stats UPSERT has its own key)."""
        return [ch for ch in c.chunks if "serving_stats" not in ch[1]]

    def test_a_second_run_the_same_day_gets_only_the_remainder(self):
        c = t1.FakeClient(ratio=2.5)
        s1 = self.sync(c, [t1.job(i) for i in range(5)], max_writes=200, max_internship_writes=100)
        key = sync_d1.ledger_key(t1.JSHARD, "main")
        spent = self.day(c)[key]
        self.assertEqual(spent, s1.written("main") + wl.SELF_COST * len(self.opp_chunks(c)))
        later = T0 + timedelta(hours=10)
        s2 = self.sync(c, [t1.job(i) for i in list(range(5)) + list(range(100, 140))], now=later, max_writes=200,
                       max_internship_writes=100)
        self.assertEqual(s2.meters["main"].budget, 200 - spent)
        self.assertLessEqual(s2.written("main"), 200 - spent)
        self.assertGreater(s2.c["inserted"], 0)
        self.assertGreater(s2.c["skipped_budget"], 0)
        self.assertEqual(s2.meters["main"].latest.key, spent + s2.meters["main"].recorded)
        line = s2.line(t1.JSHARD).split()
        self.assertIn("ledger=ok", line)
        self.assertIn("ledger_spent_key=%d" % spent, line)
        self.assertIn("budget_effective=%d" % (200 - spent), line)
        self.assertIn("budget_effective_internships=100", line)

    def test_a_new_utc_day_resets(self):
        c = t1.FakeClient(ratio=2.5)
        self.sync(c, [t1.job(i) for i in range(10)], max_writes=200)
        n1 = len(self.opp_chunks(c))
        day1 = self.day(c)
        s2 = self.sync(c, [t1.job(i) for i in range(100, 110)], now=T0 + timedelta(days=1), max_writes=200)
        self.assertEqual(s2.meters["main"].budget, 200)
        self.assertEqual(self.day(c), day1)  # yesterday untouched
        key = sync_d1.ledger_key(t1.JSHARD, "main")
        self.assertEqual(self.day(c, "2026-11-13")[key], s2.written("main") + wl.SELF_COST * (len(self.opp_chunks(c)) - n1))

    def test_account_cap_limits_every_key(self):
        c = t1.FakeClient(ratio=2.5)
        c.con(wl.DB).execute(wl.SCHEMA)
        c.con(wl.DB).execute("INSERT INTO write_ledger VALUES (?, 'd1:open-source:main', 94950)", [DAY])
        s = self.sync(c, [t1.job(i) for i in range(10)], max_writes=5000, max_internship_writes=5000)
        self.assertEqual((s.meters["main"].budget, s.meters["internships"].budget), (50, 50))
        self.assertLessEqual(s.written("main"), 50)

    def test_dry_run_shows_the_effective_budget_and_writes_no_ledger(self):
        c = t1.FakeClient(ratio=2.5)
        self.sync(c, [t1.job(i) for i in range(10)], max_writes=200)
        before = self.day(c)
        s = self.sync(c, [t1.job(i) for i in range(100, 140)], dry=True, max_writes=200)
        self.assertEqual(self.day(c), before)
        self.assertEqual(s.meters["main"].budget, 200 - before[sync_d1.ledger_key(t1.JSHARD, "main")])
        self.assertLessEqual(s.written("main"), s.meters["main"].budget)

    def test_unreadable_ledger_never_blocks_the_sync(self):
        c = t1.FakeClient(ratio=2.5)
        real = c.query

        def query(title, sql, params=None):
            if title == wl.DB:
                raise sync_d1.D1Error("HTTP 403 not allowed")
            return real(title, sql, params)
        c.query = query
        s = self.sync(c, [t1.job(i) for i in range(5)], max_writes=200)
        self.assertEqual(s.c["inserted"], 5)
        self.assertIn("ledger=unavailable", s.line(t1.JSHARD).split())
        self.assertIn("budget_effective=200", s.line(t1.JSHARD).split())

    def test_without_a_ledger_the_line_says_off(self):
        c = t1.FakeClient(ratio=2.5)
        s = sync_d1.sync(t1.JSHARD, c, rows=[t1.job(1)], now=T0, log=quiet)
        self.assertIn("ledger=off", s.line(t1.JSHARD).split())
        self.assertNotIn(wl.DB, c.dbs)

    def test_cli_flags(self):
        seen = {}

        def fake_sync(shard, client, dry_run, max_writes, stats=None, ledger=None, runs_per_day=1, **kw):
            seen.update(cap=ledger.account_cap, runs=runs_per_day, dry=ledger.dry)
            return stats
        env = {"CLOUDFLARE_API_TOKEN": "x" * 40, wl.ACCOUNT_CAP_ENV: "60000", "XLAKE_TURSO_DBS": "none"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sync_d1, "sync", fake_sync), \
                redirect_stdout(io.StringIO()):
            sync_d1.main(["--shard", "hackathons", "--runs-per-day", "4", "--dry-run"])
            self.assertEqual(seen, {"cap": 60000, "runs": 4, "dry": True})
            sync_d1.main(["--shard", "hackathons", "--account-daily-cap", "70000"])
            self.assertEqual(seen, {"cap": 70000, "runs": 1, "dry": False})


class PagesLedgerTest(unittest.TestCase):
    def test_pages_budget_is_capped_and_recorded(self):
        f = tp.Fake()  # one SQLite for every db name: the ledger shares it
        lg = wl.Ledger(lambda sql, params: f.query(wl.DB, sql, params)[0], now=T0, log=quiet)
        st = sp.sync([tp.row(i) for i in range(5)], [], f, log=quiet, max_writes=1000, ledger=lg)
        spent = dict(f.con.execute("SELECT key, written FROM write_ledger").fetchall())
        self.assertEqual(spent["pages:xlake-community"], st.reported + wl.SELF_COST)  # one chunk
        self.assertIn("ledger=ok", st.line(False).split())
        f.con.execute("UPDATE write_ledger SET written = 977")
        lg2 = wl.Ledger(lambda sql, params: f.query(wl.DB, sql, params)[0], now=T0, log=quiet)
        st2 = sp.sync([tp.row(i) for i in range(10, 20)], [], f, log=quiet, max_writes=1000, ledger=lg2)
        self.assertEqual(st2.budget, 23)
        self.assertGreaterEqual(st2.c["insert"], 1)  # the first chunk projects 9 est x PRIOR_RATIO 2.5
        self.assertLessEqual(st2.reported, 23)
        self.assertGreater(st2.c["deferred"], 0)
        self.assertEqual(st2.c["insert"] + st2.c["deferred"], 10)
        self.assertEqual(len(st2.pending), st2.c["deferred"])
        self.assertIn("budget_effective=23", st2.line(False).split())


class RefLedgerTest(unittest.TestCase):
    def test_ref_budget_is_capped_and_every_chunk_recorded(self):
        d1 = tr.FakeD1()
        d1.con(wl.DB).execute(wl.SCHEMA)
        day = wl.utc_day(tr.T0)
        d1.con(wl.DB).execute("INSERT INTO write_ledger VALUES (?, 'ref:fellowships', ?)", [day, 5000 - 20])
        lg = sync_d1.open_ledger(d1, False, log=quiet)
        lg.day = day
        st = sr_sync(d1, tr.rows(5), ledger=lg)
        # 20 left today: the index rows (one part, the manifest, the legacy row, the summary, the featured row, the
        # directory page and its meta row: 2 each) and two new docs (3 each)
        self.assertEqual((st.meter.budget, st.c["new"], st.c["skipped_budget"]), (20, 2, 3))
        spent = dict(d1.con(wl.DB).execute("SELECT key, written FROM write_ledger WHERE day = ?", [day]).fetchall())
        # one docs chunk + seven index rows, each recorded
        self.assertEqual(spent["ref:fellowships"], 5000 - 20 + st.reported + 8 * wl.SELF_COST)
        self.assertIn("budget_effective=20", st.line("fellowships").split())

    def test_ref_dry_run_never_writes_the_ledger(self):
        d1 = tr.FakeD1()
        lg = sync_d1.open_ledger(d1, True, log=quiet)
        st = sr_sync(d1, tr.rows(3), dry=True, ledger=lg)
        self.assertEqual(st.meter.budget, sr.DEFAULT_MAX_WRITES)
        self.assertFalse(any("write_ledger" in x for x in d1.log if not x.startswith("SELECT")))


def sr_sync(d1, rs, dry=False, **kw):
    return sr.sync("fellowships", d1, dry_run=dry, now=tr.T0, rows=rs, registry={}, save_registry=lambda reg: None,
                   log=quiet, **kw)


if __name__ == "__main__":
    unittest.main()
