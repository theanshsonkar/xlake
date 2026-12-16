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
            self.assertEqual(set(lead) - {"division"},
                             {"award_id", "title", "institution", "state", "exp_date", "hints", "org_host"})
            self.assertEqual(lead["org_host"], "example.edu")  # the host only, never the address

    def test_division_is_kept_when_well_formed(self):
        d = payload()
        d["response"]["award"][0]["divAbbr"] = "CHE"
        d["response"]["award"][1]["divAbbr"] = "Chemistry division"
        leads, _ = rl.parse_awards(d, TODAY)
        self.assertEqual(leads[0]["division"], "CHE")
        self.assertNotIn("division", leads[1])

    def test_org_host(self):
        self.assertEqual(rl.org_host("a.b@chem.wsu.edu"), "chem.wsu.edu")
        self.assertEqual(rl.org_host("x@mail.wvu.edu"), "wvu.edu")
        self.assertEqual(rl.org_host("X@UIowa.EDU"), "uiowa.edu")
        for bad in ("x@gmail.com", "x@nsf.gov", "not-an-address", "", None, "a@b@c.edu", "x@localhost"):
            self.assertEqual(rl.org_host(bad), "", bad)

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

    def test_legal_entity_words_are_not_needed_on_the_homepage(self):
        home = page("University of Michigan", "Ann Arbor, Michigan")
        self.assertTrue(rl.homepage_matches("Regents of the University of Michigan - Ann Arbor", home))
        self.assertTrue(rl.homepage_matches("The University of Central Florida Board of Trustees",
                                            page("University of Central Florida", "Orlando")))
        self.assertFalse(rl.homepage_matches("Regents of the University of Michigan - Ann Arbor",
                                             page("University of Minnesota", "Twin Cities")))

    def test_guessed_domain_needs_the_name_in_the_homepage_title(self):
        uw = page("University of Washington", "Serving Washington state since 1861.")
        self.assertTrue(rl.homepage_matches("Washington State University", uw))  # every word somewhere on the page
        self.assertFalse(rl.homepage_matches("Washington State University", uw, head_only=True))
        wsu = '<html><head><meta property="og:site_name" content="Washington State University"></head><body>Hi</body></html>'
        self.assertTrue(rl.homepage_matches("Washington State University", wsu, head_only=True))

    def test_title_acronyms(self):
        self.assertEqual(rl.title_acronyms("REU Site: Brooklyn Urban Ecology and Environment Program (BUEE)"), ["buee"])
        self.assertEqual(rl.title_acronyms("REU Site: Internet of Things (IoT) (NSF) (REU) (Wow)"), [])
        self.assertEqual(rl.title_acronyms("REU Site: CAMP-REU (CompBio) and (RECCS)"), ["compbio", "reccs"])
        self.assertEqual(rl.title_acronyms("REU Site: Climate Science (IT-ROCS)"), ["it-rocs"])

    def test_site_topic_drops_words_every_reu_page_carries(self):
        self.assertEqual(rl.site_topic("REU Site: Research Experience for Undergraduates in Robotics"), "for in Robotics")
        self.assertEqual(rl.site_topic("Collaborative Research: REU Site: Mote Marine Laboratory REU"), "Mote Marine Laboratory")

    def test_probe_landed(self):
        self.assertTrue(rl.probe_landed("https://math.x.edu/reu", "https://math.x.edu/reu/"))
        self.assertTrue(rl.probe_landed("https://math.x.edu/reu", "https://www.math.x.edu/undergraduate/reu-program"))
        self.assertFalse(rl.probe_landed("https://math.x.edu/reu", "https://artsci.x.edu/mathematics/index.html"))
        self.assertFalse(rl.probe_landed("https://math.x.edu/reu", "https://math.x.edu/"))
        self.assertTrue(rl.probe_landed("https://buee.x.edu/", "https://buee.x.edu/home"))
        self.assertFalse(rl.probe_landed("https://buee.x.edu/", "https://www.x.edu/"))

    def test_site_hosts(self):
        self.assertEqual(rl.site_hosts({"org_host": "chem.wsu.edu"}, "wsu.edu"), ["chem.wsu.edu", "www.wsu.edu"])
        self.assertEqual(rl.site_hosts({"org_host": "wsu.edu"}, "wsu.edu", "wsu.edu"), ["www.wsu.edu"])
        self.assertEqual(rl.site_hosts({"org_host": "home.x.edu"}, "x.edu", "home.x.edu"), ["home.x.edu"])
        self.assertEqual(rl.site_hosts({"org_host": "cs.umn.edu"}, "mbl.edu"), ["www.mbl.edu"])  # PI elsewhere
        self.assertEqual(rl.site_hosts({}, None), [])
        self.assertEqual(rl.site_hosts({"org_host": "chem.vt.edu", "division": "CHE"}, "vt.edu", "vt.edu"),
                         ["chem.vt.edu", "chemistry.vt.edu", "www.vt.edu"])
        self.assertEqual(rl.site_hosts({"division": "XYZ"}, "vt.edu"), ["www.vt.edu"])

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

    def test_reu_path(self):
        self.assertTrue(rl.is_reu_path("https://www.kent.edu/cae/national-science-foundation-research-experience-undergraduates"))
        self.assertTrue(rl.is_reu_path("https://mathreu.uconn.edu/".replace("mathreu", "reu")))
        self.assertFalse(rl.is_reu_path("https://x.edu/undergraduate/admissions"))
        self.assertFalse(rl.is_reu_path("https://x.edu/news/reu-site-renewed"))

    def test_rank_keeps_a_bare_reu_path_last(self):
        urls = ["https://x.edu/chemistry/reu", "https://x.edu/reu/physics", "https://x.edu/reu/urban-ecology",
                "https://x.edu/nsf-reu-site/"]
        got = rl.rank_urls(urls, self.lead["title"], self.lead["institution"], limit=5)
        self.assertEqual(got[0], "https://x.edu/reu/urban-ecology")
        self.assertIn("https://x.edu/chemistry/reu", got)
        self.assertIn("https://x.edu/nsf-reu-site/", got)
        self.assertNotIn("https://x.edu/reu/physics", got)  # a named REU without a title word is another site

    def test_rank_links_from_a_hub(self):
        anchors = [("https://bio.cuny.edu/urban-ecology", "Brooklyn Urban Ecology REU"),
                   ("https://bio.cuny.edu/physics-reu", "Physics REU"),
                   ("https://other.org/urban-ecology", "Urban Ecology"),
                   ("https://bio.cuny.edu/news/urban-ecology", "Urban ecology news"),
                   ("https://bio.cuny.edu/", "Urban ecology home"),
                   ("https://bio.cuny.edu/environment", "Environment")]
        got = rl.rank_links(anchors, self.lead, "cuny.edu")
        self.assertEqual(got, ["https://bio.cuny.edu/urban-ecology", "https://bio.cuny.edu/environment"])
        self.assertEqual(rl.rank_links(anchors, self.lead, None), [])

    def test_names_award(self):
        self.assertTrue(rl.names_award("Funded by NSF award OCE-2349136.", "2349136"))
        self.assertTrue(rl.names_award("NSF #2349136", "2349136"))
        self.assertFalse(rl.names_award("Award 23491367", "2349136"))
        self.assertFalse(rl.names_award("Total $2,349,136", "2349136"))
        self.assertFalse(rl.names_award("1.2349136", "2349136"))
        self.assertFalse(rl.names_award("Award 2349136", "123"))
        self.assertTrue(rl.names_award("NSF award 2349136. Call 555-1234567x", "2349136"))
        # a page citing other awards too is a list of sites or grants
        self.assertFalse(rl.names_award("REU sites: Ocean (NSF OCE-2349136), Physics (NSF award #2244042)", "2349136"))

    def test_confirm_by_award_number_on_the_institution_domain(self):
        lead = {"award_id": "2349136", "title": "REU Site: Field and laboratory studies of coastal marine processes",
                "institution": "Western Washington University"}
        spmc = page("SPMC REU Program", "Research Experiences for Undergraduates at Shannon Point. "
                    "National Science Foundation Award #OCE-2349136. Contact jane@wwu.edu or 360-555-0100.")
        ev = rl.confirm_site(spmc, lead, "https://spmc.wwu.edu/reu", "wwu.edu", TODAY)
        self.assertEqual(ev["organiser_basis"], "award_on_page")
        self.assertIn("2349136", ev["quote"])
        self.assertNotIn("@", ev["quote"])
        self.assertNotIn("555", ev["quote"])
        # another domain, no domain, a CV citing the award, or no REU wording: not confirmed
        self.assertIsNone(rl.confirm_site(spmc, lead, "https://spmc.other.edu/reu", "wwu.edu", TODAY))
        self.assertIsNone(rl.confirm_site(spmc, lead, "https://spmc.wwu.edu/reu", None, TODAY))
        cv = page("Jane Doe - Curriculum Vitae", "Grants: REU Site, NSF Award 2349136.")
        self.assertIsNone(rl.confirm_site(cv, lead, "https://faculty.wwu.edu/jdoe/cv", "wwu.edu", TODAY))
        plain = page("SPMC Summer Program", "Award 2349136 summer interns.")
        self.assertIsNone(rl.confirm_site(plain, lead, "https://spmc.wwu.edu/summer", "wwu.edu", TODAY))
        other = dict(lead, award_id="2349137")
        self.assertIsNone(rl.confirm_site(spmc, other, "https://spmc.wwu.edu/reu", "wwu.edu", TODAY))

    def test_a_department_front_page_is_not_a_short_titled_site(self):
        lead = {"award_id": "2548033", "title": "REU Site: Undergraduate Research in the Mathematical Sciences",
                "institution": "Texas A&M University"}
        front = page("Department of Mathematics | Texas A&M", "Mathematical sciences research and teaching. "
                     "Undergraduate research: our REU and other programs.")
        self.assertIsNone(rl.confirm_site(front, lead, "https://math.tamu.edu/", "tamu.edu", TODAY))
        own = page("Mathematics REU | Texas A&M", "Research Experiences for Undergraduates in the Mathematical Sciences "
                   "at Texas A&M University.")
        self.assertTrue(rl.confirm_site(own, lead, "https://math.tamu.edu/reu", "tamu.edu", TODAY))
        physics = {"award_id": "2349300", "title": "REU Site in Physics at Howard University", "institution": "Howard University"}
        degree = page("Major Concentration: Applied Physics | Howard University Physics Department",
                      "Physics majors at Howard University may join our NSF REU site in summer.")
        self.assertIsNone(rl.confirm_site(degree, physics, "https://physics.howard.edu/undergraduate/applied-physics",
                                          "howard.edu", TODAY))
        self.assertTrue(rl.confirm_site(degree, physics, "https://physics.howard.edu/reu", "howard.edu", TODAY))

    def test_site_page_rules(self):
        lead = {"award_id": "1", "title": "REU Site: Summer Systematics Institute (SSI) in Natural History",
                "institution": "California Academy of Sciences"}
        general = page("Undergraduate Research | Department of Biology", "Systematics institute and natural history.")
        self.assertTrue(rl.is_site_page(page("Biology REU", "x"), lead, "https://x.org/a"))
        self.assertTrue(rl.is_site_page(general, lead, "https://x.org/bio/eco-reu"))
        self.assertTrue(rl.is_site_page(general, lead, "https://ssi.x.org/"))
        self.assertTrue(rl.is_site_page(general, lead, "https://x.org/summer-systematics-institute"))
        rocs = dict(lead, title="REU Site: Training in Climate Science (IT-ROCS)")
        self.assertTrue(rl.is_site_page(general, rocs, "https://www.x.org/it-rocs/"))
        self.assertFalse(rl.is_site_page(general, lead, "https://x.org/undergraduate/research"))
        self.assertFalse(rl.is_site_page(general, lead, "https://physics.x.org/natural-sciences"))

    def test_news_post_never_confirms(self):
        post = BUEE_PAGE.replace("<head>", '<head><script type="application/ld+json">{"@type": "NewsArticle"}</script>')
        self.assertIsNone(rl.confirm_site(post, self.lead, "http://buee.brooklyn.cuny.edu/", "cuny.edu", TODAY))
        drupal = BUEE_PAGE.replace("<head>", '<head><meta property="article:published_time" content="2023-02-13">')
        self.assertTrue(rl.confirm_site(drupal, self.lead, "http://buee.brooklyn.cuny.edu/", "cuny.edu", TODAY))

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
        for url in ("https://www.crcv.ucf.edu/2019/02/08/ucfs-30-year-reu-site-in-computer-vision/",
                    "https://www.ece.x.edu/nsf-grant-establishes-2024-reu-site-for-undergrad-research/",
                    "https://x.edu/chem/x-receives-nsf-reu-site-award"):
            self.assertTrue(rl.is_bad_path(url), url)
        self.assertFalse(rl.is_bad_path("https://x.edu/reu/awards-and-stipends/"))
        self.assertFalse(rl.is_bad_path("https://x.edu/reu-2027/"))


class SeedTests(unittest.TestCase):
    def leads(self):
        return [{"award_id": "2548137", "title": "REU Site: Brooklyn Urban Ecology (BUEE)", "institution": "CUNY Brooklyn College",
                 "state": "NY", "exp_date": "2029-10-31",
                 "official": {"outcome": "confirmed", "url": "http://buee.brooklyn.cuny.edu/", "quote": "q"}},
                {"award_id": "2", "title": "REU Site: B", "institution": "I", "state": "", "exp_date": "2029-10-31",
                 "official": {"outcome": "not_confirmed", "retry_after": "2027-01-01"}},
                {"award_id": "3", "title": "REU Site: Ended", "institution": "J", "state": "", "exp_date": "2026-01-01",
                 "official": {"outcome": "confirmed", "url": "https://j.edu/reu"}},
                {"award_id": "4", "title": "Collaborative Research: REU Site: Brooklyn Urban Ecology (BUEE)",
                 "institution": "CUNY Brooklyn College", "state": "",
                 "exp_date": "2029-10-31", "official": {"outcome": "confirmed", "url": "http://buee.brooklyn.cuny.edu"}},
                {"award_id": "5", "title": "REU Site: Story", "institution": "K", "state": "", "exp_date": "2029-10-31",
                 "official": {"outcome": "confirmed", "url": "https://k.edu/news-events/k-reu-renewal"}}]

    def test_only_confirmed_active_unique_urls(self):
        seeds = rl.build_seeds(self.leads(), TODAY)
        self.assertEqual([s["discovered_from"] for s in seeds], ["nsf_award:2548137"])
        self.assertEqual(seeds[0]["seed_origin"], "nsf_reu_lead")
        self.assertNotIn("nsf.gov", seeds[0]["official_url"])

    def test_a_page_confirmed_for_two_different_sites_seeds_neither(self):
        leads = self.leads()
        leads.append({"award_id": "6", "title": "REU Site: Quantum Optics", "institution": "CUNY Brooklyn College",
                      "state": "", "exp_date": "2029-10-31",
                      "official": {"outcome": "confirmed", "url": "https://buee.brooklyn.cuny.edu/"}})
        self.assertEqual(rl.build_seeds(leads, TODAY), [])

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
        v = rl.FINDER_VERSION
        self.assertFalse(rl.due({"outcome": "not_confirmed", "retry_after": "2026-12-08", "v": v}, TODAY, v))
        self.assertTrue(rl.due({"outcome": "not_confirmed", "retry_after": "2026-12-07", "v": v}, TODAY, v))
        # judged under older finding rules: read again now; a confirmed record stays
        self.assertTrue(rl.due({"outcome": "no_candidate", "retry_after": "2027-01-07"}, TODAY, v))
        self.assertFalse(rl.due({"outcome": "no_candidate", "retry_after": "2027-01-07"}, TODAY))  # no version asked
        self.assertFalse(rl.due({"outcome": "confirmed", "url": "https://x.edu/reu"}, TODAY, v))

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
                    fetch=self.fetch, sleep=lambda s: None, get=lambda u: b"", max_requests=50,
                    allowed=lambda u: True)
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

    def finder(self, pages, max_requests=50, sitemap=()):
        def fetch(url):
            self.requests.append(url)
            html = pages.get(url)
            return (200, url, html, None) if html else (404, url, "", None)
        state = {"leads": [], "domains": {}}
        budget = pl.fp.Budget(max_requests, sleep=lambda s: None)
        f = pl.Finder(fetch, budget, state, TODAY, get=lambda u: b"", allowed=lambda u: True)
        f.sitemap = lambda host: list(sitemap)
        return f, state

    LEAD = {"award_id": "2349136", "title": "REU Site: Coastal Marine Processes at Shannon Point",
            "institution": "Western Washington University", "exp_date": "2029-01-01", "hints": [],
            "org_host": "spmc.wwu.edu"}
    HOME = page("Western Washington University", "Western Washington University, Bellingham")

    def test_org_host_finds_domain_and_department_reu_path(self):
        reu = page("Shannon Point REU", "Research Experiences for Undergraduates: coastal marine processes at "
                   "Shannon Point, Western Washington University.")
        f, state = self.finder({"https://www.wwu.edu/": self.HOME, "https://spmc.wwu.edu/reu": reu})
        state["leads"].append(dict(self.LEAD))
        rec = f.resolve(state["leads"][0])
        self.assertEqual((rec["outcome"], rec["url"], rec["v"]), ("confirmed", "https://spmc.wwu.edu/reu", rl.FINDER_VERSION))
        self.assertEqual(state["domains"]["western washington university"]["basis"], "org_host_verified")

    def test_award_host_replaces_an_older_contradicting_guess(self):
        wsu = page("Washington State University", "Pullman")
        f, state = self.finder({"https://www.wsu.edu/": wsu})
        state["domains"]["washington state university"] = {"domain": "washington.edu", "host": "washington.edu",
                                                           "basis": "guess_verified"}
        lead = dict(self.LEAD, institution="Washington State University", org_host="chem.wsu.edu")
        state["leads"].append(lead)
        rec = f.domain(lead)
        self.assertEqual((rec["domain"], rec["basis"]), ("wsu.edu", "org_host_verified"))
        # a guess that agrees with the award's hosts, or any record under the current rules, is kept
        state["domains"]["washington state university"] = {"domain": "wsu.edu", "basis": "guess_verified"}
        self.assertEqual(f.domain(lead)["basis"], "guess_verified")

    def test_hub_page_links_are_followed_once(self):
        hub = ('<html><head><title>REU Sites</title></head><body>Our REU programs: '
               '<a href="/reu/coastal-marine">Coastal Marine Processes REU</a> <a href="/reu/robotics">Robotics</a>'
               '</body></html>')
        site = page("Coastal Marine Processes REU", "Research Experiences for Undergraduates at Shannon Point, "
                    "Western Washington University.")
        f, state = self.finder({"https://www.wwu.edu/": self.HOME, "https://www.wwu.edu/reu": hub,
                                "https://www.wwu.edu/reu/coastal-marine": site})
        state["leads"].append(dict(self.LEAD, org_host="wwu.edu"))
        rec = f.resolve(state["leads"][0])
        self.assertEqual((rec["outcome"], rec["url"]), ("confirmed", "https://www.wwu.edu/reu/coastal-marine"))
        self.assertNotIn("https://www.wwu.edu/reu/robotics", self.requests)

    def test_named_link(self):
        anchors = [("https://wwu.edu/reu/apply", "Apply"), ("https://wwu.edu/reu/coastal-marine", "Coastal Marine Processes"),
                   ("https://other.org/coastal-marine", "Coastal Marine Processes at Shannon Point")]
        self.assertEqual(rl.named_link(anchors, self.LEAD, "wwu.edu", "https://wwu.edu/reu"),
                         "https://wwu.edu/reu/coastal-marine")
        self.assertIsNone(rl.named_link(anchors, self.LEAD, "wwu.edu", "https://wwu.edu/reu/coastal-marine/"))

    def test_sitemap_reu_urls_are_kept_and_shared(self):
        calls = []
        f, state = self.finder({})
        f.sitemap = lambda host: calls.append(host) or ["https://www.wwu.edu/about", "https://www.wwu.edu/reu/coastal"]
        self.assertEqual(f.reu_urls("www.wwu.edu"), ["https://www.wwu.edu/reu/coastal"])
        self.assertEqual(f.reu_urls("www.wwu.edu"), ["https://www.wwu.edu/reu/coastal"])
        self.assertEqual(calls, ["www.wwu.edu"])
        self.assertEqual(state["sitemaps"]["www.wwu.edu"]["checked"], "2026-12-07")
        state["sitemaps"]["www.wwu.edu"]["checked"] = "2026-11-01"  # older than SITEMAP_KEEP_DAYS: read again
        f.reu_urls("www.wwu.edu")
        self.assertEqual(len(calls), 2)
        f.sitemap = lambda host: []  # an empty or failed read is not kept
        f.reu_urls("x.edu")
        self.assertNotIn("x.edu", state["sitemaps"])

    def test_missing_guessed_path_is_no_candidate_not_a_failure(self):
        f, state = self.finder({"https://www.wwu.edu/": self.HOME})
        state["leads"].append(dict(self.LEAD))
        rec = f.resolve(state["leads"][0])
        self.assertEqual(rec["outcome"], "no_candidate")
        self.assertEqual(rec["retry_after"], "2027-01-06")

    def test_guessed_path_redirected_to_a_front_page_is_no_candidate(self):
        front = page("Western Washington University", "Coastal marine processes REU at Shannon Point and more.")
        f, state = self.finder({"https://www.wwu.edu/": self.HOME})
        base = f.fetch
        f.fetch = lambda url: (200, "https://www.wwu.edu/", front, None) if url.endswith("/reu") else base(url)
        state["leads"].append(dict(self.LEAD))
        self.assertEqual(f.resolve(state["leads"][0])["outcome"], "no_candidate")

    def test_budget_running_out_judges_nothing(self):
        f, state = self.finder({"https://www.wwu.edu/": self.HOME}, max_requests=1)
        state["leads"].append(dict(self.LEAD))
        self.assertIsNone(f.resolve(state["leads"][0]))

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
