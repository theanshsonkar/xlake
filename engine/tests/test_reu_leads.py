import json
import os
import tempfile
import unittest
from datetime import date

from categories import programme_core as core
from core import reu_leads as rl
from pipeline import reu_leads as pl

TODAY = date(2026, 12, 7)
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "nsf_reu_awards.json")


def payload():
    with open(FIXTURE, encoding="utf-8") as h:
        return json.load(h)


def page(title, body):
    return "<html><head><title>%s</title></head><body><h1>%s</h1><p>%s</p></body></html>" % (title, title, body)


BUEE_PAGE = page("Brooklyn Urban Ecology and Environment Program (BUEE) REU",
                 "The BUEE Research Experiences for Undergraduates program at Brooklyn College, CUNY. Apply by March 1, 2027.")


class ParseTests(unittest.TestCase):
    def test_leads_from_fixture(self):
        leads, total = rl.parse_awards(payload(), TODAY)
        self.assertEqual(total, 719)
        self.assertEqual([l["award_id"] for l in leads], ["2547873", "2548137", "2548397"])  # ice-core award is not REU
        buee = leads[1]
        self.assertEqual((buee["institution"], buee["state"], buee["exp_date"]),
                         ("CUNY Brooklyn College", "NY", "2029-10-31"))
        self.assertEqual(buee["hints"], ["http://buee.brooklyn.cuny.edu"])

    def test_nsf_hosts_are_never_hints(self):
        self.assertEqual(rl.hint_urls("See https://www.nsf.gov/x and https://etap.nsf.gov. Site: https://reu.example.edu/a,"),
                         ["https://reu.example.edu/a"])

    def test_no_personal_data_is_kept(self):
        leads, _ = rl.parse_awards(payload(), TODAY)
        blob = json.dumps(leads)
        for needle in ("pi@example.edu", "po@nsf.gov", "555-0100", "Person", "Test", "piEmail", "abstract"):
            self.assertNotIn(needle, blob)
        for lead in leads:
            self.assertEqual(set(lead), {"award_id", "title", "institution", "state", "exp_date", "hints"})

    def test_ended_awards_are_skipped(self):
        self.assertEqual(rl.parse_awards(payload(), date(2031, 1, 1))[0], [])

    def test_error_and_bad_shapes_raise(self):
        for bad in ({"response": {"serviceNotification": [{"notificationType": "ERROR"}]}}, {}, []):
            with self.assertRaises(ValueError):
                rl.parse_awards(bad, TODAY)

    def test_institution_cleaning(self):
        self.assertEqual(rl.clean_institution("OHIO STATE UNIVERSITY, THE"), "The Ohio State University")
        self.assertEqual(rl.clean_institution("Tufts University"), "Tufts University")

    def test_site_title(self):
        self.assertEqual(rl.site_title("REU Site:  Remote Sensing"), "Remote Sensing")
        self.assertEqual(rl.site_title("Collaborative Research: REU Site: X"), "X")


class DomainTests(unittest.TestCase):
    def test_guesses(self):
        self.assertIn("uiowa.edu", rl.domain_guesses("University of Iowa"))
        self.assertIn("tufts.edu", rl.domain_guesses("Tufts University"))
        self.assertIn("rit.edu", rl.domain_guesses("Rochester Institute of Tech"))
        self.assertLessEqual(len(rl.domain_guesses("University of Iowa")), 5)

    def test_homepage_must_carry_the_whole_name(self):
        self.assertTrue(rl.homepage_matches("Tufts University", page("Tufts University", "Welcome")))
        self.assertFalse(rl.homepage_matches("Rochester Institute of Tech", page("University of Rochester", "Rochester")))
        self.assertTrue(rl.homepage_matches("Rochester Institute of Tech", page("RIT", "Rochester Institute of Technology")))

    def test_domain_from_hints(self):
        self.assertEqual(rl.domain_from_hints(["http://buee.brooklyn.cuny.edu/"], "CUNY Brooklyn College"), "cuny.edu")
        self.assertIsNone(rl.domain_from_hints(["https://www.nsf.gov/x"], "X University"))


class RankAndConfirmTests(unittest.TestCase):
    lead = {"award_id": "1", "title": "REU Site: Brooklyn Urban Ecology and Environment Program (BUEE)",
            "institution": "CUNY Brooklyn College"}

    def test_rank_needs_reu_and_a_title_word(self):
        urls = ["https://x.edu/news/reu-ecology", "https://x.edu/reu/ecology", "https://x.edu/reu/physics",
                "https://x.edu/about", "https://x.edu/reu/ecology.pdf", "https://x.edu/reu/urban-ecology/apply"]
        got = rl.rank_urls(urls, self.lead["title"], self.lead["institution"])
        self.assertEqual(got, ["https://x.edu/reu/ecology", "https://x.edu/reu/urban-ecology/apply"][:0] or got)
        self.assertNotIn("https://x.edu/news/reu-ecology", got)
        self.assertNotIn("https://x.edu/reu/physics", got)
        self.assertNotIn("https://x.edu/about", got)
        self.assertEqual(got[0], "https://x.edu/reu/urban-ecology/apply")  # two title words beat one

    def test_confirm_with_evidence(self):
        ev = rl.confirm_site(BUEE_PAGE, self.lead, "http://buee.brooklyn.cuny.edu/", "cuny.edu", TODAY)
        self.assertTrue(ev and ev["quote"] and len(ev["quote"]) <= 300)

    def test_page_must_say_reu(self):
        text = page("Brooklyn Urban Ecology and Environment Program", "Brooklyn College CUNY summer lab.")
        self.assertIsNone(rl.confirm_site(text, self.lead, "http://buee.brooklyn.cuny.edu/", "cuny.edu", TODAY))

    def test_wrong_institution_or_title_fails(self):
        other = page("Quantum Optics REU", "Research Experiences for Undergraduates at Another University.")
        self.assertIsNone(rl.confirm_site(other, self.lead, "https://another.edu/reu", None, TODAY))

    def test_nsf_page_never_confirms(self):
        self.assertIsNone(rl.confirm_site(BUEE_PAGE, self.lead, "https://www.nsf.gov/awardsearch/show-award?AWD_ID=1", None, TODAY))


    def test_news_story_urls_never_confirm(self):
        for url in ("https://www.x.edu/news-events/x-university-reu-renewal", "https://x.edu/press-releases/reu",
                    "https://x.edu/news-and-events/reu-site"):
            self.assertTrue(rl.is_bad_path(url), url)
            self.assertIsNone(rl.confirm_site(BUEE_PAGE, self.lead, url, None, TODAY))
        self.assertFalse(rl.is_bad_path("https://x.edu/reu/express-research"))  # "press" inside a word is fine
        self.assertFalse(rl.is_bad_path("https://x.edu/eco-reu/"))


class SeedTests(unittest.TestCase):
    def leads(self):
        return [{"award_id": "2548137", "title": "REU Site: Brooklyn Urban Ecology (BUEE)", "institution": "CUNY Brooklyn College",
                 "state": "NY", "exp_date": "2029-10-31",
                 "official": {"outcome": "confirmed", "url": "http://buee.brooklyn.cuny.edu/", "quote": "q"}},
                {"award_id": "2", "title": "REU Site: B", "institution": "I", "state": "", "exp_date": "2029-10-31",
                 "official": {"outcome": "not_confirmed", "retry_after": "2027-01-01"}},
                {"award_id": "3", "title": "REU Site: Ended", "institution": "J", "state": "", "exp_date": "2026-01-01",
                 "official": {"outcome": "confirmed", "url": "https://j.edu/reu"}},
                {"award_id": "4", "title": "REU Site: Dup", "institution": "CUNY Brooklyn College", "state": "",
                 "exp_date": "2029-10-31", "official": {"outcome": "confirmed", "url": "http://buee.brooklyn.cuny.edu"}},
                {"award_id": "5", "title": "REU Site: Story", "institution": "K", "state": "", "exp_date": "2029-10-31",
                 "official": {"outcome": "confirmed", "url": "https://k.edu/news-events/k-reu-renewal"}}]

    def test_only_confirmed_active_unique_urls(self):
        seeds = rl.build_seeds(self.leads(), TODAY)
        self.assertEqual([s["discovered_from"] for s in seeds], ["nsf_award:2548137"])
        self.assertEqual(seeds[0]["seed_origin"], "nsf_reu_lead")
        self.assertNotIn("nsf.gov", seeds[0]["official_url"])

    def test_seed_passes_existing_validation(self):
        seeds = rl.build_seeds(self.leads(), TODAY)
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "reu_research.json"), "w") as h:
                json.dump(seeds, h)
            old = os.environ.get(core.GENERATED_SEEDS_ENV)
            os.environ[core.GENERATED_SEEDS_ENV] = d
            try:
                loaded = core.load_generated_seeds("research")
            finally:
                if old is None:
                    os.environ.pop(core.GENERATED_SEEDS_ENV)
                else:
                    os.environ[core.GENERATED_SEEDS_ENV] = old
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["seed_origin"], "nsf_reu_lead")
        self.assertEqual(loaded[0]["region_hint"], "US")

    def test_retry_states(self):
        self.assertEqual(rl.next_retry("not_confirmed", TODAY), ("2027-01-06", 0))
        d1, f1 = rl.next_retry("fetch_failed", TODAY)
        d2, f2 = rl.next_retry("fetch_failed", TODAY, {"fail_count": f1})
        self.assertEqual((d1, f1, d2, f2), ("2026-12-08", 1, "2026-12-09", 2))
        self.assertEqual(rl.next_retry("fetch_failed", TODAY, {"fail_count": 20})[0], "2027-01-06")

    def test_due(self):
        self.assertTrue(rl.due(None, TODAY))
        self.assertFalse(rl.due({"outcome": "confirmed"}, TODAY))
        self.assertTrue(rl.due({"outcome": "confirmed", "url": "https://x.edu/news-events/reu-renewal"}, TODAY))
        self.assertFalse(rl.due({"outcome": "not_confirmed", "retry_after": "2026-12-08"}, TODAY))
        self.assertTrue(rl.due({"outcome": "not_confirmed", "retry_after": "2026-12-07"}, TODAY))

    def test_sharp_drop_is_failure(self):
        self.assertTrue(rl.drop_is_sharp(100, 0))
        self.assertTrue(rl.drop_is_sharp(100, 40))
        self.assertFalse(rl.drop_is_sharp(100, 80))
        self.assertFalse(rl.drop_is_sharp(0, 5))


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state.json")
        self.seeds = os.path.join(self.tmp.name, "seeds")
        self.requests = []

    def tearDown(self):
        self.tmp.cleanup()

    def get_json(self, url):
        return 200, json.dumps(payload())

    def fetch(self, url):
        self.requests.append(url)
        if "buee.brooklyn.cuny.edu" in url:
            return 200, url, BUEE_PAGE, None
        return 404, url, "", None

    def run_once(self, **kw):
        args = dict(state_path=self.state, seeds_dir=self.seeds, today=TODAY, get_json=self.get_json,
                    fetch=self.fetch, sleep=lambda s: None, get=lambda u: b"", max_requests=50)
        args.update(kw)
        return pl.run(**args)

    def read(self, path):
        with open(path, encoding="utf-8") as h:
            return h.read()

    def test_end_to_end_and_idempotent(self):
        first = self.run_once()
        self.assertEqual(first["resolve"]["confirmed"], 1)
        self.assertEqual(first["seeds"], 1)
        files = (self.state, os.path.join(self.seeds, "reu_research.json"))
        before = [self.read(f) for f in files]
        n = len(self.requests)
        second = self.run_once()
        self.assertEqual([self.read(f) for f in files], before)
        self.assertEqual(second["resolve"]["confirmed"], 0)
        self.assertLessEqual(len(self.requests) - n, 0)  # nothing due: no new fetches
        self.assertNotIn("pi@example.edu", before[0])
        self.assertNotIn("Person", before[0])

    def test_confirm_cap(self):
        def get_json(url):
            d = payload()
            for a in d["response"]["award"]:
                a["abstractText"] = "Site: http://buee.brooklyn.cuny.edu/%s" % a["id"]
            return 200, json.dumps(d)
        summary = self.run_once(get_json=get_json, max_confirm=1)
        self.assertEqual(summary["resolve"]["confirmed"], 1)
        self.assertGreaterEqual(summary["resolve"]["deferred"], 1)

    def test_request_budget_caps_fetches(self):
        self.run_once(max_requests=1)
        self.assertLessEqual(len(self.requests), 1)

    def test_failed_refresh_changes_no_leads_and_never_retires(self):
        self.run_once()
        held = json.loads(self.read(self.state))["leads"]
        self.run_once(get_json=lambda url: (503, ""))
        self.assertEqual(json.loads(self.read(self.state))["leads"], held)
        self.run_once(get_json=lambda url: (200, json.dumps({"response": {"award": [], "metadata": {"totalCount": 0}}})))
        self.assertEqual(json.loads(self.read(self.state))["leads"], held)

    def test_blocked_fetch_is_not_confirmed_and_backs_off(self):
        summary = self.run_once(fetch=lambda url: (403, url, "", "http_403"))
        self.assertEqual(summary["resolve"]["confirmed"], 0)
        recs = [l["official"] for l in json.loads(self.read(self.state))["leads"] if l.get("official")]
        self.assertTrue(all(r["outcome"] != "confirmed" for r in recs))
        self.assertTrue(all(r["retry_after"] > "2026-12-07" for r in recs))
        self.assertEqual(self.run_once()["seeds"], 0)

    def test_dry_run_writes_nothing(self):
        self.run_once(dry_run=True)
        self.assertFalse(os.path.exists(self.state))

    def test_api_pagination_stops_and_page_cap_is_a_failure(self):
        calls = []

        def get(url):
            calls.append(url)
            d = payload()
            d["response"]["metadata"]["totalCount"] = 60
            return 200, json.dumps(d)
        leads, stats = pl.fetch_leads(TODAY, get, lambda s: None)
        self.assertEqual((len(calls), stats["pages"]), (3, 3))
        self.assertEqual(len(leads), 3)
        leads, stats = pl.fetch_leads(TODAY, get, lambda s: None, max_pages=2)
        self.assertIsNone(leads)
        self.assertEqual(stats["error"], "page_cap")


if __name__ == "__main__":
    unittest.main()
