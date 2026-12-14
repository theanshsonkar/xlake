"""Oracle Recruiting Cloud adapter, resolver detection and admission (offline;
the listing page shape is a trimmed live recording in tests/fixtures/oracle)."""
import copy
import json
import os
import sys
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from core import robots  # noqa: E402
from pipeline import admit_boards, resolve  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "oracle")
TOKEN = "jpmc.fa.oraclecloud.com|CX_1001"


def recorded_page():
    with open(os.path.join(FIX, "jpmc_page.json"), encoding="utf-8") as fh:
        return json.load(fh)


def page_of(reqs, total):
    """A listing page in the recorded shape, holding `reqs` and claiming `total`."""
    page = recorded_page()
    page["items"][0]["requisitionList"] = reqs
    page["items"][0]["TotalJobsCount"] = total
    return page


def req(jid, title="Software Engineer", country="IN", place="Pune, Maharashtra, India"):
    r = copy.deepcopy(recorded_page()["items"][0]["requisitionList"][0])
    r.update({"Id": str(jid), "Title": title, "PrimaryLocationCountry": country,
              "PrimaryLocation": place, "secondaryLocations": []})
    return r


def offset_of(url):
    finder = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["finder"][0]
    return int(finder.split("offset=")[1].split(",")[0])


class OracleAdapterTest(unittest.TestCase):
    def read(self, responses, page_size=None):
        """`responses` maps offset -> (status, body, error)."""
        calls = []

        def fake(url, **_kw):
            calls.append(url)
            return responses[offset_of(url)]

        patches = [mock.patch.object(boards, "_request", side_effect=fake)]
        if page_size:
            patches.append(mock.patch.object(boards, "ORACLE_PAGE_SIZE", page_size))
        for p in patches:
            p.start()
        try:
            r = boards.list_board("oracle", TOKEN)
        finally:
            for p in patches:
                p.stop()
        return r, calls

    def test_recorded_page_maps_fields(self):
        page = recorded_page()
        page["items"][0]["TotalJobsCount"] = 3
        r, calls = self.read({0: (200, page, None)})
        self.assertIsNone(r.error)
        self.assertFalse(r.truncated)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith(
            "https://jpmc.fa.oraclecloud.com/hcmRestApi/resources/latest/"
            "recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations"
            "&finder=findReqs;siteNumber=CX_1001,limit=200,offset=0,"))
        self.assertEqual([p.job_id for p in r.postings], ["210803535", "210813166", "210736532"])
        a = r.postings[0]
        self.assertEqual(a.url, "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience"
                                "/en/sites/CX_1001/job/210803535")
        self.assertEqual(a.location, "Bengaluru, Karnataka, India; Mumbai, Maharashtra, India")
        self.assertEqual(a.locations, ["Bengaluru, Karnataka, India", "Mumbai, Maharashtra, India"])
        self.assertEqual(a.posted_on, "2026-12-14")
        self.assertTrue(a.meta["posted_at"].startswith("2026-12-14"))
        self.assertEqual(a.meta["team"], "Software Engineering")
        self.assertTrue(a.description.startswith("Drive impactful technology"))
        self.assertEqual(r.postings[2].location, "Singapore")

    def test_india_place_without_country_gets_it_from_the_code(self):
        page = page_of([req(1, place="Gurugram")], 1)
        r, _ = self.read({0: (200, page, None)})
        self.assertEqual(r.postings[0].location, "Gurugram, India")

    def test_workplace_and_internship(self):
        x = req(7, title="Technology Intern")
        x["WorkplaceTypeCode"] = "ORA_HYBRID"
        r, _ = self.read({0: (200, page_of([x], 1), None)})
        self.assertEqual(r.postings[0].meta["workplace"], "hybrid")
        self.assertEqual(r.postings[0].meta["employment_type"], "internship")

    def test_paginates_to_the_reported_total(self):
        responses = {
            0: (200, page_of([req(1), req(2)], 5), None),
            2: (200, page_of([req(3), req(4)], 5), None),
            4: (200, page_of([req(5)], 5), None),
        }
        r, calls = self.read(responses, page_size=2)
        self.assertIsNone(r.error)
        self.assertEqual([offset_of(u) for u in calls], [0, 2, 4])
        self.assertEqual(r.count, 5)
        self.assertFalse(r.truncated)

    def test_shifted_posting_is_kept_once_and_shortfall_is_truncated(self):
        responses = {
            0: (200, page_of([req(1), req(2)], 4), None),
            2: (200, page_of([req(2), req(3)], 4), None),
            4: (200, page_of([], 4), None),
        }
        r, _ = self.read(responses, page_size=2)
        self.assertEqual([p.job_id for p in r.postings], ["1", "2", "3"])
        self.assertTrue(r.truncated)

    def test_site_count_above_served_rows_is_complete_when_list_ends(self):
        # The site counts a requisition its finder never serves (DTCC: 410 vs 409).
        responses = {
            0: (200, page_of([req(1), req(2)], 4), None),
            2: (200, page_of([req(3)], 4), None),
        }
        r, _ = self.read(responses, page_size=2)
        self.assertIsNone(r.error)
        self.assertFalse(r.truncated)
        self.assertEqual(r.extra["site_total"], 4)

    def test_count_that_moves_during_the_read_marks_a_shortfall_truncated(self):
        responses = {
            0: (200, page_of([req(1), req(2)], 5), None),
            2: (200, page_of([req(3)], 4), None),
        }
        r, _ = self.read(responses, page_size=2)
        self.assertEqual(r.reported_total, 5)
        self.assertTrue(r.truncated)

    def test_failure_mid_pagination_is_a_partial_error(self):
        responses = {
            0: (200, page_of([req(1), req(2)], 4), None),
            2: (None, None, "http_503"),
        }
        r, _ = self.read(responses, page_size=2)
        self.assertEqual(r.error, "http_503_partial_at_2")
        self.assertEqual(admit_boards.classify_check(r), admit_boards.READ_FAILED)

    def test_page_cap_marks_truncated(self):
        responses = {i: (200, page_of([req(i), req(i + 100)], 99), None) for i in (0, 2)}
        with mock.patch.object(boards, "ORACLE_MAX_PAGES", 2):
            r, calls = self.read(responses, page_size=2)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(r.error)
        self.assertTrue(r.truncated)

    def test_zero_rows_from_a_board_reporting_jobs_is_a_failure(self):
        r, _ = self.read({0: (200, page_of([], 12), None)})
        self.assertEqual(r.error, "zero_of_reported_12")

    def test_empty_board_is_empty_not_error(self):
        r, _ = self.read({0: (200, page_of([], 0), None)})
        self.assertIsNone(r.error)
        self.assertEqual(admit_boards.classify_check(r), admit_boards.EMPTY)

    def test_unexpected_shape_and_http_errors(self):
        r, _ = self.read({0: (200, {"items": []}, None)})
        self.assertEqual(r.error, "unexpected_shape")
        r, _ = self.read({0: (404, None, "http_404")})
        self.assertEqual(admit_boards.classify_check(r), admit_boards.DEAD)

    def test_malformed_token_makes_no_request(self):
        with mock.patch.object(boards, "_request") as req_:
            r = boards.list_board("oracle", "example.com|CX_1")
        req_.assert_not_called()
        self.assertEqual(r.error, "invalid_token")


class OracleDiscoveryTest(unittest.TestCase):
    def test_registered_everywhere(self):
        self.assertIn("oracle", boards.PLATFORMS)
        self.assertIn("oracle", resolve.READABLE)
        self.assertEqual(admit_boards.PLATFORM_POLICY.get("oracle"), "admit")

    def test_resolver_finds_candidate_site_on_careers_page(self):
        html = ('<a href="https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/'
                'en/sites/CX_1/job/12345">Apply</a>')
        platform, token, _ev = resolve._scan(html, "https://www.acme.com/careers")
        self.assertEqual((platform, token), ("oracle", "eeho.fa.us2.oraclecloud.com|CX_1"))

    def test_resolver_accepts_site_link_without_language(self):
        html = '"https://JPMC.fa.oraclecloud.com/hcmUI/CandidateExperience/sites/CX_1001/requisitions"'
        _p, token, _ev = resolve._scan(html, "https://careers.acme.com/")
        self.assertEqual(token, "jpmc.fa.oraclecloud.com|CX_1001")

    def test_oracle_pod_is_not_a_company_domain(self):
        self.assertIsNone(resolve.normalize_company_domain("jpmc.fa.oraclecloud.com"))

    def test_admission_evidence_names_the_candidate_site(self):
        e = admit_boards.build_entry("oracle", TOKEN, TOKEN, 12)
        self.assertTrue(e["evidence"].startswith(
            "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/ "))

    def test_oracle_pods_are_read_at_most_every_two_seconds(self):
        with mock.patch.object(robots, "rules_for", return_value=robots.Rules()):
            self.assertGreaterEqual(
                robots.crawl_delay("https://jpmc.fa.oraclecloud.com/hcmRestApi/x"), 2.0)
            self.assertLess(robots.crawl_delay("https://example.com/x"), 2.0)


if __name__ == "__main__":
    unittest.main()
