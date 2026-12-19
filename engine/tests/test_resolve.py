"""Focused offline tests for resolver-origin company domains."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import resolve  # noqa: E402
from pipeline import resolve_companies  # noqa: E402


class TestNormalizeCompanyDomain(unittest.TestCase):
    def test_full_url_is_normalized(self):
        self.assertEqual(
            resolve.normalize_company_domain(
                "https://www.Example.com:443/careers?x=1#f"
            ),
            "example.com",
        )

    def test_bare_host_trailing_dot_is_normalized(self):
        self.assertEqual(resolve.normalize_company_domain("example.com."), "example.com")

    def test_ats_base_and_subdomain_are_rejected(self):
        for value in (
            "greenhouse.io",
            "https://jobs.greenhouse.io/acme",
            "careers.myworkdayjobs.com",
            "boards.smartrecruiters.com.",
            "recruitee.com",
            "jobs.recruitee.com/acme",
            "personio.de",
            "jobs.personio.de/acme",
            "eightfold.ai",
            "acme.eightfold.ai/jobs",
            "freshteam.com",
            "acme.freshteam.com/jobs",
        ):
            self.assertIsNone(resolve.normalize_company_domain(value))

    def test_eightfold_token_takes_the_domain_the_page_links(self):
        link = '<a href="https://ngc.eightfold.ai/careers?domain=ngc.com&amp;x=1">Jobs</a>'
        self.assertEqual(resolve._scan(link, "https://www.northropgrumman.com/careers",
                                       "northropgrumman.com")[:2], ("eightfold", "ngc|ngc.com"))
        # No domain on the link: the company's own domain, as before.
        self.assertEqual(resolve._scan('<a href="https://acme.eightfold.ai/careers">Jobs</a>',
                                       "https://acme.com/careers", "acme.com")[:2],
                         ("eightfold", "acme|acme.com"))

    def test_real_domain_passes_without_stripping_jobs_or_careers(self):
        self.assertEqual(
            resolve.normalize_company_domain("https://careers.example.com/jobs"),
            "careers.example.com",
        )
        self.assertEqual(
            resolve.normalize_company_domain("jobs.example.com"),
            "jobs.example.com",
        )

    def test_resolution_registry_entry_has_domain_only_when_valid(self):
        valid = resolve.Resolution(
            company="Example", domain="https://www.Example.com/careers",
            platform="greenhouse", token="example", readable=True,
        ).as_registry_entry()
        self.assertEqual(valid["company_domain"], "example.com")

        vendor = resolve.Resolution(
            company="Example", domain="https://jobs.greenhouse.io/example",
            platform="greenhouse", token="example", readable=True,
        ).as_registry_entry()
        self.assertNotIn("company_domain", vendor)

    def test_writer_registry_entry_has_domain_only_when_valid(self):
        row = {
            "platform": "greenhouse", "token": "example", "company": "Example",
            "segment": "india", "evidence": "test", "domain": "example.com",
        }
        self.assertEqual(
            resolve_companies._resolver_registry_entry(row)["company_domain"],
            "example.com",
        )
        row["domain"] = "boards.greenhouse.io/example"
        self.assertNotIn(
            "company_domain", resolve_companies._resolver_registry_entry(row)
        )


def _page(body: str, title: str = "") -> str:
    """A page long enough to count as content (the resolver ignores stubs)."""
    return "<html><head><title>{}</title></head><body>{}{}</body></html>".format(
        title, body, "<p>filler</p>" * 300)


class FakeSite:
    """Replays pages by URL in place of resolve._fetch_page; 404 otherwise."""

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def __call__(self, url, user_agent=None):
        self.calls.append(url)
        if url in self.pages:
            final, body = self.pages[url]
            return 200, final, body, None
        return 404, url, "", "http_404"


class ResolverFixtureCase(unittest.TestCase):
    def run_site(self, pages, domain="acme.in"):
        site = FakeSite(pages)
        original = resolve._fetch_page
        resolve._fetch_page = site
        try:
            return resolve.resolve("Acme", domain), site
        finally:
            resolve._fetch_page = original


class TestScanPatterns(ResolverFixtureCase):
    def test_eu_greenhouse_board(self):
        p, t, _ = resolve._scan('<a href="https://job-boards.eu.greenhouse.io/groww">View openings</a>', "")
        self.assertEqual((p, t), ("greenhouse", "groww"))

    def test_workday_lowercase_locale_is_not_the_site(self):
        for url in ("https://intel.wd1.myworkdayjobs.com/en-us/External/job/x",
                    "https://intel.wd1.myworkdayjobs.com/en-US/External"):
            p, t, _ = resolve._scan("", url)
            self.assertEqual((p, t), ("workday", "intel.wd1.myworkdayjobs.com|intel|External"))

    def test_vendor_urls_only_ignores_page_signals(self):
        js = 'load("/platform/js/search/search.js");'
        self.assertEqual(resolve._scan(js, "https://acme.in/x.js")[0], "successfactors")
        self.assertIsNone(resolve._scan(js, "", vendor_urls_only=True)[0])
        js2 = 'fetch("https://api.lever.co/v0/postings/acme?mode=json")'
        self.assertEqual(resolve._scan(js2, "", vendor_urls_only=True)[:2], ("lever", "acme"))


class TestLinkScore(unittest.TestCase):
    def test_international_is_not_intern(self):
        self.assertEqual(resolve.link_score("International Travel Insurance", "/travel-insurance"), 0)

    def test_listing_beats_careers_adjacent(self):
        jobs = resolve.link_score("apply now", "/careers/jobs")
        life = resolve.link_score("LIFE@ACME", "/careers/life-at-acme")
        hire = resolve.link_score("Hiring process", "/careers/how-we-hire")
        self.assertGreater(jobs, life)
        self.assertGreater(jobs, hire)
        self.assertGreater(resolve.link_score("View open roles", "/careers/x"),
                           resolve.link_score("Careers", "/careers"))

    def test_careers_host_counts_without_path(self):
        self.assertGreater(resolve.link_score("Apply Now", "/", "careers.acme.in"), 0)
        self.assertEqual(resolve.link_score("Apply Now", "/", "www.acme.in"), 0)

    def test_plain_careers_link_counts(self):
        self.assertGreater(resolve.link_score("Join Us", "/joinus"), 0)
        self.assertGreater(resolve.link_score("Careers", "/corporate/careers/"), 0)


class TestCandidateLinks(unittest.TestCase):
    def test_long_card_anchor_and_query_variants(self):
        card = "<div>" + "<span class='x'>decor</span>" * 40 + "Current Openings</div>"
        html = ('<a href="/careers/job-openings/">' + card + '</a>'
                '<a href="/careers/job-openings/?department=engineering">Engineering</a>'
                '<a href="https://jobs.example.org/x">Jobs</a>'
                '<a href="mailto:hr@acme.in">Careers</a>')
        links = resolve._candidate_links(html, "https://www.acme.in/careers/")
        self.assertEqual([u for _s, u in links], ["https://www.acme.in/careers/job-openings"])

    def test_careers_scripts_same_site_only(self):
        html = ('<script src="/wp-content/js/us-careers.js"></script>'
                '<script src="/_next/static/chunks/pages/careers-ab12.js"></script>'
                '<script src="/static/main.js"></script>'
                '<script src="https://cdn.other.com/careers.js"></script>')
        self.assertEqual(resolve._careers_scripts(html, "https://acme.in/careers"), [
            "https://acme.in/wp-content/js/us-careers.js",
            "https://acme.in/_next/static/chunks/pages/careers-ab12.js",
        ])


class TestChallenge(ResolverFixtureCase):
    def test_challenge_pages(self):
        waf = "<script>window.awsWafCookieDomainList = ['acme.in'];</script>"
        self.assertTrue(resolve.is_challenge("https://acme.in/careers", waf))
        self.assertTrue(resolve.is_challenge("https://validate.perfdrive.com/?ssa=1", _page("")))
        self.assertFalse(resolve.is_challenge("https://acme.in/careers", _page("Careers")))

    def test_challenge_everywhere_is_bot_blocked_not_bespoke(self):
        waf = _page("<script>window.awsWafCookieDomainList = ['acme.in'];</script>")
        pages = {"https://acme.in" + p: ("https://acme.in" + p, waf) for p in resolve.CAREERS_PATHS}
        pages["https://acme.in/"] = ("https://acme.in/", waf)
        res, _ = self.run_site(pages)
        self.assertEqual(res.error, "bot_blocked")
        self.assertIsNone(res.platform)

    def test_redirect_to_challenge_host_is_not_a_homepage(self):
        pages = {"https://acme.in/careers": ("https://validate.perfdrive.com/?ssc=x", _page("verify"))}
        res, _ = self.run_site(pages)
        self.assertEqual(res.error, "bot_blocked")


class TestResolveFollow(ResolverFixtureCase):
    def test_homepage_link_to_careers_page_is_bespoke(self):
        pages = {
            "https://acme.in/": ("https://acme.in/", _page('<a href="/joinus">Join Us</a>')),
            "https://acme.in/joinus": ("https://acme.in/joinus", _page("<h1>Work with us</h1>")),
        }
        res, _ = self.run_site(pages)
        self.assertEqual(res.platform, "bespoke")
        self.assertEqual(res.careers_url, "https://acme.in/joinus")

    def test_homepage_with_no_careers_link_stays_redirect(self):
        home = ("https://acme.in/", _page('<a href="/pricing">Pricing</a>'))
        pages = {"https://acme.in/careers": home, "https://acme.in/": home}
        res, _ = self.run_site(pages)
        self.assertEqual(res.error, "careers_path_redirects_to_homepage")

    def test_two_level_follow_reaches_board(self):
        pages = {
            "https://acme.in/": ("https://acme.in/", _page('<a href="/company/team-acme">Careers</a>')),
            "https://acme.in/company/team-acme": (
                "https://acme.in/company/team-acme",
                _page('<a href="/company/team-acme/openings">See open positions</a>',
                      title="Careers at Acme")),
            "https://acme.in/company/team-acme/openings": (
                "https://acme.in/company/team-acme/openings",
                _page('<a href="https://jobs.lever.co/acme/123">Engineer</a>')),
        }
        res, _ = self.run_site(pages)
        self.assertEqual((res.platform, res.token, res.readable), ("lever", "acme", True))
        self.assertTrue(res.found_via_hop)

    def test_careers_script_holds_board(self):
        pages = {
            "https://acme.in/careers": ("https://acme.in/careers",
                                        _page('<script src="/js/acme-careers.js"></script>')),
            "https://acme.in/js/acme-careers.js": (
                "https://acme.in/js/acme-careers.js",
                'fetch("https://api.lever.co/v0/postings/acme?group=team&mode=json")'),
        }
        res, _ = self.run_site(pages)
        self.assertEqual((res.platform, res.token), ("lever", "acme"))
        self.assertEqual(res.careers_url, "https://acme.in/careers")

    def test_product_page_reached_by_jobs_link_is_not_a_careers_page(self):
        pages = {
            "https://acme.in/": ("https://acme.in/", _page('<a href="/solutions/work-order-jobs">Jobs</a>')),
            "https://acme.in/solutions/work-order-jobs": (
                "https://acme.in/solutions/work-order-jobs",
                _page("Schedule jobs", title="Work Order and Job Management Software")),
        }
        res, _ = self.run_site(pages)
        self.assertEqual(res.error, "careers_path_redirects_to_homepage")

    def test_follow_budget_is_bounded(self):
        links = "".join('<a href="/careers/team-{0}">Open positions {0}</a>'.format(i) for i in range(20))
        pages = {"https://acme.in/careers": ("https://acme.in/careers", _page(links))}
        res, site = self.run_site(pages)
        hops = [t for t in res.tried if t.startswith("hop ")]
        self.assertEqual(len(hops), resolve.MAX_FOLLOW)
        self.assertEqual(res.platform, "bespoke")


if __name__ == "__main__":
    unittest.main()
