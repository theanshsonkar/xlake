import json
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import audience  # noqa: E402
from pipeline import ref_directory as rdir  # noqa: E402
from pipeline import ref_index as ri  # noqa: E402
from pipeline import sync_ref_d1 as sr  # noqa: E402
from tests.test_reference_doc import hack, prog  # noqa: E402
from tests.test_sync_ref_d1 import CAT, FakeD1, T0, rows  # noqa: E402

TODAY = "2026-12-20"


def item(name, i=0):
    return {"name": name, "org": "Org", "country": None, "url": "https://example.org/%d" % i, "slug": None}


class ServedRecordsTest(unittest.TestCase):
    def test_programmes_only_and_served_only(self):
        rs = [prog(programme_id="ok", programme_name="Open Fellowship"),
              prog(programme_id="portal", programme_name="Dean's Award", source_mechanism="university_portal",
                   scope="institution_students"),
              prog(programme_id="job", programme_name="Research Fellow",
                   official_url="https://boards.greenhouse.io/acme/jobs/123"),
              prog(programme_id="dup", programme_name="Duplicate Fellowship", is_duplicate=True),
              prog(programme_id="held", programme_name="Held Fellowship", hidden_reason="duplicate_other_category"),
              prog(programme_id="closed", programme_name="Closed Fellowship", lifecycle="closed"),
              {"record_type": "contribution", "contribution_id": "c1", "title": "Fix a bug",
               "official_url": "https://github.com/a/b/issues/1", "lifecycle": "open"},
              {"record_type": "job", "title": "Engineer", "url": "https://acme.org/jobs/1", "lifecycle": "open"},
              hack(deadline="2099-01-10", registration_deadline="2099-01-10")]
        got = sorted(r["id"] for r in rdir.served_records(rs))
        self.assertEqual(len(got), 2)
        self.assertTrue(got[0].startswith("hackathon:"))
        self.assertEqual(got[1:], ["programme:ok"])  # one university's own award: not served (owner 2026-12-20)
        entrant = prog(programme_id="entry", programme_name="Entrance Scholarship", scope="institution_entrants")
        self.assertIn("programme:entry", [r["id"] for r in rdir.served_records(rs + [entrant])])

    def test_entry_fields_only(self):
        rec = {"id": "programme:x", "title": " X Award ", "org": None, "country": "us", "url": "https://x.org/",
               "deadline": "2027-01-01", "status": "open", "proof_quote": "q", "summary": "s"}
        self.assertEqual(rdir.entry(rec, None), {"name": "X Award", "org": None, "country": "US",
                                                 "url": "https://x.org/", "slug": None})
        self.assertEqual(tuple(rdir.entry(rec, "x-award")), rdir.FIELDS)

    def test_institution_scope_entries_are_marked_own(self):
        rec = {"id": "programme:x", "title": "X Award", "url": "https://x.org/"}
        self.assertNotIn("own", rdir.entry(rec, None))
        self.assertNotIn("own", rdir.entry(dict(rec, scope=None), None))
        for scope in audience.INSTITUTION_SCOPES:
            self.assertIs(rdir.entry(dict(rec, scope=scope), "x-award")["own"], True)

    def test_entries_sorted_by_name_casefold_then_id_with_page_slugs(self):
        recs = [{"id": "b", "title": "beta", "url": "u"}, {"id": "a2", "title": "Alpha", "url": "u"},
                {"id": "a1", "title": "alpha", "url": "u"}, {"id": "n", "title": None, "url": "u"}]
        got = rdir.entries(recs, {"a1": "alpha"})
        self.assertEqual([(e["name"], e["slug"]) for e in got], [("alpha", "alpha"), ("Alpha", None), ("beta", None)])

    def test_page_slugs_skip_withdrawn_withheld_and_stubs(self):
        es = [{"id": "1", "slug": "a", "title": "A", "state": "open"},
              {"id": "2", "slug": "b", "title": None, "state": "withdrawn"},
              {"id": "3", "slug": "c", "title": "C", "state": "open", "withheld": True},
              {"id": "4", "slug": "d", "title": "D", "state": "closed"}]
        self.assertEqual(rdir.page_slugs(es), {"1": "a", "4": "d"})


class RowsTest(unittest.TestCase):
    def test_pages_of_300_and_meta(self):
        items = [item("N%04d" % i, i) for i in range(650)]
        st = rdir.Stats()
        out = rdir.rows(CAT, items, {}, TODAY, TODAY + "T01:00:00Z", st=st)
        self.assertEqual(list(out), [CAT + "/directory/1", CAT + "/directory/2", CAT + "/directory/3", CAT + "/directory"])
        p1 = out[CAT + "/directory/1"].value
        self.assertEqual(set(p1), {"page", "pages", "total", "generated_at", "entries"})
        self.assertEqual((p1["page"], p1["pages"], p1["total"], len(p1["entries"])), (1, 3, 650, 300))
        self.assertEqual(len(out[CAT + "/directory/3"].value["entries"]), 50)
        self.assertEqual(out[CAT + "/directory"].value, {"pages": 3, "total": 650, "generated_at": TODAY + "T01:00:00Z"})
        self.assertEqual((st.total, st.pages, st.state), (650, 3, "changed"))

    def test_generated_at_never_changes_a_hash(self):
        items = [item("A")]
        a = rdir.rows(CAT, items, {}, TODAY, "t1")
        b = rdir.rows(CAT, items, {}, TODAY, "t2")
        self.assertEqual({k: v.hash_basis for k, v in a.items()}, {k: v.hash_basis for k, v in b.items()})

    def test_shrinking_deletes_pages_past_the_end(self):
        stored = {CAT + "/directory/%d" % n: {"doc_hash": "x", "updated_at": "2026-12-19T00:00:00Z"} for n in (1, 2, 3)}
        out = rdir.rows(CAT, [item("A")], stored, TODAY, "t")
        self.assertIsNone(out[CAT + "/directory/2"])
        self.assertIsNone(out[CAT + "/directory/3"])
        self.assertIsNotNone(out[CAT + "/directory/1"])

    def test_changed_twice_in_a_day_waits_for_tomorrow(self):
        stored = {CAT + "/directory": {"doc_hash": "old", "updated_at": TODAY + "T00:10:00Z"}}
        st = rdir.Stats()
        self.assertEqual(rdir.rows(CAT, [item("A")], stored, TODAY, "t", st=st), {})
        self.assertEqual(st.state, "deferred")
        stored[CAT + "/directory"]["updated_at"] = "2026-12-19T23:00:00Z"
        self.assertTrue(rdir.rows(CAT, [item("A")], stored, TODAY, "t"))

    def test_unchanged_today_is_same(self):
        items = [item("A")]
        stored = {CAT + "/directory": {"doc_hash": ri.sha1(ri._json(items)), "updated_at": TODAY + "T00:10:00Z"}}
        st = rdir.Stats()
        self.assertTrue(rdir.rows(CAT, items, stored, TODAY, "t", st=st))
        self.assertEqual(st.state, "same")

    def test_empty_directory_is_a_failed_read(self):
        st = rdir.Stats()
        self.assertEqual(rdir.rows(CAT, [], {CAT + "/directory/1": {"doc_hash": "x"}}, TODAY, "t", st=st), {})
        self.assertEqual(st.state, "empty")


class SyncDirectoryTest(unittest.TestCase):
    def setUp(self):
        self.d1 = FakeD1()
        self.reg = {}

    def tearDown(self):
        for c in self.d1.dbs.values():
            c.close()

    def run_sync(self, rs, now=T0, **kw):
        def save(reg):
            self.reg = reg
        return sr.sync(CAT, self.d1, now=now, rows=rs, registry=self.reg, save_registry=save, log=lambda *_: None, **kw)

    def stored(self, key):
        got = self.d1.q("SELECT doc FROM ref_index WHERE category = ?", (key,))
        return json.loads(got[0][0]) if got else None

    def test_single_institution_award_is_in_no_page_directory_or_featured_list(self):
        rs = rows(2) + [prog(programme_id="portal", programme_name="Dean's Award",
                             source_mechanism="university_portal", scope="institution_students")]
        st = self.run_sync(rs)
        page = self.stored(CAT + "/directory/1")
        self.assertEqual([(e["name"], e["slug"]) for e in page["entries"]],
                         [("Programme Number A Fellowship", "programme-number-a-fellowship"),
                          ("Programme Number B Fellowship", "programme-number-b-fellowship")])
        self.assertEqual(self.stored(CAT + "/directory")["total"], 2)
        feat = self.stored(CAT + "/featured")
        self.assertEqual([e["slug"] for e in feat["entries"]],
                         ["programme-number-a-fellowship", "programme-number-b-fellowship"])
        self.assertEqual(st.artifact_lines(CAT)[1], "directory fellowships: total=2 pages=1 written=2 state=changed")
        self.assertNotIn("programme:portal", {r[0] for r in self.d1.q("SELECT id FROM programme_ref")})

    def test_entrance_award_is_in_the_directory_with_a_page_but_never_featured(self):
        rs = rows(2) + [prog(programme_id="entry", programme_name="Entrance Scholarship", scope="institution_entrants")]
        self.run_sync(rs)
        page = self.stored(CAT + "/directory/1")
        entry = next(e for e in page["entries"] if e["name"] == "Entrance Scholarship")
        self.assertEqual((entry["slug"], entry.get("own")), ("entrance-scholarship", True))
        feat = self.stored(CAT + "/featured")
        self.assertEqual([e["slug"] for e in feat["entries"]],
                         ["programme-number-a-fellowship", "programme-number-b-fellowship"])
        self.assertIn("programme:entry", {r[0] for r in self.d1.q("SELECT id FROM programme_ref")})

    def test_second_run_same_day_writes_nothing_then_a_change_waits_a_day(self):
        self.run_sync(rows(3))
        st = self.run_sync(rows(3), now=T0 + timedelta(hours=1))
        self.assertEqual((st.est, st.directory_written, st.directory.state), (0, 0, "same"))
        st = self.run_sync(rows(4), now=T0 + timedelta(hours=6))
        self.assertEqual((st.directory_written, st.directory.state), (0, "deferred"))
        self.assertEqual(self.stored(CAT + "/directory")["total"], 3)
        st = self.run_sync(rows(4), now=T0 + timedelta(days=1))
        self.assertEqual((st.directory.state, self.stored(CAT + "/directory")["total"]), ("changed", 4))
        self.assertEqual(st.directory_written, 2)

    def test_dry_run_prints_artifact_lines(self):
        st = sr.sync(CAT, None, dry_run=True, now=T0, rows=rows(3), registry={}, save_registry=lambda r: None,
                     log=lambda *_: None)
        f, d = st.artifact_lines(CAT)
        self.assertTrue(f.startswith("featured fellowships: candidates=3 chosen=3 famous=0 with_logo=0 experienced=0 by_region="))
        self.assertEqual(d, "directory fellowships: total=3 pages=1 written=2 state=changed")


if __name__ == "__main__":
    unittest.main()
