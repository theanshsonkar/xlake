import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import ref_index as ri  # noqa: E402
from pipeline import ref_summary as rs  # noqa: E402
from pipeline import sync_ref_d1 as sr  # noqa: E402
from tests.test_ref_index import CAT, NOW, Store, entries, entry  # noqa: E402
from tests.test_sync_ref_d1 import FakeD1, T0, rows  # noqa: E402

TODAY = "2026-12-19"
FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "ref_summary.json")


def e(i, **kw):
    d = {"slug": "p-%04d" % i, "id": "programme:%d" % i, "title": "Programme %d" % i, "org": "Org", "state": "open",
         "predicted": False, "deadline": None, "opens": None, "country": None, "level": [], "indexable": True,
         "lastmod": "2026-12-10", "last_confirmed": "2026-12-10"}
    d.update(kw)
    return d


def hubs(s, kind):
    return {h["key"]: h["n"] for h in s["hubs"] if h["kind"] == kind}


class SummaryTest(unittest.TestCase):
    def test_fixture_golden(self):
        # The same fixture and answer are checked by the API's mirror (xlake-frontend mcp/test/refSummary.test.ts).
        with open(FIXTURE, encoding="utf-8") as f:
            fx = json.load(f)
        self.assertEqual(rs.build(fx["entries"], fx["today"], fx["generation"]), fx["summary"])

    def test_counts_only_linkable(self):
        s = rs.build([e(1), e(2, state="upcoming"), e(3, state="closed"), e(4, indexable=False), e(5, title=" "),
                      e(6, title=None), e(7, indexable=1)], TODAY)
        self.assertEqual(s["counts"], {"programmes": 3, "open": 1, "upcoming": 1, "closed": 1})
        self.assertEqual(s["total"], 7)

    def test_deadline_days_open_confirmed_in_window(self):
        s = rs.build([e(1, deadline="2026-12-19"), e(2, deadline="2026-12-31T23:00:00Z"), e(3, deadline="2026-12-18"),
                      e(4, deadline="2026-12-20", predicted=True), e(5, deadline="2026-12-20", state="upcoming"),
                      e(6, deadline="2027-03-21"), e(7, deadline="2027-03-22"), e(8, deadline="soon")], TODAY)
        self.assertEqual(s["deadline_days"], {"2026-12-19": 1, "2026-12-31": 1, "2027-03-21": 1})  # day 92 in, 93 out

    def test_hubs_open_opening_soon_closing_countries(self):
        es = [e(1), e(2, deadline="2027-01-05"), e(3, deadline="2027-07-31"), e(4, deadline="2026-12-01"),
              e(5, deadline="2027-01-09", predicted=True),
              e(6, state="upcoming", opens="2026-12-19", country="us"), e(7, state="upcoming", opens="2027-03-19"),
              e(8, state="upcoming", opens="2027-03-20"), e(9, state="upcoming", opens="2026-12-18"),
              e(10, country=" IN "), e(11, state="listed", country="IN", last_confirmed="2026-12-18"),
              e(12, state="closed", country="IN"), e(13, country="India"), e(14, indexable=False, country="IN")]
        s = rs.build(es, TODAY)
        self.assertEqual(hubs(s, "open"), {None: 7})
        self.assertEqual(hubs(s, "opening-soon"), {None: 2})  # day 90 in, day 91 and yesterday out
        self.assertEqual(hubs(s, "closing"), {"2027-01": 1})  # past, predicted and after June 2027 left out
        self.assertEqual(hubs(s, "in"), {"IN": 1, "US": 1})  # open or upcoming, two-letter codes only
        self.assertEqual([h["kind"] for h in s["hubs"]], ["open", "opening-soon", "closing", "in", "in"])

    def test_closing_window_is_seven_months(self):
        self.assertEqual(rs.closing_months("2026-12-19"),
                         ["2026-12", "2027-01", "2027-02", "2027-03", "2027-04", "2027-05", "2027-06"])

    def test_hub_lastmod_is_newest_member(self):
        s = rs.build([e(1, lastmod="2026-12-01"), e(2, lastmod="2026-12-09"), e(3, lastmod=None)], TODAY)
        self.assertEqual(hubs(s, "open"), {None: 3})
        self.assertEqual(s["hubs"][0]["lastmod"], "2026-12-09")
        self.assertEqual(s["lastmod"], "2026-12-09")

    def test_served_status_guard(self):
        self.assertEqual(rs.served_status(e(1, state="listed", last_confirmed="2026-12-05"), TODAY), "listed")
        self.assertEqual(rs.served_status(e(1, state="listed", last_confirmed="2026-12-04"), TODAY), "recheck_due")
        self.assertEqual(rs.served_status(e(1, state="listed", last_confirmed=None), TODAY), "recheck_due")
        self.assertEqual(rs.served_status(e(1, state="unverified"), TODAY), "recheck_due")
        self.assertEqual(rs.served_status(e(1, state=" open "), TODAY), "open")

    def test_soon_candidates_bounded_soonest_first_with_organisers(self):
        es = [e(i, deadline="2027-01-%02d" % (1 + i % 28), org=None if i < 25 else "Org") for i in range(60)]
        s = rs.build(es, TODAY)
        soon = s["soon"]
        self.assertLessEqual(len(soon), 2 * rs.HIGHLIGHT_SOON)
        self.assertEqual([x["deadline"] for x in soon], sorted(x["deadline"] for x in soon))
        self.assertGreaterEqual(sum(1 for x in soon if x["org"]), rs.HIGHLIGHT_SOON)
        firsts = sorted(es, key=lambda x: (x["deadline"], x["slug"]))[:rs.HIGHLIGHT_SOON]
        self.assertTrue({x["slug"] for x in firsts} <= {x["slug"] for x in soon})

    def test_recent_candidates_latest_first_ties_by_title(self):
        es = [e(i, title="T %02d" % (40 - i), last_confirmed="2026-12-%02d" % (1 + i % 3)) for i in range(40)]
        es.append(e(99, state="closed", last_confirmed="2026-12-18"))
        s = rs.build(es, TODAY)
        self.assertEqual(len(s["recent"]), rs.HIGHLIGHT_RECENT)
        self.assertEqual({x["last_confirmed"] for x in s["recent"]}, {"2026-12-03"})
        titles = [x["title"] for x in s["recent"]]
        self.assertEqual(titles, sorted(titles))
        self.assertEqual(s["confirmed_fresh"], 40)

    def test_stable_whatever_the_entry_order(self):
        with open(FIXTURE, encoding="utf-8") as f:
            fx = json.load(f)
        a = rs.build(fx["entries"], TODAY, "g")
        b = rs.build(list(reversed(fx["entries"])), TODAY, "g")
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))


def derive(today=TODAY):
    return lambda es, gen: {ri.summary_key(CAT): rs.build(es, today, gen)}


class SummaryRowTest(unittest.TestCase):
    def test_written_after_the_manifest_and_names_its_generation(self):
        s = Store()
        ip = ri.plan(CAT, entries(300), s.stored(), NOW, derive=derive())
        keys = [k for _, k, _, _ in ip.order(CAT)]
        self.assertLess(keys.index(ri.manifest_key(CAT)), keys.index(ri.summary_key(CAT)))
        s.apply(ip)
        summ = json.loads(s.rows[ri.summary_key(CAT)]["doc"])
        self.assertEqual(summ["generation"], s.rows[ri.manifest_key(CAT)]["doc_hash"])
        self.assertEqual(summ["counts"]["programmes"], 300)

    def test_unchanged_summary_is_not_rewritten_a_new_day_rewrites_only_it(self):
        s = Store()
        s.apply(ri.plan(CAT, entries(300), s.stored(), NOW, derive=derive()))
        same = ri.plan(CAT, entries(300), s.stored(), NOW, derive=derive())
        self.assertFalse(same.changed)
        nxt = ri.plan(CAT, entries(300), s.stored(), NOW, derive=derive("2026-12-20"))
        self.assertEqual(([k for _, k, _, _ in nxt.order(CAT)], nxt.rows()),
                         ([ri.summary_key(CAT)], {"inserts": 0, "upserts": 1, "deletes": 0}))

    def test_summary_is_never_deleted_as_a_stale_part(self):
        s = Store()
        s.apply(ri.plan(CAT, entries(300), s.stored(), NOW, derive=derive()))
        ip = ri.plan(CAT, entries(300, start=9000), s.stored(), NOW)
        self.assertNotIn(ri.summary_key(CAT), ip.deletes)

    def test_derived_keys_are_checked(self):
        for bad in ("other/summary", CAT + "/part/x", ri.manifest_key(CAT)):
            with self.assertRaises(ValueError):
                ri.plan(CAT, entries(3), {}, NOW, derive=lambda es, gen, k=bad: {k: 1})


class SyncSummaryTest(unittest.TestCase):
    def setUp(self):
        self.d1 = FakeD1()

    def run_sync(self, rs_, **kw):
        st = sr.Stats()
        sr.sync("fellowships", self.d1, rows=rs_, registry={"ids": {}}, save_registry=lambda r: None,
                now=T0, stats=st, log=lambda *_: None, **kw)
        return st

    def summary(self):
        r = self.d1.q("SELECT doc FROM ref_index WHERE category = 'fellowships/summary'")
        return json.loads(r[0][0]) if r else None

    def test_sync_writes_the_summary_and_a_budget_skip_keeps_the_previous_one(self):
        st = self.run_sync(rows(3))
        self.assertEqual(st.summary, "written")
        before = self.summary()
        self.assertEqual(before["counts"]["programmes"], len([d for d in self.d1.index() if d.get("indexable")]))
        rs3 = rows(3)
        rs3[0]["programme_name"] = "Completely New Name Fellowship"
        st = self.run_sync(rs3, max_writes=sr.COST["update"] + 1)
        self.assertEqual((st.index, st.summary), ("skipped_budget", "skipped_budget"))
        self.assertEqual(self.summary(), before)  # still readable, still naming the stored generation
        self.assertEqual(before["generation"], self.d1.q(
            "SELECT doc_hash FROM ref_index WHERE category = 'fellowships/manifest'")[0][0])
        st = self.run_sync(rs3)
        self.assertEqual(st.summary, "written")
        self.assertNotEqual(self.summary()["generation"], before["generation"])
        self.assertIn("summary=written", st.line("fellowships"))


if __name__ == "__main__":
    unittest.main()
