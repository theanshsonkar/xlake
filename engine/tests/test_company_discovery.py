"""Offline tests: company-list discovery (core.company_sources, pipeline.discover_companies),
the resolver's robots gate, Zoho Recruit India hosts, domain-mode Common Crawl tokens,
multi-crawl ids, and company-list hints in admit_boards."""

import html
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from core import company_sources as cs  # noqa: E402
from core import discovery  # noqa: E402
from pipeline import admit_boards, discover_companies as dc, enumerate_boards, resolve  # noqa: E402


def yc_page(companies, location="India", total=1, page=1, industry=None):
    props = {"companies": companies, "totalPages": total, "currentPage": page,
             "locationName": location, "industryName": industry}
    blob = html.escape(json.dumps({"component": "x", "props": props}), quote=True)
    return '<div id="app" data-page="{}"></div>'.format(blob)


ZEPTO = {"slug": "zepto", "name": "Zepto", "website": "https://www.zeptonow.com/",
         "location": "Mumbai, Maharashtra, India", "ycdc_status": "Active"}

CATEGORY = """
<div id="mw-subcategories"><h2>Subcategories</h2>
<a href="/wiki/Category:Software_companies_based_in_Mumbai">x</a></div>
<div id="mw-pages"><h2>Pages</h2>
<ul><li><a href="/wiki/List_of_Indian_IT_companies">List</a></li>
<li><a href="/wiki/Zerodha" title="Zerodha">Zerodha</a></li>
<li><a href="/wiki/Postman_(software)">Postman</a></li></ul>
<a href="/w/index.php?title=Category:X&amp;pagefrom=Q#mw-pages">next page</a>
</div><div id="catlinks"></div>
"""

TABLE = """
<table class="wikitable sortable"><tr><th>Company</th><th>Country</th></tr>
<tr><td><a href="https://en.wikipedia.org/wiki/Razorpay">Razorpay</a></td><td>Fintech</td><td>India</td></tr>
<tr><td><a href="https://en.wikipedia.org/wiki/Stripe,_Inc.">Stripe</a></td><td>Fintech</td><td>United States</td></tr>
<tr><td><a href="/wiki/Indiana_Co">Indiana</a></td><td>Indiana</td></tr>
<tr><td><a href="https://en.wikipedia.org/wiki/Redco?action=edit&amp;redlink=1" class="new">Redco</a></td><td>India</td></tr>
</table>
"""

RANKED = """
<table class="wikitable"><tr><th>Country</th><th>Companies</th></tr>
<tr><td>1</td><td><a href="/wiki/Germany">Germany</a></td><td>28</td></tr></table>
<table class="wikitable"><tr><th>Rank</th><th>Company</th><th>Country</th></tr>
<tr><td>1</td><td><a href="https://en.wikipedia.org/wiki/Apple_Inc.">Apple</a></td>
<td><span class="flagicon"><a href="/wiki/File:Flag_of_the_United_States.svg"><img src="x"></a></span> US</td></tr>
<tr><td>2</td><td><a href="/wiki/Samsung">Samsung</a></td>
<td><span class="flagicon"><a href="/wiki/File:Flag_of_South_Korea.svg"></a></span> South Korea</td></tr></table>
"""

ARTICLE = """<h1 id="firstHeading"><span>Zerodha</span></h1>
<table class="infobox vcard"><tr><th scope="row" class="infobox-label">Website</th>
<td class="infobox-data"><span class="url"><a rel="nofollow" class="external text"
href="https://zerodha.com/">zerodha.com</a></span></td></tr></table>"""


class TestYcParser(unittest.TestCase):
    def test_location_page(self):
        err, rows, total = cs.yc_location_page(yc_page([ZEPTO, {"name": "NoSite"}], total=4))
        self.assertIsNone(err)
        self.assertEqual(total, 4)
        self.assertEqual(rows, [{"name": "Zepto", "website": "https://www.zeptonow.com/",
                                 "location": "Mumbai, Maharashtra, India", "status": "Active",
                                 "ref": "yc:zepto"}])

    def test_unknown_location_is_a_failure_not_all_companies(self):
        err, rows, _ = cs.yc_location_page(yc_page([ZEPTO], location=None))
        self.assertEqual((err, rows), ("unknown_location", []))

    def test_not_a_listing(self):
        self.assertEqual(cs.yc_location_page("<html></html>")[0], "no_listing")


class TestWikipediaParsers(unittest.TestCase):
    def test_category(self):
        got = cs.wiki_category(CATEGORY)
        self.assertEqual(got["articles"], ["Zerodha", "Postman_(software)"])
        self.assertEqual(got["subcategories"], ["Category:Software_companies_based_in_Mumbai"])
        self.assertEqual(got["next"],
                         "https://en.wikipedia.org/w/index.php?title=Category:X&pagefrom=Q#mw-pages")

    def test_table_rows_by_country_word(self):
        self.assertEqual(cs.wiki_table_articles(TABLE, "India"), ["Razorpay"])

    def test_empty_country_keeps_every_row_explicitly(self):
        every = ["Razorpay", "Stripe,_Inc.", "Indiana_Co"]  # red link has no article
        self.assertEqual(cs.wiki_table_articles(TABLE, ""), every)
        self.assertEqual(cs.wiki_table_articles(TABLE), every)
        self.assertEqual(cs.wiki_table_articles(TABLE, "  "), every)
        self.assertEqual(cs.wiki_table_articles(TABLE, "Nowhere"), [])

    def test_name_not_in_first_cell_skips_rank_and_flags(self):
        # without name_header every table is read (a country table adds "Germany")
        self.assertEqual(cs.wiki_table_articles(RANKED, ""), ["Germany", "Apple_Inc.", "Samsung"])

    def test_name_header_picks_column_and_table(self):
        self.assertEqual(cs.wiki_table_articles(RANKED, "", "^Company$"), ["Apple_Inc.", "Samsung"])
        self.assertEqual(cs.wiki_table_articles(RANKED, "", "^Name$"), [])
        self.assertEqual(cs.wiki_table_articles(RANKED, "Korea", "^Company$"), ["Samsung"])

    def test_red_link_name_is_not_replaced_by_a_later_link(self):
        page = ('<table class="wikitable"><tr><th>Company</th><th>Industry</th></tr><tr><td>'
                '<a href="/w/index.php?title=Redco&amp;redlink=1" class="new">Redco</a></td>'
                '<td><a href="/wiki/Retail">Retail</a></td></tr></table>')
        self.assertEqual(cs.wiki_table_articles(page, ""), [])
        self.assertEqual(cs.wiki_table_articles(page, "", "^Company$"), [])

    def test_infobox_website_and_name(self):
        self.assertEqual(cs.wiki_infobox_website(ARTICLE), "https://zerodha.com/")
        self.assertEqual(cs.wiki_display_name(ARTICLE, "Zerodha"), "Zerodha")
        self.assertIsNone(cs.wiki_infobox_website("<p>no infobox</p>"))


class TestCompanyHost(unittest.TestCase):
    def test_official_host(self):
        self.assertEqual(cs.company_host("https://www.Zeptonow.com/"), "zeptonow.com")
        self.assertEqual(cs.company_host("groww.in"), "groww.in")

    def test_profiles_and_aggregators_are_not_company_sites(self):
        for url in ("https://www.linkedin.com/company/x", "https://www.naukri.com/x",
                    "https://www.crunchbase.com/organization/x", "https://wellfound.com/company/x",
                    "", "not a url"):
            self.assertIsNone(cs.company_host(url), url)


class FakeFetch:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        if url in self.pages:
            return self.pages[url], None
        return None, "http_404"


class TestCollect(unittest.TestCase):
    def test_yc_paginates_until_total_pages(self):
        base = "https://www.ycombinator.com/companies/location/india"
        f = FakeFetch({base: yc_page([ZEPTO], total=2),
                       base + "?page=2": yc_page([dict(ZEPTO, slug="groww", name="Groww",
                                                       website="https://groww.in")], total=2, page=2)})
        rows, errors = dc.collect_yc(["india"], f)
        self.assertEqual([r["name"] for r in rows], ["Zepto", "Groww"])
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["evidence"], base)

    def test_yc_failed_read_is_reported(self):
        rows, errors = dc.collect_yc(["india"], FakeFetch({}))
        self.assertEqual(rows, [])
        self.assertEqual(len(errors), 1)

    def test_yc_industry_list_needs_industry_name(self):
        base = "https://www.ycombinator.com/companies/industry/ai"
        rows, errors = dc.collect_yc(["ai"], FakeFetch({base: yc_page([ZEPTO], location=None, industry="AI")}),
                                     kind="industry")
        self.assertEqual([r["name"] for r in rows], ["Zepto"])
        rows, errors = dc.collect_yc(["nope"], FakeFetch({
            "https://www.ycombinator.com/companies/industry/nope": yc_page([ZEPTO], location=None)}),
            kind="industry")
        self.assertEqual((rows, len(errors)), ([], 1))

    def test_yc_all_directory_needs_no_name_and_stops_at_clamped_page(self):
        base = "https://www.ycombinator.com/companies/location/all"
        # YC clamps page 3 to its last page (2): the repeat is not read as new companies
        f = FakeFetch({base: yc_page([ZEPTO], location=None, total=3),
                       base + "?page=2": yc_page([dict(ZEPTO, slug="b", name="B", website="https://b.io")],
                                                 location=None, total=3, page=2),
                       base + "?page=3": yc_page([ZEPTO], location=None, total=3, page=2)})
        rows, errors = dc.collect_yc([], f, kind="all")
        self.assertEqual([r["name"] for r in rows], ["Zepto", "B"])
        self.assertEqual(errors, [])

    def test_yc_status_filter(self):
        base = "https://www.ycombinator.com/companies/location/all"
        f = FakeFetch({base: yc_page([ZEPTO, dict(ZEPTO, name="Gone", website="https://gone.io",
                                                  ycdc_status="Inactive"),
                                      dict(ZEPTO, name="Pub", website="https://pub.io",
                                           ycdc_status="Public")], location=None)})
        rows, _ = dc.collect_yc([], f, kind="all", statuses=["Active", "Public"])
        self.assertEqual([r["name"] for r in rows], ["Zepto", "Pub"])

    def test_yc_region_order_is_industries_locations_all(self):
        u = "https://www.ycombinator.com/companies/"
        f = FakeFetch({
            u + "industry/ai": yc_page([dict(ZEPTO, name="AiCo", website="https://ai.co")],
                                       location=None, industry="AI"),
            u + "location/india": yc_page([dict(ZEPTO, name="InCo", website="https://in.co")]),
            u + "location/all": yc_page([dict(ZEPTO, name="AllCo", website="https://all.co")], location=None)})
        rows, errors = dc.collect_yc_region(
            {"yc_industries": ["ai"], "yc_locations": ["india"], "yc_all": True}, f)
        self.assertEqual([r["name"] for r in rows], ["AiCo", "InCo", "AllCo"])
        self.assertEqual(errors, [])

    def test_yc_site_that_is_a_board_is_a_direct_board(self):
        self.assertEqual(dc.direct_board("https://jobs.ashbyhq.com/acme"),
                         {"platform": "ashby", "token": "acme"})
        self.assertEqual(dc.direct_board("https://job-boards.greenhouse.io/acme/jobs/1"),
                         {"platform": "greenhouse", "token": "acme"})
        self.assertIsNone(dc.direct_board("https://acme.com/careers"))  # resolver reads that
        self.assertIsNone(dc.direct_board("https://jobs.smartrecruiters.com/acme"))  # not a platform we read
        self.assertIsNone(dc.direct_board("https://www.workatastartup.com/companies/acme"))

    def test_direct_boards_are_resolved_without_fetch_and_keyed_by_board(self):
        rows = dc.dedupe_companies([
            {"name": "Acme", "website": "https://jobs.ashbyhq.com/acme", "source": "yc",
             "direct_board": {"platform": "ashby", "token": "acme"}},
            {"name": "Beta", "website": "https://jobs.ashbyhq.com/beta", "source": "yc",
             "direct_board": {"platform": "ashby", "token": "beta"}},
            {"name": "Odd", "website": "https://jobs.smartrecruiters.com/odd", "source": "yc"},
            {"name": "Work", "website": "https://www.workatastartup.com/companies/w", "source": "yc"}])
        self.assertEqual([r["name"] for r in rows], ["Acme", "Beta"])  # distinct, aggregator/vendor hosts dropped

        def boom(name, domain):
            raise AssertionError("a direct board must not be fetched")

        resolved = dc.resolve_all(rows, {}, boom)
        cands = dc.candidate_rows(rows, resolved, [])
        self.assertEqual([(c["platform"], c["token"], c["company"]) for c in cands],
                         [("ashby", "acme", "Acme"), ("ashby", "beta", "Beta")])
        self.assertNotIn("company_domain", cands[0])

    def test_wikipedia_tables_categories_articles(self):
        w = "https://en.wikipedia.org/wiki/"
        f = FakeFetch({w + "List_of_unicorns": TABLE, w + "Category:Tech_of_India": CATEGORY,
                       w + "Zerodha": ARTICLE,
                       w + "Razorpay": ARTICLE.replace("zerodha.com", "razorpay.com")
                                               .replace("Zerodha", "Razorpay")})
        cfg = {"wikipedia_tables": [{"page": "List_of_unicorns", "country": "India"}],
               "wikipedia_categories": ["Category:Tech_of_India"], "category_depth": 0}
        rows, errors = dc.collect_wikipedia(cfg, f)
        self.assertEqual([(r["name"], r["website"]) for r in rows],
                         [("Razorpay", "https://razorpay.com/"), ("Zerodha", "https://zerodha.com/")])
        # depth 0: the subcategory is not read; the "next page" link is followed (and fails)
        self.assertNotIn(w + "Category:Software_companies_based_in_Mumbai", f.calls)
        self.assertTrue(any("pagefrom=Q" in c for c in f.calls))
        self.assertTrue(any("Postman" in e for e in errors))

    def test_dedupe_by_host_first_source_wins(self):
        rows = dc.dedupe_companies([
            {"name": "Zepto", "website": "https://zeptonow.com", "source": "yc"},
            {"name": "Zepto (company)", "website": "https://www.zeptonow.com/", "source": "wikipedia"},
            {"name": "Profile", "website": "https://linkedin.com/company/z", "source": "yc"}])
        self.assertEqual([(r["name"], r["domain"]) for r in rows], [("Zepto", "zeptonow.com")])

    def test_empty_source_is_failed(self):
        got = dc.collect({"yc_locations": ["india"], "wikipedia_categories": []}, FakeFetch({}))
        self.assertEqual(got["failed_sources"], ["yc"])
        self.assertEqual(got["companies"], [])


class TestResolveAndCandidates(unittest.TestCase):
    COMPANIES = [{"name": "Zepto", "domain": "zeptonow.com", "source": "yc"},
                 {"name": "Groww", "domain": "groww.in", "source": "yc"},
                 {"name": "Old", "domain": "old.in", "source": "wikipedia"},
                 {"name": "Fresh", "domain": "fresh.in", "source": "wikipedia"}]

    def test_resolve_skips_cached_and_builds_candidates(self):
        calls = []

        def fake_resolve(name, domain):
            calls.append(domain)
            table = {
                "zeptonow.com": ("lever", "zepto", True),
                "groww.in": ("greenhouse", "groww", True),
                "fresh.in": ("freshteam", "fresh", False),
            }
            p, t, readable = table.get(domain, (None, None, False))
            return resolve.Resolution(company=name, domain=domain, platform=p, token=t,
                                      readable=readable, careers_url="https://{}/careers".format(domain))

        cached = {"old.in": {"platform": None, "token": None, "readable": False, "error": "bot_blocked"}}
        resolved = dc.resolve_all(self.COMPANIES, cached, fake_resolve, workers=2)
        self.assertEqual(sorted(calls), ["fresh.in", "groww.in", "zeptonow.com"])
        registry = [{"platform": "greenhouse", "token": "groww"}]
        rows = dc.candidate_rows(self.COMPANIES, resolved, registry)
        self.assertEqual(rows, [{"platform": "lever", "token": "zepto", "company": "Zepto",
                                 "company_domain": "zeptonow.com", "source": "company-list:yc",
                                 "careers_url": "https://zeptonow.com/careers"}])
        # a board reached through a redirect to another site keeps no list name
        resolved["zeptonow.com"]["careers_url"] = "https://acquirer.com/careers"
        moved = dc.candidate_rows(self.COMPANIES, resolved, registry)[0]
        self.assertNotIn("company", moved)
        self.assertNotIn("company_domain", moved)
        t = dc.tally(self.COMPANIES, resolved)
        self.assertEqual(t["bot_blocked"], 1)
        self.assertEqual(t["freshteam"], 1)


class TestResolveLimit(unittest.TestCase):
    def test_resolves_only_n_new_companies_and_continues_next_run(self):
        comps = [{"name": n, "domain": n + ".com", "website": "https://" + n + ".com",
                  "source": "wikipedia", "ref": "w:" + n, "evidence": "e"} for n in "abcd"]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(dc, "DISCOVERY_CACHE_DIR", tmp), \
                mock.patch.object(dc, "REGISTRY_PATH", os.path.join(tmp, "none.json")), \
                mock.patch.object(dc, "CONFIG_PATH", os.path.join(tmp, "cfg.json")), \
                mock.patch.object(resolve, "resolve") as res:
            res.side_effect = lambda name, dom: SimpleNamespace(
                platform="workday", token=name, readable=True, careers_url="https://" + dom,
                evidence="", error=None)
            dc._dump(dc.CONFIG_PATH, {"r": {"wikipedia_tables": [{"page": "P"}]}})
            dc._dump(os.path.join(tmp, "companies_r.json"), comps)
            for expect_calls in (2, 4):
                self.assertEqual(dc.main(["--region", "r", "--resolve-limit", "2"]), 0)
                self.assertEqual(res.call_count, expect_calls)
            cached = dc._load(os.path.join(tmp, "resolved_r.json"), {})
            self.assertEqual(sorted(cached), ["a.com", "b.com", "c.com", "d.com"])


class TestResolverRobots(unittest.TestCase):
    def test_disallowed_page_is_not_fetched(self):
        with mock.patch.object(resolve.robots, "allowed", return_value=(False, "robots_disallow")), \
                mock.patch.object(resolve.urllib.request, "urlopen") as op:
            status, _final, body, err = resolve._fetch_page("https://example.com/careers")
        op.assert_not_called()
        self.assertEqual((status, body, err), (None, "", "robots_disallow"))

    def test_rate_limited_host_is_left_alone(self):
        with mock.patch.object(resolve.robots, "allowed", return_value=(True, "ok")), \
                mock.patch.object(resolve.robots, "is_rate_limited", return_value=True), \
                mock.patch.object(resolve.urllib.request, "urlopen") as op:
            err = resolve._fetch_page("https://example.com/careers")[3]
        op.assert_not_called()
        self.assertEqual(err, "rate_limited_backoff")


class TestResolverHomepageFallback(unittest.TestCase):
    def test_same_site_allows_subdomains_only(self):
        self.assertTrue(resolve._same_site("careers.acme.com", "www.acme.com"))
        self.assertTrue(resolve._same_site("acme.com", "acme.com:443"))
        self.assertFalse(resolve._same_site("acme.com", "careers.acme.com"))
        self.assertFalse(resolve._same_site("notacme.com", "acme.com"))

    def test_homepage_careers_link_to_subdomain_board(self):
        home = ('<html>' + 'x' * 2100 + '<a href="https://careers.acme.com/">Careers</a>'
                '<a href="https://unstop.com/acme">Careers on Unstop</a></html>')
        board = '<a href="https://jobs.lever.co/acme/123">SDE Intern</a>'

        def fake_fetch(url, user_agent=None):
            if url == "https://acme.com/":
                return 200, url, home, None
            if url == "https://careers.acme.com":
                return 200, url, board, None
            return 404, url, "", "http_404"

        with mock.patch.object(resolve, "_fetch_page", side_effect=fake_fetch):
            r = resolve.resolve("Acme", "acme.com")
        self.assertEqual((r.platform, r.token, r.readable, r.found_via_hop), ("lever", "acme", True, True))
        self.assertIn("/ -> 200", r.tried)
        self.assertFalse(any("unstop" in t for t in r.tried))

    def test_homepage_not_read_when_a_careers_path_loads(self):
        page = "<html>" + "y" * 2100 + "</html>"
        seen = []

        def fake_fetch(url, user_agent=None):
            seen.append(url)
            if url.endswith("/careers"):
                return 200, url, page, None
            return 404, url, "", "http_404"

        with mock.patch.object(resolve, "_fetch_page", side_effect=fake_fetch):
            r = resolve.resolve("Acme", "acme.com")
        self.assertNotIn("https://acme.com/", seen)
        self.assertEqual(r.platform, "bespoke")


class TestZohoIndia(unittest.TestCase):
    def test_scan_keeps_india_host(self):
        p, t, _ = resolve._scan('<a href="https://acme.zohorecruit.in/jobs/Careers">jobs</a>', "")
        self.assertEqual((p, t), ("zohorecruit", "acme.zohorecruit.in"))
        p, t, _ = resolve._scan('<a href="https://acme.zohorecruit.com/jobs/Careers">jobs</a>', "")
        self.assertEqual((p, t), ("zohorecruit", "acme"))

    def test_adapter_host(self):
        self.assertEqual(boards.zoho_host("acme"), "acme.zohorecruit.com")
        self.assertEqual(boards.zoho_host("acme.zohorecruit.in"), "acme.zohorecruit.in")
        # anything else stays under zohorecruit.com, never an arbitrary host
        self.assertEqual(boards.zoho_host("evil.example.com"), "evil.example.com.zohorecruit.com")

    def test_adapter_reads_india_host(self):
        page = '<input type="hidden" id="jobs" value="{}">'.format(html.escape(json.dumps(
            [{"id": "7", "Posting_Title": "SDE Intern", "City": "Pune"}]), quote=True))
        with mock.patch.object(boards, "_request", return_value=(200, page, None)) as req:
            r = boards._zoho("acme.zohorecruit.in")
        self.assertEqual(req.call_args[0][0], "https://acme.zohorecruit.in/jobs/Careers")
        self.assertEqual(r.postings[0].url, "https://acme.zohorecruit.in/jobs/Careers/7")

    def test_evidence_url(self):
        e = admit_boards.build_entry("zohorecruit", "acme.zohorecruit.in", "Acme", 3)
        self.assertTrue(e["evidence"].startswith("https://acme.zohorecruit.in/jobs/Careers "))


class TestDomainTokens(unittest.TestCase):
    def test_subdomain_and_keep_host(self):
        self.assertEqual(enumerate_boards.domain_token("https://acme.keka.com/careers", "keka.com"), "acme")
        self.assertEqual(enumerate_boards.domain_token("https://Acme.zohorecruit.in/jobs", "zohorecruit.in"),
                         "acme.zohorecruit.in")
        self.assertEqual(enumerate_boards.domain_token("https://www.keka.com/x", "keka.com"), "")
        self.assertEqual(enumerate_boards.domain_token("https://acme.keka.com.evil.io/", "keka.com"), "")

    def test_eightfold_token_needs_domain_param(self):
        f = enumerate_boards._eightfold_token_from_url
        self.assertEqual(f("https://nvidia.eightfold.ai/careers?domain=nvidia.com&pid=1"),
                         "nvidia|nvidia.com")
        self.assertEqual(f("https://nvidia.eightfold.ai/careers"), "")
        self.assertEqual(f("https://www.eightfold.ai/careers?domain=x.com"), "")
        self.assertEqual(f("https://acme.eightfold.ai/careers?domain=bad"), "")

    def test_domain_mode_unions_recent_crawls(self):
        seen = []

        def fake_collect(crawl, query, mode, host, platform, max_pages, tokens):
            seen.append((crawl, query))
            tokens.add("{}-{}".format(host.split(".")[0], crawl[-1]))

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(enumerate_boards, "CACHE_DIR", d), \
                mock.patch.object(enumerate_boards, "_latest_crawl", return_value="C3"), \
                mock.patch.object(enumerate_boards, "_recent_crawls", return_value=["C3", "C2"]), \
                mock.patch.object(enumerate_boards, "_collect", side_effect=fake_collect):
            toks = enumerate_boards.enumerate_platform("zohorecruit")
            gh = enumerate_boards.enumerate_platform("ashby")
        self.assertEqual(seen[:4], [("C3", "zohorecruit.com"), ("C2", "zohorecruit.com"),
                                    ("C3", "zohorecruit.in"), ("C2", "zohorecruit.in")])
        self.assertEqual(toks, ["zohorecruit-2", "zohorecruit-3"])
        self.assertEqual(seen[4:], [("C3", "jobs.ashbyhq.com/*")])  # path mode: one crawl
        self.assertEqual(gh, ["jobs-3"])

    def test_recent_crawls_pinned_and_cached(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"CC_CRAWL_IDS": "A, B,C"}):
                self.assertEqual(discovery.recent_crawls(d, 2), ["A", "B"])
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CC_CRAWL_IDS", None)
                get = mock.Mock(return_value=json.dumps([{"id": "X"}, {"id": "Y"}, {"id": "Z"}]))
                self.assertEqual(discovery.recent_crawls(d, 2, get=get), ["X", "Y"])
                self.assertEqual(discovery.recent_crawls(d, 2, get=get), ["X", "Y"])
                self.assertEqual(get.call_count, 1)


class TestAdmissionRateLimits(unittest.TestCase):
    def _run(self, tokens, answers):
        calls = []

        def verify(p, t):
            calls.append(t)
            status, error = answers.get(t, (200, None))
            posts = [] if error else [SimpleNamespace(title="Graduate Software Engineer", location="Pune", meta={})]
            return SimpleNamespace(platform=p, token=t, count=len(posts), error=error,
                                   status=status, postings=posts)

        out = admit_boards.run_admission({"workday": tokens}, [], list_board_fn=verify,
                                         require_tech_posting=True, refused_fn=lambda p: None)
        return calls, out["report"]["workday"], out

    def test_429_defers_only_that_cluster(self):
        toks = ["a.wd3.myworkdayjobs.com|a|X", "b.wd3.myworkdayjobs.com|b|X",
                "c.wd5.myworkdayjobs.com|c|X"]
        calls, r, out = self._run(toks, {toks[0]: (429, "workday_rate_limited_429")})
        self.assertEqual(calls, [toks[0], toks[2]])  # wd3 left alone, wd5 still checked
        self.assertEqual((r["deferred"], r["blocked"], r["admit"]), (2, 0, 1))

    def test_failure_streak_is_per_cluster(self):
        bad = ["t{}.wd3.myworkdayjobs.com|t{}|X".format(i, i) for i in range(6)]
        good = "g.wd1.myworkdayjobs.com|g|X"
        answers = {t: (403, "workday_http_403") for t in bad}
        calls, r, _ = self._run(bad + [good], answers)
        self.assertEqual(len(calls), 6)  # 5 failures on wd3, 6th wd3 deferred, wd1 checked
        self.assertEqual((r["blocked"], r["deferred"], r["admit"]), (5, 1, 1))

    def test_keys(self):
        self.assertEqual(admit_boards.service_key("workday", "x.wd5.myworkdayjobs.com|x|S"),
                         "workday:wd5.myworkdayjobs.com")
        self.assertEqual(admit_boards.service_key("greenhouse", "acme"), "greenhouse")
        self.assertEqual(admit_boards.rate_limit_key("keka", "acme"), "keka:acme")
        self.assertIn("successfactors", admit_boards.PLATFORM_POLICY)


class TestIndiaAddressWithUsCityWord(unittest.TestCase):
    def test_india_named_location_is_not_us(self):
        from core import filters
        self.assertEqual(filters.location_bucket("Hyderabad - Phoenix Aquila, India"),
                         filters.INDIA_LOCATED)
        self.assertEqual(filters.location_bucket("Phoenix, AZ"), filters.US_LOCATED)
        self.assertEqual(filters.location_bucket("Indianapolis, IN"), filters.US_LOCATED)
        self.assertEqual(filters.location_bucket("Bengaluru, India; Austin, TX"), filters.US_LOCATED)


class TestAdmitHints(unittest.TestCase):
    def _verifier(self, platform, token):
        posts = [SimpleNamespace(title="Software Engineer Intern", location="Bengaluru", meta={})]
        return SimpleNamespace(platform=platform, token=token, count=1, error=None, postings=posts)

    def test_hinted_candidates_first_and_entry_carries_company_facts(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write(json.dumps({"platform": "lever", "token": "zepto", "company": "Zepto",
                                 "company_domain": "zeptonow.com", "source": "company-list:yc",
                                 "careers_url": "https://zeptonow.com/careers"}) + "\n")
            fh.write(json.dumps({"platform": "lever", "token": "crawled"}) + "\n")
        caches, hints = {"lever": ["a", "b"]}, {}
        try:
            self.assertEqual(admit_boards.load_extra_candidates(fh.name, caches, hints), 2)
        finally:
            os.unlink(fh.name)
        self.assertEqual(list(hints), [("lever", "zepto")])
        calls = []

        def verify(p, t):
            calls.append(t)
            return self._verifier(p, t)

        out = admit_boards.run_admission(caches, [], list_board_fn=verify, max_checks=1,
                                         check_offset=1, require_tech_posting=True,
                                         refused_fn=lambda p: None, hints=hints)
        self.assertEqual(calls, ["zepto"])  # the hinted board is checked before the window
        e = out["admit_entries"][0]
        self.assertEqual((e["company"], e["company_domain"], e["source"]),
                         ("Zepto", "zeptonow.com", "discovery"))
        self.assertIn("company-list:yc via https://zeptonow.com/careers", e["evidence"])

    def test_early_career_rule_still_applies_to_hinted(self):
        hints = {("lever", "zepto"): {"company": "Zepto", "source": "company-list:yc"}}

        def verify(p, t):
            posts = [SimpleNamespace(title="Staff Engineer", location="Bengaluru", meta={})]
            return SimpleNamespace(platform=p, token=t, count=1, error=None, postings=posts)

        out = admit_boards.run_admission({"lever": ["zepto"]}, [], list_board_fn=verify,
                                         require_tech_posting=True, refused_fn=lambda p: None,
                                         hints=hints)
        self.assertEqual(out["admit_entries"], [])
        self.assertEqual(out["report"]["lever"]["no_served_tech_posting"], 1)


if __name__ == "__main__":
    unittest.main()


class ResolveBudgetTest(unittest.TestCase):
    def test_time_budget_leaves_the_rest_unresolved_for_next_run(self):
        from pipeline import discover_companies as dc
        ticks = iter(range(100))
        companies = [{"name": n, "domain": n + ".com", "source": "yc"} for n in "abcd"]
        calls = []

        def fake(name, domain):
            calls.append(domain)
            return None

        orig = dc.resolution_record
        dc.resolution_record = lambda res: {"error": "bespoke"}
        try:
            out = dc.resolve_all(companies, {}, fake, workers=1, max_seconds=2,
                                 clock=lambda: next(ticks))
        finally:
            dc.resolution_record = orig
        self.assertEqual(calls, ["a.com"])
        self.assertEqual(set(out), {"a.com"})  # b, c, d are not cached: read next run
