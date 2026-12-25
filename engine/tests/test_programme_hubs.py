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
        # Existing hubs keep their ids and keep their place: a page listed twice belongs to the earlier hub.
        self.assertEqual([h["id"] for h in hubs[:5]], ["google-for-startups", "microsoft-research-academic",
                                                         "google-research-faculty", "nlnet", "sovereign-tech-agency"])
        self.assertTrue(all(not h.get("route") for h in hubs[:5]))
        self.assertEqual(len({h["id"] for h in hubs}), len(hubs))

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

    def test_a_double_colon_site_suffix_is_not_part_of_the_name(self):
        html = _page("Software Residency :: Example for Startups", "")
        self.assertEqual(ph.programme_name(html, dict(ENTRY, name=["h1", "title"]), ""), "Example for Startups: Software Residency")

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
        self.assertNotIn("name", ph.stored_verdict({"name": "X", "tech": True, "programme": False, "rule": "news"}))
        self.assertEqual(ph.stored_verdict({"name": "X", "tech": True, "programme": True})["name"], "X")
        self.assertEqual(ph.stored_verdict({"name": "X", "tech": False, "programme": True})["name"], "X")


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


    def test_a_hub_whose_names_name_destinations_keeps_its_region(self):
        url = "https://x.com/countries/europe-and-eurasia/germany/1"
        self.assertEqual(ph.hub_seed(ENTRY, url, "Award: Europe - Germany")["region_hint"], "Europe")
        self.assertEqual(ph.hub_seed(dict(ENTRY, region="US", region_from_name=False), url,
                                     "Award: Europe - Germany")["region_hint"], "US")


class SeedTests(unittest.TestCase):
    def _lead(self, i, url, name, tech=True, programme=True, rule="apply", db="example-startups"):
        return {"id": str(i), "db": db, "url": url,
                "verdict": {"name": name, "tech": tech, "programme": programme, "rule": rule}}

    def test_programmes_in_every_field_become_seeds_through_the_shared_gate(self):
        base = "https://startups.example.com/programs/"
        leads = [
            self._lead(0, base + "accelerator/india/", "Example for Startups Accelerator: India"),
            self._lead(1, base + "bakery/", "Bakery Club", tech=False),
            self._lead(2, base + "fund/", "Example Fund", programme=False, rule="no_apply_signal"),
            self._lead(3, base + "accelerator/india-2/", "Example for Startups Accelerator: India"),
            self._lead(4, base + "summer-2019/", "Example for Startups Summer 2019 Programme"),
            {"id": "5", "db": "example-startups", "url": base + "x/", "verdict": None},
            self._lead(6, base + "grant/", "CodeFund", db="example-fund"),
            self._lead(7, base + "faculty/", "Example Faculty Fellowship Program"),
        ]
        seeds, skipped = ph.seeds_for(leads, {"example-startups": ENTRY, "example-fund": GRANT_ENTRY})
        self.assertEqual([s["programme_name"] for s in seeds["startup_founder"]],
                         ["Example for Startups Accelerator: India", "Bakery Club"])  # every field (2026-12-19)
        self.assertEqual([s["programme_name"] for s in seeds["grants"]], ["CodeFund"])
        seed = seeds["startup_founder"][0]
        self.assertEqual((seed["organizer"], seed["region_hint"], seed["seed_origin"], seed["source_kind"],
                          seed["discovered_from"]),
                         ("Example for Startups", "India", "programme_hub", "official",
                          "programme_hub:example-startups"))
        self.assertTrue(seed["source_id"].startswith("startup_founder-list-hub-example-startups-example"))
        self.assertEqual(skipped, {"audience_faculty": 1, "no_apply_signal": 1, "same_name": 1, "stale_year": 1,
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


    def test_a_page_listed_by_two_hubs_belongs_to_the_earlier_hub_only(self):
        """Adding a hub never moves a page (and so never changes a seed id) of an earlier hub."""
        sitemap2 = "https://startups.example.com/sitemap2.xml"
        later = dict(ENTRY, id="example-later", category="grants", route="by_name", listing={"urls": [sitemap2]})
        pages = self._pages()
        pages[sitemap2] = _sitemap("cloud/", "accelerator/india/")
        with tempfile.TemporaryDirectory() as tmp:
            state, seeds_dir = os.path.join(tmp, "state.json"), os.path.join(tmp, "seeds")
            reader = lambda req, st, td: run_mod.read_hubs(req, st, td, registry=[ENTRY, later])  # noqa: E731
            result = run_mod.run("hubs", state, seeds_dir, TODAY, self._fetch(pages), 50, sleep=lambda s: None,
                                 known=[], known_names=[], readers={"hubs": reader})
            seeds = result["seeds"]["startup_founder"]
            self.assertEqual(len(seeds), 2)
            self.assertTrue(all(s["discovered_from"] == "programme_hub:example-startups" for s in seeds))
            self.assertEqual(result["seeds"]["grants"], [])
            with open(state) as handle:
                self.assertEqual(json.load(handle)["sources"]["hubs"]["dbs"]["example-later"], 2)


class OneSchoolTests(unittest.TestCase):
    """A donor-fund hub (``one_school_out``) leaves out an award only for one to three named schools."""

    def test_a_requirement_naming_up_to_three_schools_is_only_theirs(self):
        for text, schools in (
                ("Applicant must be graduating from Canastota High School.", ["Canastota High School"]),
                ("Any graduating senior or graduate of Kaycee High School", ["Kaycee High School"]),
                ("Must be a Sheridan High School graduate", ["Sheridan High School"]),
                ("Applicants must plan to attend Wofford College.", ["Wofford College"]),
                ("Any graduate of Lovell High School, excluding GED recipients.", ["Lovell High School"]),
                ("Students expecting to receive a degree from Surry Central High School", ["Surry Central High School"]),
                ("Applicant is a current student at St. Mary Health Center School of Nursing.",
                 ["Mary Health Center School of Nursing"]),
                ("Eligible applicants attend Episcopal School of Dallas as incoming freshmen", ["Episcopal School of Dallas"]),
                ("Institution\nAny undergraduate major at the University of Wyoming", ["University of Wyoming"]),
                ("Graduating high school seniors from Simsbury High school", ["Simsbury High school"]),
                ("Type of Student Current High School Senior, Current Community College Student\n"
                 "Pursuing a Criminal Justice degree at Manchester Community College (MCC)",
                 ["Manchester Community College"]),
                ("Current high school seniors from Moodus High School\n2028, 2031: Griswold High School",
                 ["Moodus High School", "Griswold High School"]),
                ("Awarded to students graduating from Auburn High School and Union Springs High School",
                 ["Auburn High School", "Union Springs High School"])):
            self.assertEqual(ph.only_schools(text), schools, text)

    def test_a_longer_list_a_preference_or_a_biography_is_not(self):
        for text in (
                "Graduating from Haxtun High School, Sterling High School, Merino High School or Fleming High School must apply.",
                "Preference for graduating seniors from Cathedral High School, but all may apply.",
                "Graduates of a Wyoming High School who are residents.",
                "Applicants must attend a Community College.",
                "Current Community College students in any county",
                "Students attending Winchester High School or other public high schools in the county.",
                "Ann was a 1929 graduate of Sheridan High School.",
                "In August 1939 he enrolled at Kansas State College.",
                "She grew up in Kentucky before graduating from Berea College.",
                "Applicants must be attending a Kansas College or University.",
                "Type of Student Current Undergraduate College/University Student",
                "Students must attend Yale Law School, Quinnipiac University, Western New England School of Law "
                "or University of Connecticut.",
                "Particular consideration is given to students attending Pender High School.",
                "Seniors from one of these, in turn: Enka High (2028), Reed High (2029), Owen High (2030), "
                "North High (2031) must apply.",
                "After graduating from Johnson High School in 1926, she taught."):
            self.assertEqual(ph.only_schools(text), [], text)

    def test_a_bare_name_takes_the_noun_the_page_writes_it_with(self):
        hub = {"organiser": "A Foundation", "one_school_out": True}
        page = "<h1>Art Piz</h1><p>The Art Piz memorial scholarship helps students.</p>"
        self.assertEqual(ph.programme_name(page, hub, ""), "Art Piz Memorial Scholarship")
        self.assertEqual(ph.programme_name("<h1>Art Piz</h1><p>Art Piz taught.</p>", hub, ""), "Art Piz")

    def test_only_a_marked_hub_leaves_it_out(self):
        html = _page("Kemmerer Award", "<p>Apply now. Any graduating senior of Kemmerer High School</p>")
        entry = dict(id="fund", organiser="A Foundation", category="scholarships", region="US",
                     listing={"urls": ["https://example.org/s"]}, link="(?P<url>x)")
        for marked, expected in ((True, (None, "one_school")), (False, ("scholarships", "ok"))):
            hub = dict(entry, one_school_out=marked)
            lead = {"db": "fund", "url": "https://example.org/s/a", "verdict": ph.judge(html, hub, "")}
            self.assertEqual(ph.route_for({"fund": hub})(lead), expected)

    def test_a_menu_heading_is_no_name(self):
        html = "<h1>Site Navigation</h1><h1>Nursing Scholarships</h1>"
        self.assertEqual(ph.programme_name(html, {"organiser": "A Foundation"}, ""), "Nursing Scholarships")


class AllCategoryTests(unittest.TestCase):
    """Hubs of every programme category, routing by name, the audience rule and seed-id stability."""
    STUDENTS = {
        "id": "example-students", "organiser": "Example Labs", "category": "scholarships", "route": "by_name",
        "region": "US", "listing": {"urls": ["https://example.com/students/"]},
        "link": r'href="(?P<url>https://example\.com/students/[a-z0-9-]+/)"', "name": ["h1", "title"],
    }

    def _lead(self, i, url, name, db="example-students", **verdict):
        return {"id": str(i), "db": db, "url": url,
                "verdict": dict({"name": name, "tech": True, "tech_why": "name:software", "programme": True,
                                 "rule": "apply"}, **verdict)}

    def test_every_programme_category_and_the_route_flag_are_accepted(self):
        for category in ph.CATEGORIES:
            self.assertEqual(ph.validate_registry({"hubs": [dict(ENTRY, category=category)]})[0]["category"],
                             category)
        self.assertEqual(ph.validate_registry({"hubs": [self.STUDENTS]})[0]["route"], "by_name")
        with self.assertRaises(ValueError):
            ph.validate_registry({"hubs": [dict(self.STUDENTS, route="by_url")]})
        with self.assertRaises(ValueError):
            ph.validate_registry({"hubs": [dict(ENTRY, category="hackathons")]})

    def test_the_list_pipeline_writes_every_hub_category(self):
        self.assertTrue(set(ph.CATEGORIES) <= set(run_mod.STEMS))
        path = os.path.join(os.path.dirname(run_mod.ENGINE_ROOT), ".github", "workflows", "list-leads.yml")
        with open(path, encoding="utf-8") as handle:
            self.assertIn("pipeline.commit_owned --owner list-leads", handle.read())
        from core import file_owners  # the commit step commits every list seed file the run writes
        for stem in run_mod.STEMS:
            self.assertEqual(file_owners.owners_of(file_owners.OPS + "generated_seeds/list_{}.json".format(stem)),
                             ["list-leads"], stem)

    def test_a_routed_hub_takes_the_kind_the_programme_name_or_url_names(self):
        base = "https://example.com/students/"
        cases = (("Example PhD Fellowship", base + "phd/", "fellowships"),
                 ("Example Summer Research Program", base + "a/", "research"),
                 ("Example Internship Program", base + "b/", "internship_programmes"),
                 ("Example Student Ambassadors", base + "c/", "community"),
                 ("Example Women in Computing Scholarship", base + "d/", "scholarships"),
                 ("Example STEP", base + "summer-research/", "research"),
                 ("Example Builders Day", base + "e/", "scholarships"))
        for name, url, category in cases:
            self.assertEqual(ph.category_of(self.STUDENTS, name, url), category, name)
        unrouted = dict(self.STUDENTS, category="grants", route=None)
        self.assertEqual(ph.category_of(unrouted, "Example PhD Fellowship", base + "phd/"), "grants")

    def test_routed_seeds_land_in_their_own_category_with_their_category_in_the_id(self):
        base = "https://example.com/students/"
        seeds, skipped = ph.seeds_for([
            self._lead(0, base + "phd/", "Example PhD Fellowship"),
            self._lead(1, base + "sr/", "Example Summer Research Program"),
            self._lead(2, base + "gen/", "Generation Example Scholarship"),
        ], {"example-students": self.STUDENTS})
        self.assertEqual(skipped, {})
        self.assertEqual({k: [s["programme_name"] for s in v] for k, v in seeds.items()},
                         {"fellowships": ["Example PhD Fellowship"], "research": ["Example Summer Research Program"],
                          "scholarships": ["Generation Example Scholarship"]})
        self.assertTrue(seeds["fellowships"][0]["source_id"].startswith("fellowships-list-hub-example-students-"))

    def test_a_hub_without_route_keeps_its_seed_ids(self):
        url = "https://startups.example.com/programs/accelerator/india/"
        self.assertEqual(ph.hub_seed(ENTRY, url, "Accelerator: India")["source_id"],
                         ph.hub_seed(ENTRY, url, "Accelerator: India", "startup_founder")["source_id"])
        seeds, _skipped = ph.seeds_for([self._lead(0, url, "Example Fellowship Accelerator", db="example-startups")],
                                       {"example-startups": ENTRY})
        self.assertEqual(list(seeds), ["startup_founder"])  # no route: a fellowship word does not move it

    def test_open_source_and_community_names_must_say_their_kind(self):
        oss = dict(ENTRY, id="example-oss", category="open_source")
        community = dict(ENTRY, id="example-community", category="community")
        base = "https://startups.example.com/programs/"
        seeds, skipped = ph.seeds_for([
            self._lead(0, base + "a/", "Example Summer of Code", db="example-oss", tech_why="category"),
            self._lead(1, base + "b/", "Example Grants Round", db="example-oss", tech_why="category"),
            self._lead(2, base + "c/", "Example Student Ambassadors", db="example-community"),
            self._lead(3, base + "d/", "Example Programme", db="example-community"),
        ], {"example-oss": oss, "example-community": community})
        self.assertEqual([s["programme_name"] for s in seeds["open_source"]], ["Example Summer of Code"])
        self.assertEqual([s["programme_name"] for s in seeds["community"]], ["Example Student Ambassadors"])
        self.assertEqual(skipped, {"missing_programme_noun": 2})

    def test_other_categories_keep_a_name_without_a_programme_noun(self):
        entry = dict(ENTRY, id="example-interns", category="internship_programmes")
        seeds, _skipped = ph.seeds_for([self._lead(0, "https://example.com/step/", "Example STEP",
                                                   db="example-interns")], {"example-interns": entry})
        self.assertEqual([s["programme_name"] for s in seeds["internship_programmes"]], ["Example STEP"])

    def test_a_programme_routed_out_of_a_tech_category_is_kept(self):
        entry = dict(self.STUDENTS, category="open_source")
        seeds, skipped = ph.seeds_for([self._lead(0, "https://example.com/students/f/", "Example Fellowship",
                                                  tech_why="category")], {"example-students": entry})
        self.assertEqual(skipped, {})  # every field is kept (2026-12-19); tech is a ranking signal only
        self.assertEqual(len(seeds["fellowships"]), 1)

    def test_on_a_university_host_current_student_awards_are_left_out(self):
        entry = dict(self.STUDENTS, organiser="Example University", route=None)
        base = "https://funding.example.edu/awards/"
        seeds, skipped = ph.seeds_for([
            self._lead(0, base + "a/", "Example Robotics Scholarship", audience="internal"),
            self._lead(1, base + "b/", "Example Computing Scholarship", audience="unknown"),
            self._lead(2, base + "c/", "Example Software Scholarship", audience="external"),
        ], {"example-students": entry})
        self.assertEqual([s["programme_name"] for s in seeds["scholarships"]], ["Example Software Scholarship"])
        self.assertEqual(skipped, {"audience_internal": 1, "audience_unknown": 1})
        research = dict(entry, category="research")
        seeds, _skipped = ph.seeds_for([self._lead(0, base + "r/", "Example Summer Research Program",
                                                   audience="unknown")], {"example-students": research})
        self.assertEqual(len(seeds["research"]), 1)  # only scholarships and fellowships need an external cue

    def test_a_hub_that_is_not_a_university_skips_the_audience_rule_on_an_academic_host(self):
        entry = dict(self.STUDENTS, organiser="Example Research Agency", route=None, university=False)
        seeds, skipped = ph.seeds_for([self._lead(0, "https://agency.example.edu/awards/a/",
                                                  "Example Computing Scholarship", audience="unknown")],
                                      {"example-students": entry})
        self.assertEqual(len(seeds["scholarships"]), 1)
        self.assertEqual(skipped, {})
        with self.assertRaises(ValueError):
            ph.validate_registry({"hubs": [dict(self.STUDENTS, university="no")]})

    def test_off_a_university_host_the_audience_is_not_applied(self):
        _seeds, skipped = ph.seeds_for([self._lead(0, "https://example.com/students/phd/", "Example PhD Fellowship",
                                                   audience="internal")], {"example-students": self.STUDENTS})
        self.assertEqual(skipped, {})  # "nominated by their university" is how company fellowships work

    def test_judge_keeps_the_page_audience(self):
        verdict = ph.judge(_page("Example Software Scholarship", "<p>Apply now. Only open to current students of "
                                 "the university.</p>", h1="Example Software Scholarship"), self.STUDENTS, "")
        self.assertEqual(verdict["audience"], "internal")

    def test_each_category_collector_loads_its_hub_seeds(self):
        from categories import programme_core
        base = "https://example.com/students/"
        names = {"startup_founder": "Example Accelerator", "grants": "Example Student Grant",
                 "scholarships": "Example Scholarship", "fellowships": "Example Fellowship",
                 "research": "Example Summer Research Program", "internship_programmes": "Example Internship Program",
                 "open_source": "Example Summer of Code", "community": "Example Student Ambassadors"}
        self.assertEqual(set(names), set(ph.CATEGORIES))
        with tempfile.TemporaryDirectory() as tmp:
            for category, name in names.items():
                entry = dict(ENTRY, id="example-" + category.replace("_", "-"), category=category)
                seeds, skipped = ph.seeds_for([self._lead(0, base + category + "/", name, db=entry["id"])],
                                              {entry["id"]: entry})
                self.assertEqual(skipped, {}, category)
                with open(os.path.join(tmp, "list_{}.json".format(category)), "w", encoding="utf-8") as handle:
                    json.dump(seeds[category], handle)
            old = os.environ.get(programme_core.GENERATED_SEEDS_ENV)
            os.environ[programme_core.GENERATED_SEEDS_ENV] = tmp
            try:
                for category, name in names.items():
                    loaded = programme_core.load_generated_seeds(category)
                    self.assertEqual([s["programme_name"] for s in loaded], [name], category)
                    self.assertEqual(loaded[0]["seed_origin"], ph.SEED_ORIGIN)
            finally:
                if old is None:
                    del os.environ[programme_core.GENERATED_SEEDS_ENV]
                else:
                    os.environ[programme_core.GENERATED_SEEDS_ENV] = old


if __name__ == "__main__":
    unittest.main()
