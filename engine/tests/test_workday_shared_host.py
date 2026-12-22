"""Workday's shared-host form (wdN.myworkdaysite.com/recruiting/<tenant>/<site>) and
Oracle candidate sites in token discovery (offline)."""

import unittest
from unittest import mock

from adapters import boards
from core import pacing, robots
from pipeline import enumerate_boards, resolve

TOKEN = "wd1.myworkdaysite.com|acme|AcmeCareers"


class SharedHost(unittest.TestCase):
    def test_resolver_and_discovery_read_tenant_and_site_from_the_path(self):
        for url in ("https://wd1.myworkdaysite.com/recruiting/acme/AcmeCareers",
                    "https://wd1.myworkdaysite.com/en-US/recruiting/acme/AcmeCareers/job/x/y_R1"):
            platform, token, _ = resolve._scan('<a href="{}">Jobs</a>'.format(url), "https://acme.com/")
            self.assertEqual((platform, token), ("workday", TOKEN))
            self.assertEqual(enumerate_boards._workday_token_from_url(url), TOKEN)

    def test_listing_and_apply_links(self):
        body = {"total": 1, "jobPostings": [{"title": "Software Engineer Intern",
                                             "externalPath": "/job/NY/x_R1", "bulletFields": ["R1"]}]}
        with mock.patch.object(boards, "_request", return_value=(200, body, None)) as req:
            r = boards.list_board("workday", TOKEN)
        self.assertEqual(req.call_args[0][0],
                         "https://wd1.myworkdaysite.com/wday/cxs/acme/AcmeCareers/jobs")
        self.assertEqual(r.postings[0].url,
                         "https://wd1.myworkdaysite.com/recruiting/acme/AcmeCareers/job/NY/x_R1")

    def test_paced_as_a_shared_cluster(self):
        key = robots.politeness_key("https://wd1.myworkdaysite.com/x")
        self.assertEqual(key, "wd1.myworkdaysite.com")
        self.assertTrue(pacing.is_paced(key))


class OracleDiscovery(unittest.TestCase):
    def test_token_from_a_candidate_site_url(self):
        url = "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/7"
        self.assertEqual(enumerate_boards._oracle_token_from_url(url), "acme.fa.us2.oraclecloud.com|CX_1")
        self.assertEqual(enumerate_boards._oracle_token_from_url("https://docs.oraclecloud.com/x"), "")

    def test_large_domain_is_filtered_at_the_index(self):
        self.assertIn("CandidateExperience", enumerate_boards._url_filter("oraclecloud.com"))
        self.assertEqual(enumerate_boards._url_filter("breezy.hr"), "")


if __name__ == "__main__":
    unittest.main()
