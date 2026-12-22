"""core.careersite / adapters.careersite: an employer careers site read from its sitemap and job
pages. Facts come from the page's own JobPosting block or meta tags; a page is read once; a read
that did not reach every listed job, or cannot number one, closes nothing."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards, careersite as reader  # noqa: E402
from core import careersite  # noqa: E402

HOST = "jobs.acme.com"
APPLY = "https://acme.wd5.myworkdayjobs.com/Acme/job/Austin-TX/Engineer_{}/apply"


def url(n):
    return "https://{}/job/austin/engineer/1/{}".format(HOST, n)


def sitemap(ns, mod="2026-12-01"):
    return "<urlset>{}<url><loc>https://{}/category/x</loc></url></urlset>".format(
        "".join("<url><loc>{}</loc><lastmod>{}</lastmod></url>".format(url(n), mod) for n in ns), HOST)


def meta_page(req, title="Software Engineer"):
    return ('<meta name="job-tbcn-job-title" content="{}"><meta name="job-ats-req-id" content="{}">'
            '<meta name="search-job-apply-url" content="{}">'
            '<dd class="job-description__desc-detail job-detail-location">Austin, TX</dd>'
            ).format(title, req, APPLY.format(req + "-1"))


class ParseTest(unittest.TestCase):
    def test_apply_link_names_the_requisition(self):
        for tail, req in (("R-00190561-1", "R-00190561"), ("JR-212206", "JR-212206"),
                          ("J2451732", "J2451732"), ("REQ-10114148", "REQ-10114148"),
                          ("2644514-1", "2644514")):
            self.assertEqual(careersite.requisition_from_apply(APPLY.format(tail)), req)
        self.assertEqual(careersite.requisition_from_apply("https://x.com/job/a_R1234"), "")

    def test_meta_tags_and_json_ld(self):
        job = careersite.parse_job_page(meta_page("R1001"))
        self.assertEqual((job["title"], job["requisition"], job["location"]),
                         ("Software Engineer", "R1001", "Austin, TX"))
        ld = {"@type": "JobPosting", "title": "Analyst", "datePosted": "2026-12-01",
              "identifier": {"value": "RQ230935"},
              "jobLocation": {"address": {"addressLocality": "Reston", "addressRegion": "VA"}}}
        job = careersite.parse_job_page(
            '<script type="application/ld+json">{}</script>'.format(json.dumps(ld)))
        self.assertEqual((job["requisition"], job["location"]), ("RQ230935", "Reston, VA"))

    def test_location_and_description_from_the_site_softwares_own_markup(self):
        page = ('<meta name="job-tbcn-job-title" content="Engineer">'
                '<meta name="gtm_tbcn_location" content="Brisbane~~Australia">'
                '<div class="ats-description"><p>Build things.</p></div></section>')
        job = careersite.parse_job_page(page)
        self.assertEqual((job["location"], job["description"]), ("Brisbane, Australia", "Build things."))

    def test_a_page_that_states_no_job(self):
        self.assertIsNone(careersite.parse_job_page("<title>Search jobs</title>"))

    def test_sitemap_lists_job_pages_only(self):
        self.assertEqual([u for u, _m in careersite.job_entries(sitemap([1, 2]))], [url(1), url(2)])


class ReadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pages = {url(n): meta_page("R100{}".format(n)) for n in (1, 2, 3, 4)}
        self.listed = [1, 2, 3, 4]
        self.total = 4
        self.asked = []
        for name, value in (("PAGE_INDEX_DIR", self.tmp.name), ("PAGE_BUDGET", 100)):
            p = mock.patch.object(reader, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(reader, "_get", self.get)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(reader.robots, "sitemaps", lambda _u: [])
        p.start()
        self.addCleanup(p.stop)

    def get(self, u):
        self.asked.append(u)
        if u.endswith("/sitemap.xml"):
            return 200, sitemap(self.listed), None
        if u.endswith("/search-jobs"):
            return 200, 'data-total-job-results="{}"'.format(self.total) if self.total else "", None
        page = self.pages.get(u)
        if isinstance(page, int):
            return page, "", "http_{}".format(page)
        return 200, page, None

    def read(self):
        return boards.list_board("careersite", HOST)

    def test_complete_read_then_only_new_pages(self):
        r = self.read()
        self.assertEqual((r.count, r.error, r.truncated, r.coverage()), (4, None, False, {"*"}))
        self.assertEqual(r.postings[0].meta["requisition"], "R1001")
        self.assertEqual(r.postings[0].meta["company_domain"], "acme.com")
        self.asked = []
        self.listed = [1, 2, 3]
        r = self.read()
        self.assertEqual(r.count, 3)  # a job the sitemap dropped is no longer listed
        self.assertEqual([u for u in self.asked if "/job/" in u], [])

    def test_unread_pages_make_the_read_partial(self):
        with mock.patch.object(reader, "PAGE_BUDGET", 3):
            r = self.read()
            self.assertEqual((r.count, r.truncated, r.coverage()), (3, True, frozenset()))
            r = self.read()
        self.assertEqual((r.count, r.truncated), (4, False))

    def test_a_refusal_ends_the_read_and_keeps_what_was_read(self):
        self.pages[url(2)] = 403
        r = self.read()
        self.assertTrue(r.error.startswith("careersite_job_page_http_403"))
        self.assertEqual((r.count, r.coverage()), (2, frozenset()))

    def test_sitemap_shorter_than_the_sites_own_count_is_partial(self):
        self.total = 9
        self.assertEqual(self.read().coverage(), frozenset())

    def test_a_site_that_states_no_count_never_closes_anything(self):
        self.total = None
        r = self.read()
        self.assertEqual((r.count, r.error, r.truncated, r.coverage()), (4, None, True, frozenset()))

    def test_a_sharp_drop_or_nothing_listed_is_a_failure(self):
        self.read()
        for listed in ([1], []):
            self.listed = listed
            r = self.read()
            self.assertTrue(r.error.startswith("careersite_listed_"), r.error)
            self.assertEqual(r.coverage(), frozenset())

    def test_a_job_without_a_requisition_gives_no_absence_evidence(self):
        self.pages[url(1)] = '<meta name="job-tbcn-job-title" content="Engineer">'
        r = self.read()
        self.assertTrue(r.extra["no_absence_evidence"])


if __name__ == "__main__":
    unittest.main()
