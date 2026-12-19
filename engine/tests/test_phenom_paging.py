"""Phenom search paging: a country read is COMPLETE only when the site's own count is
reached (never "close enough"); the page cap is ours and grows with the site's count;
jobs posted at the same moment that swap places across page boundaries are collected by
a second pass or by reading the facet cells; a country named by two labels is read under
both; a count that moves while reading is tolerated only slightly (offline fake site)."""
import json
import os
import sys
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402

TOKEN = "careers.acme.com|us/en"
USA, US = "United States of America", "United States"


def make_job(i, country=USA, category="Engineering"):
    return {"jobId": "R-{}".format(i), "reqId": "R-{}".format(i), "jobSeqNo": "SEQ{}".format(i),
            "title": "Software Engineer {}".format(i), "country": country, "category": category,
            "location": "Austin, Texas, {}".format(country), "postedDate": "2026-12-01T00:00:00.000+0000",
            "applyUrl": "https://acme.wd5.myworkdayjobs.com/Acme/job/R-{}/apply".format(i)}


class FakeSearch:
    """A Phenom search page that ignores ``size`` (10 jobs a page), filters by qcountry and
    category, and can drift: the first request for each offset after the first page repeats
    its own first job in place of its last (jobs posted at the same moment swapping places
    across a page boundary: one job repeats, one is missed)."""

    def __init__(self, jobs, page=10, drift=False, total_shift=None):
        self.jobs, self.page, self.drift = jobs, page, drift
        self.total_shift = total_shift or (lambda n: 0)     # n-th request -> change of totalHits
        self.requests = []
        self.seen_offsets = set()

    def __call__(self, url, **kw):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.requests.append(q)
        pool = [j for j in self.jobs if (not q.get("category") or j["category"] == q["category"])]
        facet_country = {}
        for j in pool:
            facet_country[j["country"]] = facet_country.get(j["country"], 0) + 1
        sel = [j for j in pool if j["country"] == q.get("qcountry")]
        cats = {}
        for j in sel:
            cats[j["category"]] = cats.get(j["category"], 0) + 1
        off = int(q.get("from", 0))
        key = (q.get("qcountry"), q.get("category"), off)
        page = sel[off:off + self.page]
        if self.drift and off and key not in self.seen_offsets and page:
            page = page[:-1] + [page[0]]
        self.seen_offsets.add(key)
        total = len(sel) + self.total_shift(len(self.requests))
        ers = {"status": 200, "hits": len(page), "totalHits": total,
               "data": {"jobs": page, "aggregations": [
                   {"field": "country", "value": facet_country},
                   {"field": "category", "value": cats}]}}
        html = "<script>phApp.ddo = {};</script>".format(json.dumps({"eagerLoadRefineSearch": ers}))
        return 200, html, None


def read(site, **overrides):
    overrides.setdefault("PHENOM_COUNTRIES", ("US",))
    patches = [mock.patch.object(boards, "_request", site),
               mock.patch.object(boards, "_phenom_sitemaps", lambda host: [])]
    patches += [mock.patch.object(boards, k, v) for k, v in overrides.items()]
    for p in patches:
        p.start()
    try:
        return boards.list_board("phenom", TOKEN)
    finally:
        for p in reversed(patches):
            p.stop()


class PageCapTest(unittest.TestCase):
    def test_our_own_page_cap_grows_with_the_sites_count(self):
        site = FakeSearch([make_job(i) for i in range(95)])
        r = read(site, PHENOM_MAX_PAGES=3)       # 10 pages are needed
        self.assertEqual((r.count, r.scopes), (95, {"US": "complete"}))
        self.assertFalse(r.truncated)
        self.assertEqual(len(site.requests), 10)

    def test_the_hard_ceiling_ends_a_read_as_partial_never_complete(self):
        site = FakeSearch([make_job(i) for i in range(95)])
        r = read(site, PHENOM_MAX_PAGES=3, PHENOM_HARD_MAX_PAGES=4)
        self.assertTrue(r.truncated)
        self.assertEqual(r.scopes, {"US": "partial"})
        self.assertEqual((r.count, r.extra["deferred"], r.extra["deferred_reason"]), (40, 55, "page_cap"))
        self.assertEqual(len(site.requests), 4)


class DriftTest(unittest.TestCase):
    def test_a_second_pass_collects_a_small_shortage(self):
        site = FakeSearch([make_job(i) for i in range(25)], drift=True)   # pass 1 misses 2
        r = read(site)
        self.assertEqual((r.count, r.scopes), (25, {"US": "complete"}))
        self.assertEqual(r.extra["search_passes"], 2)
        self.assertNotIn("partitioned_cells", r.extra)

    def test_a_big_shortage_is_read_cell_by_cell(self):
        cats = ["A", "B", "C", "D", "E", "F", "G", "H"]
        jobs = [make_job(i, category=cats[i % 8]) for i in range(80)]    # cells of 10
        site = FakeSearch(jobs, drift=True)                              # pass 1 misses 7
        r = read(site)
        self.assertEqual((r.count, r.scopes), (80, {"US": "complete"}))
        self.assertEqual(r.extra["partitioned_cells"], 8)
        self.assertEqual({q.get("category") for q in site.requests if q.get("category")}, set(cats))

    def test_a_filter_the_site_ignores_leaves_the_read_partial(self):
        jobs = [make_job(i, category="A" if i % 2 else "B") for i in range(60)]
        site = FakeSearch(jobs, drift=True)
        orig = site

        def ignore_category(url, **kw):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            q.pop("category", None)
            base = url.split("?")[0] + "?" + urllib.parse.urlencode(q)
            return orig(base, **kw)
        r = read(ignore_category)
        self.assertEqual(r.scopes, {"US": "partial"})
        self.assertEqual(r.extra["deferred_reason"], "paging_short")
        self.assertLess(r.count, 60)

    def test_an_exact_count_is_complete_on_the_first_pass(self):
        site = FakeSearch([make_job(i) for i in range(30)])
        r = read(site)
        self.assertEqual((r.count, r.scopes, r.extra["search_passes"]), (30, {"US": "complete"}, 1))
        self.assertEqual(len(site.requests), 3)


class LabelTest(unittest.TestCase):
    def test_a_country_named_by_two_labels_is_read_under_both(self):
        jobs = [make_job(i) for i in range(12)] + [make_job(100 + i, country=US) for i in range(3)]
        site = FakeSearch(jobs)
        r = read(site)
        self.assertEqual((r.count, r.extra["scope_reads"]["US"]["site_total"], r.scopes),
                         (15, 15, {"US": "complete"}))
        self.assertEqual(r.extra["country_labels_read"], sorted([USA.lower(), US.lower()]))

    def test_the_second_label_failing_to_read_leaves_the_country_partial(self):
        jobs = [make_job(i) for i in range(12)] + [make_job(100 + i, country=US) for i in range(3)]
        site = FakeSearch(jobs)

        def refuse_second(url, **kw):
            if dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)).get("qcountry") == US:
                return 403, None, "http_403"
            return site(url, **kw)
        r = read(refuse_second)
        self.assertEqual(r.count, 12)
        self.assertNotEqual(r.scopes["US"], "complete")


class MovingCountTest(unittest.TestCase):
    def test_a_count_that_moves_a_little_is_complete_when_every_job_was_read(self):
        jobs = [make_job(i) for i in range(1000)]
        # One job is removed after the first page: totalHits 1000 -> 999, every page read to its end.
        site = FakeSearch(jobs, page=100, total_shift=lambda n: 0 if n == 1 else -1)
        r = read(site)
        self.assertEqual((r.count, r.scopes), (1000, {"US": "complete"}))
        self.assertEqual(r.extra["search_total_moved"], [1000, 999])

    def test_a_count_that_moves_a_lot_is_never_complete(self):
        jobs = [make_job(i) for i in range(100)]
        site = FakeSearch(jobs, page=10, total_shift=lambda n: -2 * n)     # keeps moving
        r = read(site)
        self.assertNotEqual(r.scopes["US"], "complete")

    def test_a_site_that_reports_less_than_it_lists_is_partial_only_when_short(self):
        # The site's count (30) is above what its pages hold (25): never complete.
        jobs = [make_job(i) for i in range(25)]
        site = FakeSearch(jobs, total_shift=lambda n: 5)
        r = read(site)
        self.assertEqual(r.scopes, {"US": "partial"})
        self.assertEqual(r.extra["deferred"], 5)


if __name__ == "__main__":
    unittest.main()
