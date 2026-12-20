import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import shards  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import ref_index as ri  # noqa: E402
from pipeline import sync_d1  # noqa: E402
from pipeline import sync_ref_d1 as sr  # noqa: E402
from tests.test_reference_doc import hack, prog  # noqa: E402

CAT = "fellowships"
DB = "xlake-fellowships"
T0 = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)


class FakeD1:
    """In-memory D1: one sqlite DB per title; records every statement."""

    def __init__(self):
        self.dbs, self.log, self.rows_read = {}, [], 0

    def con(self, title):
        return self.dbs.setdefault(title, sqlite3.connect(":memory:"))

    def query(self, title, sql, params=None):
        self.log.append(sql)
        c = self.con(title)
        before = c.total_changes
        try:
            if params is not None:
                cur = c.execute(sql, params)
                cols = [d[0] for d in cur.description or []]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                self.rows_read += len(rows)
            else:
                c.executescript(sql)
                rows = []
        except sqlite3.OperationalError as e:
            raise sync_d1.D1Error(str(e))
        c.commit()
        return rows, c.total_changes - before

    def q(self, sql, args=()):
        return self.con(DB).execute(sql, args).fetchall()

    def index(self, cat=CAT, db=DB):
        """The index a reader serves (ref_index.read over every stored index row)."""
        rows = {k: {"doc": d, "doc_hash": h, "updated_at": u} for k, d, h, u in
                self.con(db).execute("SELECT category, doc, doc_hash, updated_at FROM ref_index")}
        return ri.read(cat, rows)


def rows(n=3, **kw):
    return [prog(programme_id="p%d" % i, programme_name="Programme Number %s Fellowship" % "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[i % 26]
                 + ("" if i < 26 else " %d" % i), **kw) for i in range(n)]


class SyncRefTest(unittest.TestCase):
    def setUp(self):
        self.d1 = FakeD1()
        self.saved = []
        self.reg = {}

    def tearDown(self):
        for c in self.d1.dbs.values():
            c.close()

    def run_sync(self, rs, now=T0, dry=False, **kw):
        def save(reg):
            self.saved.append((len(self.d1.log), reg))
            self.reg = reg
        kw.setdefault("registry", self.reg)
        return sr.sync(CAT, kw.pop("client", self.d1), dry_run=dry, now=now, rows=rs, save_registry=save,
                       log=lambda *_: None, **kw)

    def refs(self):
        return {s: (i, st, json.loads(d)) for s, i, st, d in
                self.d1.q("SELECT slug, id, state, doc FROM programme_ref")}

    def test_first_sync_writes_all_then_nothing(self):
        st = self.run_sync(rows())
        self.assertEqual((st.c["docs"], st.changed, st.written, st.c["new"]), (3, 3, 3, 3))
        self.assertEqual(len(self.refs()), 3)
        idx = self.d1.index()
        self.assertEqual([e["slug"] for e in idx], sorted(self.refs()))
        st2 = self.run_sync(rows())
        self.assertEqual((st2.changed, st2.written, st2.est, st2.index), (0, 0, 0, "same"))
        self.assertGreater(st2.rows_read, 0)
        self.assertIn("ref sync fellowships: docs=3 changed=0 written=0 rows_read=", st2.line(CAT))

    def test_registry_saved_before_any_d1_write(self):
        self.run_sync(rows())
        at, reg = self.saved[0]
        writes = [i for i, sql in enumerate(self.d1.log) if sql.startswith(("INSERT", "UPDATE"))]
        self.assertLessEqual(at, writes[0])
        self.assertEqual(sorted(reg["ids"]), ["programme:p0", "programme:p1", "programme:p2"])

    def test_only_changed_doc_is_written(self):
        self.run_sync(rows())
        rs = rows()
        rs[1]["summary"] = "A different summary."
        st = self.run_sync(rs)
        # the summary is not in the index and lastmod is the same day: the index row stays
        self.assertEqual((st.changed, st.written, st.c["updated"], st.index), (1, 1, 1, "same"))
        self.assertEqual([s for s, (_, _, d) in self.refs().items() if d["summary"] == "A different summary."],
                         ["programme-number-b-fellowship"])

    def test_renamed_programme_keeps_its_url(self):
        self.run_sync(rows())
        rs = rows()
        rs[0]["programme_name"] = "Completely New Name Fellowship"
        self.run_sync(rs)
        refs = self.refs()
        self.assertEqual(refs["programme-number-a-fellowship"][2]["title"], "Completely New Name Fellowship")
        self.assertEqual(len(refs), 3)

    def test_vanished_row_is_withdrawn_not_deleted_and_comes_back(self):
        self.run_sync(rows())
        st = self.run_sync(rows()[:2])
        self.assertEqual(st.c["withdrawn"], 1)
        slug, (rid, state, doc) = next((s, v) for s, v in self.refs().items() if v[0] == "programme:p2")
        self.assertEqual((state, doc["state"], doc["indexable"], doc["noindex_reason"]),
                         ("withdrawn", "withdrawn", False, "withdrawn"))
        self.assertEqual(self.reg["retired"], {slug: "programme:p2"})
        idx = {e["slug"]: e for e in self.d1.index()}
        self.assertEqual((idx[slug]["state"], idx[slug]["indexable"]), ("withdrawn", False))
        st = self.run_sync(rows()[:2])  # already withdrawn: no write
        self.assertEqual((st.changed, st.written), (0, 0))
        st = self.run_sync(rows())  # back: same slug, doc rewritten
        self.assertEqual((st.c["updated"], st.c["new"]), (1, 0))
        self.assertEqual(self.refs()[slug][1], "open")
        self.assertEqual(self.reg["retired"], {})

    def test_sharp_drop_is_a_bad_read(self):
        self.run_sync(rows(30))
        st = self.run_sync(rows(30)[:5])
        self.assertEqual((st.c["withdrawn"], st.c["guarded"]), (0, 25))
        self.assertEqual({v[1] for v in self.refs().values()}, {"open"})
        st = self.run_sync(rows(30)[:5], force=True)
        self.assertEqual(st.c["withdrawn"], 25)

    def test_zero_docs_is_a_failed_read(self):
        self.run_sync(rows())
        st = self.run_sync([])
        self.assertEqual((st.c["docs"], st.written), (0, 0))
        self.assertEqual(len(self.saved), 1)
        self.assertEqual({v[1] for v in self.refs().values()}, {"open"})

    def test_budget_skips_and_index_only_names_written_docs(self):
        # the index: one part, the manifest, the legacy row, the summary, the featured row and the directory
        # (one page and its meta row)
        st = self.run_sync(rows(5), max_writes=7 * sr.COST["index"] + 2 * sr.COST["insert"])
        self.assertEqual((st.c["new"], st.c["skipped_budget"]), (2, 3))
        idx = self.d1.index()
        self.assertEqual(sorted(e["slug"] for e in idx), sorted(self.refs()))
        self.assertEqual(len(self.reg["ids"]), 5)  # slugs given out are kept
        st = self.run_sync(rows(5))
        self.assertEqual(st.c["new"], 3)
        self.assertEqual(len(self.refs()), 5)

    def test_dry_run_writes_nothing_and_creates_no_table(self):
        st = self.run_sync(rows(), dry=True)
        self.assertEqual((st.changed, st.written, st.d1), (3, 0, "no_table"))
        self.assertGreater(st.est, 0)
        self.assertEqual(self.saved, [])
        self.assertFalse([s for s in self.d1.log if not s.startswith("SELECT")])

    def test_dry_run_without_credentials_plans_against_empty_d1(self):
        st = self.run_sync(rows(), dry=True, client=None)
        self.assertEqual((st.c["docs"], st.changed, st.written, st.d1), (3, 3, 0, "unread"))

    def test_d1_slug_kept_when_registry_lost(self):
        rs = rows()
        rs[0]["first_seen"] = "2027-01-01"  # would lose the bare slug to a newcomer without D1
        self.run_sync(rs)
        before = {v[0]: s for s, v in self.refs().items()}
        newcomer = prog(programme_id="zz", programme_name="Programme Number A Fellowship",
                        first_seen="2000-01-01")
        self.run_sync(rs + [newcomer], registry={})
        after = {v[0]: s for s, v in self.refs().items()}
        for rid, slug in before.items():
            self.assertEqual(after[rid], slug)
        self.assertNotEqual(after["programme:zz"], before["programme:p0"])

    def test_next_day_changes_only_what_the_date_changes(self):
        self.run_sync(rows())
        st = self.run_sync(rows(), now=T0 + timedelta(days=1))
        self.assertEqual(st.changed, 0)

    def test_not_a_reference_category(self):
        st = sr.sync("jobs-greenhouse", self.d1, rows=rows(), log=lambda *_: None)
        self.assertEqual((st.c["docs"], self.d1.log), (0, []))

    def test_schema_is_idempotent_and_leaves_opportunities_alone(self):
        c = sqlite3.connect(":memory:")
        c.executescript(ex.SCHEMA)
        c.executescript(ex.REF_SCHEMA)
        c.executescript(ex.REF_SCHEMA)
        self.assertNotIn("programme_ref", ex.SCHEMA)
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        c.close()
        self.assertTrue({"opportunities", "programme_ref", "ref_index"} <= tables)

    def test_registry_file_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(shards.load_slugs(CAT, d))
            reg = {"ids": {"programme:a": "a"}, "retired": {}}
            shards.save_slugs(CAT, reg, d)
            self.assertEqual(shards.load_slugs(CAT, d), reg)
            self.assertTrue(shards.slugs_path(CAT, d).endswith("fellowships.json"))
        with self.assertRaises(ValueError):
            shards.slugs_path("jobs-greenhouse")



class MoreCategoriesSyncTest(unittest.TestCase):
    def setUp(self):
        self.d1 = FakeD1()

    def tearDown(self):
        for c in self.d1.dbs.values():
            c.close()

    def sync(self, shard, rs):
        return sr.sync(shard, self.d1, now=T0, rows=rs, registry={}, save_registry=lambda reg: None,
                       log=lambda *_: None)

    def test_ref_db_per_category(self):
        self.assertEqual(sr.ref_db("internship_programmes"), "xlake-internships")
        self.assertEqual(sr.ref_db("hackathons"), "xlake-hackathons")
        self.assertEqual(sr.ref_db("startup"), "xlake-startup")
        self.assertEqual(sr.ref_db("community"), "xlake-community")

    def test_internship_programmes_live_in_the_internships_db_beside_postings(self):
        db = "xlake-internships"
        self.d1.con(db).executescript(ex.SCHEMA)
        self.d1.con(db).execute("INSERT INTO opportunities (id, type, title, url, status) "
                                "VALUES ('job:1', 'internship', 'Intern', 'https://x.org/1', 'open')")
        rs = [prog(category="internship", opportunity_type="internship", programme_id="i%d" % i,
                   programme_name="Summer Internship Scheme %s" % "ABC"[i]) for i in range(3)]
        st = self.sync("internship_programmes", rs)
        self.assertEqual((st.c["docs"], st.written), (3, 3))
        self.assertEqual(set(self.d1.dbs), {db})  # no xlake-internship-programmes
        c = self.d1.con(db)
        self.assertEqual({r[0] for r in c.execute("SELECT category FROM programme_ref")}, {"internship_programmes"})
        self.assertEqual({r[0].split("/")[0] for r in c.execute("SELECT category FROM ref_index")}, {"internship_programmes"})
        self.assertEqual(c.execute("SELECT id, title FROM opportunities").fetchall(), [("job:1", "Intern")])
        self.assertFalse([sql for sql in self.d1.log if "opportunities" in sql])

    def test_open_source_programmes_sync_beside_its_issues(self):
        # Programmes get pages; the shard's single issues (contribution rows) get none and the
        # opportunities table they are served from is never touched.
        db = "xlake-open-source"
        self.assertEqual(sr.ref_db("open_source"), db)
        self.d1.con(db).executescript(ex.SCHEMA)
        self.d1.con(db).execute("INSERT INTO opportunities (id, type, title, url, status) "
                                "VALUES ('contribution:1', 'open_source', 'Fix it', 'https://github.com/a/b/issues/1', 'open')")
        issue = {"record_type": "contribution", "category": "open-source-contributions",
                 "opportunity_type": "open_source_contribution", "id": "contribution:1", "title": "Fix it",
                 "official_url": "https://github.com/a/b/issues/1", "lifecycle": "open"}
        rs = [prog(category="open-source-programmes", opportunity_type="open_source_programme",
                   programme_id="os%d" % i, programme_name="Summer of Code %s" % "ABC"[i]) for i in range(2)]
        st = self.sync("open_source", rs + [issue])
        self.assertEqual((st.c["docs"], st.written), (2, 2))
        self.assertEqual(set(self.d1.dbs), {db})
        c = self.d1.con(db)
        self.assertEqual({r[0] for r in c.execute("SELECT category FROM programme_ref")}, {"open_source"})
        self.assertEqual(c.execute("SELECT count(*) FROM programme_ref WHERE id LIKE 'contribution:%'").fetchone(), (0,))
        self.assertEqual({r[0].split("/")[0] for r in c.execute("SELECT category FROM ref_index")}, {"open_source"})
        self.assertFalse([sql for sql in self.d1.log if "opportunities" in sql])

    def test_startup_and_community_sync_into_their_dbs(self):
        for shard, category in (("startup", "startup-founder"), ("community", "community")):
            st = self.sync(shard, [prog(category=category, opportunity_type=category)])
            self.assertEqual((st.c["docs"], st.written), (1, 1), shard)
            got = self.d1.con("xlake-" + shard).execute("SELECT category FROM programme_ref").fetchall()
            self.assertEqual(got, [(shard,)])

    def test_community_db_keeps_its_write_ledger(self):
        c = self.d1.con("xlake-community")
        c.execute("CREATE TABLE write_ledger (day TEXT, key TEXT, written INTEGER, PRIMARY KEY (day, key))")
        c.execute("INSERT INTO write_ledger VALUES ('2026-12-08', 'd1:community:main', 7)")
        self.sync("community", [prog(category="community", opportunity_type="community")])
        self.assertEqual(c.execute("SELECT * FROM write_ledger").fetchall(), [("2026-12-08", "d1:community:main", 7)])

    def test_first_hackathon_sync_plan_fits_the_budget(self):
        rs = [hack(hackathon_id="https://h%d.example.org/" % i, official_url="https://h%d.example.org/" % i,
                   application_url="https://h%d.example.org/" % i, title="Hack Event %d" % i,
                   official_evidence={}) for i in range(400)]
        st = sr.Stats()
        p = sr.plan("hackathons", rs, None, {}, T0.date(), "2026-12-08T06:00:00Z", st=st, log=lambda *_: None)
        self.assertEqual((len(p["writes"]), p["withdraws"], st.c["skipped_budget"]), (400, [], 0))
        self.assertTrue(all(kind == "insert" for kind, _, _ in p["writes"]))
        self.assertLessEqual(st.est, sr.DEFAULT_MAX_WRITES)
        self.assertEqual((p["index"].total, sum(x["n"] for x in p["index"].parts)), (400, 400))
        self.assertEqual(len(set(p["registry"]["ids"].values())), 400)


if __name__ == "__main__":
    unittest.main()
