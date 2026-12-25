"""Sites we do not read (core.no_read): no request, no archived copy, not served."""
import os
import unittest
from unittest import mock

from core import aggregators, archive_cycles, cc_discovery, no_read, robots, webfetch
from pipeline import publish_supabase

PAGE = "https://www.techstars.com/accelerators/boston"


class Hosts(unittest.TestCase):
    def test_a_host_and_its_subdomains_only(self):
        for url in (PAGE, "https://apply.techstars.com/", "techstars.com/x", "HTTPS://TECHSTARS.COM"):
            self.assertTrue(no_read.stopped(url), url)
        for url in ("https://nottechstars.com/", "https://x.example/techstars.com", "https://techstars.com.x.example/", "", None):
            self.assertFalse(no_read.stopped(url), url)


class NothingIsRequested(unittest.TestCase):
    def test_not_even_robots_txt_and_no_override(self):
        with mock.patch.object(robots, "_fetch_rules", side_effect=AssertionError("requested")), \
                mock.patch.dict(os.environ, {"LAKE_IGNORE_ROBOTS": "1"}):
            may, why = robots.allowed(PAGE)
        self.assertFalse(may)
        self.assertTrue(why.startswith("robots_disallow"))  # what the readers count as "the site said no"

    def test_the_page_reader_stops(self):
        with mock.patch.object(webfetch, "_one", side_effect=AssertionError("requested")):
            answer = webfetch.fetch_page(PAGE)
        self.assertIsNone(answer[0])

    def test_no_archived_copy(self):
        self.assertIsNone(archive_cycles.official_url({"official_url": PAGE}))
        self.assertEqual(cc_discovery.prefilter(PAGE), (None, no_read.SOURCE_TERMS))


class Serving(unittest.TestCase):
    def test_a_programme_of_that_site_is_withheld(self):
        row = {"official_url": PAGE, "apply_url": "https://apply.techstars.com/"}
        self.assertEqual(aggregators.withheld_reason(row), no_read.SOURCE_TERMS)
        self.assertEqual(publish_supabase.quality_reason(dict(row, type="programme", name="X Accelerator")), no_read.SOURCE_TERMS)

    def test_another_organisers_programme_that_applies_there_stays(self):
        row = {"official_url": "https://uni.example/accelerator", "apply_url": "https://apply.techstars.com/"}
        self.assertIsNone(aggregators.withheld_reason(row))


if __name__ == "__main__":
    unittest.main()
