"""Gem, Breezy and Teamtailor board feeds: reads, fields, partial and empty reads,
and their registration (offline)."""

import json
import unittest
from unittest import mock

from adapters import boards
from core import filters, jobmeta, robots
from pipeline import admit_boards, enumerate_boards, resolve

SECRET = "Write to jane.doe@acme.com or call +1 415 555 0100."
TEXT = "<p>We need 1-2 years of experience. Pay: $90,000 - $110,000 per year. " + SECRET + "</p>"

GEM = [{
    "id": "g1", "title": "Software Engineer Intern", "absolute_url": "https://jobs.gem.com/acme/g1",
    "content": TEXT, "location": {"name": "San Francisco, United States"}, "location_type": "hybrid",
    "employment_type": "intern", "first_published_at": "2026-12-01T10:00:00.000Z",
    "departments": [{"name": "Engineering"}], "offices": [],
}]

BREEZY = [{
    "id": "b1", "name": "Junior Backend Developer", "url": "https://acme.breezy.hr/p/b1-junior",
    "published_date": "2026-11-20T08:00:00.000Z", "type": {"id": "fullTime", "name": "Full-Time"},
    "location": {"is_remote": True, "name": "Pune, MH"}, "department": "Tech",
    "salary": "$40,000 - $50,000 / year",
    "company": {"name": "Acme Labs", "logo_url": None},
    "locations": [{"city": "Pune", "state": {"name": "Maharashtra"},
                   "country": {"id": "IN", "name": "India"}}],
}]


def tt_item(n, **jp):
    post = {"hiringOrganization": {"name": "Acme", "logo": "https://img.example/l.svg"},
            "employmentType": "FULL_TIME", "description": TEXT,
            "jobLocation": [{"address": {"addressLocality": "Austin", "addressRegion": "North America",
                                         "addressCountry": "US"}}]}
    post.update(jp)
    return {"id": "t{}".format(n), "title": "Data Engineer Intern",
            "url": "https://careers.acme.com/jobs/{}-x".format(n),
            "date_published": "2026-12-10T10:00:00+01:00", "_jobposting": post}


def reads(*answers):
    return mock.patch.object(boards, "_request", side_effect=list(answers))


class Feeds(unittest.TestCase):
    def assert_nothing_personal(self, result):
        stored = json.dumps([p.__dict__ for p in result.postings])
        self.assertNotIn("jane.doe", stored)
        self.assertNotIn("555 0100", stored)

    def test_gem(self):
        with reads((200, GEM, None)) as req:
            r = boards.list_board("gem", "acme")
        req.assert_called_once_with("https://api.gem.com/job_board/v0/acme/job_posts/",
                                    user_agent=boards.webfetch.BOT_UA)
        (p,) = r.postings
        self.assertEqual((p.job_id, p.url), ("g1", "https://jobs.gem.com/acme/g1"))
        self.assertEqual(p.location, "San Francisco, United States")
        self.assertEqual(p.meta["workplace"], "hybrid")
        self.assertEqual(p.meta["posted_at"][:10], "2026-12-01")
        self.assertEqual((p.meta["salary_min"], p.meta["salary_max"]), (90000, 110000))
        self.assertEqual(p.description, "1-2 years of experience required.")
        self.assertEqual(r.coverage(), boards.read_scope.coverage(None, True))
        self.assert_nothing_personal(r)

    def test_gem_every_office_and_no_sample_posts(self):
        both = dict(GEM[0], offices=[{"name": "SF", "location": {"name": "San Francisco, United States"}},
                                     {"name": "Austin", "location": {"name": "Austin, United States"}}])
        demo = dict(GEM[0], id="g2", content_plain="***DEMO JOB POST*** Great role")
        with reads((200, [both, demo], None)):
            r = boards.list_board("gem", "acme")
        self.assertEqual([p.locations for p in r.postings], [["San Francisco, United States", "Austin, United States"]])
        self.assertFalse(r.truncated)

    def test_breezy_remote_location_and_company(self):
        with reads((200, BREEZY, None)):
            r = boards.list_board("breezy", "acme")
        (p,) = r.postings
        self.assertEqual(p.location, "Remote, Pune, Maharashtra, India")
        self.assertEqual(p.meta["workplace"], "remote")
        self.assertEqual(p.meta["employment_type"], "full-time")
        self.assertIsNone(p.meta.get("posted_at"))  # published_date is a re-publishing date
        self.assertEqual(p.meta["salary_min"], 40000)
        self.assertEqual(r.extra["company_display_name"], "Acme Labs")

    def test_teamtailor_follows_every_page(self):
        first = {"items": [tt_item(1)], "next_url": "https://careers.acme.com/jobs.json?page=2"}
        with reads((200, first, None), (200, {"items": [tt_item(2)]}, None)), \
                mock.patch.object(boards.time, "sleep") as sleep:
            r = boards.list_board("teamtailor", "careers.acme.com")
        self.assertEqual([p.job_id for p in r.postings], ["t1", "t2"])
        self.assertEqual(r.postings[0].location, "Austin, United States")
        self.assertEqual(r.extra["company_display_name"], "Acme")
        self.assertTrue(r.coverage())
        sleep.assert_called_once_with(1.0)
        self.assert_nothing_personal(r)

    def test_teamtailor_failed_page_is_a_partial_read(self):
        first = {"items": [tt_item(1)], "next_url": "https://careers.acme.com/jobs.json?page=2"}
        with reads((200, first, None), (503, None, "http_503")), mock.patch.object(boards.time, "sleep"):
            r = boards.list_board("teamtailor", "careers.acme.com")
        self.assertEqual((r.count, r.error), (1, "http_503"))
        self.assertFalse(r.coverage())

    def test_teamtailor_next_page_on_another_host_is_not_followed(self):
        first = {"items": [tt_item(1)], "next_url": "https://evil.example/jobs.json"}
        with reads((200, first, None)):
            r = boards.list_board("teamtailor", "careers.acme.com")
        self.assertTrue(r.truncated)
        self.assertFalse(r.coverage())

    def test_empty_feed_covers_nothing(self):
        for platform, token, body in (("gem", "acme", []), ("breezy", "acme", []),
                                      ("teamtailor", "acme.teamtailor.com", {"items": []})):
            with reads((200, body, None)):
                r = boards.list_board(platform, token)
            self.assertEqual(r.count, 0, platform)
            self.assertFalse(r.coverage(), platform)
            self.assertEqual(admit_boards.classify_check(r), admit_boards.EMPTY)

    def test_unusable_rows_make_the_read_partial(self):
        with reads((200, GEM + [{"id": "g2", "title": "No link"}], None)):
            r = boards.list_board("gem", "acme")
        self.assertTrue(r.truncated)
        self.assertFalse(r.coverage())

    def test_wrong_shape_and_bad_token(self):
        with reads((200, {"jobs": []}, None)):
            self.assertEqual(boards.list_board("gem", "acme").error, "unexpected_shape")
        with reads() as req:
            self.assertEqual(boards.list_board("breezy", "a/b").error, "invalid_token")
            self.assertEqual(boards.list_board("teamtailor", "nohost").error, "invalid_token")
        req.assert_not_called()


class Registration(unittest.TestCase):
    def test_registered_everywhere(self):
        for platform in ("gem", "breezy", "teamtailor"):
            self.assertIn(platform, boards.PLATFORMS)
            self.assertIn(platform, resolve.READABLE)
            self.assertEqual(admit_boards.PLATFORM_POLICY[platform], "admit")
            self.assertIn(platform, enumerate_boards.SOURCES)
            self.assertIn(platform, admit_boards.EVIDENCE_URL)

    def test_resolver_finds_boards_on_careers_pages(self):
        for html, want in (
                ('<a href="https://jobs.gem.com/acme">Jobs</a>', ("gem", "acme")),
                ('<a href="https://acme.breezy.hr/">Jobs</a>', ("breezy", "acme")),
                ('<a href="https://acme.na.teamtailor.com/jobs">Jobs</a>',
                 ("teamtailor", "acme.na.teamtailor.com"))):
            platform, token, _ = resolve._scan(html, "https://acme.com/careers")
            self.assertEqual((platform, token), want)

    def test_resolver_knows_a_teamtailor_site_on_the_employers_host(self):
        page = '<script src="https://assets-aws.teamtailor-cdn.com/assets/careersite-1a.js"></script>'
        platform, token, _ = resolve._scan(page, "https://careers.acme.com/jobs")
        self.assertEqual((platform, token), ("teamtailor", "careers.acme.com"))

    def test_vendor_hosts_are_not_employer_domains(self):
        self.assertIsNone(jobmeta.domain_from_url("https://jobs.gem.com/acme/1"))
        self.assertIsNone(resolve.normalize_company_domain("acme.breezy.hr"))
        self.assertEqual(jobmeta.domain_from_url("https://www.gem.com/about"), "gem.com")

    def test_teamtailor_token_is_the_whole_host(self):
        of = enumerate_boards._teamtailor_token_from_url
        self.assertEqual(of("https://acme.na.teamtailor.com/jobs/1"), "acme.na.teamtailor.com")
        self.assertEqual(of("https://www.teamtailor.com/x"), "")

    def test_politeness(self):
        self.assertEqual(robots.politeness_key("https://acme.breezy.hr/json"), "breezy.hr")
        self.assertEqual(robots.politeness_key("https://a.na.teamtailor.com/x"), "teamtailor.com")
        with mock.patch.object(robots, "rules_for", return_value=robots.Rules()), \
                mock.patch.object(robots, "DEFAULT_DELAY", 0.3):
            for url in ("https://api.gem.com/x", "https://a.breezy.hr/json"):
                self.assertGreaterEqual(robots.crawl_delay(url), 1.0)

    def test_company_name_comes_from_the_board(self):
        r = boards.BoardResult("breezy", "acme")
        r.extra["company_display_name"] = "Acme Labs"
        r.postings = [boards.Posting("breezy", "acme", "1", "Software Engineer Intern")]
        out = admit_boards.run_admission({"breezy": ["acme"]}, [], list_board_fn=lambda p, t: r,
                                         require_tech_posting=True)
        self.assertEqual(out["admit_entries"][0]["company"], "Acme Labs")


class ExperienceFacts(unittest.TestCase):
    def test_facts_keep_the_stage_reading(self):
        for text in ("Minimum 5 years of experience with Go. " + SECRET,
                     "0-1 years of experience. Freshers welcome.", "We build things."):
            facts = filters.experience_facts(text)
            full = filters.resolve_stage("unknown", text)
            short = filters.resolve_stage("unknown", facts)
            self.assertEqual(short.stage_resolved, full.stage_resolved, text)
            self.assertEqual(short.experience_min, full.experience_min, text)
            self.assertNotIn("jane", facts or "")


if __name__ == "__main__":
    unittest.main()
