import io
import math
import os
import re
import sqlite3
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import export_d1 as ex  # noqa: E402
from pipeline import sync_d1  # noqa: E402
from core import jobmeta, write_budget  # noqa: E402


# These tests are about row ops and their costs on the base indexes; the family index of the
# jobs and internships DBs (export_d1.EXTRA_INDEXES) has its own tests in test_index_migrate.
_NO_EXTRA = mock.patch.dict(ex.EXTRA_INDEXES, clear=True)


def setUpModule():
    _NO_EXTRA.start()


def tearDownModule():
    _NO_EXTRA.stop()

JSHARD = "jobs-greenhouse"
T0 = datetime(2026, 11, 12, 8, 0, tzinfo=timezone.utc)
# What D1 reports: the cost model matches it (ratio 1, the sync's prior).
D1 = sync_d1.MODEL_PRIOR
# The test DB's opportunities indexes after a live sync: primary key, ix_deadline_checked,
# ix_opens_coalesce, ix_src_id. One insert writes the row, 4 index entries and 1 FTS row.
INSERT_W = 6
ONE_INSERT = INSERT_W  # the smallest budget that admits one insert


def _indexes(con):
    """{index name: columns it names} of the opportunities table (expression indexes by name match)."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(opportunities)")]
    out = {}
    for name, sql in con.execute("SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='opportunities'"):
        named = {r[2] for r in con.execute("PRAGMA index_info('%s')" % name) if r[2]}
        if sql:
            named |= {c for c in cols if re.search(r"\b%s\b" % c, sql.split(" ON ", 1)[1])}
        out[name] = named
    return out


def d1_written(con, sql):
    """Rows written as D1 counts them (workerd row-count patch), written out independently of
    core.d1_write_cost: an insert counts the row and one entry per index; an update the row
    and one per index holding a SET column; a delete only the row; any FTS statement 1."""
    ix = _indexes(con).values()
    n = 0
    for s in sql.split("\n"):
        if s.startswith("INSERT INTO opportunities ("):
            n += 1 + len(ix)
        elif s.startswith("UPDATE opportunities SET "):
            set_cols = set(re.findall(r"(?:SET |, )(\w+) = ", s.split(" WHERE id = ")[0]))
            n += 1 + sum(1 for c in ix if c & set_cols)
        elif s.startswith(("DELETE FROM opportunities WHERE", "INSERT INTO opportunities_fts",
                           "DELETE FROM opportunities_fts")):
            n += 1
    return n


def db_of(title):
    """xlake-open-source -> open_source"""
    return title[len("xlake-"):].replace("-", "_")


class FakeClient:
    """In-memory D1. rows_written is SQLite's change count, or with ``ratio`` set,
    ceil(ratio x what D1 counts for the chunk) (``d1_written``). A chunk of statements is
    all-or-nothing, as one D1 query is. A new DB gets its export schema
    (``export_d1.schema_for``)."""

    def __init__(self, ratio=None):
        self.dbs = {}
        self.fail = None
        self.ratio = ratio
        self.chunks = []  # (title, sql) of every write chunk sent

    def con(self, title):
        if title not in self.dbs:
            c = sqlite3.connect(":memory:")
            c.executescript(ex.schema_for(db_of(title)))
            self.dbs[title] = c
        return self.dbs[title]

    def query(self, title, sql, params=None):
        if self.fail:
            raise sync_d1.D1Error(self.fail)
        c = self.con(title)
        before = c.total_changes
        try:
            if params is not None:
                cur = c.execute(sql, params)
                cols = [d[0] for d in cur.description or []]
                return [dict(zip(cols, r)) for r in cur.fetchall()], 0
            c.commit()  # what a test wrote directly is already in the DB
            if sql.startswith("ALTER"):
                c.execute(sql)
            else:
                c.executescript("BEGIN;\n" + sql + "\nCOMMIT;")
        except sqlite3.OperationalError as e:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise sync_d1.D1Error(str(e))
        c.commit()
        if sql.startswith(("CREATE", "ALTER", "DROP")):
            return [], 0
        self.chunks.append((title, sql))
        if self.ratio is not None:
            return [], math.ceil(self.ratio * d1_written(c, sql))
        return [], c.total_changes - before

    def q(self, title, sql, args=()):
        return self.con(title).execute(sql, args).fetchall()


def job(i, last_seen=T0, **kw):
    r = {"platform": "greenhouse", "token": "acme", "job_id": str(i), "title": "Software Engineer #%d" % i,
         "company_name": "Acme", "url": "https://boards.greenhouse.io/acme/jobs/%d" % i,
         "is_live": True, "last_seen": last_seen.isoformat(), "location": "Bengaluru",
         "level": "intern" if kw.pop("intern", False) else "entry", "workplace": "hybrid"}
    r.update(kw)
    return r


def prog(pid="f1", **kw):
    r = {"record_type": "programme", "category": "fellowship", "programme_id": pid,
         "programme_name": "Test Fellowship " + pid, "organizer": "Test Foundation",
         "official_url": "https://test.org/" + pid, "application_url": "https://test.org/apply",
         "is_live": True, "last_checked_at": T0.isoformat()}
    r.update(kw)
    return r


def workday_read(day, **kw):
    """One Workday intern posting as the sweep stores it after a read on ``day``: the list
    API states its age relative to that day ("Posted N Days Ago"), so the raw text moves
    every day while the posting date it stands for does not."""
    posted = datetime(2026, 11, 9, tzinfo=timezone.utc)
    ago = "Posted %d Days Ago" % (day - posted).days
    r = job(7, last_seen=day, platform="workday", token="acme.wd5.myworkdayjobs.com|acme|Careers",
            url="https://acme.wd5.myworkdayjobs.com/Careers/job/Pune/Intern_R1", title="Software Intern",
            location="Pune", intern=True, is_internship=True, posted_on=ago,
            posted_at=jobmeta.to_iso(ago, now=day))
    r.update(kw)
    return r


class WorkdayRereadTest(unittest.TestCase):
    """An unchanged Workday posting re-read days later is a cheap touch; a real change is an update."""

    def setUp(self):
        self.c = FakeClient(ratio=D1)

    def sync(self, row, now):
        return sync_d1.sync("jobs-workday", self.c, rows=[row], now=now, log=lambda *_: None)

    def test_same_posting_read_on_a_later_day_is_a_touch(self):
        self.sync(workday_read(T0), T0)
        later = T0 + timedelta(days=4)
        s = self.sync(workday_read(later), later)
        self.assertEqual((s.c["touched"], s.c["updated"], s.c["inserted"]), (1, 0, 0))
        self.assertEqual(self.c.q("xlake-internships", "SELECT posted_at, last_checked FROM opportunities"),
                         [("2026-11-09", later.isoformat())])

    def test_real_changes_are_updates(self):
        later = T0 + timedelta(days=4)
        for change in ({"title": "Software Engineering Intern"}, {"deadline": "2026-12-31"},
                       {"location": "Bengaluru"}):
            with self.subTest(change=change):
                self.c = FakeClient(ratio=D1)
                self.sync(workday_read(T0), T0)
                s = self.sync(workday_read(later, **change), later)
                self.assertEqual((s.c["updated"], s.c["touched"]), (1, 0))


class UnconfirmedPostingTest(unittest.TestCase):
    """A posting whose board refused reads for 7+ days becomes recheck_due (core.lifecycle's
    confirmation window, reason ``blocked``): a status-only D1 update. The row stays served,
    its FTS rows are not rewritten, last_confirmed does not move (the failed read confirmed
    nothing) and the update SETs no indexed column: 1 row written."""

    def test_status_only_update_without_fts(self):
        from core import lifecycle, retire
        c = FakeClient(ratio=D1)
        row = lifecycle.migrate(workday_read(T0))
        sync_d1.sync("jobs-workday", c, rows=[row], now=T0, log=lambda *_: None)
        later = T0 + timedelta(days=8)
        board = (row["platform"], row["token"])
        retire.apply([row], set(), set(), {board}, {board}, later.isoformat(),
                     failures={board: "HTTP 429"})  # board answers 429
        lifecycle.reconcile([row], later.date(), later.isoformat())
        self.assertEqual((lifecycle.state(row), lifecycle.reason(row)),
                         (lifecycle.RECHECK_DUE, lifecycle.BLOCKED))
        c.chunks = []
        s = sync_d1.sync("jobs-workday", c, rows=[row], now=later, log=lambda *_: None)
        self.assertEqual((s.c["updated"], s.c["touched"], s.c["inserted"]), (1, 0, 0))
        self.assertEqual(c.q("xlake-internships",
                             "SELECT status, last_checked, last_confirmed, recheck_reason FROM opportunities"),
                         [("recheck_due", T0.isoformat(), T0.isoformat(), "blocked")])
        sql = "\n".join(q for _, q in c.chunks)
        self.assertNotIn("opportunities_fts", sql)
        self.assertEqual(d1_written(c.con("xlake-internships"), sql), 1)
        self.assertEqual(s.est, 1)


class LevelLineTest(unittest.TestCase):
    def test_counts_each_level_and_the_rows_stating_none(self):
        recs = [{"level": '["undergrad", "grad"]'}, {"level": "[]"}, {"level": '["grad"]'}, {}]
        self.assertEqual(sync_d1.level_line("grants", recs), "d1 level grants: rows=4 grad=2 none=2 undergrad=1")


class RowHashTest(unittest.TestCase):
    def test_unset_added_columns_keep_the_old_hash(self):
        rec = {c: None for c in ex.COLUMNS}
        rec.update(id="x", title="Fellowship", type="fellowship")
        import hashlib, json
        old_cols = [c for c in ex.COLUMNS if c not in ex.ADDED_COLUMNS]
        old = hashlib.sha1(json.dumps([rec.get(c) for c in old_cols if c != "last_checked"],
                                      ensure_ascii=False, separators=(",", ":"), default=str).encode()).hexdigest()
        self.assertEqual(sync_d1.rec_hash(rec), old)

    def test_set_added_column_changes_the_hash(self):
        rec = {c: None for c in ex.COLUMNS}
        a = sync_d1.rec_hash(rec)
        rec["city"] = "Pune"
        self.assertNotEqual(sync_d1.rec_hash(rec), a)
        rec["city"], rec["family"] = None, "Pune"
        self.assertNotEqual(sync_d1.rec_hash(rec), sync_d1.rec_hash(dict(rec, family=None, city="Pune")))


    def test_audience_columns_are_added_columns_and_hash_only_when_set(self):
        for col in ("audience", "experience_required"):
            self.assertIn(col, ex.ADDED_COLUMNS)
            self.assertIn(col, ex.COLUMNS)
            self.assertIn(col, ex.TABLE_SCHEMA)
        rec = {c: None for c in ex.COLUMNS}
        a = sync_d1.rec_hash(rec)  # jobs and internships: NULL, no rewrite
        self.assertNotEqual(sync_d1.rec_hash(dict(rec, audience="student")), a)
        self.assertNotEqual(sync_d1.rec_hash(dict(rec, audience="experienced", experience_required="5 years")),
                            sync_d1.rec_hash(dict(rec, audience="experienced")))

    def test_audience_is_neither_touched_nor_searched(self):
        self.assertNotIn("audience", sync_d1.TOUCH_COLUMNS)
        self.assertNotIn("audience", ex.FTS_TOPIC_COLUMNS)

    def test_scope_is_an_added_column_and_hashes_only_when_set(self):
        self.assertIn("scope", ex.ADDED_COLUMNS)
        self.assertIn("scope", ex.COLUMNS)
        self.assertIn("scope TEXT", ex.TABLE_SCHEMA)
        self.assertNotIn("scope", sync_d1.TOUCH_COLUMNS)
        self.assertNotIn("scope", ex.FTS_TOPIC_COLUMNS)
        rec = {c: None for c in ex.COLUMNS}
        a = sync_d1.rec_hash(rec)  # every row without an institution scope: NULL, no rewrite
        self.assertNotEqual(sync_d1.rec_hash(dict(rec, scope="institution_students")), a)
        self.assertNotEqual(sync_d1.rec_hash(dict(rec, scope="institution_students")),
                            sync_d1.rec_hash(dict(rec, scope="institution_entrants")))


class ScopeColumnTest(unittest.TestCase):
    """``scope`` (2026-12-20): an institution scope on a programme row, NULL on every other row."""
    PROG = {"record_type": "programme", "category": "scholarship", "programme_id": "s1",
            "programme_name": "Smith Scholarship", "organizer": "Example University",
            "official_url": "https://example.edu/s1", "programme_status": "open", "lifecycle": "open",
            "last_checked_at": "2026-12-20T10:00:00+00:00"}

    def test_institution_scopes_are_exported(self):
        for value in ("institution_students", "institution_entrants"):
            self.assertEqual(ex.scope_of(dict(self.PROG, scope=value)), value)

    def test_open_missing_or_unknown_scope_is_null(self):
        for extra in ({}, {"scope": "open"}, {"scope": "members"}, {"scope": None}):
            self.assertIsNone(ex.scope_of(dict(self.PROG, **extra)))

    def test_only_programme_rows_carry_it(self):
        for rtype in ("hackathon", "contribution"):
            self.assertIsNone(ex.scope_of({"record_type": rtype, "scope": "institution_students"}))
        self.assertIsNone(ex.scope_of({"title": "SWE", "scope": "institution_students"}))  # a job posting

    def test_to_record_carries_scope(self):
        rec = ex.to_record(dict(self.PROG, scope="institution_students"))
        self.assertIsNotNone(rec)
        self.assertEqual(rec["scope"], "institution_students")
        self.assertIsNone(ex.to_record(dict(self.PROG))["scope"])


class SyncD1Test(unittest.TestCase):
    def setUp(self):
        self.c = FakeClient(ratio=D1)

    def run_sync(self, rows, shard=JSHARD, now=T0, **kw):
        return sync_d1.sync(shard, self.c, rows=rows, now=now, log=lambda *_: None, **kw)

    def jobs(self, sql="SELECT COUNT(*) FROM opportunities"):
        return self.c.q("xlake-jobs", sql)

    def intern_count(self):
        return self.c.q("xlake-internships", "SELECT COUNT(*) FROM opportunities")

    def test_job_shard_writes_internships_db_first(self):
        self.assertEqual(sync_d1.JOB_SHARD_WRITE_ORDER, ("internships", "jobs"))

    def test_exhausted_jobs_budget_does_not_block_internships(self):
        rows = [job(1), job(2, is_internship=True), job(3), job(4, is_internship=True)]
        s = self.run_sync(rows, max_writes=0, max_internship_writes=100)
        self.assertEqual(self.intern_count(), [(2,)])
        self.assertEqual(self.jobs(), [(0,)])
        self.assertEqual((s.c["skipped_budget"], s.c["skipped_budget_internships"]), (2, 0))
        self.assertEqual(s.spent, {"main": 0, "internships": 2 * INSERT_W})

    def test_exhausted_internship_budget_does_not_block_jobs(self):
        rows = [job(1), job(2, is_internship=True), job(3), job(4, is_internship=True)]
        s = self.run_sync(rows, max_writes=100, max_internship_writes=ONE_INSERT)
        self.assertEqual(self.intern_count(), [(1,)])
        self.assertEqual(self.jobs(), [(2,)])
        self.assertEqual((s.c["skipped_budget"], s.c["skipped_budget_internships"]), (0, 1))
        self.assertEqual(s.est, 3 * INSERT_W)

    def test_sync_line_shows_both_budgets_and_skips(self):
        rows = [job(1, is_internship=True), job(2, is_internship=True), job(3)]
        s = self.run_sync(rows, max_writes=50, max_internship_writes=ONE_INSERT)
        line = s.line(JSHARD)
        for part in ("skipped_budget=0", "skipped_budget_internships=1", "budget=50",
                     "budget_internships=6", "est_writes=12", "est_writes_internships=6",
                     "reported_writes=12", "reported_writes_internships=6", "write_ratio=1.00",
                     "write_ratio_internships=1.00"):
            self.assertIn(part, line.split())

    def test_a_live_run_that_ran_out_of_budget_warns(self):
        rows = [job(1), job(2, is_internship=True), job(3)]
        warned = self.run_sync(rows, max_writes=0, max_internship_writes=100).left_over(JSHARD)
        self.assertTrue(warned.startswith("::warning::"))
        self.assertIn("2 planned rows not written", warned)
        done = self.run_sync(rows, max_writes=100, max_internship_writes=100)
        self.assertIsNone(done.left_over(JSHARD))

    def test_default_internship_budget_is_conservative(self):
        self.assertEqual(sync_d1.DEFAULT_MAX_INTERNSHIP_WRITES, 2000)
        s = self.run_sync([job(1, is_internship=True)])
        self.assertEqual(s.budget, {"main": sync_d1.DEFAULT_MAX_WRITES,
                                    "internships": sync_d1.DEFAULT_MAX_INTERNSHIP_WRITES})

    def test_internship_budget_from_env(self):
        for env, want in (({}, 2000), ({"D1_MAX_INTERNSHIP_WRITES": ""}, 2000),
                          ({"D1_MAX_INTERNSHIP_WRITES": "abc"}, 2000), ({"D1_MAX_INTERNSHIP_WRITES": "-5"}, 2000),
                          ({"D1_MAX_INTERNSHIP_WRITES": " 20000 "}, 20000), ({"D1_MAX_INTERNSHIP_WRITES": "0"}, 0)):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(sync_d1.internship_budget_from_env(), want, env)

    def test_main_passes_internship_budget(self):
        seen = {}

        def fake_sync(shard, client, dry_run, max_writes, stats=None, force=False, max_internship_writes=None, **kw):
            seen.update(max_writes=max_writes, intern=max_internship_writes)
            stats.budget = {"main": max_writes, "internships": max_internship_writes}
            return stats
        env = {"CLOUDFLARE_API_TOKEN": "x" * 40, "D1_MAX_INTERNSHIP_WRITES": "7000", "XLAKE_TURSO_DBS": "none"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sync_d1, "sync", fake_sync), \
                redirect_stdout(out):
            sync_d1.main(["--shard", JSHARD, "--max-writes", "500"])
            self.assertEqual(seen, {"max_writes": 500, "intern": 7000})
            sync_d1.main(["--shard", JSHARD, "--max-internship-writes", "300"])
            self.assertEqual(seen, {"max_writes": sync_d1.DEFAULT_MAX_WRITES, "intern": 300})
        self.assertIn("budget_internships=300", out.getvalue())

    def test_inserts_fresh_pairs_first_then_newest(self):
        t = lambda h: T0 + timedelta(hours=h)  # noqa: E731
        rows = [
            job(1, is_internship=True, title="Firmware Intern", company_name="CVS", last_seen=t(1)),
            job(2, is_internship=True, title="Firmware  INTERN", company_name="cvs", last_seen=t(5)),
            job(3, is_internship=True, title="Firmware Intern", company_name="CVS", last_seen=t(3)),
            job(4, is_internship=True, title="Data Intern", company_name="Acme", last_seen=t(2)),
            job(5, is_internship=True, title="UX Design Intern", company_name="Acme", last_seen=t(4)),
        ]
        ids = {i: ex.to_standard(r)["id"] for i, r in enumerate(rows, 1)}
        st = sync_d1.Stats()
        plan = sync_d1._plan("internships", JSHARD, [ex.to_standard(r) for r in rows], {}, t(6), st=st)
        got = [item["id"] for kind, item, _ in plan if kind == "insert"]
        # fresh pairs newest first (CVS via its newest row 2, then 5, then 4), then CVS repeats newest first
        self.assertEqual(got, [ids[2], ids[5], ids[4], ids[3], ids[1]])

    def test_pair_already_served_in_d1_is_written_last(self):
        t = lambda h: T0 + timedelta(hours=h)  # noqa: E731
        served = job(9, is_internship=True, title="Firmware Intern", company_name="CVS", last_seen=t(0))
        self.run_sync([served])
        rows = [served,
                job(1, is_internship=True, title="Firmware Intern", company_name="CVS", last_seen=t(5)),
                job(2, is_internship=True, title="Data Intern", company_name="Acme", last_seen=t(1))]
        s = self.run_sync(rows, now=t(6), max_internship_writes=ONE_INSERT)
        self.assertEqual(s.c["skipped_budget_internships"], 1)
        titles = self.c.q("xlake-internships", "SELECT title FROM opportunities ORDER BY title")
        self.assertEqual(titles, [("Data Intern",), ("Firmware Intern",)])  # the older fresh pair won

    def test_order_inserts_keeps_every_row(self):
        recs = [{"id": "a", "org": "X", "title": "T", "last_checked": "2026-12-01"},
                {"id": "b", "org": "X", "title": "T", "last_checked": "2026-12-02"},
                {"id": "c", "org": "Y", "title": "T", "last_checked": ""}]
        self.assertEqual([r["id"] for r in sync_d1.order_inserts(recs, {("y", "t")})], ["b", "a", "c"])

    def test_order_inserts_gives_each_organiser_a_turn_for_programmes(self):
        recs = [{"id": "a%d" % i, "type": "scholarship", "org": "A University", "title": "A award %d" % i,
                 "last_checked": "2026-12-20T06:10:0%d" % (9 - i)} for i in range(3)]
        recs += [{"id": "b%d" % i, "type": "scholarship", "org": "B University", "title": "B award %d" % i,
                  "last_checked": "2026-12-20T06:00:0%d" % (9 - i)} for i in range(2)]
        got = [r["id"] for r in sync_d1.order_inserts(recs, set())]
        self.assertEqual(got, ["a0", "b0", "a1", "b1", "a2"])  # a budget of 2 serves both universities
        jobs = [{"id": "j%d" % i, "type": "job", "org": "Acme", "title": "T%d" % i, "family": "sde_backend",
                 "last_checked": "2026-12-20T06:10:0%d" % (9 - i)} for i in range(2)]
        jobs += [{"id": "k0", "type": "job", "org": "Beta", "title": "U", "family": "sde_backend",
                  "last_checked": "2026-12-20T06:00:00"}]
        self.assertEqual([r["id"] for r in sync_d1.order_inserts(jobs, set())], ["j0", "j1", "k0"])  # jobs unchanged

    def test_order_inserts_tiers_tech_then_early_then_india(self):
        def rec(i, family, level, country, lc="2026-12-01"):
            return {"id": i, "type": "job", "org": "O" + i, "title": "T", "family": family, "level": level,
                    "country": country, "last_checked": lc}
        recs = [rec("rest", "sales", "[]", "US", "2026-12-09"),
                rec("india", "sales", "[]", "IN", "2026-12-08"),
                rec("early", "sales", '["entry","early_career"]', "US", "2026-12-07"),
                rec("tech", "other", "[]", "US", "2026-12-06"),  # other is not a tech family
                rec("tech_any", "sde_backend", '["mid"]', "US", "2026-12-02"),
                rec("tech_in", "ml_ai", "[]", "IN", "2026-12-03"),
                rec("tech_early", "data_science", '["intern"]', "DE", "2026-12-01")]
        got = [r["id"] for r in sync_d1.order_inserts(recs, set())]
        self.assertEqual(got, ["tech_early", "tech_in", "tech_any", "early", "india", "rest", "tech"])

    def test_order_inserts_keeps_freshness_and_diversity_inside_a_tier(self):
        recs = [{"id": "a", "org": "X", "title": "T", "family": "mobile", "last_checked": "2026-12-01"},
                {"id": "b", "org": "X", "title": "T", "family": "mobile", "last_checked": "2026-12-03"},
                {"id": "c", "org": "Y", "title": "T", "family": "mobile", "last_checked": "2026-12-02"},
                {"id": "d", "org": "Z", "title": "T", "family": "other", "last_checked": "2026-12-04"}]
        for r in recs:
            r["type"] = "internship"
        # tier 1: b (newest X), c (fresh Y), a (X repeat); then the unknown-family tier
        self.assertEqual([r["id"] for r in sync_d1.order_inserts(recs, set())], ["b", "c", "a", "d"])
        # a pair placed in an earlier tier is a repeat in a later one
        recs[3].update(org="X")
        self.assertEqual([r["id"] for r in sync_d1.order_inserts(recs, set())], ["b", "c", "a", "d"])

    def test_insert_tier_reads_level_json(self):
        self.assertEqual(sync_d1.insert_tier({"type": "internship", "family": "security",
                                              "level": '["intern","undergrad"]', "country": "IN"}), (0, 0, 0))
        # programmes are untouched: one tier whatever their level or country
        self.assertEqual(sync_d1.insert_tier({"type": "fellowship", "level": '["early_career"]', "country": "IN"}),
                         (1, 1, 1))

    def test_first_sync_inserts_second_is_noop(self):
        rows = [job(1), job(2)]
        s = self.run_sync(rows)
        self.assertEqual(s.c["inserted"], 2)
        self.assertEqual(self.jobs(), [(2,)])
        self.assertEqual(self.jobs("SELECT COUNT(*) FROM opportunities_fts"), [(2,)])
        self.assertEqual(self.jobs("SELECT DISTINCT src FROM opportunities"), [(JSHARD,)])
        self.assertGreater(s.reported, 0)
        s2 = self.run_sync(rows)
        self.assertEqual((s2.est, s2.reported), (0, 0))

    def test_role_facts_are_written(self):
        self.run_sync([job(1, title="Backend Engineer (SDE-1)", location="Bangalore, Karnataka")])
        self.assertEqual(self.jobs("SELECT family, city, workplace FROM opportunities"),
                         [("sde_backend", "Bengaluru", "hybrid")])
        self.assertEqual(self.jobs("SELECT level FROM opportunities"), [('["entry","early_career"]',)])

    def test_add_columns_on_an_older_table(self):
        old = ex.SCHEMA.replace("last_checked TEXT,\n  family TEXT, city TEXT", "last_checked TEXT")
        self.assertNotIn("family", old)
        c = self.c.dbs["xlake-jobs"] = sqlite3.connect(":memory:")
        c.executescript(old)
        sync_d1.add_columns(self.c, "xlake-jobs")
        sync_d1.add_columns(self.c, "xlake-jobs")  # again: already there is fine
        cols = [r[1] for r in c.execute("PRAGMA table_info(opportunities)")]
        self.assertEqual(cols[-2:], ["family", "city"])

    def test_changed_title_updates_fts(self):
        self.run_sync([job(1)])
        self.run_sync([job(1, title="Platform Engineer")])
        self.assertEqual(self.jobs("SELECT title FROM opportunities"), [("Platform Engineer",)])
        self.assertEqual(self.jobs("SELECT COUNT(*) FROM opportunities_fts WHERE opportunities_fts MATCH 'Platform'"), [(1,)])
        self.assertEqual(self.jobs("SELECT COUNT(*) FROM opportunities_fts"), [(1,)])

    def test_non_fts_change_skips_fts(self):
        self.run_sync([job(1)])
        s = self.run_sync([job(1, workplace="remote")])
        self.assertEqual(s.c["updated"], 1)
        self.assertEqual(self.jobs("SELECT workplace FROM opportunities"), [("remote",)])
        self.assertEqual(s.est, 1)  # workplace is not indexed: the row only

    def test_last_checked_touch_threshold(self):
        self.run_sync([job(1)])
        s = self.run_sync([job(1, last_seen=T0 + timedelta(hours=13))])
        self.assertEqual(s.est, 0)  # jobs: moved < 72h -> no write
        s = self.run_sync([job(1, last_seen=T0 + timedelta(hours=73))])
        self.assertEqual((s.c["touched"], s.c["updated"]), (1, 0))  # moved > 72h: 1 cheap write
        self.assertEqual(self.jobs("SELECT last_checked FROM opportunities")[0][0], (T0 + timedelta(hours=73)).isoformat())

    def test_removed_owned_row_deleted_foreign_kept(self):
        self.run_sync([job(1), job(2)])
        self.c.con("xlake-jobs").execute("UPDATE opportunities SET src='jobs-lever' WHERE id=(SELECT id FROM opportunities LIMIT 1)")
        foreign = self.jobs("SELECT id FROM opportunities WHERE src='jobs-lever'")[0][0]
        s = self.run_sync([job(3)])
        self.assertEqual(s.c["deleted"], 1)
        ids = {r[0] for r in self.jobs("SELECT id FROM opportunities")}
        self.assertIn(foreign, ids)
        self.assertEqual(len(ids), 2)
        self.assertEqual(self.jobs("SELECT COUNT(*) FROM opportunities_fts"), [(2,)])

    def _bulk(self, db, rows, shard):
        self.c.con(db)
        self.run_sync(rows, shard=shard)
        c = self.c.con(db)
        c.execute("UPDATE opportunities SET src=NULL, h=NULL")
        c.commit()

    def test_null_src_single_source_claim_and_delete(self):
        self._bulk("xlake-fellowships", [prog("a"), prog("b")], "fellowships")
        s = self.run_sync([prog("a")], shard="fellowships")
        self.assertEqual((s.c["claimed"], s.c["deleted"]), (1, 1))
        self.assertEqual(self.c.q("xlake-fellowships", "SELECT src FROM opportunities"), [("fellowships",)])

    def test_null_src_multi_source_deletes_only_old(self):
        self._bulk("xlake-jobs", [job(1), job(2), job(3)], JSHARD)
        c = self.c.con("xlake-jobs")
        ids = [r[0] for r in c.execute("SELECT id FROM opportunities ORDER BY id")]
        c.execute("UPDATE opportunities SET last_checked=? WHERE id=?", ((T0 - timedelta(days=10)).isoformat(), ids[0]))
        c.execute("UPDATE opportunities SET last_checked=? WHERE id=?", ((T0 - timedelta(days=2)).isoformat(), ids[1]))
        c.commit()
        rows = [job(i) for i in (1, 2, 3)]
        cur = {r["id"] for r in ex.route(rows)["jobs"]}
        self.assertEqual(cur, set(ids))
        # only job 3 is still served by this shard; 1 (old) deleted, 2 (recent) kept
        s = self.run_sync([job(3)])
        self.assertEqual(s.c["deleted"], 1)
        left = {r[0] for r in c.execute("SELECT id FROM opportunities")}
        self.assertEqual(left, {ids[1], ids[2]})

    def test_foreign_id_skipped(self):
        self.run_sync([job(1)])
        s = self.run_sync([job(1)], shard="jobs-lever")
        self.assertEqual((s.c["foreign"], s.c["inserted"]), (1, 0))
        self.assertEqual(self.jobs("SELECT src FROM opportunities"), [(JSHARD,)])
        self.assertEqual(self.jobs("SELECT COUNT(*) FROM opportunities_fts"), [(1,)])

    def test_owned_rows_are_read_through_the_src_index(self):
        self.run_sync([job(1)])  # a live sync creates ix_src_id after the src column
        plan = " ".join(str(r) for r in self.jobs(
            "EXPLAIN QUERY PLAN SELECT id FROM opportunities WHERE src = 'x' AND id > '' ORDER BY id LIMIT 5"))
        self.assertIn("ix_src_id", plan)
        plan = " ".join(str(r) for r in self.jobs(
            "EXPLAIN QUERY PLAN SELECT id FROM opportunities WHERE src IS NULL AND id > '' ORDER BY id LIMIT 5"))
        self.assertIn("ix_src_id", plan)

    def test_foreign_check_reads_only_candidate_ids(self):
        self.run_sync([job(1), job(2)], shard="jobs-lever")
        seen = []
        real = self.c.query

        def spy(title, sql, params=None):
            seen.append(sql)
            return real(title, sql, params)
        self.c.query = spy
        s = self.run_sync([job(1), job(3)])
        self.assertEqual((s.c["foreign"], s.c["inserted"]), (1, 1))
        selects = [q for q in seen if q.startswith("SELECT")]
        self.assertTrue(selects)
        self.assertFalse(any(q.startswith("SELECT id FROM opportunities WHERE id > ?") for q in selects))  # no id scan
        self.assertTrue(any("id IN (" in q for q in selects))

    def test_huge_candidate_set_falls_back_to_one_id_scan(self):
        self.run_sync([job(1)], shard="jobs-lever")
        old = sync_d1.FOREIGN_LOOKUP_MAX
        sync_d1.FOREIGN_LOOKUP_MAX = 1
        try:
            s = self.run_sync([job(1), job(2), job(3)])
        finally:
            sync_d1.FOREIGN_LOOKUP_MAX = old
        self.assertEqual((s.c["foreign"], s.c["inserted"]), (1, 2))

    def test_rows_read_is_counted_from_d1_meta(self):
        c = sync_d1.Client("t", "a")
        c._ids["db"] = "uuid"
        c._call = lambda method, url, body=None: {"result": [{"results": [{"id": 1}], "meta": {"rows_read": 7}}]}
        c.query("db", "SELECT 1")
        c.query("db", "SELECT 1")
        self.assertEqual(c.rows_read, 14)

    def test_budget_stops_and_resumes(self):
        rows = [job(i) for i in range(5)]
        s = self.run_sync(rows, max_writes=2 * INSERT_W + 1)  # real writes: 2 inserts x 6 = 12
        self.assertEqual(s.c["inserted"], 2)
        self.assertEqual(s.c["skipped_budget"], 3)
        s = self.run_sync(rows, max_writes=2 * INSERT_W + 1)
        self.assertEqual(s.c["inserted"], 2)
        s = self.run_sync(rows, max_writes=100)
        self.assertEqual(self.jobs(), [(5,)])

    def test_missing_token_skips(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(out):
            self.assertEqual(sync_d1.main(["--shard", JSHARD]), 0)
        self.assertIn("skipped: no CLOUDFLARE_API_TOKEN", out.getvalue())

    def test_api_error_never_fails_a_live_leg(self):
        out = io.StringIO()
        self.c.fail = "daily limit"
        env = {"CLOUDFLARE_API_TOKEN": "t" * 40, "CLOUDFLARE_ACCOUNT_ID": "a", "XLAKE_TURSO_DBS": "none"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(sync_d1, "Client", lambda *a: self.c), \
                mock.patch.object(sync_d1.shards, "load_shard", lambda n: [job(1)]), \
                redirect_stdout(out):
            self.assertEqual(sync_d1.main(["--shard", JSHARD]), 0)
            self.assertEqual(sync_d1.main(["--shard", JSHARD, "--dry-run"]), 1)  # a dry run must show it
        self.assertIn("daily limit", out.getvalue())

    def test_dry_run_writes_nothing(self):
        s = self.run_sync([job(1)], dry_run=True)
        self.assertEqual(s.c["inserted"], 1)
        self.assertEqual(self.jobs(), [(0,)])



class ReadCountingClient(FakeClient):
    """FakeClient that bills reads like D1: every returned SELECT row counts 1 and every
    write chunk counts 1 (a stand-in for the meta.rows_read D1 reports). Records SELECTs."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.rows_read = 0
        self.selects = []

    def query(self, title, sql, params=None):
        rows, w = super().query(title, sql, params)
        if params is not None:
            self.selects.append(sql)
            self.rows_read += len(rows)
        elif not sql.startswith(("CREATE", "ALTER", "DROP")):
            self.rows_read += 1
        return rows, w


class FtsDeleteByRowidTest(unittest.TestCase):
    """opportunities_fts.id is UNINDEXED: filtering FTS by id scans the whole table, so FTS
    rows are deleted by the rowids read once per DB (core.fts_rowids)."""

    def setUp(self):
        self.c = ReadCountingClient()

    def run_sync(self, rows, **kw):
        return sync_d1.sync(JSHARD, self.c, rows=rows, now=T0, log=lambda *_: None, **kw)

    def fts(self, sql):
        return self.c.q("xlake-jobs", sql)

    def map_reads(self):
        return [s for s in self.c.selects if "_fts" in s]

    def test_delete_and_fts_update_use_every_rowid_of_the_id(self):
        self.run_sync([job(1), job(2)])
        ids = dict(self.fts("SELECT title, id FROM opportunities"))
        gone, changed = ids["Software Engineer #2"], ids["Software Engineer #1"]
        con = self.c.con("xlake-jobs")
        for i in (gone, changed):  # a duplicate FTS row, as past bugs left
            con.execute("INSERT INTO opportunities_fts (id, title) VALUES (?, 'dup')", [i])
        con.commit()
        rowids = {i: sorted(r for (r,) in self.fts("SELECT rowid FROM opportunities_fts WHERE id = '%s'" % i))
                  for i in (gone, changed)}
        self.c.chunks = []
        s = self.run_sync([job(1, title="Platform Engineer")])
        self.assertEqual((s.c["deleted"], s.c["updated"]), (1, 1))
        sql = "\n".join(chunk for _, chunk in self.c.chunks)
        self.assertNotRegex(sql, r"_fts WHERE id")
        for i in (gone, changed):
            for r in rowids[i]:
                self.assertIn("DELETE FROM opportunities_fts WHERE rowid = %d AND id = '%s';" % (r, i), sql)
        self.assertEqual(self.fts("SELECT id, title FROM opportunities_fts"), [(changed, "Platform Engineer")])
        self.assertEqual(len(self.map_reads()), 1)  # one keyset pass for the jobs DB

    def test_no_fts_delete_op_no_map_read(self):
        self.run_sync([job(1), job(2)])  # inserts only
        self.run_sync([job(1, workplace="remote"), job(2, last_seen=T0 + timedelta(hours=73))])  # update w/o FTS, touch
        self.assertEqual(self.map_reads(), [])

    def test_id_without_fts_row_gets_no_fts_delete_but_new_fts_row(self):
        self.run_sync([job(1)])
        self.c.con("xlake-jobs").execute("DELETE FROM opportunities_fts")
        self.c.chunks = []
        self.run_sync([job(1, title="Platform Engineer")])
        sql = "\n".join(chunk for _, chunk in self.c.chunks)
        self.assertNotIn("DELETE FROM opportunities_fts", sql)
        self.assertEqual(self.fts("SELECT title FROM opportunities_fts"), [("Platform Engineer",)])

    def test_dry_run_does_not_read_the_map_and_projects_one_fts_row_per_id(self):
        self.c = ReadCountingClient(ratio=D1)  # reports writes as D1 counts them
        self.run_sync([job(1), job(2), job(3)])
        self.c.chunks = []
        rows = [job(1, title="Platform Engineer"), job(2)]  # an FTS update and a removal
        dry = self.run_sync(rows, dry_run=True)
        self.assertEqual(self.c.chunks, [])
        self.assertEqual(self.map_reads(), [])
        self.assertEqual((dry.rows_read_fts_map, dry.rows_read_writes), (0, 0))
        live = self.run_sync(rows)
        self.assertEqual(len(self.map_reads()), 1)  # the live run reads it to delete by rowid
        self.assertEqual(dry.plan, live.plan)
        self.assertEqual((dry.c["updated"], dry.c["deleted"]), (live.c["updated"], live.c["deleted"]))
        self.assertEqual(dry.written("main"), live.written("main"))  # projection = what was reported

    def test_live_run_with_no_budget_left_does_not_read_the_map(self):
        self.run_sync([job(1), job(2)])
        s = self.run_sync([job(1, title="Platform Engineer")], max_writes=0)
        self.assertEqual(self.map_reads(), [])
        self.assertEqual((s.c["updated"], s.c["deleted"], s.rows_read_fts_map), (0, 0, 0))
        jobs = [pl for pl in s.plan if pl["db"] == "jobs"][0]
        self.assertEqual((jobs["update"], jobs["delete"]), (1, 1))  # still planned and reported

    def test_fts_rows_from_the_map_or_one_without_it(self):
        self.assertEqual(sync_d1.fts_rows("a", {"a": [4, 4, 9]}), 2)
        self.assertEqual(sync_d1.fts_rows("b", {"a": [4]}), 0)
        self.assertEqual(sync_d1.fts_rows("a", None), sync_d1.FTS_ROWS_UNREAD)

    def test_fts_map_needed(self):
        upd = [("update", {}, {"fts": True})]
        self.assertTrue(sync_d1.fts_map_needed(upd, False, 10))
        self.assertFalse(sync_d1.fts_map_needed(upd, True, 10))  # dry run
        self.assertFalse(sync_d1.fts_map_needed(upd, False, 0))  # nothing can be sent
        self.assertFalse(sync_d1.fts_map_needed([("update", {}, {"fts": False}), ("touch", {}, {})], False, 10))
        self.assertTrue(sync_d1.fts_map_needed([("delete", {}, {})], False, 1))

    def test_log_line_splits_read_costs(self):
        self.run_sync([job(1), job(2)])
        self.c.rows_read = 0
        s = self.run_sync([job(1, title="Platform Engineer")])
        # read phase: 2 owned rows + the table check (1 row), the live schema (2 rows) and
        # index list (4 rows) of both DBs; map: 2 FTS rows; writes: the one chunk sent
        self.assertEqual((s.rows_read, s.rows_read_fts_map, s.rows_read_writes), (16, 2, 1))
        self.assertIn("rows_read=16 rows_read_fts_map=2 rows_read_writes=1", s.line(JSHARD))


class PagedReadTest(unittest.TestCase):
    """Planning reads come in short pages; the plan does not depend on the page size."""

    def db(self, n=5):
        c = ReadCountingClient()
        sync_d1.sync(JSHARD, c, rows=[job(i) for i in range(n)], now=T0, log=lambda *_: None)
        c.selects = []
        return c

    def plan(self, c, rows):
        return sync_d1.sync(JSHARD, c, dry_run=True, rows=rows, now=T0, log=lambda *_: None).plan

    def test_short_pages_read_every_owned_row_and_plan_the_same(self):
        rows = [job(i, title="Changed %d" % i) if i % 2 else job(i) for i in range(1, 5)]  # job 0 gone
        full = self.plan(self.db(), rows)
        c = self.db()
        with mock.patch.object(sync_d1, "PAGE", 2):
            paged = self.plan(c, rows)
        self.assertEqual(paged, full)
        self.assertEqual(paged[-1]["existing"], 5)
        owned = [s for s in c.selects if "WHERE src = ? AND id > ?" in s]
        self.assertEqual(len(owned), 3 + 1)  # jobs: 2 + 2 + 1 rows; internships: one empty page
        self.assertTrue(all(s.endswith("LIMIT 2") for s in owned))

    def test_id_scan_pages_by_id_page(self):
        c = self.db(n=5)
        with mock.patch.object(sync_d1, "ID_PAGE", 2):
            ids = sync_d1._read_all_ids(c, "xlake-jobs")
        self.assertEqual(len(ids), 5)
        self.assertEqual(len([s for s in c.selects if s.startswith("SELECT id FROM")]), 3)


class RealWriteBudgetTest(unittest.TestCase):
    """Budgets hold in rows written as D1 reports them (core.write_budget)."""

    def sync(self, rows, ratio, **kw):
        self.c = FakeClient(ratio=ratio)
        return sync_d1.sync(JSHARD, self.c, rows=rows, now=T0, log=lambda *_: None, **kw)

    def test_stops_at_the_real_budget_when_d1_reports_more_than_the_estimate(self):
        s = self.sync([job(i) for i in range(200)], 3.0, max_writes=1000)
        self.assertLessEqual(s.reported, 1000)
        self.assertGreater(s.reported, 1000 - 3 * INSERT_W)  # stops within one op
        self.assertEqual(s.c["inserted"], self.c.q("xlake-jobs", "SELECT COUNT(*) FROM opportunities")[0][0])
        self.assertLess(s.c["inserted"], 1000 // INSERT_W)  # the model alone would allow 166
        self.assertEqual(s.c["inserted"] + s.c["skipped_budget"], 200)
        self.assertIn("write_ratio=3.00", s.line(JSHARD).split())

    def test_pools_are_independent(self):
        rows = [job(i, is_internship=True) for i in range(50)] + [job(100 + i) for i in range(20)]
        s = self.sync(rows, 3.0, max_writes=10000, max_internship_writes=100)
        self.assertLessEqual(s.written("internships"), 100)
        self.assertEqual((s.c["skipped_budget"], s.c["inserted"] - (50 - s.c["skipped_budget_internships"])),
                         (0, 20))
        self.assertGreater(s.c["skipped_budget_internships"], 40)
        self.assertEqual(s.reported, s.written("main") + s.written("internships"))
        self.assertIn("reported_writes_internships=%d" % s.written("internships"), s.line(JSHARD).split())

    def test_overshoot_stays_under_two_percent(self):
        for ratio in (1.2, 3.0, 4.5):  # prior 1: D1 above it, a little and far
            s = self.sync([job(i) for i in range(3000)], ratio, max_writes=20000)
            self.assertGreater(s.c["skipped_budget"], 0, ratio)
            self.assertLessEqual(s.reported, 20000 * 1.02, ratio)
            self.assertGreater(s.reported, 20000 * 0.97, ratio)

    def test_chunks_shrink_near_the_limit(self):
        sent = []
        pool = write_budget.Pool(10000)
        ops = [(1, ["s%d;" % i]) for i in range(20000)]
        write_budget.run(ops, pool, lambda sql: sent.append(sql.count("\n") + 1) or 3 * (sql.count("\n") + 1),
                         10 ** 9)
        self.assertTrue(pool.stopped)
        self.assertLessEqual(pool.written, 10000 * 1.02)
        self.assertLessEqual(sent[-1] * 3, 10000 * 0.02)  # the last chunk is small
        self.assertGreater(sent[0], sent[-1])

    def test_dry_run_projects_what_a_live_run_writes(self):
        rows = [job(i) for i in range(100)]
        dry = self.sync(rows, None, dry_run=True, max_writes=800)
        self.assertEqual(self.c.chunks, [])
        self.assertEqual(dry.reported, 0)
        self.assertLessEqual(dry.written("main"), 800)
        line = dry.line(JSHARD).split()
        self.assertIn("projected_writes=%d" % dry.written("main"), line)
        self.assertIn("write_ratio=%.2f" % sync_d1.MODEL_PRIOR, line)
        live = self.sync(rows, D1, max_writes=800)
        self.assertEqual(live.c["inserted"], dry.c["inserted"])
        self.assertEqual(live.c["skipped_budget"], dry.c["skipped_budget"])
        self.assertNotIn("projected_writes=0", live.line(JSHARD))

    def test_an_ops_statements_are_never_split(self):
        sent = []
        ops = [(9, ["INSERT a%d;" % i, "FTS a%d;" % i]) for i in range(40)]

        def send(sql):
            sent.append(sql.split("\n"))
            return 9 * len(sent[-1])  # ratio 4.5
        done = write_budget.run(ops, write_budget.Pool(500), send, 60)
        flat = [x for chunk in sent for x in chunk]
        self.assertEqual(len(flat), 2 * done)
        for chunk in sent:
            self.assertEqual(len(chunk) % 2, 0)
            self.assertEqual([x.split()[1] for x in chunk[0::2]], [x.split()[1] for x in chunk[1::2]])
        # via sync: every insert travels with its own FTS row
        self.sync([job(i) for i in range(60)], 3.0, max_writes=700)
        for _, sql in self.c.chunks:
            lines = sql.split("\n")
            self.assertEqual(sum(x.startswith("INSERT INTO opportunities (") for x in lines),
                             sum(x.startswith("INSERT INTO opportunities_fts") for x in lines))
        self.assertEqual(self.c.q("xlake-jobs", "SELECT COUNT(*) FROM opportunities"),
                         self.c.q("xlake-jobs", "SELECT COUNT(*) FROM opportunities_fts"))

    def test_order_is_kept_and_the_rest_counted_as_skipped(self):
        old = [job(i, last_seen=T0 - timedelta(days=5)) for i in range(10)]
        self.sync(old, None)
        c = self.c
        # 4 removals (rows gone from the shard), 6 touches (last_checked moved >72h), 30 inserts
        rows = [job(i) for i in range(4, 10)] + [job(100 + i) for i in range(30)]
        c.ratio = 2.0
        st = sync_d1.Stats()
        s = sync_d1.sync(JSHARD, c, rows=rows, now=T0, log=lambda *_: None, max_writes=150, stats=st)
        # D1 at twice the model: a delete 2 x 2 (row + FTS row), a touch 2 x 2 (row + ix_deadline_checked)
        self.assertEqual((s.c["deleted"], s.c["touched"]), (4, 6))  # 4 x 4 + 6 x 4 = 40 real
        self.assertEqual(s.c["inserted"], 9)  # 40 + 9 x 12 = 148; a 10th would cross 150
        self.assertEqual(s.c["skipped_budget"], 21)
        self.assertLessEqual(s.reported, 150)

    def test_a_probing_pool_sends_a_small_first_chunk(self):
        for probe, first in ((None, 5000), (write_budget.PROBE_SHARE, 100)):
            sent = []
            pool = write_budget.Pool(10000, prior=1.0, probe=probe)
            write_budget.run([(1, ["s%d;" % i]) for i in range(20000)], pool,
                             lambda sql: sent.append(sql.count("\n") + 1) or 3 * (sql.count("\n") + 1), 10 ** 9)
            self.assertEqual(sent[0], first)  # D1 at 3x the prior: the probe learns it on 100 ops
            self.assertLessEqual(pool.written, 10000 * (1.02 if probe else 1.6))

    def test_ops_after_a_stop_are_skipped_even_if_cheaper(self):
        ops = [(9, ["d;"]), (9, ["d;"]), (1, ["t;"])]
        pool = write_budget.Pool(30)
        self.assertEqual(write_budget.run(ops, pool, lambda sql: 18 * (sql.count("\n") + 1), 10 ** 6), 1)
        self.assertTrue(pool.stopped)

    def test_zero_budget_sends_nothing(self):
        s = self.sync([job(1), job(2, is_internship=True)], 2.0, max_writes=0, max_internship_writes=0)
        self.assertEqual(self.c.chunks, [])
        self.assertEqual((s.c["skipped_budget"], s.c["skipped_budget_internships"]), (1, 1))

    def test_ratio_never_projects_below_the_estimate(self):
        pool = write_budget.Pool(1000)
        self.assertEqual(pool.ratio(), write_budget.PRIOR_RATIO)  # nothing seen yet
        write_budget.run([(10, ["t;"])], pool, lambda sql: 3, 10 ** 6)
        self.assertAlmostEqual(pool.observed(), 0.3)
        self.assertEqual(pool.ratio(), write_budget.MIN_RATIO)
        self.assertEqual(pool.project(10), 10)


class MinimalUpdateTest(unittest.TestCase):
    """An update SETs an indexed column only when it changed (D1 charges every index holding a
    SET column, changed or not); unindexed columns are always SET (they cost nothing extra)."""

    def setUp(self):
        self.c = SpyClient(ratio=D1)

    def run_sync(self, rows, now=T0, **kw):
        return sync_d1.sync(JSHARD, self.c, rows=rows, now=now, log=lambda *_: None, **kw)

    def updates(self):
        return [line for _, sql in self.c.chunks for line in sql.split("\n")
                if line.startswith("UPDATE opportunities SET")]

    def set_cols(self, line):
        return re.findall(r"(?:SET |, )(\w+) = ", line.split(" WHERE id = ")[0])

    def test_unchanged_indexed_columns_and_fresh_last_checked_are_left_out(self):
        self.run_sync([job(1)])
        self.c.chunks = []
        s = self.run_sync([job(1, title="Platform Engineer", last_seen=T0 + timedelta(hours=5))],
                          now=T0 + timedelta(hours=5))
        (line,) = self.updates()
        cols = self.set_cols(line)
        for c in ("deadline", "expected_opens", "opens", "last_checked", "src"):
            self.assertNotIn(c, cols)  # unchanged, or (last_checked) moved < 72h
        for c in ("title", "org", "proof_quote", "h"):
            self.assertIn(c, cols)
        self.assertEqual(s.est, 3)  # row + FTS delete + FTS insert
        self.assertEqual(self.c.q("xlake-jobs", "SELECT title, last_checked FROM opportunities"),
                         [("Platform Engineer", T0.isoformat())])

    def test_changed_indexed_column_and_due_last_checked_are_set(self):
        self.run_sync([job(1)])
        self.c.chunks = []
        later = T0 + timedelta(days=4)
        s = self.run_sync([job(1, deadline="2026-12-31", last_seen=later)], now=later)
        (line,) = self.updates()
        self.assertIn("deadline", self.set_cols(line))
        self.assertIn("last_checked", self.set_cols(line))
        self.assertEqual(s.est, 2)  # row + ix_deadline_checked (deadline and last_checked)
        self.assertEqual(self.c.q("xlake-jobs", "SELECT deadline, last_checked FROM opportunities"),
                         [("2026-12-31", later.isoformat())])

    def test_set_columns(self):
        cost = sync_d1.table_cost(None, "xlake-jobs")
        rec = dict({c: None for c in ex.COLUMNS}, id="x", title="T", deadline="2026-12-31",
                   last_checked="2026-12-10T00:00:00+00:00")
        old = {"id": "x", "src": JSHARD, "deadline": "2026-12-31", "last_checked": "2026-12-09T00:00:00+00:00",
               "expected_opens": None, "opens": None}
        cols = sync_d1.set_columns("jobs", JSHARD, rec, old, cost)
        self.assertNotIn("deadline", cols)
        self.assertNotIn("last_checked", cols)  # 24h < 72h for the jobs DBs
        self.assertNotIn("src", cols)
        self.assertEqual(cols[-1], "h")
        self.assertIn("last_checked", sync_d1.set_columns("fellowships", JSHARD, rec, old, cost))  # 12h there
        claim = sync_d1.set_columns("jobs", JSHARD, rec, dict(old, src=None), cost)
        self.assertIn("src", claim)
        unknown = sync_d1.set_columns("jobs", JSHARD, rec, {}, cost)  # nothing read: every column
        self.assertEqual(unknown, [c for c in ex.COLUMNS if c != "id"] + ["src", "h"])

    def test_live_sync_drops_unused_indexes_dry_run_does_not(self):
        legacy = "\n".join("CREATE INDEX %s ON opportunities(country);" % n for n in ex.UNUSED_INDEXES)
        for dry in (True, False):
            with self.subTest(dry=dry):
                self.c = SpyClient(ratio=D1)
                self.c.con("xlake-jobs").executescript(legacy)
                s = self.run_sync([job(1)], dry_run=dry)
                left = {n for (n,) in self.c.q("xlake-jobs", "SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertEqual(bool(left & set(ex.UNUSED_INDEXES)), dry)
                self.assertEqual(s.est, INSERT_W)  # both project the cost after the drop
                if not dry:
                    self.assertEqual(s.reported, INSERT_W)


class CleanTokenTest(unittest.TestCase):
    def test_extra_lines_and_spaces(self):
        from pipeline.sync_d1 import clean_token
        tok = "a" * 40
        self.assertEqual(clean_token(tok + "\n"), tok)
        self.assertEqual(clean_token("  %s  \ncurl -X GET https://x" % tok), tok)
        self.assertEqual(clean_token("Bearer\n" + tok), tok)
        self.assertEqual(clean_token("short\n"), "")
        cmd = 'curl "https://api.cloudflare.com/client/v4/user/tokens/verify" \\\n     -H "Authorization: Bearer %s"' % tok
        self.assertEqual(clean_token(cmd), tok)



class DeleteGuardTest(unittest.TestCase):
    def test_sharp_drop_never_removes_rows(self):
        from datetime import datetime, timezone
        from pipeline import sync_d1 as sd
        now = datetime(2026, 11, 13, tzinfo=timezone.utc)
        existing = {"p:%d" % i: {"id": "p:%d" % i, "src": "grants", "h": "x"} for i in range(100)}
        cur = [{"id": "p:%d" % i} for i in range(10)]  # 90% would vanish
        st = sd.Stats()
        plan = sd._plan("grants", "grants", cur, existing, now, set(), st)
        self.assertFalse([k for k, _, _ in plan if k == "delete"])
        self.assertEqual(st.c.get("guarded_deletes"), 90)

    def test_normal_churn_still_removes(self):
        from datetime import datetime, timezone
        from pipeline import sync_d1 as sd
        now = datetime(2026, 11, 13, tzinfo=timezone.utc)
        existing = {"p:%d" % i: {"id": "p:%d" % i, "src": "grants", "h": "x"} for i in range(100)}
        cur = [{"id": "p:%d" % i} for i in range(95)]
        plan = sd._plan("grants", "grants", cur, existing, now, set(), sd.Stats())
        self.assertEqual(len([k for k, _, _ in plan if k == "delete"]), 5)

    def _plan(self, owned, current, explained, reason="closed", hidden=(), deadline=None, force=False):
        """owned rows p:0..owned-1 (D1 status open; ``hidden`` ids status closed); current
        p:0..current-1 served; ``explained`` ids present in the shard, not served for ``reason``."""
        from datetime import datetime, timezone
        from pipeline import sync_d1 as sd
        now = datetime(2026, 11, 13, tzinfo=timezone.utc)
        hidden = set(hidden)
        existing = {"p:%d" % i: {"id": "p:%d" % i, "src": "grants", "h": "x", "deadline": deadline,
                                 "status": "closed" if i in hidden else "open"} for i in range(owned)}
        cur = [{"id": "p:%d" % i} for i in range(current)]
        exp = {"p:%d" % i: ("t", reason) for i in explained}
        st = sd.Stats()
        plan = sd._plan("grants", "grants", cur, existing, now, set(), st, exp, force)
        return [i["id"] for k, i, _ in plan if k == "delete"], st

    def test_rule_removals_are_exempt(self):
        ids, st = self._plan(100, 10, range(10, 100), reason="aggregator_only")  # 90% by a serving rule
        self.assertEqual(len(ids), 90)
        self.assertNotIn("guarded_deletes", st.c)

    def test_already_hidden_liveness_removals_are_exempt(self):
        ids, st = self._plan(100, 10, range(10, 100), hidden=range(10, 100))  # D1 status already closed
        self.assertEqual(len(ids), 90)
        self.assertNotIn("guarded_deletes", st.c)

    def test_past_deadline_counts_as_already_hidden(self):
        ids, st = self._plan(100, 10, range(10, 100), deadline="2026-11-01")
        self.assertEqual(len(ids), 90)
        self.assertNotIn("guarded_deletes", st.c)

    def test_newly_unserved_liveness_removals_trip_the_guard(self):
        ids, st = self._plan(100, 10, range(10, 100))  # a bug flips 90 served rows to closed
        self.assertEqual(ids, [])
        self.assertEqual(st.c.get("guarded_deletes"), 90)

    def test_few_newly_unserved_removals_apply(self):
        ids, st = self._plan(100, 90, range(90, 100))
        self.assertEqual(len(ids), 10)
        self.assertNotIn("guarded_deletes", st.c)

    def test_missing_rows_still_trip_the_guard(self):
        ids, st = self._plan(100, 10, [])
        self.assertEqual(ids, [])
        self.assertEqual(st.c.get("guarded_deletes"), 90)

    def test_mixed_applies_exempt_and_guards_the_rest(self):
        # 20 rule + 20 already hidden (applied); 20 newly closed + 30 missing of 80 served - 20 rule (>30%): guarded
        from datetime import datetime, timezone
        from pipeline import sync_d1 as sd
        now = datetime(2026, 11, 13, tzinfo=timezone.utc)
        existing = {"p:%d" % i: {"id": "p:%d" % i, "src": "grants", "h": "x",
                                 "status": "closed" if 30 <= i < 50 else "open"} for i in range(100)}
        exp = {"p:%d" % i: ("t", "duplicate_of:z") for i in range(10, 30)}
        exp.update({"p:%d" % i: ("t", "closed") for i in range(30, 70)})
        st = sd.Stats()
        plan = sd._plan("grants", "grants", [{"id": "p:%d" % i} for i in range(10)], existing, now, set(), st, exp)
        ids = [i["id"] for k, i, _ in plan if k == "delete"]
        self.assertEqual(sorted(ids), sorted("p:%d" % i for i in range(10, 50)))
        self.assertEqual(st.c.get("guarded_deletes"), 50)
        self.assertEqual(st.plan[0]["delete_split"],
                         "present=40 (rule: duplicate_of=20; hidden_already: 20) "
                         "newly_unserved=20 (closed=20) missing=30 guarded=50")

    def test_force_applies_guarded_removals(self):
        ids, st = self._plan(100, 10, range(10, 50), force=True)  # 40 newly closed + 50 missing
        self.assertEqual(len(ids), 90)
        self.assertEqual(st.c.get("forced_deletes"), 90)
        self.assertNotIn("guarded_deletes", st.c)
        self.assertEqual(st.plan[0]["guarded"], 0)

    def test_force_changes_nothing_below_the_guard(self):
        ids, st = self._plan(100, 90, range(90, 100), force=True)
        self.assertEqual(len(ids), 10)
        self.assertNotIn("forced_deletes", st.c)

    def test_guarded_sample_names_rows_per_class(self):
        _, st = self._plan(100, 10, range(10, 50))  # 40 newly closed + 50 missing
        sample = st.plan[0]["guarded_sample"]
        self.assertEqual(len(sample["newly_unserved"]), 8)
        self.assertEqual(sample["newly_unserved"][0], "p:10 (closed, )")
        self.assertTrue(sample["missing"][0].startswith("p:50 ("))
        _, st = self._plan(100, 95, [97], reason="aggregator_only")
        self.assertEqual(st.plan[0]["guarded_sample"], {"missing": [
            "p:95 (, last_checked=None)", "p:96 (, last_checked=None)", "p:98 (, last_checked=None)",
            "p:99 (, last_checked=None)"]})

    def test_explained_deletes_come_first(self):
        ids, _ = self._plan(100, 90, [95, 96], reason="aggregator_only")
        self.assertEqual(ids[:2], ["p:95", "p:96"])

    def test_split_in_plan_stats(self):
        _, st = self._plan(100, 95, [97], reason="aggregator_only")
        pl = st.plan[0]
        self.assertEqual((pl["delete"], pl["guarded"]), (5, 0))
        self.assertEqual(pl["delete_split"],
                         "present=1 (rule: aggregator_only=1; hidden_already: 0) newly_unserved=0 missing=4 guarded=0")

    def test_guard_reads_status_and_deadline(self):
        from pipeline import sync_d1 as sd
        self.assertIn("status", sd.READ_COLS)
        self.assertIn("deadline", sd.READ_COLS)


class InterleaveTest(unittest.TestCase):
    def test_alternates_then_appends_the_rest(self):
        from pipeline.sync_d1 import interleave
        self.assertEqual(interleave([1, 2, 3], ["a"]), [1, "a", 2, 3])
        self.assertEqual(interleave([1], ["a", "b", "c"]), [1, "a", "b", "c"])
        self.assertEqual(interleave([], ["a"]), ["a"])
        self.assertEqual(interleave([1, 2], []), [1, 2])



class FairOrderTest(SyncD1Test):
    """A budget that covers only part of the plan still lets new rows in."""

    def test_budget_stop_splits_between_updates_and_inserts(self):
        self.run_sync([job(i) for i in range(4)], max_writes=10000)
        changed = [job(i, title="Software Engineer, Platform #%d" % i) for i in range(4)]  # 4 updates
        fresh = [job(i, company_name="Newco") for i in range(10, 14)]  # 4 inserts
        upd = 3  # an update of an unindexed column with an FTS refresh: row + FTS delete + FTS insert
        s = self.run_sync(changed + fresh, max_writes=2 * (upd + ONE_INSERT))
        # inserts lead the round robin (insert, update, insert, ...): both make progress
        self.assertGreaterEqual(s.c["updated"], 1)
        self.assertEqual(s.c["inserted"], 2)

    def test_budget_stop_splits_between_inserts_and_scope_removals(self):
        # 4 served rows turn non-tech (rule non_tech) and 4 new tech rows arrive; a budget for
        # about half the plan removes some and inserts some, instead of all removals first
        nurses = [job(i, title="Registered Nurse %d" % i) for i in range(4)]
        self.run_sync([job(i) for i in range(4)], max_writes=10000)
        fresh = [job(i, company_name="Newco") for i in range(10, 14)]
        s = self.run_sync(nurses + fresh, max_writes=4 * ONE_INSERT)
        self.assertGreaterEqual(s.c["inserted"], 1)
        self.assertGreaterEqual(s.c["deleted"], 1)
        self.assertLess(s.c["inserted"] + s.c["deleted"], 8)
        s = self.run_sync(nurses + fresh, max_writes=10000)  # the next runs drain the rest
        titles = [t for (t,) in self.c.q("xlake-jobs", "SELECT title FROM opportunities")]
        self.assertFalse([t for t in titles if "Nurse" in t])
        self.assertEqual(len(titles), 4)


class ScopeRemovalOrderTest(unittest.TestCase):
    def test_plan_order(self):
        now = datetime(2026, 12, 13, tzinfo=timezone.utc)
        existing = {"job:%d" % i: {"id": "job:%d" % i, "src": JSHARD, "h": "x", "status": "open",
                                   "org": "O", "title": "T%d" % i} for i in range(6)}
        cur = [{"id": "job:0", "type": "job", "org": "O", "title": "T0", "last_checked": "2026-12-13"},
               {"id": "job:n1", "type": "job", "org": "N", "title": "A", "family": "mobile", "last_checked": "2026-12-13"},
               {"id": "job:n2", "type": "job", "org": "N", "title": "B", "family": "mobile", "last_checked": "2026-12-12"}]
        explained = {"job:1": ("Nurse", "non_tech"), "job:2": ("Senior", "senior_job"),
                     "job:3": ("Closed", "closed"), "job:4": ("Agg", "aggregator_only")}  # job:5 is missing
        plan = sync_d1._plan("jobs", JSHARD, cur, existing, now, set(), sync_d1.Stats(), explained)
        got = [(k, i["id"]) for k, i, _ in plan]
        # correctness deletes first (closed, other rules, missing); then insert, scope removal, update
        self.assertEqual(sorted(got[:3]), [("delete", "job:3"), ("delete", "job:4"), ("delete", "job:5")])
        self.assertEqual(got[3:], [("insert", "job:n1"), ("delete", "job:1"), ("update", "job:0"),
                                   ("insert", "job:n2"), ("delete", "job:2")])

    def test_interleave_round_robin(self):
        self.assertEqual(sync_d1.interleave([1, 2, 3], ["a"], ["x", "y"]), [1, "a", "x", 2, "y", 3])
        self.assertEqual(sync_d1.interleave(), [])


GUEST = "internship_programmes"  # its rows live in the internships DB, whose home writers are the job shards


class SpyClient(FakeClient):
    """FakeClient that keeps every SQL text it was asked to run."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.sql = []

    def query(self, title, sql, params=None):
        self.sql.append((title, sql))
        return super().query(title, sql, params)


class HomeDbTest(SyncD1Test):
    """A shard writing a DB that is not its home touches only rows with src = shard."""

    def setUp(self):
        self.c = SpyClient(ratio=D1)

    def intern(self, i, **kw):
        return job(i, is_internship=True, **kw)

    def null_rows(self, idx, age=timedelta(days=30)):
        """Internship rows in D1 with src/h cleared (legacy, unowned) and an old last_checked."""
        self.run_sync([self.intern(i) for i in idx])
        c = self.c.con("xlake-internships")
        c.execute("UPDATE opportunities SET src=NULL, h=NULL, last_checked=?", ((T0 - age).isoformat(),))
        c.commit()
        return {r[0] for r in c.execute("SELECT id FROM opportunities")}

    def test_home_dbs(self):
        self.assertEqual(sync_d1.home_dbs(JSHARD), ("internships", "jobs"))
        self.assertEqual(sync_d1.home_dbs("fellowships"), ("fellowships",))
        self.assertEqual(sync_d1.home_dbs("open_source"), ("open_source",))
        self.assertEqual(sync_d1.home_dbs(GUEST), ())
        self.assertFalse(sync_d1.is_home("internships", GUEST))
        self.assertTrue(sync_d1.is_home("internships", JSHARD))

    def test_guest_never_reads_claims_or_deletes_null_src_rows(self):
        legacy = self.null_rows(range(1, 4))
        self.c.sql.clear()
        s = self.run_sync([self.intern(i) for i in range(1, 3)] + [self.intern(9)], shard=GUEST)
        reads = [sql for title, sql in self.c.sql if title == "xlake-internships" and sql.startswith("SELECT")]
        self.assertTrue(reads)
        self.assertFalse(any("src IS NULL" in sql for sql in reads))
        self.assertEqual((s.c["claimed"], s.c["deleted"], s.c["inserted"], s.c["foreign"]), (0, 0, 1, 2))
        c = self.c.con("xlake-internships")
        left_null = {r[0] for r in c.execute("SELECT id FROM opportunities WHERE src IS NULL")}
        self.assertEqual(left_null, legacy)  # stale (30 days) and still never deleted by a guest
        self.assertEqual(c.execute("SELECT COUNT(*) FROM opportunities WHERE src=?", (GUEST,)).fetchall(), [(1,)])

    def test_guest_writes_carry_its_own_src(self):
        self.run_sync([self.intern(1), self.intern(2)], shard=GUEST)
        self.c.chunks.clear()
        self.run_sync([self.intern(1, title="Renamed Intern")], shard=GUEST)
        sent = "\n".join(sql for _, sql in self.c.chunks)
        self.assertIn("DELETE FROM opportunities WHERE id = ", sent)
        self.assertNotIn("src IS NULL", sent)
        for line in sent.split("\n"):
            if line.startswith(("DELETE FROM opportunities WHERE", "UPDATE opportunities SET")):
                self.assertTrue(line.endswith("AND src = '%s';" % GUEST), line)

    def test_guest_deletes_its_own_missing_rows(self):
        self.null_rows(range(100, 103))
        self.run_sync([self.intern(i) for i in range(1, 6)], shard=GUEST)
        s = self.run_sync([self.intern(i) for i in range(1, 5)], shard=GUEST)
        self.assertEqual(s.c["deleted"], 1)
        c = self.c.con("xlake-internships")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM opportunities WHERE src=?", (GUEST,)).fetchall(), [(4,)])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM opportunities WHERE src IS NULL").fetchall(), [(3,)])

    def test_guest_removal_guard_counts_only_its_own_rows(self):
        self.null_rows(range(1000, 1200))  # 200 unowned rows must not dilute the guard
        self.run_sync([self.intern(i) for i in range(1, 31)], shard=GUEST)
        s = self.run_sync([self.intern(i) for i in range(1, 6)], shard=GUEST)  # 25 of 30 vanish
        self.assertEqual(s.c["deleted"], 0)
        self.assertEqual(s.c.get("guarded_deletes"), 25)
        self.assertEqual(s.plan[0]["owned"], 30)

    def test_sweep_owned_ids_are_foreign_to_the_guest(self):
        self.run_sync([self.intern(1)])  # the sweep shard owns job:<sha1>
        s = self.run_sync([self.intern(1)], shard=GUEST)
        self.assertEqual((s.c["foreign"], s.c["inserted"], s.c["claimed"]), (1, 0, 0))
        self.assertEqual(self.c.q("xlake-internships", "SELECT src FROM opportunities"), [(JSHARD,)])

    def test_guest_ledger_key_and_internships_pool(self):
        s = self.run_sync([self.intern(1)], shard=GUEST, max_writes=0, max_internship_writes=1000)
        self.assertEqual(s.meters["internships"].key, "d1:%s:internships" % GUEST)
        self.assertEqual(s.spent, {"main": 0, "internships": INSERT_W})
        self.assertEqual(self.intern_count(), [(1,)])

    def test_job_shard_still_owns_null_src_rows(self):
        self.null_rows(range(1, 4))
        s = self.run_sync([self.intern(1)])
        self.assertEqual((s.c["claimed"], s.c["deleted"]), (1, 2))  # stale unowned rows: home removes them
        self.assertEqual(self.c.q("xlake-internships", "SELECT id, src FROM opportunities"),
                         [(ex.to_standard(self.intern(1))["id"], JSHARD)])


if __name__ == "__main__":
    unittest.main()
