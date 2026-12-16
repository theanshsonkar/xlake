import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import programme_hubs as ph  # noqa: E402
from pipeline import list_leads as run_mod  # noqa: E402

TODAY = date(2026, 12, 16)
SITEMAP = "https://startups.example.com/sitemap.xml"

ENTRY = {
    "id": "example-startups", "organiser": "Example for Startups", "brand": "Example for Startups",
    "category": "startup_founder", "region": "Global",
    "listing": {"urls": [SITEMAP]},
    "link": r"<loc>(?P<url>https://startups\.example\.com/programs/[^<]+)</loc>",
    "url_skip": r"/reports/",
    "name": ["title", "h1"],
}
GRANT_ENTRY = {
    "id": "example-fund", "organiser": "Example Foundation", "brand": "ExFund", "category": "grants",
    "region": "Europe", "listing": {"urls": ["https://fund.example.org/propose/"]},
    "link": r'href="(?P<url>/[a-z]+/)"', "name": ["h1", "title"],
}


def _page(title, body, h1=None):
    return ("<html><head><title>{}</title></head><body><nav>Apply menu</nav><main>{}<div>{}</div></main>"
            "<footer>x</footer></body></html>").format(title, "<h1>{}</h1>".format(h1) if h1 else "", body)


def _sitemap(*paths):
    return "<urlset>" + "".join("<url><loc>https://startups.example.com/programs/{}</loc></url>".format(p)
                                for p in paths) + "</urlset>"


class RegistryTests(unittest.TestCase):
    def test_the_shipped_registry_is_valid(self):
        path = os.path.join(run_mod.ENGINE_ROOT, "data", "operations", "programme_hubs.json")
        with open(path, encoding="utf-8") as handle:
            hubs = ph.validate_registry(json.load(handle))
        self.assertTrue(hubs)
        self.assertTrue(all(h["category"] in ph.CATEGORIES for h in hubs))

    def test_a_bad_category_a_missing_url_group_or_a_duplicate_id_is_refused(self):
        with self.assertRaises(ValueError):
            ph.validate_registry({"hubs": [dict(ENTRY, category="jobs")]})
        with self.assertRaises(ValueError):
            ph.validate_registry({"hubs": [dict(ENTRY, link="<loc>(.*)</loc>")]})
        with self.assertRaises(ValueError):
            ph.validate_registry({"hubs": [ENTRY, dict(ENTRY)]})
        with self.assertRaises(ValueError):
            ph.validate_registry({"hubs": [dict(ENTRY, listing={"urls": ["http://plain.example.com/"]})]})


class ListingTests(unittest.TestCase):
    def test_sitemap_links_without_skipped_urls(self):
        leads = ph.parse_listing(_sitemap("accelerator/india/", "reports/2024/", "academy/"), ENTRY, SITEMAP)
        self.assertEqual([lead["url"] for lead in leads], ["https://startups.example.com/programs/accelerator/india/",
                                                           "https://startups.example.com/programs/academy/"])


class NameTests(unittest.TestCase):
    def test_a_title_naming_the_programme_family_reads_family_then_part(self):
        html = _page("Japan - Example for Startups Accelerator", "", h1="Japan")
        self.assertEqual(ph.programme_name(html, ENTRY, ""), "Example for Startups Accelerator: Japan")

    def test_a_title_tail_that_is_only_the_organiser_is_dropped_and_the_brand_put_first(self):
        html = _page("Founders Academy - Example for Startups", "")
        self.assertEqual(ph.programme_name(html, ENTRY, ""), "Example for Startups: Founders Academy")

    def test_a_name_that_carries_the_brand_is_kept_as_it_is(self):
        html = _page("Example for Startups Accelerator: Canada", "")
        self.assertEqual(ph.programme_name(html, ENTRY, ""), "Example for Startups Accelerator: Canada")

    def test_h1_first_with_the_brand(self):
        html = _page("ExFund; CodeFund", "", h1="CodeFund")
        self.assertEqual(ph.programme_name(html, GRANT_ENTRY, ""), "ExFund: CodeFund")


class VerdictTests(unittest.TestCase):
    def test_an_apply_signal_makes_a_programme(self):
        for text in ("Applications are now closed. Register your interest", "Apply now", "Who is eligible?",
                     "Submit your proposals by 1 March", "Call for proposals", "Open call for startups"):
            self.assertEqual(ph.programme_verdict("Example Accelerator", text), (True, "apply"), text)

    def test_no_apply_signal(self):
        self.assertEqual(ph.programme_verdict("Example Fund", "The fund supported 100 founders."),
                         (False, "no_apply_signal"))

    def test_report_recipients_and_news_pages_are_not_programmes(self):
        for name in ("Example Fund 2024 Report", "Award recipients", "Shortlisted startups", "Accelerator news"):
            self.assertEqual(ph.programme_verdict(name, "Apply now"), (False, "not_a_programme"), name)

    def test_judge_keeps_name_tech_and_programme(self):
        verdict = ph.judge(_page("Growth Academy: AI for Security - Example for Startups",
                                 "<p>Apply now.</p>"),
                           ENTRY, "")
        self.assertEqual((verdict["name"], verdict["tech"], verdict["programme"]),
                         ("Example for Startups: Growth Academy: AI for Security", True, True))

    def test_a_non_tech_organiser_needs_tech_evidence(self):
        verdict = ph.judge(_page("Bakery Fund", "<p>Apply now for a bakery grant.</p>", h1="Bakery Fund"),
                           GRANT_ENTRY, "")
        self.assertFalse(verdict["tech"])
        verdict = ph.judge(_page("CodeFund", "<p>Submit your proposals for open source software.</p>",
                                 h1="CodeFund"), GRANT_ENTRY, "")
        self.assertTrue(verdict["tech"])

    def test_a_soft_404_is_a_missing_page(self):
        verdict = ph.judge("<html><title>Page not found</title></html>", ENTRY, "")
        self.assertEqual((verdict["rule"], verdict["name"]), ("page_missing", ""))

    def test_only_kept_verdicts_store_the_name(self):
        self.assertNotIn("name", ph.stored_verdict({"name": "X", "tech": False, "programme": True, "rule": "apply"}))
        self.assertEqual(ph.stored_verdict({"name": "X", "tech": True, "programme": True})["name"], "X")


class RegionTests(unittest.TestCase):
    def test_region_words_in_the_name_or_path(self):
        self.assertEqual(ph.region_of("Accelerator: India", "https://x.com/a/india/", "Global"), "India")
        self.assertEqual(ph.region_of("Fund: U.S.", "https://x.com/fund/united-states/", "Global"), "US")
        self.assertEqual(ph.region_of("Accelerator: Canada", "https://x.com/a/canada/", "Global"), "Canada")
        self.assertEqual(ph.region_of("Growth Academy UK", "https://x.com/UK/Europe/", "Global"), "Europe")

    def test_a_multi_region_name_keeps_the_hub_region(self):
        self.assertEqual(ph.region_of("Accelerator: Europe Middle East Africa",
                                      "https://x.com/a/europe-middle-east-africa/", "Global"), "Global")
        self.assertEqual(ph.region_of("Accelerator: Japan", "https://x.com/a/japan/", "Global"), "Global")


class SeedTests(unittest.TestCase):
    def _lead(self, i, url, name, tech=True, programme=True, rule="apply", db="example-startups"):
        return {"id": str(i), "db": db, "url": url,
                "verdict": {"name": name, "tech": tech, "programme": programme, "rule": rule}}

    def test_only_tech_programmes_become_seeds_through_the_shared_gate(self):
        base = "https://startups.example.com/programs/"
        leads = [
            self._lead(0, base + "accelerator/india/", "Example for Startups Accelerator: India"),
            self._lead(1, base + "bakery/", "Bakery Club", tech=False),
            self._lead(2, base + "fund/", "Example Fund", programme=False, rule="no_apply_signal"),
            self._lead(3, base + "accelerator/india-2/", "Example for Startups Accelerator: India"),
            self._lead(4, base + "summer-2019/", "Example for Startups Summer 2019 Programme"),
            {"id": "5", "db": "example-startups", "url": base + "x/", "verdict": None},
            self._lead(6, base + "grant/", "CodeFund", db="example-fund"),
        ]
        seeds, skipped = ph.seeds_for(leads, {"example-startups": ENTRY, "example-fund": GRANT_ENTRY})
        self.assertEqual([s["programme_name"] for s in seeds["startup_founder"]],
                         ["Example for Startups Accelerator: India"])
        self.assertEqual([s["programme_name"] for s in seeds["grants"]], ["CodeFund"])
        seed = seeds["startup_founder"][0]
        self.assertEqual((seed["organizer"], seed["region_hint"], seed["seed_origin"], seed["source_kind"],
                          seed["discovered_from"]),
                         ("Example for Startups", "India", "programme_hub", "official",
                          "programme_hub:example-startups"))
        self.assertTrue(seed["source_id"].startswith("startup_founder-list-hub-example-startups-example"))
        self.assertEqual(skipped, {"not_tech": 1, "no_apply_signal": 1, "same_name": 1, "stale_year": 1,
                                   "page_unread": 1})


class ReaderTests(unittest.TestCase):
    def _pages(self):
        base = "https://startups.example.com/programs/"
        return {
            SITEMAP: _sitemap("accelerator/india/", "reports/2024/", "fund/", "cloud/"),
            base + "accelerator/india/": _page("India - Example for Startups Accelerator",
                                                "<p>Apply now: for software startups.</p>"),
            base + "fund/": _page("Example Fund - Example for Startups", "<p>The fund backed 40 founders.</p>"),
            base + "cloud/": _page("Cloud Credits - Example for Startups",
                                   "<p>Apply for credits for your machine learning startup.</p>"),
        }

    def _fetch(self, pages, calls=None):
        def fetch(url):
            if calls is not None:
                calls.append(url)
            return (200, url, pages[url], None) if url in pages else (404, url, "", "http_404")
        return fetch

    def _run(self, tmp, fetch, known_names=(), today=TODAY):
        state, seeds_dir = os.path.join(tmp, "state.json"), os.path.join(tmp, "seeds")
        reader = lambda req, st, td: run_mod.read_hubs(req, st, td, registry=[ENTRY])  # noqa: E731
        return run_mod.run("hubs", state, seeds_dir, today, fetch, 50, sleep=lambda s: None, known=[],
                           known_names=list(known_names), readers={"hubs": reader}), state, seeds_dir

    def test_hub_pages_become_startup_seeds_and_state_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            result, state, seeds_dir = self._run(tmp, self._fetch(self._pages(), calls))
            self.assertNotIn("https://startups.example.com/programs/reports/2024/", calls)
            names = [s["programme_name"] for s in result["seeds"]["startup_founder"]]
            self.assertEqual(names, ["Example for Startups Accelerator: India", "Example for Startups: Cloud Credits"])
            self.assertEqual(result["seeds"]["grants"], [])
            with open(state) as handle:
                saved = json.load(handle)
            self.assertEqual(saved["sources"]["hubs"]["dbs"]["example-startups"], 3)
            self.assertEqual(len(saved["hub_pages"]), 3)
            self.assertTrue(os.path.isfile(os.path.join(seeds_dir, "list_startup_founder.json")))
            self.assertFalse(os.path.isfile(os.path.join(seeds_dir, "list_grants.json")))

    def test_a_hand_seed_with_the_same_name_covers_a_hub_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, _state, _dir = self._run(tmp, self._fetch(self._pages()),
                                             known_names=["Example for Startups Accelerator: India"])
            self.assertEqual([s["programme_name"] for s in result["seeds"]["startup_founder"]],
                             ["Example for Startups: Cloud Credits"])
            self.assertEqual(result["report"]["covered_startup_founder"], 1)

    def test_a_failed_hub_read_keeps_the_cached_programmes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._run(tmp, self._fetch(self._pages()))
            result, _state, _dir = self._run(tmp, self._fetch({}))
            self.assertEqual(len(result["seeds"]["startup_founder"]), 2)

    def test_a_sharp_drop_in_the_hub_listing_keeps_the_cached_programmes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._run(tmp, self._fetch(self._pages()))
            pages = self._pages()
            pages[SITEMAP] = _sitemap("cloud/")
            result, state, _dir = self._run(tmp, self._fetch(pages))
            self.assertEqual(len(result["seeds"]["startup_founder"]), 2)
            with open(state) as handle:
                self.assertEqual(json.load(handle)["sources"]["hubs"]["dbs"]["example-startups"], 3)

    def test_cached_verdicts_are_not_read_again_until_they_age(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._run(tmp, self._fetch(self._pages()))
            calls = []
            self._run(tmp, self._fetch(self._pages(), calls))
            self.assertEqual(calls, [SITEMAP])
            calls = []
            self._run(tmp, self._fetch(self._pages(), calls), today=date(2027, 6, 1))
            self.assertIn("https://startups.example.com/programs/cloud/", calls)


if __name__ == "__main__":
    unittest.main()
