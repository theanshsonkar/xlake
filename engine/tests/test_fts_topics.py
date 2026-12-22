"""Subject words find programmes: the ``topics`` FTS column of the programme DBs, and the
one-time, budgeted, all-or-nothing rebuild that adds it to a live index (core.fts_migrate,
sync_d1.migrate_fts)."""
import json
import os
import sqlite3
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import fts_migrate as fm  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import sync_d1  # noqa: E402
from test_sync_d1 import FakeClient, T0, job, prog  # noqa: E402


# These tests are about row ops and their costs on the base indexes; the family index of the
# jobs and internships DBs (export_d1.EXTRA_INDEXES) has its own tests in test_index_migrate.
_NO_EXTRA = mock.patch.dict(ex.EXTRA_INDEXES, clear=True)


def setUpModule():
    _NO_EXTRA.start()


def tearDownModule():
    _NO_EXTRA.stop()

FDB = "xlake-fellowships"
ELIG = "Open to undergraduate students in computer science and statistics."
# The serving schema before the topics column: no ``topics`` in the table, base FTS.
OLD_SCHEMA = ex.SCHEMA.replace(",\n  topics TEXT", "")


class DeclaredColumnsTest(unittest.TestCase):
    def test_base_and_topic_schemas(self):
        self.assertEqual(fm.declared_columns(ex.fts_create_sql(ex.FTS_BASE_COLUMNS)), ex.FTS_BASE_COLUMNS)
        self.assertEqual(fm.declared_columns(ex.fts_create_sql(ex.FTS_TOPIC_COLUMNS)), ex.FTS_TOPIC_COLUMNS)

    def test_as_sqlite_keeps_it(self):
        con = sqlite3.connect(":memory:")
        con.executescript(ex.schema_for("scholarships"))
        sql = con.execute("SELECT sql FROM sqlite_master WHERE name = 'opportunities_fts'").fetchone()[0]
        self.assertEqual(fm.declared_columns(sql), ex.FTS_TOPIC_COLUMNS)

    def test_options_and_quotes_are_not_columns(self):
        sql = "CREATE VIRTUAL TABLE t USING fts5(a UNINDEXED, b, tokenize='unicode61 remove_diacritics 2', prefix='2,3')"
        self.assertEqual(fm.declared_columns(sql), ("a", "b"))

    def test_nothing_read(self):
        self.assertEqual(fm.declared_columns(None), ())
        self.assertEqual(fm.declared_columns("CREATE TABLE x (a)"), ())


class DecideTest(unittest.TestCase):
    """One test per state of core.fts_migrate.decide."""
    OLD, NEW = ex.FTS_BASE_COLUMNS, ex.FTS_TOPIC_COLUMNS

    def d(self, live=None, **kw):
        args = dict(home=True, frozen=False, backlog=0, dry=False)
        args.update(kw)
        return fm.decide(self.OLD if live is None else live, self.NEW, **args)

    def test_no_index(self):
        self.assertEqual(self.d(live=()), fm.NO_INDEX)

    def test_current(self):
        self.assertEqual(self.d(live=self.NEW), fm.CURRENT)

    def test_guest_never_migrates(self):
        self.assertEqual(self.d(home=False), fm.GUEST)

    def test_frozen(self):
        self.assertEqual(self.d(frozen=True), fm.FROZEN)

    def test_backlog_waits(self):
        self.assertEqual(self.d(backlog=3), fm.BACKLOG)

    def test_dry_plans(self):
        self.assertEqual(self.d(dry=True), fm.PLANNED)

    def test_live_rebuilds(self):
        self.assertEqual(self.d(), fm.REBUILD)


class SchemaTest(unittest.TestCase):
    def fts_cols(self, db):
        con = sqlite3.connect(":memory:")
        con.executescript(ex.schema_for(db))
        return [r[1] for r in con.execute("PRAGMA table_info(opportunities_fts)")]

    def test_programme_dbs_index_topics(self):
        for db in ("fellowships", "scholarships", "grants", "research", "hackathons", "startup"):
            self.assertIn(db, ex.TOPIC_DBS)
            self.assertEqual(self.fts_cols(db), list(ex.FTS_TOPIC_COLUMNS))

    def test_jobs_internships_keep_the_base_index(self):
        for db in ("jobs", "internships", "open_source"):
            self.assertEqual(self.fts_cols(db), list(ex.FTS_BASE_COLUMNS))
        self.assertEqual(ex.SCHEMA, ex.schema_for("open_source"))

    def test_table_has_topics_everywhere(self):
        con = sqlite3.connect(":memory:")
        con.executescript(ex.SCHEMA)
        self.assertIn("topics", [r[1] for r in con.execute("PRAGMA table_info(opportunities)")])
        self.assertTrue(sync_d1.has_column(ex.SCHEMA, "topics"))
        self.assertFalse(sync_d1.has_column(OLD_SCHEMA, "topics"))


class TopicsFillTest(unittest.TestCase):
    def test_programme_gets_eligibility_and_description(self):
        rec = ex.to_record(prog(eligibility=ELIG, description="Summer research in machine learning."))
        self.assertIn("computer science", rec["topics"])
        self.assertIn("machine learning", rec["topics"])

    def test_scrubbed_deduped_capped(self):
        rec = ex.to_record(prog(eligibility="Write to x@y.org. " + "biology " * 200,
                                description="needs_confirmation"))
        self.assertNotIn("x@y.org", rec["topics"])
        self.assertLessEqual(len(rec["topics"]), ex.TOPICS_MAX)
        std = {"eligibility": {"other": "Physics"}}
        self.assertEqual(ex.topics_text({"description": "physics", "themes": ["AI/ML", "", 3]}, std),
                         "Physics | AI/ML")

    def test_nothing_held_is_none(self):
        self.assertIsNone(ex.to_record(prog(eligibility="needs_confirmation"))["topics"])

    def test_jobs_have_no_topics_and_keep_their_hash(self):
        rec = ex.to_record(job(1, eligibility="Computer science graduates"))
        self.assertIsNone(rec["topics"])
        without = {k: v for k, v in rec.items() if k != "topics"}
        self.assertEqual(sync_d1.rec_hash(rec), sync_d1.rec_hash(dict(without, topics=None)))

    def test_export_db_is_searchable_by_subject(self):
        rec = ex.to_record(prog(eligibility=ELIG))
        con = sqlite3.connect(":memory:")
        con.executescript(ex.build_sql([rec], "fellowships"))
        self.assertEqual(con.execute("SELECT id FROM opportunities_fts WHERE opportunities_fts MATCH "
                                     "'\"computer\" \"science\"'").fetchall(), [(rec["id"],)])


class RebuildSqlTest(unittest.TestCase):
    def test_sql_text_equals_python_text(self):
        """The rebuild's SQL expressions index the same words the sync's inserts do."""
        con = sqlite3.connect(":memory:")
        con.executescript(OLD_SCHEMA.replace("family TEXT, city TEXT", "family TEXT, city TEXT, topics TEXT"))
        recs = []
        for i, skills in enumerate(['["python","go"]', "[]", None, "not json"]):
            rec = {c: None for c in ex.COLUMNS}
            rec.update(id="r%d" % i, type="job", title="T%d" % i, url="u", status="open", skills=skills,
                       org="Org", location="Pune", topics="math" if i else None)
            recs.append(rec)
            con.execute("INSERT INTO opportunities (%s) VALUES (%s)" % (", ".join(ex.COLUMNS), ",".join("?" * len(ex.COLUMNS))),
                        [rec[c] for c in ex.COLUMNS])
        cols = ex.FTS_TOPIC_COLUMNS
        con.executescript("\n".join(fm.rebuild_statements(ex.FTS_TABLE, "opportunities",
                                                          ex.fts_create_sql(cols, False), cols,
                                                          sync_d1.FTS_REBUILD_EXPRS)))
        got = {r[0]: r[1:] for r in con.execute("SELECT %s FROM opportunities_fts" % ", ".join(cols))}
        for rec in recs:
            want = tuple(ex._fts_text(rec, c) or None for c in cols[1:])
            self.assertEqual(tuple(v or None for v in got[rec["id"]]), want)


class MigrateSyncTest(unittest.TestCase):
    """The sync of a programme DB whose live index predates ``topics``."""

    def setUp(self):
        self.c = FakeClient()  # rows_written = SQLite's change count
        con = sqlite3.connect(":memory:")
        con.executescript(OLD_SCHEMA)
        self.c.dbs[FDB] = con
        # Served before the change: rows in, no topics anywhere.
        with mock.patch.object(ex, "TOPIC_DBS", ()):
            self.sync([prog("f1", eligibility=ELIG), prog("f2")])
        self.assertEqual(self.fts_cols(), list(ex.FTS_BASE_COLUMNS))

    def sync(self, rows, **kw):
        logs = []
        st = sync_d1.sync("fellowships", self.c, rows=rows, now=T0, log=logs.append, **kw)
        st.logs = logs
        return st

    def q(self, sql):
        return self.c.q(FDB, sql)

    def fts_cols(self):
        return [r[1] for r in self.q("PRAGMA table_info(opportunities_fts)")]

    def subject_hits(self):
        return self.q("SELECT id FROM opportunities_fts WHERE opportunities_fts MATCH '\"statistics\"'")

    def rows(self):
        return [prog("f1", eligibility=ELIG), prog("f2")]

    def test_first_run_fills_topics_then_rebuilds_once(self):
        st = self.sync(self.rows())
        self.assertEqual(st.c["updated"], 1)  # f1 gains topics; f2 has none: no write
        self.assertEqual(self.fts_cols(), list(ex.FTS_TOPIC_COLUMNS))
        self.assertEqual(len(self.subject_hits()), 1)
        self.assertEqual(self.q("SELECT count(*) FROM opportunities_fts"), [(2,)])
        self.assertIn("fts_rebuild=fellowships:rebuilt/2", st.line("fellowships"))
        # The update went out before the rebuild without an FTS refresh (the old index had no topics).
        self.assertNotIn("DELETE FROM opportunities_fts", "\n".join(s for _, s in self.c.chunks[:-1]))
        again = self.sync(self.rows())
        self.assertIn("fts_rebuild=none", again.line("fellowships"))
        self.assertEqual((again.est, again.reported), (0, 0))

    def test_after_the_rebuild_a_topic_change_refreshes_the_fts_row(self):
        self.sync(self.rows())
        self.sync([prog("f1", eligibility="Open to students of marine biology."), prog("f2")])
        self.assertEqual(self.subject_hits(), [])
        self.assertEqual(len(self.q("SELECT id FROM opportunities_fts WHERE opportunities_fts MATCH 'marine'")), 1)
        self.assertEqual(self.q("SELECT count(*) FROM opportunities_fts"), [(2,)])

    def test_dry_run_plans_and_writes_nothing(self):
        self.c.chunks = []
        st = self.sync(self.rows(), dry_run=True)
        self.assertEqual(self.c.chunks, [])
        self.assertEqual(self.fts_cols(), list(ex.FTS_BASE_COLUMNS))
        self.assertIn("fts_rebuild=fellowships:planned/2", st.line("fellowships"))

    def test_failed_rebuild_keeps_the_old_index(self):
        with mock.patch.dict(sync_d1.FTS_REBUILD_EXPRS, {"topics": "no_such_column"}):
            st = self.sync(self.rows())
        self.assertIn("fellowships:failed/2", st.line("fellowships"))
        self.assertTrue(any("old index kept" in str(x) for x in st.logs))
        self.assertEqual(self.fts_cols(), list(ex.FTS_BASE_COLUMNS))
        self.assertEqual(self.q("SELECT count(*) FROM opportunities_fts"), [(2,)])  # never empty
        self.assertEqual(len(self.q("SELECT id FROM opportunities_fts WHERE opportunities_fts MATCH 'Test'")), 2)
        st = self.sync(self.rows())  # the marker still says rebuild: the next run does it
        self.assertIn("fellowships:rebuilt/2", st.line("fellowships"))
        self.assertEqual(len(self.subject_hits()), 1)

    def test_over_budget_waits(self):
        with mock.patch.object(sync_d1, "FTS_REBUILD_MAX", 2):  # 2 rows + the create = 3
            st = self.sync(self.rows())
        self.assertIn("fellowships:skipped_budget/2", st.line("fellowships"))
        self.assertEqual(self.fts_cols(), list(ex.FTS_BASE_COLUMNS))

    def test_backlog_defers(self):
        st = self.sync(self.rows(), max_writes=0)
        self.assertIn("fellowships:skipped_frozen", st.line("fellowships"))
        with mock.patch.object(sync_d1.write_budget, "run", side_effect=lambda ops, pool, *a, **k: 0):
            st = self.sync(self.rows())
        self.assertIn("fellowships:deferred_backlog", st.line("fellowships"))
        self.assertEqual(self.fts_cols(), list(ex.FTS_BASE_COLUMNS))

    def test_ledger_key_per_db(self):
        self.assertEqual(sync_d1.fts_rebuild_key("scholarships"), "fts:scholarships")


class JobsUnchangedTest(unittest.TestCase):
    def test_jobs_db_never_rebuilt_and_insert_cost_unchanged(self):
        c = FakeClient(ratio=1.0)
        st = sync_d1.sync("jobs-greenhouse", c, rows=[job(1)], now=T0, log=lambda *_: None)
        self.assertIn("fts_rebuild=none", st.line("jobs-greenhouse"))
        cols = [r[1] for r in c.q("xlake-jobs", "PRAGMA table_info(opportunities_fts)")]
        self.assertEqual(cols, list(ex.FTS_BASE_COLUMNS))
        self.assertEqual(st.reported, 6)  # row + 4 index entries + 1 FTS row, as before
        self.assertEqual(c.q("xlake-jobs", "SELECT topics FROM opportunities"), [(None,)])


class CuratedSubjects(unittest.TestCase):
    def test_a_curated_subject_is_indexed_and_never_cut_off(self):
        text = ex.topics_text({"programme_id": "fellowship-mats", "description": "Funded research. " * 60}, {})
        self.assertTrue(text.startswith("AI safety"))
        self.assertLessEqual(len(text), ex.TOPICS_MAX)
        self.assertIsNone(ex.topics_text({"programme_id": "no-such"}, {}))

    def test_every_id_is_a_seeded_programme(self):
        import glob
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        seeds = "".join(open(p, encoding="utf-8").read() for p in glob.glob(os.path.join(root, "categories", "*", "*.json")))
        for programme_id in ex.curated_subjects():
            self.assertIn('"%s"' % programme_id, seeds)


if __name__ == "__main__":
    unittest.main()
