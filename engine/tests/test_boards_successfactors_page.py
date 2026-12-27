"""SuccessFactors job pages: the page, not the sitemap slug, names the job; a detail read holds."""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from core import pacing  # noqa: E402
from pipeline import sweep  # noqa: E402

PAGE = """<html><meta property="og:title" content="Security Analyst - Cloud" />
<span itemprop="jobLocation"><span itemprop="address">
<meta itemprop="streetAddress" content="Diegem, BE, 1831"></span></span>
<span itemprop="address"><meta itemprop="addressLocality" content="Pune">
<meta itemprop="addressRegion" content="MH"><meta itemprop="addressCountry" content="IN"></span>
<meta itemprop="datePosted" content="Wed Dec 02 00:00:00 UTC 2026">
<span itemprop="title" data-careersite-propertyid="title">Security Analyst - Cloud</span>
<span itemprop="description"><span>We need <b>5+ years of experience</b> in cloud security.</span>
<p>Join us.</p></span></html>"""


def field(text, attrs=""):
    return '<span lang="en-US"{} class="rtltextaligneligible">{} </span>'.format(attrs, text)


def plain_page(*country, city=""):
    title = field("Platform Engineer I", ' itemprop="title"')
    return title + "".join(map(field, country)) + title + field(city) + (
        '<span itemprop="description" class="rtltextaligneligible"><p>Write Java, in India, daily.</p></span>')


class PlaceUnderTheTitle(unittest.TestCase):
    def place(self, *country, **kw):
        return boards.successfactors_page(plain_page(*country, **kw)).get("location")

    def test_country_and_city(self):
        self.assertEqual(self.place("India", city="Gautam Buddha Nagar, Uttar Pradesh"),
                         "Gautam Buddha Nagar, Uttar Pradesh, India")
        self.assertEqual(self.place("Singapore", city="Singapore, Singapore"), "Singapore, Singapore")
        self.assertEqual(self.place("India"), "India")

    def test_nothing_is_guessed_without_a_country(self):
        self.assertIsNone(self.place("Full time", city="Python, Java"))
        self.assertIsNone(self.place())

    def test_microdata_wins(self):
        self.assertEqual(boards.successfactors_page(PAGE + field("France"))["location"], "Diegem, BE; Pune, MH, India")

    def test_a_described_posting_without_a_place_is_read_once_more(self):
        def posting(location="", **meta):
            return boards.Posting("successfactors", "h", "1", "Analyst", location=location, url="u",
                                  description="Text.", meta={"_slug": True, **meta})
        self.assertTrue(boards.wants_detail(posting()))
        self.assertFalse(boards.wants_detail(posting(place_read=True)))
        self.assertFalse(boards.wants_detail(posting("Pune")))


class PageTest(unittest.TestCase):
    def test_reads_title_places_date_and_text(self):
        d = boards.successfactors_page(PAGE)
        self.assertEqual((d["title"], d["location"], d["posted_at"]),
                         ("Security Analyst - Cloud", "Diegem, BE; Pune, MH, India", "2026-12-02"))
        self.assertEqual(d["description"], "We need 5+ years of experience in cloud security. Join us.")

    def test_a_page_without_a_job_states_nothing(self):
        self.assertEqual(boards.successfactors_page("<html><title>Careers</title></html>"), {})

    def test_only_sitemap_postings_want_a_page_read(self):
        slug = boards.Posting("successfactors", "h", "1", "Pune Analyst", url="u", meta={"_slug": True})
        self.assertTrue(boards.wants_detail(slug))
        self.assertFalse(boards.wants_detail(boards.Posting("successfactors", "h", "1", "Analyst", url="u")))


class SweepTest(unittest.TestCase):
    def run_sweep(self, td, fetched):
        url = "https://careers.x.test/job/Pune-Security-Analyst-Cloud-IND-411001/1/"
        entry = [{"platform": "successfactors", "token": "careers.x.test", "company": "X"}]
        board = boards.BoardResult("successfactors", "careers.x.test", status=200, postings=[boards.Posting(
            "successfactors", "careers.x.test", "1", "Pune Security Analyst Cloud IND 411001",
            location="Pune", url=url, meta={"_slug": True})])
        jobs, hidden = os.path.join(td, "jobs.json"), os.path.join(td, "hidden.json")

        def detail(p):
            fetched.append(p.url)
            return boards.successfactors_page(PAGE)

        with mock.patch.object(sweep, "DATA", td), mock.patch.object(sweep, "OUT_JOBS", jobs), \
                mock.patch.object(sweep, "OUT_HIDDEN", hidden), \
                mock.patch.object(sweep, "OUT_RUNS", os.path.join(td, "runs.jsonl")), \
                mock.patch.object(sweep, "list_board", return_value=board), \
                mock.patch.object(sweep, "posting_detail", side_effect=detail), \
                mock.patch.object(sweep, "load_registry", return_value=entry), \
                mock.patch.object(sweep.tiering, "load_tier_state", return_value={}), \
                mock.patch.object(sweep.tiering, "save_tier_state"), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            sweep.sweep(entry, workers=1, budget_seconds=60)
        self.addCleanup(pacing.reset_for_tests)
        with open(jobs) as fh:
            return json.load(fh)[0]

    def test_the_page_facts_hold_on_the_next_run_without_a_second_read(self):
        with tempfile.TemporaryDirectory() as td:
            fetched = []
            first = self.run_sweep(td, fetched)
            second = self.run_sweep(td, fetched)
        self.assertEqual(len(fetched), 1)
        for row in (first, second):
            self.assertEqual((row["title"], row["location"], row["posted_at"], row["experience_min"]),
                             ("Security Analyst - Cloud", "Diegem, BE; Pune, MH, India", "2026-12-02", 5.0))
            self.assertEqual(row["hidden_reason"], first["hidden_reason"])
        self.assertTrue(first["hidden_reason"])


if __name__ == "__main__":
    unittest.main()
