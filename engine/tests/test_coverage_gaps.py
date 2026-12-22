import json
import os
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import lifecycle  # noqa: E402
from pipeline import coverage  # noqa: E402
from tests.liveness import lake  # noqa: E402

TODAY = date(2026, 12, 6)
RECENT = "2026-12-01T00:00:00+00:00"


def setUpModule():
    """The served check reads its own clock: it is pinned to TODAY like the rows' dates."""
    clock = mock.patch.object(coverage.ps, "_today", lambda: TODAY.isoformat())
    clock.start()
    unittest.addModuleCleanup(clock.stop)


def item(**kw):
    base = {"name": "Chevening Scholarships", "organiser": "FCDO", "category": "scholarships",
            "domain": "chevening.org", "extra_domains": [], "aliases": ["Chevening"],
            "opens_month": 8, "closes_month": 11, "cycle_basis": "official_page", "region": "international"}
    base.update(kw)
    return base


def row(url="https://www.chevening.org/apply", **kw):
    r = {"record_type": "programme", "category": "scholarship", "programme_name": "Chevening Scholarships",
         "official_url": url, "application_url": url, "programme_status": "open", "deadline": "2026-12-20",
         "last_checked_at": RECENT, "is_live": True}
    r.update(kw)
    return lake(r, TODAY)


def gap(it, rows):
    return coverage.classify(it, rows, TODAY)["gap"], coverage.classify(it, rows, TODAY)["reason"]


class GapClassTest(unittest.TestCase):
    def test_served(self):
        self.assertEqual(gap(item(), [row()])[0], "served")

    def test_served_upcoming_is_explicit(self):
        r = row(programme_status="upcoming", deadline="2027-11-20")
        g, why = gap(item(), [r])
        self.assertEqual(g, "served")
        self.assertIn("upcoming", why)

    def test_missing_and_junk_ignored(self):
        self.assertEqual(gap(item(), [])[0], "missing")
        junk = row(hidden_reason="source_removed")
        self.assertEqual(gap(item(), [junk])[0], "missing")

    def test_hidden_aggregator_only(self):
        r = row("https://unstop.com/p/chevening")
        it = item(domain="unstop.com")  # matched via an aggregator link only
        g, why = gap(it, [r])
        self.assertEqual(g, "hidden")
        self.assertIn("aggregator_only", why)

    def test_blocked(self):
        r = row(is_live=False, read_blocked="http_403")
        r = lake(dict(r, lifecycle="closed", lifecycle_reason="source_removed"))
        r2 = row(read_blocked="http_429")
        from core import lifecycle
        lifecycle.transition(r2, lifecycle.NEEDS_CONFIRMATION, RECENT, reason="not_reconfirmed")
        r2["deadline"] = "2020-01-01"  # not served: past deadline
        r2["programme_status"] = "closed"
        self.assertEqual(gap(item(), [r])[0], "blocked")

    def test_stale_unserved_old_check(self):
        r = row(last_checked_at="2026-10-01T00:00:00+00:00", hidden_reason="closed_deadline_passed",
                deadline="2026-11-01")
        r = lake(dict(r, lifecycle="open"))
        g, why = gap(item(), [r])
        self.assertEqual(g, "stale")

    def test_stale_served_unverified_flag(self):
        r = lake(dict(row(), lifecycle="unverified", verification_flag="verification_expired"))
        self.assertEqual(gap(item(), [r])[0], "stale")

    def test_wrong_link_dates_no_deadline(self):
        self.assertEqual(gap(item(), [row("https://www.other.org/chevening", programme_name="Chevening")])[0],
                         "missing")  # no domain match at all
        r = row()
        r["application_url"] = "https://apply.example.com/x"  # separate apply portal: fine
        self.assertEqual(gap(item(), [r])[0], "served")
        r = row()
        r["official_url"] = "https://www.other.org/chevening"  # served main link off-domain
        self.assertEqual(gap(item(), [r]), ("wrong", "wrong:link"))
        self.assertEqual(gap(item(), [row(deadline="2027-06-30")]), ("wrong", "wrong:dates"))
        self.assertEqual(gap(item(), [row(deadline=None)]), ("wrong", "wrong:no_deadline"))

    def test_wrong_exemptions(self):
        self.assertEqual(gap(item(), [row(deadline=None, programme_status="rolling")])[0], "served")
        self.assertEqual(gap(item(cycle_basis="approx"), [row(deadline="2027-06-30")])[0], "served")
        self.assertEqual(gap(item(closes_month=None), [row(deadline=None)])[0], "served")
        self.assertEqual(gap(item(closes_month=1), [row(deadline="2026-12-31")])[0], "served")  # +-1, wraps

    def test_closed(self):
        r = lake(dict(row(), lifecycle="closed", lifecycle_reason="deadline_passed", programme_status="closed",
                      deadline="2026-11-20", hidden_reason="closed_deadline_passed"))
        g, why = gap(item(), [r])
        self.assertEqual(g, "closed")
        self.assertIn("deadline_passed", why)

    def test_closed_but_upcoming_twin_is_served(self):
        closed = lake(dict(row(), lifecycle="closed", programme_status="closed", deadline="2026-11-20"))
        nxt = row(programme_status="upcoming", deadline="2027-11-20")
        self.assertEqual(gap(item(), [closed, nxt])[0], "served")

    def test_withheld_other_reason(self):
        r = row(link_quality=["link_dead"])
        self.assertEqual(gap(item(), [r])[0], "withheld")


class PercentTest(unittest.TestCase):
    def test_region_category_pct(self):
        items = [item(name="A", aliases=[], domain="a.org"), item(name="B", aliases=[], domain="b.org"),
                 item(name="C", aliases=[], domain="c.org", region="india", category="research"),
                 item(name="I", aliases=[], domain="co.com", region="us", category="internships")]
        rows = {"scholarships": [row("https://a.org/x", programme_name="A"),
                                 lake(dict(row("https://b.org/x", programme_name="B"), lifecycle="closed"))],
                "research": [], "internships": [{"title": "I intern", "url": "https://co.com/j/1"}]}
        res = coverage.evaluate(items, rows, TODAY)
        p = coverage.percentages(res)
        self.assertEqual(p["international"]["scholarships"]["pct"], 50.0)
        self.assertEqual(p["international"]["scholarships"]["tracked_pct"], 100.0)
        self.assertEqual(p["india"]["research"]["pct"], 0.0)
        self.assertEqual(p["us"]["internships"]["pct"], 100.0)
        self.assertEqual(coverage.compact(p)["international"]["scholarships"], [1, 2, 2])
        md = coverage.render_markdown(res, p)
        self.assertIn("### closed (1)", md)
        self.assertIn("### missing (1)", md)


class OwnerCategoryTest(unittest.TestCase):
    """A must-have withheld only because another category owns the programme is judged where it is served."""

    def setUp(self):
        self.it = item(name="CERN Summer Student Programme", aliases=[], domain="home.cern", category="research",
                       closes_month=None)
        self.dup = row("https://home.cern/summer-student-programme/", category="research",
                       programme_name="CERN Summer Student Programme", duplicate_of_category="fellowship")
        lifecycle.transition(self.dup, lifecycle.HIDDEN, RECENT, reason="duplicate_other_category")
        self.alone = coverage.classify(self.it, [self.dup], TODAY)["gap"]

    def owner_row(self, **kw):
        return row("https://home.cern/summer-student-programme/", category="fellowship",
                   programme_name="CERN Summer Student Programme", **kw)

    def test_served_in_owner_category(self):
        res = coverage.evaluate([self.it], {"research": [self.dup], "fellowships": [self.owner_row()]}, TODAY)[0]
        self.assertEqual(res["gap"], "served")
        self.assertEqual(res["category"], "research")
        self.assertIn("as fellowships", res["reason"])

    def test_owner_not_serving_stays_withheld(self):
        closed = lake(dict(self.owner_row(), lifecycle="closed"))
        res = coverage.evaluate([self.it], {"research": [self.dup], "fellowships": [closed]}, TODAY)[0]
        self.assertEqual(res["gap"], self.alone)
        self.assertNotIn("as fellowships", res["reason"])

    def test_owner_category_absent_stays_withheld(self):
        res = coverage.evaluate([self.it], {"research": [self.dup]}, TODAY)[0]
        self.assertEqual(res["gap"], self.alone)


class ServedElsewhereTest(unittest.TestCase):
    """A must-have with no row in its own category counts where another programme category serves it."""

    def setUp(self):
        self.it = item(name="Fulbright U.S. Student Program", aliases=[], domain="fulbrightprogram.org",
                       category="scholarships", closes_month=None)

    def test_served_in_another_category(self):
        fel = row("https://fulbrightprogram.org/student", category="fellowship", programme_name="Fulbright U.S. Student Program")
        res = coverage.evaluate([self.it], {"scholarships": [], "fellowships": [fel]}, TODAY)[0]
        self.assertEqual(res["gap"], "served")
        self.assertEqual(res["category"], "scholarships")
        self.assertIn("as fellowships", res["reason"])

    def test_same_domain_other_programme_does_not_count(self):
        other = row("https://fulbrightprogram.org/specialist", category="fellowship", programme_name="Specialist Program Roster")
        res = coverage.evaluate([self.it], {"scholarships": [], "fellowships": [other]}, TODAY)[0]
        self.assertEqual(res["gap"], "missing")

    def test_closed_elsewhere_stays_missing(self):
        fel = lake(dict(row("https://fulbrightprogram.org/student", category="fellowship",
                            programme_name="Fulbright U.S. Student Program"), lifecycle="closed"))
        res = coverage.evaluate([self.it], {"scholarships": [], "fellowships": [fel]}, TODAY)[0]
        self.assertEqual(res["gap"], "missing")


class LoaderTest(unittest.TestCase):
    def test_region_and_legacy_files(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "fellowships.json"), "w") as f:
                json.dump([{"name": "X", "org": "O", "domain": "x.org"}], f)
            legacy = coverage.load_benchmarks(d)
            self.assertEqual((legacy[0]["region"], legacy[0]["category"], legacy[0]["organiser"]),
                             ("all", "fellowships", "O"))
            with open(os.path.join(d, "india.json"), "w") as f:
                json.dump({"region": "india", "updated": "2026-12-01", "items": [
                    {"name": "Y", "organiser": "P", "category": "research", "domain": "y.in",
                     "opens_month": 13, "closes_month": 3}]}, f)
            new = coverage.load_benchmarks(d)  # region files win; legacy ignored
            self.assertEqual([(i["name"], i["region"], i["opens_month"], i["closes_month"]) for i in new],
                             [("Y", "india", None, 3)])
            self.assertEqual(coverage.load_benchmarks(d, region="us"), [])


if __name__ == "__main__":
    unittest.main()


class SharedDomainTest(unittest.TestCase):
    def test_items_sharing_a_domain_need_a_name_match(self):
        from pipeline import coverage as cov
        a = {"name": "Post Matric Scholarship for SC", "domain": "socialjustice.gov.in", "category": "scholarships"}
        b = {"name": "PM YASASVI", "domain": "socialjustice.gov.in", "category": "scholarships"}
        cov.mark_shared_domains([a, b])
        r = {"programme_name": "Post Matric Scholarship for SC students",
             "official_url": "https://socialjustice.gov.in/schemes/pms"}
        self.assertEqual(len(cov.match(a, [r])), 1)
        self.assertEqual(len(cov.match(b, [r])), 0)
        c = {"name": "Goldwater", "domain": "goldwaterscholarship.gov", "category": "scholarships"}
        cov.mark_shared_domains([c])
        self.assertEqual(len(cov.match(c, [{"title": "x", "url": "https://goldwaterscholarship.gov/"}])), 1)
