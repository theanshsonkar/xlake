import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import ref_index as ri  # noqa: E402
from pipeline import sync_ref_d1 as sr  # noqa: E402
from pipeline import turso  # noqa: E402
from tests.test_sync_ref_d1 import FakeD1, T0, rows  # noqa: E402

CAT = "scholarships"
NOW = "2026-12-19T03:30:00Z"


def entry(i, **kw):
    """An index entry of realistic size (~580 bytes, like the live scholarships index)."""
    e = {"slug": "example-foundation-scholarship-%05d" % i, "id": "programme:%040x" % i,
         "title": "The Example Foundation International Scholarship Programme %d" % i,
         "org": "Example Foundation for Education %d" % i, "logo": "https://www.example-%d.org/static/logo.png" % i,
         "state": "open", "predicted": False, "last_confirmed": "2026-12-18", "deadline": "2027-03-15",
         "opens": None, "country": "IN", "level": ["undergraduate", "masters"], "indexable": True,
         "lastmod": "2026-12-19", "withheld": False, "tech": i % 3 == 0, "audience": "student",
         "experience_required": None}
    e.update(kw)
    return e


def entries(n, start=0):
    return [entry(i) for i in range(start, start + n)]


class Store:
    """The ref_index table as a dict, applying an IndexPlan in its order."""

    def __init__(self):
        self.rows = {}
        self.ops = []

    def apply(self, ip, now=NOW, stop_after=None):
        for i, (op, key, doc, h) in enumerate(ip.order(CAT)):
            if stop_after is not None and i >= stop_after:
                return
            self.ops.append((op, key))
            if op == "put":
                self.rows[key] = {"doc": doc, "doc_hash": h, "updated_at": now}
            else:
                self.rows.pop(key, None)

    def stored(self):
        """What sync_ref_d1.read_index_rows returns: docs only for the manifest."""
        return {k: {"doc_hash": r["doc_hash"], "updated_at": r["updated_at"],
                    "doc": r["doc"] if k == ri.manifest_key(CAT) else None} for k, r in self.rows.items()}

    def sync(self, es, now=NOW):
        ip = ri.plan(CAT, es, self.stored(), now)
        self.apply(ip, now)
        return ip

    def parts(self):
        return {k for k in self.rows if k.startswith(CAT + "/part/")}


class PartitionTest(unittest.TestCase):
    def test_parts_bounded_and_in_slug_order(self):
        es = entries(2040)
        parts = ri.partition(es, [])
        self.assertEqual([e for _, p in parts for e in p], es)
        self.assertEqual(parts[0][0], "")
        for first, p in parts:
            self.assertEqual(first if first else p[0]["slug"], p[0]["slug"])
            self.assertLessEqual(len(ri._json(p).encode()), ri.MAX_PART_BYTES)
            self.assertLessEqual(len(p), ri.MAX_PART_ENTRIES)
            self.assertGreater(len(ri._json(p).encode()), ri.MAX_PART_BYTES // 4)

    def test_one_change_rewrites_one_part(self):
        s = Store()
        base = entries(2040)
        first = s.sync(base)
        self.assertEqual(len(first.part_writes), len(first.parts))
        for label, es in (("added", sorted(base + [entry(5000, slug="example-foundation-scholarship-01000a")],
                                           key=lambda e: e["slug"])),
                          ("changed", [entry(i, state="closed") if i == 777 else e for i, e in enumerate(base)]),
                          ("removed", base[:500] + base[501:])):
            ip = ri.plan(CAT, es, s.stored(), NOW)
            self.assertEqual(len(ip.part_writes), 1, label)
            self.assertIsNotNone(ip.manifest, label)

    def test_growth_splits_only_the_full_part(self):
        s = Store()
        s.sync(entries(1000))
        before = {p["key"] for p in json.loads(s.rows[ri.manifest_key(CAT)]["doc"])["parts"]}
        # 300 new programmes at the end of the slug range: only the last part changes and splits
        ip = s.sync(entries(1300))
        after = {p["key"] for p in ip.parts}
        self.assertEqual(len(before - after), 1)
        self.assertGreaterEqual(len(after - before), 2)

    def test_shrink_merges_small_neighbours(self):
        s = Store()
        s.sync(entries(2040))
        ip = s.sync(entries(100))
        self.assertEqual(len(ip.parts), 1)

    def test_unchanged_index_writes_nothing(self):
        s = Store()
        s.sync(entries(2040))
        ip = ri.plan(CAT, entries(2040), s.stored(), "2026-12-20T03:30:00Z")
        self.assertFalse(ip.changed)


class WriteOrderTest(unittest.TestCase):
    def test_parts_then_manifest_then_legacy_then_deletes(self):
        s = Store()
        s.sync(entries(300))
        s.sync(entries(300, start=10000))
        ip = ri.plan(CAT, entries(300, start=20000), s.stored(), NOW)
        ops = [(op, k.split("/")[1] if "/" in k else "legacy") for op, k, _, _ in ip.order(CAT)]
        kinds = [k if op == "put" else "delete" for op, k in ops]
        self.assertEqual(kinds, sorted(kinds, key=["part", "manifest", "legacy", "delete"].index))
        self.assertIn("delete", kinds)

    def test_reader_never_sees_a_half_written_generation(self):
        s = Store()
        old = entries(2040)
        s.sync(old)
        new = [entry(i, state="closed") for i in range(2040)]
        ip = ri.plan(CAT, new, s.stored(), "2026-12-20T03:30:00Z")
        for stop in range(len(ip.order(CAT)) + 1):
            t = Store()
            t.rows = {k: dict(v) for k, v in s.rows.items()}
            t.apply(ri.plan(CAT, new, t.stored(), "2026-12-20T03:30:00Z"), "2026-12-20T03:30:00Z", stop_after=stop)
            got = ri.read(CAT, t.rows)
            self.assertIn(got, (old, new), stop)

    def test_stale_parts_kept_one_generation_then_deleted(self):
        s = Store()
        g1 = s.sync(entries(300))
        k1 = {p["key"] for p in g1.parts}
        g2 = s.sync(entries(300, start=10000))
        self.assertTrue(k1 <= s.parts())  # a reader holding generation 1 still finds its parts
        k2 = {p["key"] for p in g2.parts}
        g3 = s.sync(entries(300, start=20000))
        self.assertEqual(s.parts(), k2 | {p["key"] for p in g3.parts})
        self.assertFalse(k1 & s.parts())

    def test_orphan_parts_of_a_stopped_run_are_deleted(self):
        s = Store()
        s.sync(entries(300))
        s.apply(ri.plan(CAT, entries(300, start=10000), s.stored(), NOW), stop_after=1)  # one part, no switch
        orphan = s.parts() - {p["key"] for p in json.loads(s.rows[ri.manifest_key(CAT)]["doc"])["parts"]}
        self.assertEqual(len(orphan), 1)
        ip = s.sync(entries(300, start=20000))
        self.assertIn(orphan.pop(), ip.deletes)


class ReadRuleTest(unittest.TestCase):
    def test_old_single_row_only(self):
        es = entries(3)
        self.assertEqual(ri.read(CAT, {CAT: {"doc": ri._json(es), "doc_hash": "h", "updated_at": "t"}}), es)
        self.assertIsNone(ri.read(CAT, {}))

    def test_newer_wins_tie_goes_to_parts(self):
        s = Store()
        es = entries(3)
        s.sync(es)
        old = [entry(9)]
        s.rows[CAT] = {"doc": ri._json(old), "doc_hash": "x", "updated_at": "2026-12-18T00:00:00Z"}
        self.assertEqual(ri.read(CAT, s.rows), es)
        s.rows[CAT]["updated_at"] = "2026-12-20T00:00:00Z"  # an older engine wrote it after the parts
        self.assertEqual(ri.read(CAT, s.rows), old)

    def test_mixed_generation_falls_back(self):
        s = Store()
        es = entries(3)
        s.sync(es)
        key = next(iter(s.parts()))
        s.rows[key]["doc_hash"] = "another generation"
        self.assertEqual(ri.read(CAT, s.rows), es)  # the legacy row (it fits)
        del s.rows[CAT]
        self.assertIsNone(ri.read(CAT, s.rows))


class SizeTest(unittest.TestCase):
    def test_every_request_bounded_at_10000_entries(self):
        es = entries(10000)
        ip = ri.plan(CAT, es, {}, NOW)
        self.assertEqual(ip.legacy_state, "too_big")
        self.assertIsNone(ip.legacy)
        self.assertLessEqual(len(ip.parts), 100)  # a reader can name them all in one statement
        for op, key, doc, h in ip.order(CAT):
            body = json.dumps({"requests": turso.requests_for(sr.INDEX_SQL, [key, doc, h, NOW])}).encode()
            self.assertLess(len(body), 300_000, key)
            self.assertLess(len(body), turso.MAX_BODY)
            self.assertLess(len((doc or "").encode()), 2_000_000)  # D1 row limit

    def test_legacy_written_only_while_it_fits(self):
        self.assertEqual(ri.plan(CAT, entries(1000), {}, NOW).legacy_state, "written")
        self.assertEqual(ri.plan(CAT, entries(2040), {}, NOW).legacy_state, "too_big")


class SyncBudgetTest(unittest.TestCase):
    """Through sync_ref_d1 on the fake D1: the budget never leaves a half generation."""

    def setUp(self):
        self.d1 = FakeD1()

    def tearDown(self):
        for c in self.d1.dbs.values():
            c.close()

    def run_sync(self, rs, now=T0, **kw):
        return sr.sync("fellowships", self.d1, now=now, rows=rs, registry={}, save_registry=lambda reg: None,
                       log=lambda *_: None, **kw)

    def test_index_over_budget_keeps_previous_generation(self):
        self.run_sync(rows(3))
        before = self.d1.index()
        rs = rows(3)
        rs[0]["programme_name"] = "Completely New Name Fellowship"
        st = self.run_sync(rs, max_writes=sr.COST["update"] + 1)
        self.assertEqual(st.index, "skipped_budget")
        self.assertEqual(self.d1.index(), before)
        st = self.run_sync(rs)
        self.assertEqual(st.index, "changed")
        self.assertIn("Completely New Name Fellowship", [e["title"] for e in self.d1.index()])

    def test_log_line_reports_parts(self):
        st = self.run_sync(rows(3))
        self.assertIn("index_entries=3 index_parts=1 parts_written=1 parts_deleted=0 legacy_index=written"
                      " summary=written", st.line("fellowships"))
        keys = [r[0] for r in self.d1.q("SELECT category FROM ref_index ORDER BY category")]
        self.assertEqual(keys[:4], ["fellowships", "fellowships/directory", "fellowships/directory/1",
                                    "fellowships/featured"])
        self.assertEqual(keys[4], "fellowships/manifest")
        self.assertTrue(keys[5].startswith("fellowships/part/"))
        self.assertEqual(keys[6:], ["fellowships/summary"])


if __name__ == "__main__":
    unittest.main()
