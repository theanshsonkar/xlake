"""Turso client, store routing and per-backend budgets (offline: a fake Hrana server on SQLite)."""
import io
import json
import os
import sqlite3
import sys
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import backends, write_ledger as wl  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import store, sync_d1, turso  # noqa: E402

T0 = datetime(2026, 11, 12, 8, 0, tzinfo=timezone.utc)
JWT = "eyJhbGciOiJFZERTQSJ9.eyJhIjoicnciLCJpYXQiOjE3NjV9.c2lnbmF0dXJlLXBhcnQtb2YtdGhlLWp3dA"


def typed(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


class FakeHrana:
    """A Hrana v2 pipeline server on in-memory SQLite, one DB per URL host. Usable as
    ``urlopen``; records every request body. ``fail``: a list of exceptions raised first."""

    def __init__(self):
        self.dbs, self.bodies, self.fail, self.headers = {}, [], [], []

    def con(self, db):
        if db not in self.dbs:
            self.dbs[db] = sqlite3.connect(":memory:", isolation_level=None)
        return self.dbs[db]

    def run(self, con, stmt):
        args = [turso.from_value(a) for a in stmt.get("args") or []]
        before = con.total_changes
        cur = con.execute(stmt["sql"], args)
        rows = cur.fetchall()
        cols = [{"name": d[0]} for d in cur.description or []]
        written = con.total_changes - before
        return {"cols": cols, "rows": [[typed(x) for x in r] for r in rows],
                "affected_row_count": written, "rows_read": len(rows), "rows_written": written}

    def __call__(self, req, timeout=None):
        if self.fail:
            raise self.fail.pop(0)
        self.headers.append(dict(req.header_items()))
        body = json.loads(req.data)
        self.bodies.append(body)
        con = self.con(req.full_url.split("//")[1].split(".")[0])
        out = []
        for r in body["requests"]:
            if r["type"] == "close":
                out.append({"type": "ok", "response": {"type": "close"}})
            elif r["type"] == "execute":
                try:
                    out.append({"type": "ok", "response": {"type": "execute", "result": self.run(con, r["stmt"])}})
                except sqlite3.Error as e:
                    out.append({"type": "error", "error": {"message": "SQLite error: %s" % e}})
            else:
                res, errs = [], []
                for step in r["batch"]["steps"]:
                    if not self.holds(step.get("condition"), res, errs):
                        res.append(None)
                        errs.append(None)
                        continue
                    try:
                        res.append(self.run(con, step["stmt"]))
                        errs.append(None)
                    except sqlite3.Error as e:
                        res.append(None)
                        errs.append({"message": "SQLite error: %s" % e})
                out.append({"type": "ok", "response": {"type": "batch", "result": {
                    "step_results": res, "step_errors": errs}}})
        return io.BytesIO(json.dumps({"baton": None, "results": out}).encode())

    def holds(self, cond, res, errs):
        if cond is None:
            return True
        if cond["type"] == "ok":
            return res[cond["step"]] is not None and errs[cond["step"]] is None
        if cond["type"] == "not":
            return not self.holds(cond["cond"], res, errs)
        raise AssertionError(cond)


def http_error(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b"boom"))


class SqliteD1:
    """In-memory D1 stand-in (the ledger DB and anything left on D1)."""

    def __init__(self):
        self.dbs, self.rows_read = {}, 0

    def con(self, db):
        return self.dbs.setdefault(db, sqlite3.connect(":memory:"))

    def query(self, db, sql, params=None):
        c = self.con(db)
        before = c.total_changes
        try:
            if params is not None:
                cur = c.execute(sql, params)
                cols = [d[0] for d in cur.description or []]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            else:
                c.executescript(sql)
                rows = []
        except sqlite3.Error as e:
            raise sync_d1.D1Error(str(e))
        c.commit()
        return rows, c.total_changes - before


def tclient(fake, **kw):
    return turso.TursoClient("tok", url_template="https://{db}.test", urlopen=fake, sleep=lambda s: None, **kw)


class SplitSqlTest(unittest.TestCase):
    def test_quotes_and_comments(self):
        sql = ("INSERT INTO t VALUES ('a;b', 'it''s; fine');\n-- a; comment\n"
               "UPDATE t SET x = \"q;\" WHERE [c;d] = 1; /* x; y */ ;\n  ;DELETE FROM t;")
        self.assertEqual(turso.split_sql(sql), [
            "INSERT INTO t VALUES ('a;b', 'it''s; fine')",
            "-- a; comment\nUPDATE t SET x = \"q;\" WHERE [c;d] = 1",
            "DELETE FROM t"])

    def test_engine_schema_and_chunks(self):
        self.assertEqual(len(turso.split_sql(ex.SCHEMA)), 4)
        self.assertEqual(len(turso.split_sql(ex.REF_SCHEMA)), 2)
        self.assertEqual(turso.split_sql("SELECT 1"), ["SELECT 1"])
        self.assertEqual(turso.split_sql(" ;\n-- only a comment\n"), [])


class TypedValuesTest(unittest.TestCase):
    def test_args(self):
        self.assertEqual([turso.to_arg(v) for v in (None, True, 12, 1.5, "x", b"\x01")], [
            {"type": "null"}, {"type": "integer", "value": "1"}, {"type": "integer", "value": "12"},
            {"type": "float", "value": 1.5}, {"type": "text", "value": "x"}, {"type": "blob", "base64": "AQ=="}])

    def test_values_and_rows(self):
        res = {"cols": [{"name": "a"}, {"name": "b"}, {"name": "c"}, {"name": "d"}],
               "rows": [[{"type": "integer", "value": "9007199254740993"}, {"type": "text", "value": "x"},
                         {"type": "null"}, {"type": "float", "value": 2.5}]]}
        self.assertEqual(turso._rows(res), [{"a": 9007199254740993, "b": "x", "c": None, "d": 2.5}])

    def test_jwt_token_kept_whole(self):
        self.assertEqual(turso.clean_token(" %s \n" % JWT), JWT)
        self.assertEqual(turso.clean_token("Authorization: Bearer %s" % JWT), JWT)
        self.assertEqual(turso.clean_token("short"), "")


class RequestsTest(unittest.TestCase):
    def test_single_statement_is_one_execute(self):
        reqs = turso.requests_for("SELECT * FROM t WHERE a = ? AND b = ?;", ["x", 3])
        self.assertEqual(reqs, [{"type": "execute", "stmt": {"sql": "SELECT * FROM t WHERE a = ? AND b = ?",
                                 "args": [{"type": "text", "value": "x"}, {"type": "integer", "value": "3"}]}},
                                {"type": "close"}])

    def test_chunk_is_one_transactional_batch(self):
        steps = turso.requests_for("INSERT INTO t VALUES (1);\nINSERT INTO t VALUES (2);", None)[0]["batch"]["steps"]
        self.assertEqual([s["stmt"]["sql"] for s in steps],
                         ["BEGIN", "INSERT INTO t VALUES (1)", "INSERT INTO t VALUES (2)", "COMMIT", "ROLLBACK"])
        self.assertNotIn("condition", steps[0])
        self.assertEqual([s["condition"] for s in steps[1:4]],
                         [{"type": "ok", "step": 0}, {"type": "ok", "step": 1}, {"type": "ok", "step": 2}])
        self.assertEqual(steps[4]["condition"], {"type": "not", "cond": {"type": "ok", "step": 3}})

    def test_params_with_many_statements_refused(self):
        with self.assertRaises(turso.TursoError):
            turso.requests_for("SELECT 1; SELECT 2", [1])


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.f = FakeHrana()
        self.c = tclient(self.f)

    def test_rows_written_summed_and_rows_read_counted(self):
        self.c.query("xlake-jobs", "CREATE TABLE t (a INTEGER PRIMARY KEY, b TEXT)")
        rows, w = self.c.query("xlake-jobs", "INSERT INTO t VALUES (1, 'x;y');\nINSERT INTO t VALUES (2, NULL);\n"
                                             "UPDATE t SET b = 'z' WHERE a = 2;")
        self.assertEqual((rows, w), ([], 3))
        rows, w = self.c.query("xlake-jobs", "SELECT a, b FROM t WHERE a >= ? ORDER BY a", [1])
        self.assertEqual(rows, [{"a": 1, "b": "x;y"}, {"a": 2, "b": "z"}])
        self.assertEqual(self.c.rows_read, 2)
        self.assertEqual(self.f.headers[0]["Authorization"], "Bearer tok")

    def test_failed_chunk_rolls_back_and_raises_d1_error(self):
        self.c.query("xlake-jobs", "CREATE TABLE t (a INTEGER PRIMARY KEY)")
        with self.assertRaises(sync_d1.D1Error) as cm:
            self.c.query("xlake-jobs", "INSERT INTO t VALUES (1);\nINSERT INTO nope VALUES (2);")
        self.assertIn("no such table", str(cm.exception))
        self.assertEqual(self.c.query("xlake-jobs", "SELECT COUNT(*) AS n FROM t", [])[0], [{"n": 0}])

    def test_statement_error_maps_like_d1(self):
        self.c.query("xlake-jobs", "CREATE TABLE t (a TEXT)")
        with self.assertRaises(turso.TursoError) as cm:
            self.c.query("xlake-jobs", "ALTER TABLE t ADD COLUMN a TEXT;")
        self.assertIn("duplicate column", str(cm.exception).lower())

    def test_retries_5xx_and_network_then_succeeds(self):
        self.f.fail = [http_error(503), urllib.error.URLError("reset")]
        sleeps = []
        c = turso.TursoClient("tok", url_template="https://{db}.test", urlopen=self.f, sleep=sleeps.append)
        self.assertEqual(c.query("xlake-jobs", "SELECT 1 AS one", [])[0], [{"one": 1}])
        self.assertEqual(sleeps, [2, 4])

    def test_gives_up_after_three_attempts(self):
        self.f.fail = [http_error(500)] * 3
        with self.assertRaises(turso.TursoError) as cm:
            self.c.query("xlake-jobs", "SELECT 1", [])
        self.assertIn("HTTP 500", str(cm.exception))
        self.assertEqual(self.f.bodies, [])

    def test_4xx_is_not_retried(self):
        self.f.fail = [http_error(401), http_error(500)]
        with self.assertRaises(turso.TursoError):
            self.c.query("xlake-jobs", "SELECT 1", [])
        self.assertEqual(len(self.f.fail), 1)

    def test_body_over_limit_refused_before_sending(self):
        with mock.patch.object(turso, "MAX_BODY", 100):
            with self.assertRaises(turso.TursoError):
                self.c.query("xlake-jobs", "SELECT '%s'" % ("x" * 200))
        self.assertEqual(self.f.bodies, [])

    def test_url(self):
        c = turso.TursoClient("tok")
        self.assertEqual(c.url("xlake-open-source"),
                         "https://xlake-open-source-theanshsonkar.aws-ap-south-1.turso.io/v2/pipeline")


class PacingTest(unittest.TestCase):
    """The client leaves TURSO_PACE_MS between one request's end and the next one's start."""

    def setUp(self):
        self.f, self.now, self.sleeps = FakeHrana(), [100.0], []

    def client(self, pace_ms):
        def sleep(s):
            self.sleeps.append(round(s, 3))
            self.now[0] += s
        return turso.TursoClient("tok", url_template="https://{db}.test", urlopen=self.f, sleep=sleep,
                                 pace_ms=pace_ms, clock=lambda: self.now[0])

    def test_first_request_not_delayed_then_each_waits_the_rest_of_the_gap(self):
        c = self.client(500)
        c.query("xlake-jobs", "SELECT 1 AS one", [])
        self.assertEqual(self.sleeps, [])
        self.now[0] += 0.2  # engine work between requests counts toward the gap
        c.query("xlake-jobs", "SELECT 1 AS one", [])
        c.query("xlake-jobs", "SELECT 1 AS one", [])
        self.assertEqual(self.sleeps, [0.3, 0.5])
        self.assertAlmostEqual(c.paced_s, 0.8)
        self.now[0] += 2  # a long pause already covers the gap
        c.query("xlake-jobs", "SELECT 1 AS one", [])
        self.assertEqual(len(self.sleeps), 2)

    def test_write_chunks_are_paced_too(self):
        c = self.client(250)
        c.query("xlake-jobs", "CREATE TABLE t (a INTEGER)")
        c.query("xlake-jobs", "INSERT INTO t VALUES (1);\nINSERT INTO t VALUES (2);")
        self.assertEqual(self.sleeps, [0.25])

    def test_failed_request_still_starts_the_gap_and_backoff_is_not_pace(self):
        c = self.client(500)
        self.f.fail = [http_error(401)]
        with self.assertRaises(turso.TursoError):
            c.query("xlake-jobs", "SELECT 1", [])
        self.f.fail = [http_error(503)]
        c.query("xlake-jobs", "SELECT 1 AS one", [])
        self.assertEqual(self.sleeps, [0.5, 2])  # the pace, then the 5xx backoff
        self.assertAlmostEqual(c.paced_s, 0.5)

    def test_zero_turns_pacing_off(self):
        c = self.client(0)
        for _ in range(3):
            c.query("xlake-jobs", "SELECT 1 AS one", [])
        self.assertEqual((self.sleeps, c.paced_s), ([], 0.0))

    def test_pace_from_env(self):
        p = turso.pace_from_env
        self.assertEqual(p({}), turso.DEFAULT_PACE_MS)
        self.assertEqual(p({"TURSO_PACE_MS": " 200 "}), 200)
        self.assertEqual(p({"TURSO_PACE_MS": "0"}), 0)
        for bad in ("", "-5", "fast", "1.5"):
            self.assertEqual(p({"TURSO_PACE_MS": bad}), turso.DEFAULT_PACE_MS)

    def test_store_passes_the_env_pace_and_logs_it(self):
        env = {"TURSO_TOKEN": JWT, "XLAKE_TURSO_DBS": "jobs", "TURSO_PACE_MS": "300"}
        c = store.client_from_env(env)
        self.assertEqual(c.turso.pace_ms, 300)
        self.assertIn("turso_pace_ms=300", c.describe())
        self.assertEqual(c.paced_s, 0.0)
        self.assertNotIn("pace", store.RoutingClient(d1=SqliteD1()).describe())


class BackendsTest(unittest.TestCase):
    def test_serving_dbs_match_export(self):
        self.assertEqual(backends.SERVING_DBS, tuple(sync_d1.db_title(n) for n in ex.DB_NAMES))
        self.assertIn(wl.DB, backends.PINNED_D1)

    def test_parse(self):
        p = backends.parse_turso_dbs
        self.assertEqual(p(""), frozenset())
        self.assertEqual(p(None), frozenset())
        self.assertEqual(p("none"), frozenset())
        self.assertEqual(p("xlake-scholarships, jobs,open_source"),
                         {"xlake-scholarships", "xlake-jobs", "xlake-open-source"})
        self.assertEqual(p("all"), frozenset(backends.SERVING_DBS) - backends.PINNED_D1)
        for bad in ("xlake-jbos", "community", "all,jobs"):
            with self.assertRaises(backends.ConfigError):
                p(bad)

    def test_scale_budget(self):
        self.assertEqual(backends.scale_budget(3000, backends.D1), 3000)
        self.assertEqual(backends.scale_budget(3000, backends.TURSO, 3), 9000)
        with mock.patch.dict(os.environ, {backends.MULTIPLIER_ENV: "5"}):
            self.assertEqual(backends.scale_budget(1000, backends.TURSO), 5000)
        with mock.patch.dict(os.environ, {backends.MULTIPLIER_ENV: "-1"}):
            self.assertEqual(backends.scale_budget(1000, backends.TURSO), 3000)

    def test_explicit_turso_budget_ignores_the_multiplier(self):
        for m in ("3", "7"):
            with mock.patch.dict(os.environ, {backends.MULTIPLIER_ENV: m}):
                self.assertEqual(backends.scale_budget(3000, backends.TURSO, turso=15000), 15000)
        self.assertEqual(backends.scale_budget(3000, backends.D1, turso=15000), 3000)  # D1 never uses it
        self.assertEqual(backends.scale_budget(0, backends.TURSO, turso=15000), 0)  # 0 still freezes
        self.assertEqual(backends.scale_budget(3000, backends.TURSO, 3, turso=0), 9000)  # none given

    def test_open_pools_uses_the_explicit_turso_budgets(self):
        from pipeline import sync_d1
        st = sync_d1.Stats()
        sync_d1.open_pools(st, "fellowships", ["main@turso", "internships@turso"], 3000, 2000, True, None, 1,
                           turso_max_writes=15000, turso_max_internship_writes=0)
        self.assertEqual(st.budget["main@turso"], 15000)
        self.assertEqual(st.budget["internships@turso"], 2000 * backends.multiplier_from_env())
        self.assertEqual(st.budget["main"], 3000)  # the D1 pool keeps the D1 number


class RoutingTest(unittest.TestCase):
    ENV = {"CLOUDFLARE_API_TOKEN": "c" * 40, "CLOUDFLARE_ACCOUNT_ID": "a"}

    def test_routes_named_dbs_to_turso(self):
        c = store.client_from_env(dict(self.ENV, TURSO_TOKEN=JWT, XLAKE_TURSO_DBS="scholarships,xlake-jobs"))
        self.assertIsInstance(c.turso, turso.TursoClient)
        self.assertEqual(c.turso.token, JWT)
        self.assertEqual({db: c.backend(db) for db in ("xlake-jobs", "xlake-scholarships", "xlake-grants", wl.DB)},
                         {"xlake-jobs": "turso", "xlake-scholarships": "turso", "xlake-grants": "d1", wl.DB: "d1"})
        self.assertEqual(backends.of(c, "xlake-jobs"), "turso")
        self.assertEqual(backends.of(object(), "xlake-jobs"), "d1")

    def test_missing_token_fails_loudly(self):
        with self.assertRaises(backends.ConfigError):
            store.client_from_env(dict(self.ENV, XLAKE_TURSO_DBS="jobs"))
        with self.assertRaises(backends.ConfigError):
            store.RoutingClient(d1=object(), turso_dbs=frozenset({"xlake-jobs"}))

    def test_no_turso_dbs_is_d1_only(self):
        c = store.client_from_env(dict(self.ENV, TURSO_TOKEN=JWT, XLAKE_TURSO_DBS="none"))
        self.assertIsNone(c.turso)
        self.assertEqual(c.backend("xlake-jobs"), "d1")
        self.assertIsNone(store.client_from_env({}))

    def test_query_goes_to_the_chosen_backend(self):
        d1, f = SqliteD1(), FakeHrana()
        c = store.RoutingClient(d1, tclient(f), frozenset({"xlake-jobs"}))
        c.query("xlake-jobs", "CREATE TABLE t (a)")
        c.query("xlake-grants", "CREATE TABLE g (a)")
        self.assertIn("xlake-jobs", f.dbs)
        self.assertNotIn("xlake-jobs", d1.dbs)
        self.assertIn("xlake-grants", d1.dbs)
        only_turso = store.RoutingClient(None, tclient(f), frozenset({"xlake-jobs"}))
        with self.assertRaises(sync_d1.D1Error):
            only_turso.query(wl.DB, "SELECT 1", [])

    def test_sync_main_exits_on_missing_token(self):
        env = dict(self.ENV, XLAKE_TURSO_DBS="jobs")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stdout", new=io.StringIO()) as out:
            self.assertEqual(sync_d1.main(["--shard", "jobs-greenhouse", "--dry-run"]), 1)
        self.assertIn("::error::", out.getvalue())


class LedgerBackendTest(unittest.TestCase):
    DAY = datetime(2026, 12, 13, tzinfo=timezone.utc)

    def setUp(self):
        self.d1 = SqliteD1()
        self.q = lambda sql, params: self.d1.query(wl.DB, sql, params)[0]
        self.d1.query(wl.DB, wl.SCHEMA)

    def day(self):
        return wl.read_day(self.q, "2026-12-13")

    def test_keys(self):
        self.assertEqual(wl.key_for("d1:jobs-workday:main", "turso"), "turso:jobs-workday:main")
        self.assertEqual(wl.key_for("ref:grants", "turso"), "turso:ref:grants")
        self.assertEqual(wl.key_for("ref:grants", "d1"), "ref:grants")
        self.assertEqual(sync_d1.ledger_key("jobs-workday", "internships@turso"), "turso:jobs-workday:internships")
        self.assertEqual(sync_d1.ledger_key("jobs-workday", "main"), "d1:jobs-workday:main")
        self.assertEqual(wl.backend_of("turso:x:main"), "turso")
        self.assertEqual(wl.backend_of(wl.SELF_KEY_TURSO), "d1")

    def test_caps_are_per_backend(self):
        wl.add(self.q, "2026-12-13", "d1:a:main", 90_000)
        wl.add(self.q, "2026-12-13", "turso:b:main", 250_000)
        led = wl.Ledger(self.q, now=self.DAY, account_cap=95_000, turso_cap=300_000)
        d1m = led.meter("d1:c:main", 10_000)
        tm = led.meter("turso:c:main", 90_000)
        self.assertEqual((d1m.spent.total, d1m.budget), (90_000, 5_000))
        self.assertEqual((tm.spent.total, tm.budget), (250_000, 50_000))

    def test_turso_chunk_records_its_ledger_write_on_d1(self):
        led = wl.Ledger(self.q, now=self.DAY)
        m = led.meter("turso:c:main", 1000)
        self.assertEqual(m.written(100), 900)
        self.assertEqual(self.day(), {"turso:c:main": 100, wl.SELF_KEY_TURSO: wl.SELF_COST_TURSO})
        self.assertEqual(m.recorded, 100)
        d = led.meter("d1:c:main", 1000)
        d.written(10)
        self.assertEqual(self.day()["d1:c:main"], 10 + wl.SELF_COST)
        self.assertEqual(led.meter("d1:x:main", 1000).spent.total, 10 + wl.SELF_COST + wl.SELF_COST_TURSO)

    def test_turso_cap_env(self):
        with mock.patch.dict(os.environ, {wl.TURSO_CAP_ENV: "123"}):
            self.assertEqual(wl.turso_cap_from_env(), 123)
        with mock.patch.dict(os.environ, {wl.TURSO_CAP_ENV: ""}):
            self.assertEqual(wl.turso_cap_from_env(), 300_000)


def job(i, intern=False):
    return {"platform": "greenhouse", "token": "acme", "job_id": str(i), "title": "Software Engineer #%d" % i,
            "company_name": "Acme", "url": "https://boards.greenhouse.io/acme/jobs/%d" % i,
            "is_live": True, "last_seen": T0.isoformat(), "location": "Bengaluru",
            "level": "intern" if intern else "entry", "workplace": "hybrid", "is_internship": intern}


class FirstLoadIntoTursoTest(unittest.TestCase):
    """A sync into an empty Turso DB creates the schema and inserts the shard; budgets,
    ledger keys and the summary line follow the backend."""

    def setUp(self):
        self.d1, self.f = SqliteD1(), FakeHrana()
        self.client = store.RoutingClient(self.d1, tclient(self.f), frozenset({"xlake-jobs", "xlake-internships"}))
        self.rows = [job(i) for i in range(6)] + [job(100 + i, intern=True) for i in range(4)]

    def sync(self, dry=False, **kw):
        led = sync_d1.open_ledger(self.client, dry, log=lambda *_: None)
        return sync_d1.sync("jobs-greenhouse", self.client, dry_run=dry, rows=self.rows, now=T0,
                            log=lambda *_: None, ledger=led, max_writes=1000, max_internship_writes=500, **kw)

    def count(self, db):
        return self.f.con(db).execute("SELECT COUNT(*) FROM opportunities").fetchone()[0]

    def test_dry_run_on_empty_db_plans_inserts_and_writes_nothing(self):
        st = self.sync(dry=True)
        self.assertEqual(st.c["inserted"], 10)
        for db in ("xlake-jobs", "xlake-internships"):
            self.assertEqual(self.f.con(db).execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0], 0)
        tables = self.d1.query(wl.DB, "SELECT name FROM sqlite_master WHERE type = 'table'", [])[0]
        self.assertEqual(tables, [])  # a dry run never creates the ledger

    def test_live_first_load(self):
        st = self.sync()
        self.assertEqual((self.count("xlake-jobs"), self.count("xlake-internships")), (6, 4))
        cols = {r[1] for r in self.f.con("xlake-jobs").execute("PRAGMA table_info(opportunities)")}
        self.assertTrue({"src", "h", "family", "city"} <= cols)
        idx = {r[0] for r in self.f.con("xlake-jobs").execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("ix_src_id", idx)
        fts = self.f.con("xlake-jobs").execute("SELECT COUNT(*) FROM opportunities_fts").fetchone()[0]
        self.assertEqual(fts, 6)
        self.assertEqual((st.budget["main@turso"], st.budget["internships@turso"]), (3000, 1500))
        self.assertEqual((st.written("main"), st.written("internships")), (0, 0))
        self.assertGreater(st.written("main@turso"), 0)
        day = wl.read_day(lambda s, p: self.d1.query(wl.DB, s, p)[0], wl.utc_day())
        self.assertEqual(day["turso:jobs-greenhouse:main"], st.written("main@turso"))
        self.assertEqual(day["turso:jobs-greenhouse:internships"], st.written("internships@turso"))
        self.assertNotIn("d1:jobs-greenhouse:main", day)
        line = st.line("jobs-greenhouse")
        for part in ("budget_turso=3000", "budget_internships_turso=1500",
                     "reported_writes_turso=%d" % st.written("main@turso"), "inserted=10"):
            self.assertIn(part, line.split())
        # the second run changes nothing
        st2 = self.sync()
        self.assertEqual((st2.c["inserted"], st2.c["updated"], st2.reported), (0, 0, 0))

    def test_preview_wrapper_keeps_the_backend(self):
        from pipeline import preview
        ro = preview.ReadOnlyD1(self.client)
        self.assertEqual((ro.backend("xlake-jobs"), ro.backend("xlake-grants")), ("turso", "d1"))
        st = sync_d1.sync("jobs-greenhouse", ro, dry_run=True, rows=self.rows, now=T0, log=lambda *_: None)
        self.assertIn("main@turso", st.pools)
        self.assertEqual(st.c["inserted"], 10)

    def test_d1_dbs_untouched(self):
        self.sync()
        self.assertEqual(set(self.d1.dbs), {wl.DB})


if __name__ == "__main__":
    unittest.main()


class StoreErrorIdentityTest(unittest.TestCase):
    """The workflows run sync_d1 as a script, so a second copy of the module exists. The
    error class must be the same object in both copies, or a Turso "duplicate column"
    error escapes ``except D1Error`` and aborts the sync (seen live 2026-12-13)."""

    def test_script_copy_shares_the_error_class(self):
        import importlib.util
        from core import store_errors
        from pipeline import sync_d1, turso
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pipeline", "sync_d1.py")
        spec = importlib.util.spec_from_file_location("sync_d1_as_main", path)
        copy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(copy)
        self.assertIs(copy.D1Error, store_errors.D1Error)
        self.assertIs(sync_d1.D1Error, store_errors.D1Error)
        self.assertTrue(issubclass(turso.TursoError, copy.D1Error))
        with self.assertRaises(copy.D1Error):
            raise turso.TursoError("SQLite error: duplicate column name: family")


class ConfigFileTest(unittest.TestCase):
    def _file(self, text):
        import tempfile
        f = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        f.write(text); f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_file_lists_dbs_and_comments_are_ignored(self):
        p = self._file("# header\nxlake-grants  # moved\n\nscholarships\n")
        self.assertEqual(backends.configured("", p), "xlake-grants,scholarships")
        self.assertEqual(backends.parse_turso_dbs(backends.configured(None, p)),
                         frozenset({"xlake-grants", "xlake-scholarships"}))

    def test_env_overrides_the_file(self):
        p = self._file("xlake-grants\n")
        self.assertEqual(backends.configured("none", p), "none")
        self.assertEqual(backends.configured("jobs", p), "jobs")
        self.assertEqual(backends.configured("  ", p), "xlake-grants")

    def test_missing_file_is_all_d1(self):
        self.assertEqual(backends.configured("", "/nonexistent/turso_dbs.txt"), "")

    def test_committed_file_parses(self):
        backends.parse_turso_dbs(backends.read_config())  # a typo there must fail CI, not a run
