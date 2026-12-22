"""Phenom career-site adapter: detection, country-filtered search listing, the
sitemap + JSON-LD fallback, caps and deferral, refusals, detail reads and
admission (offline fixtures under tests/fixtures/phenom)."""
import os
import sys
import unittest
import urllib.parse
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from core import jobmeta, robots, shards  # noqa: E402
from pipeline import admit_boards, resolve  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "phenom")
TOKEN = "careers.acme.com|global/en"
ORIGIN = "https://careers.acme.com"


def fx(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return fh.read()


class FakeSite:
    """Routes _request calls to fixtures. `routes` maps a predicate name to a
    (status, body, error) tuple; every URL asked for is recorded."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, **kw):
        self.calls.append(url)
        parts = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(parts.query))
        if parts.path.endswith("/search-results"):
            key = "search_from_{}".format(q.get("from", "0"))
        else:
            key = parts.path
        hit = self.routes.get(key)
        if hit is None:
            return 404, None, "http_404"
        return hit


def ok(name):
    return 200, fx(name), None


def run(site, token=TOKEN, sitemaps=(), **overrides):
    overrides.setdefault("PHENOM_COUNTRIES", ("IN",))
    patches = [mock.patch.object(boards, "_request", site),
               mock.patch.object(boards, "_phenom_sitemaps", lambda host: list(sitemaps))]
    patches += [mock.patch.object(boards, k, v) for k, v in overrides.items()]
    for p in patches:
        p.start()
    try:
        return boards.list_board("phenom", token)
    finally:
        for p in reversed(patches):
            p.stop()


SEARCH_OK = {"search_from_0": ok("search_page1.html"), "search_from_2": ok("search_page2.html")}
SITEMAP_ROUTES = {
    "search_from_0": ok("search_shell.html"),
    "/global/en/sitemap_index.xml": ok("sitemap_index.xml"),
    "/global/en/sitemap1.xml": ok("sitemap1.xml"),
    "/global/en/job/ACMEGLOBALR1001EXTERNALENGLOBAL/Graduate-Engineer-Trainee": ok("job_india.html"),
    "/global/en/job/ACMEGLOBALR2001EXTERNALENGLOBAL/Sales-Manager": ok("job_us.html"),
    "/global/en/job/ACMEGLOBALR1003EXTERNALENGLOBAL/Software-Engineering-Intern": ok("job_intern.html"),
}


class DetectionTest(unittest.TestCase):
    def test_phenom_site_resolves_to_host_and_locale(self):
        platform, token, evidence = resolve._scan(
            fx("landing.html"), "https://careers.acme.com/global/en/home", "acme.com")
        self.assertEqual((platform, token), ("phenom", TOKEN))
        self.assertIn("phenompeople.com/CareerConnectResources", evidence)

    def test_phenom_wins_over_a_fronted_workday_link_on_the_same_page(self):
        # landing.html also links acme.wd5.myworkdayjobs.com.
        self.assertEqual(resolve._scan(fx("landing.html"), "https://careers.acme.com/global/en")[0],
                         "phenom")

    def test_widget_without_phenom_runtime_is_not_a_phenom_site(self):
        self.assertEqual(resolve._scan(fx("widget_only.html"), "https://www.acme.com/careers"),
                         (None, None, ""))

    def test_bare_host_token_when_url_has_no_locale(self):
        self.assertEqual(resolve.phenom_token(fx("landing.html"), "https://jobs.acme.com/")[0],
                         "jobs.acme.com")

    def test_phenom_is_readable_and_not_a_company_domain(self):
        self.assertIn("phenom", resolve.READABLE)
        self.assertIsNone(resolve.normalize_company_domain("cdn.phenompeople.com"))
        self.assertTrue(jobmeta.is_ats_host("assets.phenompeople.com"))

    def test_token_parts_and_site_url(self):
        self.assertEqual(boards.phenom_parts("Careers.Acme.com|/IN/en/"), ("careers.acme.com", "in/en"))
        self.assertEqual(boards.phenom_parts("careers.acme.com|not a locale"), ("careers.acme.com", ""))
        self.assertEqual(boards.phenom_site_url(TOKEN), "https://careers.acme.com/global/en")
        self.assertEqual(boards.phenom_locale_of("https://x.com/global/en/job/1"), "global/en")

    def test_country_site_listed_in_robots_is_preferred(self):
        maps = ["https://talent.acme.com/in/en/sitemap.xml",
                "https://talent.acme.com/us/en/sitemap_index.xml"]
        self.assertEqual(boards.phenom_choose_locale("us/en", maps), "in/en")
        self.assertEqual(boards.phenom_choose_locale("us/en", maps[1:]), "us/en")
        self.assertEqual(boards.phenom_choose_locale(
            "", ["https://x.com/fr/fr/sitemap_index.xml", "https://x.com/global/en/sitemap_index.xml"]),
            "global/en")
        self.assertEqual(boards.phenom_choose_locale("", []), "")

    def test_phenom_boards_are_swept_by_the_other_leg(self):
        self.assertEqual(shards.shard_of({"platform": "phenom"}), "jobs-other")
        self.assertEqual(shards.shard_of({"platform": "careersite"}), "jobs-careersite")


class SearchListingTest(unittest.TestCase):
    def test_country_filtered_search_reads_every_page(self):
        site = FakeSite(dict(SEARCH_OK))
        r = run(site)
        self.assertIsNone(r.error)
        self.assertFalse(r.truncated)
        self.assertEqual((r.count, r.extra["scope_reads"]["IN"]["site_total"]), (3, 3))
        self.assertEqual(r.scopes, {"IN": "complete"})
        self.assertEqual(r.extra["listing"], "search")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(site.calls[0]).query))
        self.assertEqual(q, {"qcountry": "India", "sortBy": "Most recent", "size": "100"})
        self.assertEqual(len(site.calls), 2)
        first = r.postings[0]
        self.assertEqual(first.title, "Graduate Engineer Trainee")
        self.assertEqual(first.job_id, "R-1001")
        self.assertEqual(first.url, ORIGIN + "/global/en/job/ACMEGLOBALR1001EXTERNALENGLOBAL")
        self.assertEqual(first.location, "Bengaluru, Karnataka, India")
        self.assertEqual(first.meta["company_domain"], "acme.com")
        self.assertEqual(first.meta["employment_type"], "full-time")
        self.assertTrue(first.posted_on.startswith("2026-12-01"))

    def test_multi_location_job_shows_its_india_location(self):
        r = run(FakeSite(dict(SEARCH_OK)))
        self.assertEqual(r.postings[1].location, "Hyderabad, Telangana, India")
        # A bare city gets its country so the location filter can place it.
        self.assertEqual(r.postings[2].location, "Pune, India")
        self.assertEqual(r.postings[2].meta["employment_type"], "internship")

    def test_apply_links_name_the_fronted_board(self):
        r = run(FakeSite(dict(SEARCH_OK)))
        self.assertEqual(len(r.extra["apply_url_sample"]), 1)
        self.assertEqual(admit_boards.fronted_boards(r),
                         ["workday:acme.wd5.myworkdayjobs.com|acme|Acme_Careers"])

    def test_page_cap_defers_the_rest_without_error(self):
        site = FakeSite(dict(SEARCH_OK))
        r = run(site, PHENOM_MAX_PAGES=1, PHENOM_HARD_MAX_PAGES=1)
        self.assertIsNone(r.error)
        self.assertTrue(r.truncated)
        self.assertEqual(r.count, 2)
        self.assertEqual((r.extra["deferred"], r.extra["deferred_reason"]), (1, "page_cap"))
        self.assertEqual(len(site.calls), 1)

    def test_short_paging_is_partial_after_a_second_pass(self):
        # Page 2 repeats a job from page 1 (unstable order): 2 of 3 distinct.
        site = FakeSite({"search_from_0": ok("search_page1.html"),
                         "search_from_2": ok("search_page1.html")})
        r = run(site)
        self.assertIsNone(r.error)
        self.assertTrue(r.truncated)
        self.assertEqual(r.extra["search_passes"], 2)
        self.assertEqual(r.extra["deferred_reason"], "paging_short")
        self.assertEqual(len(site.calls), 4)

    def test_403_is_a_failed_read_and_no_other_route_is_tried(self):
        site = FakeSite({"search_from_0": (403, None, "http_403"),
                         "/global/en/sitemap_index.xml": ok("sitemap_index.xml")})
        r = run(site)
        self.assertEqual(r.error, "phenom_search_http_403")
        self.assertEqual((r.count, r.status), (0, 403))
        self.assertEqual(len(site.calls), 1)
        self.assertEqual(admit_boards.classify_check(r), admit_boards.BLOCKED)

    def test_failure_on_a_later_page_keeps_rows_but_is_an_error(self):
        site = FakeSite({"search_from_0": ok("search_page1.html"),
                         "search_from_2": (None, None, "rate_limited_429")})
        r = run(site)
        self.assertEqual(r.error, "phenom_search_rate_limited_429_partial_at_2")
        self.assertEqual(r.count, 2)
        self.assertFalse(r.ok)

    def test_bot_challenge_is_a_refused_read(self):
        r = run(FakeSite({"search_from_0": ok("challenge.html")}))
        self.assertEqual(r.error, "phenom_search_bot_challenge_imperva")
        self.assertEqual(r.count, 0)

    def test_invalid_token(self):
        self.assertEqual(run(FakeSite({}), token="nohost").error, "invalid_token")


class SitemapFallbackTest(unittest.TestCase):
    def test_json_ld_pages_filtered_to_india(self):
        site = FakeSite(dict(SITEMAP_ROUTES))
        r = run(site)
        self.assertIsNone(r.error)
        self.assertFalse(r.truncated)
        self.assertEqual(r.extra["listing"], "sitemap")
        self.assertEqual(r.extra["search_not_server_rendered"], True)
        self.assertEqual(r.extra["sitemap_job_urls"], 3)  # duplicates and non-job URLs dropped
        self.assertEqual((r.extra["job_pages_read"], r.extra["off_country"]), (3, 1))
        self.assertEqual([p.job_id for p in r.postings], ["R-1001", "R-1003"])
        g = r.postings[0]
        self.assertEqual(g.title, "Graduate Engineer Trainee")
        self.assertEqual(g.location, "Bengaluru, Karnataka, India")
        self.assertEqual(g.url, ORIGIN + "/global/en/job/ACMEGLOBALR1001EXTERNALENGLOBAL")
        self.assertEqual(g.posted_on, "2026-12-01")
        self.assertEqual(g.meta["deadline"], "2027-01-15")
        self.assertEqual(g.meta["employment_type"], "full-time")
        self.assertIn("graduate programme", g.description)
        intern = r.postings[1]
        self.assertEqual(intern.meta["employment_type"], "internship")
        self.assertEqual(intern.location, "Pune, Maharashtra, IN; Singapore, SG")

    def test_robots_listed_sitemap_is_used(self):
        site = FakeSite(dict(SITEMAP_ROUTES))
        run(site, sitemaps=[ORIGIN + "/fr/fr/sitemap_index.xml", ORIGIN + "/global/en/sitemap1.xml"])
        self.assertIn(ORIGIN + "/global/en/sitemap1.xml", site.calls)
        self.assertNotIn(ORIGIN + "/global/en/sitemap_index.xml", site.calls)

    def test_robots_disallowed_search_falls_back_to_the_sitemap(self):
        routes = dict(SITEMAP_ROUTES, search_from_0=(None, None, "robots_disallow"))
        r = run(FakeSite(routes))
        self.assertTrue(r.extra["search_robots_disallowed"])
        self.assertEqual(r.count, 2)

    def test_cap_defers_unread_job_pages_and_rotates(self):
        site = FakeSite(dict(SITEMAP_ROUTES))
        r = run(site, PHENOM_MAX_JOB_PAGES=2, _phenom_day=lambda: 0)
        self.assertIsNone(r.error)
        self.assertTrue(r.truncated)
        self.assertEqual((r.extra["job_pages_read"], r.extra["deferred"]), (2, 1))
        self.assertEqual([p.job_id for p in r.postings], ["R-1001"])
        site2 = FakeSite(dict(SITEMAP_ROUTES))
        r2 = run(site2, PHENOM_MAX_JOB_PAGES=2, _phenom_day=lambda: 1)
        self.assertEqual([p.job_id for p in r2.postings], ["R-1003", "R-1001"])

    def test_robots_disallowed_job_page_is_skipped_not_failed(self):
        routes = dict(SITEMAP_ROUTES)
        routes["/global/en/job/ACMEGLOBALR2001EXTERNALENGLOBAL/Sales-Manager"] = (None, None, "robots_disallow")
        r = run(FakeSite(routes))
        self.assertIsNone(r.error)
        self.assertEqual(r.extra["robots_skipped"], 1)
        self.assertEqual(r.count, 2)

    def test_403_on_a_job_page_stops_and_is_a_partial_failure(self):
        routes = dict(SITEMAP_ROUTES)
        routes["/global/en/job/ACMEGLOBALR2001EXTERNALENGLOBAL/Sales-Manager"] = (403, None, "http_403")
        r = run(FakeSite(routes))
        self.assertEqual(r.error, "phenom_job_page_http_403_partial_at_1")
        self.assertEqual(r.count, 1)
        self.assertTrue(r.truncated)

    def test_403_on_the_sitemap_is_a_failed_read(self):
        routes = {"search_from_0": ok("search_shell.html"),
                  "/global/en/sitemap_index.xml": (403, None, "http_403"),
                  "/global/en/sitemap.xml": ok("sitemap1.xml")}
        site = FakeSite(routes)
        r = run(site)
        self.assertEqual(r.error, "phenom_sitemap_http_403")
        self.assertEqual(r.count, 0)
        self.assertNotIn(ORIGIN + "/global/en/sitemap.xml", site.calls)


class DetailTest(unittest.TestCase):
    def test_phenom_detail_reads_json_ld(self):
        p = boards.Posting("phenom", TOKEN, "R-1001", "Graduate Engineer Trainee",
                           url=ORIGIN + "/global/en/job/ACMEGLOBALR1001EXTERNALENGLOBAL")
        self.assertTrue(boards.wants_detail(p))
        with mock.patch.object(boards, "_request", return_value=ok("job_india.html")):
            det = boards.posting_detail(p)
        self.assertEqual(det["deadline"], "2027-01-15")
        self.assertIn("graduate programme", det["description"])
        self.assertNotIn("company_domain", det)

    def test_detail_failure_is_empty(self):
        with mock.patch.object(boards, "_request", return_value=(403, None, "http_403")):
            self.assertEqual(boards.phenom_detail(ORIGIN + "/global/en/job/X"), {})
        with mock.patch.object(boards, "_request", return_value=ok("challenge.html")):
            self.assertEqual(boards.phenom_detail(ORIGIN + "/global/en/job/X"), {})

    def test_wants_detail_by_platform(self):
        wd = boards.Posting("workday", "h|t|s", "1", "Intern", meta={"_path": "/job/x"})
        self.assertTrue(boards.wants_detail(wd))
        self.assertFalse(boards.wants_detail(boards.Posting("lever", "x", "1", "Intern", url="u")))
        self.assertFalse(boards.wants_detail(boards.Posting("phenom", TOKEN, "1", "I", url="u",
                                                            description="already")))
        self.assertIn("phenom", boards.DETAIL_PLATFORMS)

    def test_json_ld_employment_type_list_takes_first_named_value(self):
        self.assertEqual(jobmeta.parse_jsonld_job(fx("job_intern.html"))["employment_type"], "internship")
        self.assertEqual(len(jobmeta.jsonld_jobs(fx("job_intern.html"))), 1)


class RobotsSitemapLinesTest(unittest.TestCase):
    def test_sitemap_lines_are_kept_whatever_the_group(self):
        r = robots._parse("Sitemap: https://x.com/in/en/sitemap.xml\nUser-agent: *\nDisallow: */apply\n"
                          "\nSitemap: https://x.com/global/en/sitemap_index.xml\n")
        self.assertEqual(r.sitemaps, ["https://x.com/in/en/sitemap.xml",
                                      "https://x.com/global/en/sitemap_index.xml"])
        self.assertFalse(r.allows("/global/en/apply"))
        self.assertTrue(r.allows("/global/en/search-results"))
        self.assertEqual(robots._parse("").sitemaps, [])


def _phenom_result(token, apply_urls, titles):
    posts = [SimpleNamespace(location="Bengaluru, India", title=t, meta={}) for t in titles]
    return SimpleNamespace(platform="phenom", token=token, count=len(posts), error=None,
                           postings=posts, extra={"apply_url_sample": list(apply_urls)})


WD_APPLY = "https://acme.wd5.myworkdayjobs.com/Acme_Careers/job/Pune-India/Intern_R-1/apply"


class AdmissionTest(unittest.TestCase):
    def test_policy_and_evidence(self):
        self.assertEqual(admit_boards.PLATFORM_POLICY["phenom"], "admit")
        e = admit_boards.build_entry("phenom", TOKEN, "Acme", 3, fronts=["workday:a|b|c"])
        self.assertTrue(e["evidence"].startswith("https://careers.acme.com/global/en "))
        self.assertEqual(e["fronts"], ["workday:a|b|c"])

    def test_front_of_a_registered_board_is_covered_not_admitted(self):
        # Rule of 2026-12-13, kept while the registered board is not blocked (no access
        # record: unknown).
        registry = [{"platform": "workday", "token": "acme.wd5.myworkdayjobs.com|acme|acme_careers"}]
        calls = []

        def lb(platform, token):
            calls.append(token)
            return _phenom_result(token, [WD_APPLY], ["Software Engineering Intern"])
        res = admit_boards.run_admission({"phenom": [TOKEN]}, registry, list_board_fn=lb,
                                         require_tech_posting=True)
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual(res["report"]["phenom"]["covered"], 1)

    def test_front_of_a_blocked_board_is_admitted_in_its_place(self):
        # Owner rule 2026-12-19 (replaces the 12-13 "covered" rule for blocked boards).
        board = "acme.wd5.myworkdayjobs.com|acme|acme_careers"
        registry = [{"platform": "workday", "token": board, "company": "Acme Corp"}]
        res = admit_boards.run_admission(
            {"phenom": [TOKEN]}, registry, require_tech_posting=True,
            list_board_fn=lambda p, t: _phenom_result(t, [WD_APPLY], ["Senior Director"] * 300),
            access={"workday:" + board: "blocked"})
        [entry] = res["admit_entries"]
        self.assertEqual(entry["replaces_blocked"], ["workday:" + board])
        self.assertIn("workday:" + board, entry["fronts"])
        self.assertEqual((entry["company"], entry["company_domain"]), ("Acme Corp", "acme.com"))
        self.assertIn("blocked board", entry["evidence"])
        self.assertEqual(res["report"]["phenom"]["replaces_blocked"], 1)

    def test_front_of_a_readable_or_unknown_board_stays_covered(self):
        board = "acme.wd5.myworkdayjobs.com|acme|acme_careers"
        for state in ("readable", "unknown"):
            res = admit_boards.run_admission(
                {"phenom": [TOKEN]}, [{"platform": "workday", "token": board}],
                list_board_fn=lambda p, t: _phenom_result(t, [WD_APPLY], ["Software Intern"]),
                access={"workday:" + board: state})
            self.assertEqual(res["admit_entries"], [])
            self.assertEqual(res["report"]["phenom"]["covered"], 1)

    def test_blocked_board_front_that_did_not_read_completely_is_not_admitted(self):
        board = "acme.wd5.myworkdayjobs.com|acme|acme_careers"

        def lb(p, t):
            r = _phenom_result(t, [WD_APPLY], ["Software Intern"])
            r.coverage = lambda: frozenset()  # every country partial
            return r
        res = admit_boards.run_admission(
            {"phenom": [TOKEN]}, [{"platform": "workday", "token": board}], list_board_fn=lb,
            access={"workday:" + board: "blocked"})
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual(res["report"]["phenom"]["front_not_clean"], 1)

    def test_company_domain_evidence_links_a_site_that_names_no_board(self):
        # The company's own domain links both: the blocked board's recorded employer domain
        # is the domain the careers site sits on.
        board = "acme.wd5.myworkdayjobs.com|acme|acme_careers"
        registry = [{"platform": "workday", "token": board, "company_domain": "acme.com"}]
        hints = {("phenom", TOKEN): {"company": "Acme", "company_domain": "acme.com",
                                     "source": "blocked-board-employer",
                                     "replaces": ["workday:" + board]}}
        res = admit_boards.run_admission(
            {"phenom": [TOKEN]}, registry, hints=hints,
            list_board_fn=lambda p, t: _phenom_result(t, [], ["Software Intern"]),
            access={"workday:" + board: "blocked"})
        self.assertEqual(res["admit_entries"][0]["replaces_blocked"], ["workday:" + board])
        other = [{"platform": "workday", "token": board, "company_domain": "other.com"}]
        res = admit_boards.run_admission(
            {"phenom": [TOKEN]}, other, hints=hints,
            list_board_fn=lambda p, t: _phenom_result(t, [], ["Software Intern"]),
            access={"workday:" + board: "blocked"})
        self.assertNotIn("replaces_blocked", res["admit_entries"][0])

    def test_unregistered_front_is_admitted_with_its_fronts(self):
        res = admit_boards.run_admission(
            {"phenom": [TOKEN]}, [],
            list_board_fn=lambda p, t: _phenom_result(t, [WD_APPLY], ["Graduate Engineer Trainee"]),
            require_tech_posting=True)
        [entry] = res["admit_entries"]
        self.assertEqual(entry["fronts"], ["workday:acme.wd5.myworkdayjobs.com|acme|Acme_Careers"])

    def test_early_career_rule_applies(self):
        res = admit_boards.run_admission(
            {"phenom": [TOKEN]}, [],
            list_board_fn=lambda p, t: _phenom_result(t, [], ["Senior Director, Finance"]),
            require_tech_posting=True)
        self.assertEqual(res["admit_entries"], [])
        self.assertEqual(res["report"]["phenom"]["no_served_tech_posting"], 1)

    def test_board_already_read_through_a_registered_front_is_not_checked(self):
        registry = [{"platform": "phenom", "token": TOKEN,
                     "fronts": ["workday:acme.wd5.myworkdayjobs.com|acme|Acme_Careers"]}]
        calls = []
        res = admit_boards.run_admission(
            {"workday": ["acme.wd5.myworkdayjobs.com|acme|ACME_CAREERS"]}, registry,
            list_board_fn=lambda p, t: calls.append(t))
        self.assertEqual(calls, [])
        self.assertEqual(res["report"]["workday"]["covered"], 1)
        self.assertEqual(res["admit_entries"], [])


if __name__ == "__main__":
    unittest.main()
