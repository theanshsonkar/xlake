import gzip
import json
import os
import tempfile
import unittest
from datetime import date

from core import deep_links as dl
from pipeline import benchmark_seeds as bs
from pipeline import deep_links as pl

TODAY = date(2026, 12, 8)

ITEM = {"name": "Zephyr Scholars Research Programme", "organiser": "Zephyr Institute of Advanced Studies",
        "category": "research", "region": "india", "official_url": "https://www.zias.ac.in/",
        "domain": "zias.ac.in", "extra_domains": [], "aliases": ["ZSRP"], "note": "", "http_status": 200}
OTHER = dict(ITEM, name="Some Other Programme", aliases=[])


def page(title, body, h1=None):
    return "<html><head><title>%s</title></head><body><h1>%s</h1><p>%s</p></body></html>" % (title, h1 or title, body)


GOOD = page("Zephyr Scholars Research Programme | ZIAS",
            "The Zephyr Scholars Research Programme (ZSRP) at the Zephyr Institute of Advanced Studies. "
            "Eligibility: students in the final years of a BSc. Apply by 15 January 2027.")
NEWS = page("News: Zephyr Scholars Research Programme results announced",
            "The Zephyr Scholars Research Programme at Zephyr Institute of Advanced Studies selected students. Apply next year.")
BODY_ONLY = page("Notices | ZIAS", "Zephyr Scholars Research Programme applications are open. Eligibility and deadline inside.",
                 h1="Notices")
FRONT = ('<html><head><title>ZIAS</title></head><body><a href="/programmes">Programmes</a>'
         '<a href="/careers/jobs">Jobs</a><a href="https://other.example.org/zsrp">ZSRP elsewhere</a>'
         '<a href="/academic/zsrp-apply">Zephyr Scholars Research Programme</a></body></html>')
SITEMAP = ("<urlset><url><loc>https://www.zias.ac.in/</loc></url>"
           "<url><loc>https://www.zias.ac.in/news/zsrp-2026-results</loc></url>"
           "<url><loc>https://www.zias.ac.in/files/zephyr-scholars-research-programme.pdf</loc></url>"
           "<url><loc>https://www.zias.ac.in/academic/zephyr-scholars-research-programme</loc></url>"
           "<url><loc>https://www.zias.ac.in/academic/zephyr-scholars</loc></url>"
           "<url><loc>https://www.zias.ac.in/about/history</loc></url></urlset>")


class ItemTests(unittest.TestCase):
    def test_hosts_are_own_domains_only(self):
        item = dict(ITEM, extra_domains=["unstop.com", "scholarships.gov.in", "devpost.com"])
        self.assertEqual(dl.item_hosts(item), ["www.zias.ac.in", "scholarships.gov.in"])

    def test_variants_name_alias_acronym_and_drop_organiser_alias(self):
        item = dict(ITEM, name="Kishore Vaigyanik Protsahan Yojana (KVPY)", organiser="Indian Institute of Science",
                    aliases=["IISc", "Indian Institute of Science"])
        v = dl.variants(item)
        self.assertIn("KVPY", v)
        self.assertNotIn("Indian Institute of Science", v)
        self.assertTrue(any("Kishore" in x for x in v))
        self.assertNotIn("Indian Institute of Science", v)

    def test_alias_of_only_organiser_words_is_dropped(self):
        item = dict(ITEM, name="Harry S. Truman Scholarship", organiser="Truman Scholarship Foundation", aliases=["Truman"])
        self.assertEqual(dl.variants(item), ["Harry S. Truman Scholarship"])

    def test_item_key_is_stable(self):
        self.assertEqual(dl.item_key(ITEM), "research|zephyr scholars research programme|zias.ac.in")


class RankTests(unittest.TestCase):
    def urls(self):
        from core import discovery
        return discovery.parse_sitemap(SITEMAP)[1]

    def test_sitemap_ranking_prefers_full_name_and_skips_news_pdf_homepage(self):
        ranked = dl.rank(((u, "") for u in self.urls()), ITEM)
        self.assertEqual([u for u, _ in ranked][0], "https://www.zias.ac.in/academic/zephyr-scholars-research-programme")
        joined = " ".join(u for u, _ in ranked)
        self.assertNotIn("/news/", joined)
        self.assertNotIn(".pdf", joined)
        self.assertNotIn("history", joined)

    def test_off_domain_and_aggregator_links_are_never_candidates(self):
        pairs = [("https://other.example.org/zsrp", "Zephyr Scholars Research Programme"),
                 ("https://unstop.com/zephyr-scholars-research-programme", ""),
                 ("https://www.zias.ac.in/x/zephyr-scholars-research-programme", "")]
        self.assertEqual([u for u, _ in dl.rank(pairs, ITEM)], ["https://www.zias.ac.in/x/zephyr-scholars-research-programme"])

    def test_anchor_text_and_hubs(self):
        anchors = dl.extract_anchors(FRONT, "https://www.zias.ac.in/")
        self.assertIn(("https://www.zias.ac.in/programmes", "Programmes"), anchors)
        hubs = dl.hub_links(anchors, ITEM)
        self.assertIn("https://www.zias.ac.in/programmes", hubs)
        self.assertFalse([h for h in hubs if "careers" in h or "other.example" in h])
        top = dl.rank(anchors, ITEM)[0]
        self.assertEqual(top[0], "https://www.zias.ac.in/academic/zsrp-apply")


class ConfirmTests(unittest.TestCase):
    URL = "https://www.zias.ac.in/academic/zephyr-scholars-research-programme"

    def test_programme_page_is_confirmed_with_short_quote(self):
        ev = dl.confirm_page(GOOD, ITEM, self.URL, TODAY)
        self.assertIsNotNone(ev)
        self.assertLessEqual(len(ev["quote"]), 300)
        self.assertEqual(ev["url"], self.URL)

    def test_news_page_naming_the_programme_fails(self):
        self.assertIsNone(dl.confirm_page(NEWS, ITEM, self.URL, TODAY))
        self.assertIsNone(dl.confirm_page(GOOD, ITEM, "https://www.zias.ac.in/news/zephyr-scholars-research-programme", TODAY))

    def test_body_mention_without_heading_fails(self):
        self.assertIsNone(dl.confirm_page(BODY_ONLY, ITEM, "https://www.zias.ac.in/notices/list", TODAY))

    def test_homepage_pdf_offdomain_and_aggregator_fail(self):
        for url in ("https://www.zias.ac.in/", "https://www.zias.ac.in/a/zsrp.pdf",
                    "https://other.example.org/zsrp", "https://unstop.com/zsrp-programme"):
            self.assertIsNone(dl.confirm_page(GOOD, ITEM, url, TODAY), url)

    def test_other_programme_page_and_missing_cue_fail(self):
        self.assertIsNone(dl.confirm_page(page("Summer Internship | ZIAS", "Eligibility and apply here."), ITEM, self.URL, TODAY))
        self.assertIsNone(dl.confirm_page(page("Zephyr Scholars Research Programme", "A history of the Zephyr Institute of Advanced Studies."),
                                          ITEM, self.URL, TODAY))

    def test_acronym_alias_confirms(self):
        ev = dl.confirm_page(page("ZSRP programme at ZIAS", "ZSRP eligibility and how to apply. Zephyr Institute of Advanced Studies."),
                             ITEM, "https://www.zias.ac.in/zsrp", TODAY)
        self.assertEqual(ev["matched_name"], "ZSRP")


class SingleWordNameTests(unittest.TestCase):
    ITEM = dict(ITEM, name="Erasmus+ Student Mobility", aliases=["Erasmus+"], organiser="European Commission",
                official_url="https://erasmus-plus.example.eu/", domain="erasmus-plus.example.eu")

    def test_brand_alias_alone_does_not_confirm_a_data_page(self):
        data = page("Erasmus and your data", "Privacy notice. Apply, eligibility and deadline words appear here. European Commission.")
        self.assertIsNone(dl.confirm_page(data, self.ITEM, "https://erasmus-plus.example.eu/erasmus-and-your-data", TODAY))

    def test_brand_alias_confirms_a_programme_page(self):
        ok = page("Erasmus+ programme", "Eligibility and how to apply. European Commission.")
        self.assertIsNotNone(dl.confirm_page(ok, self.ITEM, "https://erasmus-plus.example.eu/erasmus-programme", TODAY))


class PrecisionTests(unittest.TestCase):
    """Pages that merely sit near the programme's name must not confirm."""
    ORG = dict(ITEM, name="Birla Quantum Scholarship", organiser="Birla Group", aliases=[], domain="birla.example.org",
               official_url="https://birla.example.org/")

    def confirm(self, item, title, body, url, h1=None, head_extra=""):
        html = page(title, body, h1=h1).replace("<head>", "<head>" + head_extra)
        return dl.confirm_page(html, item, url, TODAY)

    def test_organiser_named_page_is_not_the_programme(self):
        body = "Apply for our programmes. Eligibility and deadline. Birla Group."
        self.assertIsNone(self.confirm(self.ORG, "Birla Group Science Company", body, "https://birla.example.org/businesses/science"))
        self.assertIsNotNone(self.confirm(self.ORG, "Birla Quantum Scholarship | Birla Group", body,
                                          "https://birla.example.org/scholarships/birla-quantum-scholarship"))

    def test_long_headline_that_contains_the_words_is_a_story(self):
        item = dict(ITEM, name="Space Student Programme", aliases=[], organiser="Zephyr Space Organisation")
        body = "Eligibility, deadline and how to apply. Zephyr Space Organisation."
        self.assertIsNone(self.confirm(item, "Zephyr conducts student interactions with Gaganyatri onboard ISS", body,
                                       "https://www.zias.ac.in/space-student-interactions"))
        self.assertIsNotNone(self.confirm(item, "Space Student Programme", body, "https://www.zias.ac.in/space-student-programme"))

    def test_heading_must_say_the_kind_of_programme_the_name_says(self):
        item = dict(ITEM, name="Zephyr Summer Student Programme", aliases=[], organiser="Zephyr Institute of Advanced Studies")
        body = "Eligibility, deadline and how to apply. Zephyr Institute of Advanced Studies."
        self.assertIsNone(self.confirm(item, "Summer students shine at Zephyr", body, "https://www.zias.ac.in/summer-students-shine"))
        self.assertIsNotNone(self.confirm(item, "Summer Student Program | Zephyr", body, "https://www.zias.ac.in/summer-student-program"))

    def test_short_name_without_kind_word_must_be_the_whole_title(self):
        item = dict(ITEM, name="Zephyr Summer Student", aliases=[])
        body = "Eligibility, deadline and how to apply. Zephyr Institute of Advanced Studies."
        self.assertIsNone(self.confirm(item, "Summer students shine at Zephyr", body, "https://www.zias.ac.in/summer-students-shine"))
        self.assertIsNotNone(self.confirm(item, "Summer Student | Zephyr", body, "https://www.zias.ac.in/summer-student"))

    def test_article_metadata_and_story_urls_fail(self):
        body = "Eligibility, deadline and how to apply. Zephyr Institute of Advanced Studies."
        meta = '<meta property="article:published_time" content="2026-01-05">'
        self.assertIsNone(self.confirm(ITEM, "Zephyr Scholars Research Programme", body,
                                       "https://www.zias.ac.in/zephyr-scholars-research-programme", head_extra=meta))
        self.assertIsNone(self.confirm(ITEM, "My Zephyr Scholars Research Programme: 3 months in", body,
                                       "https://www.zias.ac.in/my-zephyr-scholars-research-programme-3-months-in"))
        self.assertIsNotNone(self.confirm(ITEM, "Zephyr Scholars Research Programme", body,
                                          "https://www.zias.ac.in/zephyr-scholars-research-programme-2027"))

    def test_alias_of_organiser_words_only_is_not_a_programme(self):
        item = dict(self.ORG, aliases=["Birla"])
        self.assertEqual(dl.variants(item), ["Birla Quantum Scholarship"])


class HandCheckedFailureTests(unittest.TestCase):
    """Failure modes found by replaying hand-checked benchmark items (organiser front page -> programme page)."""
    BODY = "Eligibility: undergraduates. Applications open in January; how to apply below."
    DREAM = {"name": "Dream Award", "organiser": "Scholarship America", "category": "scholarships",
             "official_url": "https://scholarshipamerica.org/", "domain": "scholarshipamerica.org", "extra_domains": [],
             "aliases": ["Scholarship America"]}
    SHPE = {"name": "SHPE Scholarships", "organiser": "Society of Hispanic Professional Engineers",
            "category": "scholarships", "official_url": "https://shpe.org/", "domain": "shpe.org", "extra_domains": [],
            "aliases": ["SHPE"]}
    FORD = {"name": "Ford Opportunity Scholarship", "organiser": "Ford Family Foundation", "category": "scholarships",
            "official_url": "https://www.tfff.org/", "domain": "tfff.org", "extra_domains": [],
            "aliases": ["Ford Family Foundation Scholarship"]}

    def dream_page(self, name):
        return page("%s - Scholarship America" % name, "The %s from Scholarship America. %s" % (name, self.BODY), h1=name)

    def test_organiser_name_alias_is_not_a_programme_name(self):
        self.assertEqual(dl.variants(self.DREAM), ["Dream Award"])
        self.assertEqual(dl.variants(dict(self.FORD, aliases=["The Ford Family Foundation"])), ["Ford Opportunity Scholarship"])
        legit = page("Is Scholarship America Legit? What to Know | Scholarship America", self.BODY)
        self.assertIsNone(dl.confirm_page(legit, self.DREAM, "https://scholarshipamerica.org/is-scholarship-america-legit/", TODAY))

    def test_run_together_slug_ranks_and_confirms(self):
        urls = ["https://scholarshipamerica.org/is-scholarship-america-legit/",
                "https://scholarshipamerica.org/how-to-apply-scholarship-america/",
                "https://scholarshipamerica.org/scholarship/dreamaward/",
                "https://scholarshipamerica.org/scholarship/nextsteps/"]
        ranked = [u for u, _ in dl.rank(((u, "") for u in urls), self.DREAM)]
        self.assertEqual(ranked, ["https://scholarshipamerica.org/scholarship/dreamaward/"])
        ev = dl.confirm_page(self.dream_page("Scholarship America Dream Award"), self.DREAM,
                             "https://scholarshipamerica.org/scholarship/dreamaward/", TODAY)
        self.assertEqual(ev["matched_name"], "Dream Award")

    def test_other_programme_on_the_same_site_does_not_confirm(self):
        url = "https://scholarshipamerica.org/scholarship/nextsteps/"
        self.assertIsNone(dl.confirm_page(self.dream_page("Scholarship America Next Steps Scholarship"), self.DREAM, url, TODAY))
        self.assertIsNone(dl.confirm_page(self.dream_page("Dream Award Recipients"), self.DREAM,
                                          "https://scholarshipamerica.org/scholarship/dreamaward/", TODAY))

    def test_host_name_does_not_lift_every_url_on_the_site(self):
        urls = ["https://shpe.org/2023-2/", "https://shpe.org/engage/", "https://shpe.org/about-shpe/",
                "https://shpe.org/about-shpe/governance/", "https://coro.example.org/visit/casino/"]
        self.assertEqual(dl.rank(((u, "") for u in urls), self.SHPE), [])
        self.assertEqual([u for u, _ in dl.rank([("https://shpe.org/engage/shpe-scholarships/", "")], self.SHPE)],
                         ["https://shpe.org/engage/shpe-scholarships/"])

    def test_history_and_about_pages_are_not_candidates(self):
        item = dict(self.FORD, name="Jeannette Rankin Scholarship", organiser="Rankin Foundation", aliases=[],
                    official_url="https://rankinfoundation.org/", domain="rankinfoundation.org")
        for url in ("https://rankinfoundation.org/history-of-jeannette-rankin-foundation/",
                    "https://rankinfoundation.org/about/history/", "https://rankinfoundation.org/about-jeannette-rankin/"):
            self.assertFalse(dl.is_candidate_url(url, item), url)
        self.assertTrue(dl.is_candidate_url("https://rankinfoundation.org/history-scholarship/", item))

    def test_front_page_link_named_like_the_programme_confirms(self):
        front = ('<a href="/scholarships/">Scholarships</a><a href="/scholarships/ford-opportunity/">Ford Opportunity</a>'
                 '<a href="/scholarships/ford-scholars/">Ford Scholars</a>')
        anchors = dl.extract_anchors(front, "https://www.tfff.org/")
        self.assertEqual(dl.rank(anchors, self.FORD)[0][0], "https://www.tfff.org/scholarships/ford-opportunity/")
        good = page("Ford Opportunity Scholarship | The Ford Family Foundation",
                    "The Ford Opportunity Scholarship from The Ford Family Foundation. " + self.BODY, h1="Ford Opportunity")
        self.assertIsNotNone(dl.confirm_page(good, self.FORD, "https://www.tfff.org/scholarships/ford-opportunity/", TODAY))
        sibling = page("Ford Scholars | The Ford Family Foundation", "The Ford Family Foundation. " + self.BODY)
        self.assertIsNone(dl.confirm_page(sibling, self.FORD, "https://www.tfff.org/scholarships/ford-scholars/", TODAY))
        hub = page("Scholarships | The Ford Family Foundation", "The Ford Family Foundation. " + self.BODY)
        self.assertIsNone(dl.confirm_page(hub, self.FORD, "https://www.tfff.org/scholarships/", TODAY))

    def test_page_that_names_a_different_programme_title_stays_unconfirmed(self):
        """Strict by design: when the organiser titles the page with another name, the benchmark needs an alias."""
        point = dict(self.FORD, name="Point Foundation Scholarship", organiser="Point Foundation", aliases=["Point Scholarship"],
                     official_url="https://pointfoundation.org/", domain="pointfoundation.org")
        flagship = page("Flagship Scholarship | Point Foundation", "Point Foundation. " + self.BODY, h1="Flagship Scholarship")
        self.assertIsNone(dl.confirm_page(flagship, point, "https://pointfoundation.org/scholarships/flagship", TODAY))
        self.assertIsNotNone(dl.confirm_page(flagship, dict(point, aliases=["Point Flagship Scholarship", "Flagship Scholarship"]),
                                             "https://pointfoundation.org/scholarships/flagship", TODAY))
        pun = page("ScholarSHPE - SHPE", "Society of Hispanic Professional Engineers. " + self.BODY, h1="ScholarSHPE")
        self.assertIsNone(dl.confirm_page(pun, self.SHPE, "https://shpe.org/engage/programs/scholarshpe/", TODAY))


class SiteWideNameTests(unittest.TestCase):
    """Found reviewing a live run: names every page of the site carries, and a family name on one member's page."""
    BODY = "Eligibility, deadline and how to apply."

    def test_site_name_in_the_title_does_not_confirm_a_sub_page(self):
        item = {"name": "Critical Language Scholarship Program", "organiser": "US Department of State",
                "category": "scholarships", "official_url": "https://clscholarship.org/", "domain": "clscholarship.org",
                "extra_domains": [], "aliases": ["CLS"]}
        home = dl.site_names(page("Critical Language Scholarship Program", "US Department of State."))
        sub = page("Critical Language Scholarship Program | Languages Offered", "US Department of State. " + self.BODY,
                   h1="Languages Offered")
        url = "https://clscholarship.org/languages"
        self.assertIsNotNone(dl.confirm_page(sub, item, url, TODAY))      # without the homepage it would pass
        self.assertIsNone(dl.confirm_page(sub, item, url, TODAY, home))

    def test_site_wide_heading_on_another_schemes_page_does_not_confirm(self):
        item = {"name": "Atal Innovation Mission", "organiser": "NITI Aayog", "category": "grants",
                "official_url": "https://aim.gov.in/", "domain": "aim.gov.in", "extra_domains": [], "aliases": ["AIM"]}
        header = "<h1>Atal Innovation Mission (AIM)</h1><h1>Atal Innovation Mission</h1>"
        home = dl.site_names("<html><head><title>AIM</title></head><body>%s</body></html>" % header)
        acic = ("<html><head><title>AIM</title></head><body>%s<h1>Atal Community Innovation Centre</h1>"
                "<p>NITI Aayog. %s</p></body></html>" % (header, self.BODY))
        self.assertIsNone(dl.confirm_page(acic, item, "https://aim.gov.in/acic.php", TODAY, home))

    def test_programme_page_still_confirms_next_to_the_site_name(self):
        item = dict(ITEM, name="Lund University Global Scholarship", organiser="Lund University", aliases=[],
                    official_url="https://www.lunduniversity.lu.se/", domain="lunduniversity.lu.se")
        home = dl.site_names(page("Lund University", "Welcome."))
        good = page("Lund University Global Scholarship | Lund University", "Lund University. " + self.BODY)
        url = "https://www.lunduniversity.lu.se/study/scholarships/lund-university-global-scholarship"
        self.assertIsNotNone(dl.confirm_page(good, item, url, TODAY, home))

    def test_one_member_of_a_family_is_not_the_family(self):
        family = dict(ITEM, name="Fulbright-Nehru Fellowships", organiser="United States-India Educational Foundation",
                      aliases=["Fulbright-Nehru"], official_url="https://www.usief.org.in/", domain="usief.org.in")
        member = dict(family, name="Fulbright-Nehru Master's Fellowships")
        html = page("2026-2027 Fulbright-Nehru Master's Fellowships - USIEF",
                    "United States-India Educational Foundation. " + self.BODY)
        url = "https://usief.org.in/fulbright-fellowships/fulbright-nehru-masters-fellowships/"
        self.assertIsNone(dl.confirm_page(html, family, url, TODAY))
        self.assertIsNotNone(dl.confirm_page(html, member, url, TODAY))

    def test_reordered_name_is_not_a_qualifier(self):
        item = dict(ITEM, name="Eiffel Excellence Scholarship", organiser="Campus France", aliases=[],
                    official_url="https://www.campusfrance.org/en", domain="campusfrance.org")
        html = page("France Excellence Eiffel scholarship program | Campus France", "Campus France. " + self.BODY)
        self.assertIsNotNone(dl.confirm_page(html, item, "https://www.campusfrance.org/en/france-excellence-eiffel-scholarship-program", TODAY))

    def test_index_file_is_a_homepage(self):
        for url in ("https://jds-scholarship.org/index.html", "https://x.org/en/index.php", "https://x.org/default.aspx"):
            self.assertTrue(dl.is_homepage(url), url)
        self.assertFalse(dl.is_homepage("https://x.org/scholarship/index-of-awards"))


class StateTests(unittest.TestCase):
    def test_outcomes_and_retry(self):
        ok = dl.make_record(ITEM, "confirmed", TODAY, {"url": "https://x.org/a", "quote": "q" * 400, "organiser_basis": "organiser_domain"})
        self.assertLessEqual(len(ok["quote"]), 300)
        self.assertNotIn("retry_after", ok)
        nf = dl.make_record(ITEM, "not_found", TODAY)
        self.assertEqual(nf["retry_after"], "2027-01-07")
        ff = dl.make_record(ITEM, "fetch_failed", TODAY, None, {"fail_count": 1})
        self.assertEqual((ff["retry_after"], ff["fail_count"]), ("2026-12-10", 2))
        with self.assertRaises(ValueError):
            dl.make_record(ITEM, "weird", TODAY)

    def test_due(self):
        self.assertTrue(dl.due(None, ITEM, TODAY))
        nf = dl.make_record(ITEM, "not_found", TODAY)
        self.assertFalse(dl.due(nf, ITEM, date(2026, 12, 20)))
        self.assertTrue(dl.due(nf, ITEM, date(2027, 1, 8)))
        ok = dl.make_record(ITEM, "confirmed", TODAY, {"url": "https://x.org/a", "quote": "q", "organiser_basis": "b"})
        self.assertFalse(dl.due(ok, ITEM, date(2030, 1, 1)))
        self.assertTrue(dl.due(ok, dict(ITEM, official_url="https://new.example.org/"), TODAY))  # front page changed

    def test_overrides_only_for_confirmed_and_current_url(self):
        ok = dl.make_record(ITEM, "confirmed", TODAY, {"url": "https://x.org/a", "quote": "q", "organiser_basis": "b"})
        state = {"items": {dl.item_key(ITEM): ok, dl.item_key(OTHER): dl.make_record(OTHER, "not_found", TODAY)}}
        self.assertEqual(dl.overrides(state, [ITEM, OTHER]), {dl.item_key(ITEM): "https://x.org/a"})
        self.assertEqual(dl.overrides(state, [dict(ITEM, official_url="https://elsewhere.org/")]), {})


class SeedOverrideTests(unittest.TestCase):
    def test_override_replaces_front_page_in_the_seed(self):
        # A fictional institute: a real domain could be covered by a hand seed (benchmark_seeds.covered_by).
        item = dict(ITEM, name="Aarohan Quantum Studentship", aliases=[], organiser="Ministry of Examples",
                    domain="example-institute.ac.in", official_url="https://example-institute.ac.in/")
        _s, _r, waiting = bs.generate([item])
        self.assertEqual(len(waiting), 1)
        url = "https://example-institute.ac.in/studentships/aarohan-quantum"
        seeds, _r, waiting = bs.generate([item], {dl.item_key(item): url})
        self.assertEqual(waiting, [])
        self.assertEqual([s["official_url"] for s in seeds["research"]], [url])
        self.assertEqual(seeds, bs.generate([item], {dl.item_key(item): url})[0])  # deterministic


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "dl.json")
        self.seeds = os.path.join(self.tmp.name, "seeds")
        self.requests = []
        self.pages = {"https://www.zias.ac.in/": FRONT, "https://www.zias.ac.in/academic/zsrp-apply": GOOD,
                      "https://www.zias.ac.in/academic/zephyr-scholars-research-programme": GOOD}

    def tearDown(self):
        self.tmp.cleanup()

    def fetch(self, url):
        self.requests.append(url)
        if url in self.pages:
            return 200, url, self.pages[url], None
        return 404, url, "", "http_404"

    def get(self, url):
        if url.endswith("/robots.txt"):
            return b"User-agent: *\nSitemap: https://www.zias.ac.in/sitemap.xml.gz\n"
        if url.endswith("sitemap.xml.gz"):
            return gzip.compress(SITEMAP.encode())
        raise OSError("nope")

    def run_once(self, items=None, **kw):
        args = dict(state_path=self.state, seeds_dir=self.seeds, today=TODAY, fetch=self.fetch,
                    sleep=lambda s: None, get=self.get, max_requests=60, benchmarks=items or [ITEM], allowed=lambda u: True)
        args.update(kw)
        return pl.run(**args)

    def read(self, path):
        with open(path, encoding="utf-8") as h:
            return h.read()

    def test_end_to_end_confirms_seeds_and_is_idempotent(self):
        first = self.run_once()
        self.assertEqual((first["confirmed"], first["still_needs_deep_link"]), (1, 0))
        seed_file = os.path.join(self.seeds, "benchmark_research.json")
        seeds = json.loads(self.read(seed_file))
        self.assertEqual([s["official_url"] for s in seeds], ["https://www.zias.ac.in/academic/zephyr-scholars-research-programme"])
        files = (self.state, seed_file)
        before = [self.read(f) for f in files]
        n = len(self.requests)
        second = self.run_once()
        self.assertEqual([self.read(f) for f in files], before)
        self.assertEqual((second["due"], len(self.requests)), (0, n))

    def test_front_page_links_are_used_when_there_is_no_sitemap(self):
        def no_sitemap(url):
            raise OSError("no sitemap")
        out = self.run_once(get=no_sitemap)
        self.assertEqual(out["confirmed"], 1)
        rec = json.loads(self.read(self.state))["items"][dl.item_key(ITEM)]
        self.assertEqual(rec["url"], "https://www.zias.ac.in/academic/zsrp-apply")
        self.assertEqual(self.requests[0], "https://www.zias.ac.in/")

    def test_not_found_is_recorded_with_retry_and_not_reread_early(self):
        self.pages = {"https://www.zias.ac.in/": FRONT}
        out = self.run_once(get=lambda u: (_ for _ in ()).throw(OSError("x")))
        self.assertEqual((out["confirmed"], out["not_found"]), (0, 1))
        rec = json.loads(self.read(self.state))["items"][dl.item_key(ITEM)]
        self.assertEqual((rec["outcome"], rec["retry_after"]), ("not_found", "2027-01-07"))
        n = len(self.requests)
        self.run_once(today=date(2026, 12, 20))
        self.assertEqual(len(self.requests), n)

    def test_403_blocks_and_never_confirms(self):
        out = self.run_once(fetch=lambda url: (403, url, "", "http_403"))
        self.assertEqual((out["confirmed"], out["blocked"]), (0, 1))
        self.assertEqual(out["seeds"], 0)

    def test_network_failure_is_fetch_failed_with_backoff(self):
        out = self.run_once(fetch=lambda url: (None, url, "", "URLError: boom"), get=lambda u: (_ for _ in ()).throw(OSError("x")))
        self.assertEqual(out["fetch_failed"], 1)
        rec = json.loads(self.read(self.state))["items"][dl.item_key(ITEM)]
        self.assertEqual((rec["retry_after"], rec["fail_count"]), ("2026-12-09", 1))

    def test_robots_refusal_is_blocked(self):
        out = self.run_once(fetch=lambda url: (None, url, "", "robots_disallow"), get=lambda u: (_ for _ in ()).throw(OSError("x")))
        self.assertEqual(out["blocked"], 1)

    def test_caps_and_dry_run(self):
        out = self.run_once(items=[ITEM, dict(OTHER, official_url="https://www.zias.ac.in/")], max_items=1, dry_run=True)
        self.assertEqual(out["deferred"], 1)
        self.assertFalse(os.path.exists(self.state))
        self.requests.clear()
        self.run_once(max_requests=1, state_path=os.path.join(self.tmp.name, "other.json"))
        self.assertLessEqual(len(self.requests), 1 + 0)

    def test_unreadable_homepage_confirms_nothing_and_retries_soon(self):
        def fetch(url):
            self.requests.append(url)
            if url.rstrip("/") == "https://www.zias.ac.in":
                return None, url, "", "URLError: timeout"
            return (200, url, GOOD, None) if url in self.pages else (404, url, "", "http_404")
        out = self.run_once(fetch=fetch)
        self.assertEqual((out["confirmed"], out["not_found"], out["fetch_failed"]), (0, 0, 1))

    def test_site_name_from_the_homepage_blocks_a_sub_page(self):
        self.pages["https://www.zias.ac.in/"] = FRONT.replace("<title>ZIAS</title>", "<title>Zephyr Scholars Research Programme</title>")
        self.pages["https://www.zias.ac.in/academic/zephyr-scholars-research-programme"] = page(
            "Zephyr Scholars Research Programme | Hostel rules", "Zephyr Institute of Advanced Studies. Eligibility and apply.",
            h1="Hostel rules")
        self.pages["https://www.zias.ac.in/academic/zsrp-apply"] = self.pages["https://www.zias.ac.in/academic/zephyr-scholars-research-programme"]
        self.assertEqual(self.run_once()["confirmed"], 0)

    def test_news_candidate_is_not_confirmed(self):
        self.pages = {"https://www.zias.ac.in/": FRONT, "https://www.zias.ac.in/academic/zsrp-apply": NEWS,
                      "https://www.zias.ac.in/academic/zephyr-scholars-research-programme": NEWS}
        self.assertEqual(self.run_once()["confirmed"], 0)


if __name__ == "__main__":
    unittest.main()
