import json
import os
import tempfile
import unittest
from unittest.mock import patch

from categories import programme_core as core
from pipeline import benchmark_seeds as bs


def item(name, url, cat="scholarships", region="us", **kw):
    host = url.split("//")[1].split("/")[0].replace("www.", "")
    base = {"name": name, "organiser": "Org", "category": cat, "region": region, "official_url": url,
            "domain": host, "extra_domains": [], "aliases": [], "opens_month": None, "closes_month": None,
            "cycle_basis": "unknown", "http_status": 200, "note": "", "shared_domain": False}
    base.update(kw)
    return base


def run(items, existing=()):
    with patch.object(bs, "_EXISTING", lambda cat: list(existing)):
        return bs.generate(items)


class SkipReasonTests(unittest.TestCase):
    def reason(self, it, existing=(), names=None):
        return bs.skip_reason(it, list(existing), names)

    def test_own_domain_homepage_is_generated(self):
        it = item("Goldwater Scholarship", "https://goldwaterscholarship.gov/", aliases=["Goldwater"])
        self.assertEqual(self.reason(it), "")

    def test_ministry_homepage_needs_deep_link(self):
        it = item("Post Matric Scholarship", "https://minorityaffairs.gov.in/", region="india")
        self.assertEqual(self.reason(it), "needs_deep_link")

    def test_domain_shared_by_different_programmes_needs_deep_link(self):
        a = item("Alpha Award", "https://foundation.org/")
        b = item("Beta Award", "https://foundation.org/")
        names = bs._distinct_names_by_domain([a, b])
        self.assertEqual(self.reason(a, names=names), "needs_deep_link")

    def test_same_programme_listed_twice_is_not_shared(self):
        a = item("Alpha Award", "https://alphaaward.org/", region="us")
        b = item("Alpha Award", "https://alphaaward.org/", region="international")
        self.assertEqual(self.reason(a, names=bs._distinct_names_by_domain([a, b])), "")

    def test_deep_link_on_big_org_is_fine(self):
        it = item("Google PhD Fellowship", "https://research.google/programs-and-events/phd-fellowship/")
        self.assertEqual(self.reason(it), "")

    def test_dead_and_discontinued(self):
        self.assertEqual(self.reason(item("A Award", "https://a.org/x", http_status=404)), "dead_link")
        self.assertEqual(self.reason(item("A Award", "https://a.org/x", http_status=410)), "dead_link")
        self.assertEqual(self.reason(item("A Award", "https://a.org/x", note="reportedly discontinued")), "discontinued")

    def test_covered_by_url_and_by_domain_name(self):
        seed = {"official_url": "https://www.a.org/x/", "programme_name": "A Award"}
        self.assertEqual(self.reason(item("A Award", "https://a.org/x"), [seed]), "covered")
        other = {"official_url": "https://a.org/different", "programme_name": "A Award programme"}
        self.assertEqual(self.reason(item("A Award", "https://a.org/x"), [other]), "covered")

    def test_same_domain_seed_for_another_programme_does_not_cover(self):
        seed = {"official_url": "https://cra.org/about/awards/outstanding-undergraduate-researcher-award/",
                "programme_name": "CRA Outstanding Undergraduate Researcher Award"}
        dreu = item("CRA-WP Distributed Research Experiences for Undergraduates (DREU)", "https://cra.org/cra-wp/dreu/",
                    cat="research", aliases=["DREU"])
        self.assertEqual(self.reason(dreu, [seed]), "")

    def test_not_covered_by_unrelated_seed(self):
        seed = {"official_url": "https://b.org/x", "programme_name": "B Award"}
        self.assertEqual(self.reason(item("A Award", "https://a.org/x"), [seed]), "")


class ExistingSeedsTests(unittest.TestCase):
    """Only hand seeds suppress a benchmark seed: generated hub/finder seeds churn with every
    regeneration, and a must-have "covered" by one lost its own seed (and its served row)."""

    def test_only_hand_seeds_count(self):
        import importlib
        hub = {"source_id": "hub-x", "programme_id": "scholarships-hub-x", "programme_name": "Hub Award",
               "official_url": "https://hub.example/award"}
        for cat, stem in bs.CATEGORY_STEM.items():
            with self.subTest(cat=cat):
                bs._CACHE.clear()
                with patch.object(bs, "SEEDS_DIR", tempfile.mkdtemp()):
                    for name in (stem, "finder_" + stem):
                        with open(os.path.join(bs.SEEDS_DIR, name + ".json"), "w", encoding="utf-8") as handle:
                            json.dump([hub], handle)
                    urls = {s.get("official_url") for s in bs.existing_seeds(cat)}
                self.assertNotIn(hub["official_url"], urls)
        bs._CACHE.clear()

    def test_every_collector_exposes_its_hand_seeds(self):
        for cat in bs.CATEGORY_STEM:
            with self.subTest(cat=cat):
                self.assertIsInstance(bs.existing_seeds(cat), list)


class HomepageRuleTests(unittest.TestCase):
    def why(self, name, url, organiser="Org", aliases=()):
        return bs.homepage_reject_reason(item(name, url, organiser=organiser, aliases=list(aliases)))

    def test_a_academic_root_rejected_dedicated_subdomain_kept(self):
        for name, url in (("IISc Summer Research Fellowship", "https://iisc.ac.in/"),
                          ("inStem Summer Programme", "https://instem.res.in/"),
                          ("CSIR-CDRI Summer Training", "https://cdri.res.in/"),
                          ("IMSc Summer Programme", "https://www.imsc.res.in/"),
                          ("CSIR-NIO Training", "https://www.nio.res.in/")):
            self.assertEqual(self.why(name, url), "academic_root", url)
        self.assertEqual(self.why("Yale World Fellows", "https://worldfellows.yale.edu/"), "")
        self.assertEqual(self.why("Stanford Summer Research Program SSRP-Amgen", "https://ssrp-amgen.stanford.edu/"), "")
        self.assertEqual(self.why("MIT UROP", "https://urop.mit.edu/"), "")

    def test_org_front_page_rejected(self):
        cases = (
            ("ICMR JRF", "https://www.icmr.gov.in/", "Indian Council of Medical Research"),
            ("BARC Summer Training", "https://www.barc.gov.in/", "Bhabha Atomic Research Centre"),
            ("DRDO Internship", "https://www.drdo.gov.in/", "Defence Research and Development Organisation"),
            ("IGCAR Summer Training", "https://www.igcar.gov.in/", "Indira Gandhi Centre for Atomic Research"),
            ("ISRO Internship and Project Trainee", "https://www.isro.gov.in/", "Indian Space Research Organisation"),
            ("RRCAT Training", "https://www.rrcat.gov.in/", "Raja Ramanna Centre for Advanced Technology"),
            ("IIRS Outreach Programme", "https://www.iirs.gov.in/", "Indian Institute of Remote Sensing"),
            ("IUCAA Visiting Students Programme", "https://www.iucaa.in/", "Inter-University Centre for Astronomy and Astrophysics"),
            ("HDFC Bank Parivartan's ECSS Programme", "https://www.hdfcbank.com/", "HDFC Bank"),
            ("Kotak Kanya Scholarship", "https://www.kotak.com/", "Kotak Mahindra Group"),
            ("NTPC Scholarship", "https://www.ntpc.co.in/", "NTPC Limited"),
            ("Power Grid Scholarship", "https://www.powergrid.in/", "Power Grid Corporation of India"),
            ("Dream Award", "https://scholarshipamerica.org/", "Scholarship America"),
            ("Tata Capital Pankh Scholarship", "https://www.tatacapital.com/", "Tata Capital"),
            ("Aditya Birla Scholarship", "https://www.adityabirla.com/", "Aditya Birla Group"),
            ("Infosys Foundation STEM Stars", "https://www.infosys.org/", "Infosys Foundation"),
            ("Adobe Research Women-in-Technology Scholarship", "https://research.adobe.com/", "Adobe"),
            ("TWAS Fellowships", "https://twas.org/", "The World Academy of Sciences"),
            ("Thomas J. Watson Fellowship", "https://watson.foundation/", "Thomas J. Watson Foundation"),
        )
        for name, url, organiser in cases:
            self.assertEqual(self.why(name, url, organiser=organiser), "org_front_page", url)

    def test_programme_hosts_kept(self):
        cases = (
            ("Beinecke Scholarship", "https://www.beineckescholarship.org/", "Sperry Fund", ()),
            ("Stamps Scholars", "https://www.stampsscholars.org/", "Stamps Foundation", ()),
            ("Barry Goldwater Scholarship", "https://goldwaterscholarship.gov/", "Barry Goldwater Scholarship and Excellence in Education Foundation", ("Goldwater",)),
            ("LAMP Fellowship", "https://www.lampfellowship.org/", "PRS Legislative Research", ()),
            ("ONGC Foundation Scholarship", "https://ongcscholar.org/", "ONGC Foundation", ()),
            ("Teach For America", "https://www.teachforamerica.org/", "Teach For America", ()),
            ("Princeton in Asia", "https://princetoninasia.org/", "Princeton in Asia", ()),
            ("Atlas Corps", "https://www.atlascorps.org/", "Atlas Corps", ()),
            ("Jagriti Yatra", "https://www.jagritiyatra.com/", "Jagriti Sewa Sansthan", ()),
            ("Sylff Fellowships", "https://www.sylff.org/", "Tokyo Foundation", ()),
            ("Yale World Fellows", "https://worldfellows.yale.edu/", "Yale University", ()),
            ("Chevening Scholarships", "https://www.chevening.org/", "UK FCDO", ("Chevening",)),
        )
        for name, url, organiser, aliases in cases:
            self.assertEqual(self.why(name, url, organiser=organiser, aliases=aliases), "", url)

    def test_dream_award_alias_equal_to_organiser_does_not_count(self):
        self.assertEqual(self.why("Dream Award", "https://scholarshipamerica.org/", organiser="Scholarship America",
                                  aliases=["Scholarship America"]), "org_front_page")
        self.assertEqual(self.why("CSIR-NCL Summer Training", "https://www.ncl-india.org/",
                                  organiser="CSIR-National Chemical Laboratory"), "org_front_page")

    def test_c_government_host_must_hold_all_tokens_of_one_name(self):
        self.assertEqual(self.why("Startup India Seed Fund Scheme", "https://www.startupindia.gov.in/"), "gov_partial_name")
        self.assertEqual(self.why("Khelo India Athlete Scholarship", "https://kheloindia.gov.in/"), "gov_partial_name")
        self.assertEqual(self.why("Study in India", "https://studyinindia.gov.in/"), "")
        self.assertEqual(self.why("Barry Goldwater Scholarship", "https://goldwaterscholarship.gov/", aliases=["Goldwater"]), "")

    def test_dedicated_programme_site_kept(self):
        cases = (
            ("Gates Cambridge Scholarship", "https://www.gatescambridge.org/", "Gates Cambridge Trust", ("Gates Cambridge",)),
            ("UP Scholarship and Fee Reimbursement", "https://scholarship.up.gov.in/", "Government of Uttar Pradesh", ()),
            ("Madhya Pradesh Scholarship Portal", "https://scholarshipportal.mp.nic.in/", "Government of Madhya Pradesh", ()),
            ("Uttarakhand Scholarship Portal", "https://escholarship.uk.gov.in/", "Government of Uttarakhand", ()),
            ("Chhattisgarh Scholarship Portal", "https://postmatric-scholarship.cg.nic.in/", "Government of Chhattisgarh", ()),
            ("Karnataka State Scholarship Portal (SSP)", "https://ssp.postmatric.karnataka.gov.in/", "Government of Karnataka", ()),
            ("Bihar Post Matric Scholarship Portal", "https://pmsonline.bihar.gov.in/", "Government of Bihar", ()),
            ("Haryana Scholarship Portal", "https://harchhatravratti.highereduhry.ac.in/", "Government of Haryana", ()),
            ("Commonwealth Scholarships (UK)", "https://cscuk.fcdo.gov.uk/", "Commonwealth Scholarship Commission", ()),
        )
        for name, url, organiser, aliases in cases:
            self.assertEqual(self.why(name, url, organiser=organiser, aliases=aliases), "", url)

    def test_organisation_hosts_not_taken_for_programme_sites(self):
        cases = (
            ("ISRO Internship and Project Trainee", "https://www.isro.gov.in/", "Indian Space Research Organisation"),
            ("HDFC Bank Parivartan's ECSS Programme", "https://www.hdfcbank.com/", "HDFC Bank"),
            ("Aditya Birla Scholarship", "https://www.adityabirla.com/", "Aditya Birla Group"),
            ("Tata Trusts Scholarships", "https://www.tatatrusts.org/", "Tata Trusts"),
            ("LIC Golden Jubilee Scholarship", "https://licindia.in/", "Life Insurance Corporation of India"),
            ("NTPC Scholarship", "https://www.ntpc.co.in/", "NTPC Limited"),
            ("Infosys Foundation STEM Stars", "https://www.infosys.org/", "Infosys Foundation"),
            ("IISc Summer Research Fellowship", "https://iisc.ac.in/", "Indian Institute of Science"),
            ("National Fellowship for Students", "https://education.gov.in/", "Ministry of Education"),
            ("UGC Scholarship", "https://ugc.gov.in/", "University Grants Commission"),
            ("Post Matric Scholarship for SC Students", "https://socialjustice.gov.in/", "Ministry of Social Justice"),
            ("World Bank Scholarship", "https://www.worldbank.org/", "World Bank"),
            ("Aga Khan Foundation International Scholarship", "https://www.akdn.org/", "Aga Khan Foundation"),
            ("Bharti Foundation Satya Bharti Scholarship", "https://www.bhartifoundation.org/", "Bharti Foundation"),
        )
        for name, url, organiser in cases:
            self.assertNotEqual(self.why(name, url, organiser=organiser), "", url)

    def test_run_together_needs_a_scholarship_item(self):
        grant = item("Chan Zuckerberg Initiative Grants", "https://chanzuckerberg.com/", cat="grants",
                     organiser="Chan Zuckerberg Initiative")
        self.assertEqual(bs.skip_reason(grant, []), "needs_deep_link")

    def test_big_org_root_rejected(self):
        self.assertEqual(self.why("GitHub Campus Experts", "https://github.com/"), "big_org_root")

    def test_homepage_rule_only_applies_to_bare_homepages(self):
        deep = item("Dream Award", "https://scholarshipamerica.org/dream-award")
        self.assertEqual(bs.skip_reason(deep, []), "")
        bare = item("Dream Award", "https://scholarshipamerica.org/")
        self.assertEqual(bs.skip_reason(bare, []), "needs_deep_link")


class GenerateTests(unittest.TestCase):
    ITEMS = [
        item("Alpha Scholarship", "https://alpha.org/apply/", region="india"),
        item("Beta Fellowship", "https://beta.org/fellowship", cat="fellowships"),
        item("Gamma Accelerator", "https://gamma.io/accelerator", cat="startup", region="international"),
        item("Hack Event", "https://hack.dev/", cat="hackathons"),
        item("Intern Role", "https://intern.dev/", cat="internships"),
        item("Alpha Scholarship", "https://alpha.org/apply/", region="international"),
    ]

    def test_seed_shape_and_category_mapping(self):
        seeds, report, _ = run(self.ITEMS)
        self.assertEqual(len(seeds["scholarships"]), 1)
        seed = seeds["scholarships"][0]
        self.assertEqual(seed["allowed_path_hints"], ["apply"])
        self.assertEqual(seed["check_cadence"], "monthly")
        self.assertEqual(seed["region_hint"], "India")
        self.assertEqual(seed["seed_origin"], "benchmark")
        self.assertTrue(seed["source_id"].startswith("bench-scholarships-"))
        self.assertTrue(seed["programme_id"].startswith("scholarships-"))
        self.assertNotIn("cycle_hint", seed)
        self.assertTrue(seeds["startup"][0]["programme_id"].startswith("startup_founder-"))
        self.assertEqual(report["hackathons"]["not_programme_category"], 1)
        self.assertNotIn("not_programme_category", report["internships"])
        self.assertEqual(report["scholarships"]["duplicate_in_benchmark"], 1)

    def test_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            seeds, _, _ = run(self.ITEMS)
            self.assertTrue(bs.write(seeds, td))
            first = {f: open(os.path.join(td, f)).read() for f in sorted(os.listdir(td))}
            seeds, _, _ = run(self.ITEMS)
            self.assertEqual(bs.write(seeds, td), [])
            self.assertEqual(bs.write(seeds, td, check=True), [])
            self.assertEqual(first, {f: open(os.path.join(td, f)).read() for f in sorted(os.listdir(td))})


class InternshipItemTests(unittest.TestCase):
    """Internship benchmark items seed the internship programmes collector."""
    HAND = [{"source_id": "internship-x", "programme_id": "internship-x", "programme_name": "X Internship Scheme",
             "organizer": "X", "official_url": "https://x.gov.in/internship", "allowed_path_hints": ["internship"],
             "check_cadence": "monthly"}]

    def test_internship_items_generate_into_their_own_file(self):
        self.assertEqual(bs.CATEGORY_STEM["internships"], "internship_programmes")
        self.assertNotIn("internships", bs.NOT_PROGRAMME)
        items = [item("UN Internship Programme", "https://careers.un.org/internships", cat="internships",
                      region="international")]
        seeds, report, _ = run(items)
        self.assertEqual(report["internships"]["generated"], 1)
        seed = seeds["internships"][0]
        self.assertTrue(seed["source_id"].startswith("bench-internship_programmes-"))
        self.assertTrue(seed["programme_id"].startswith("internship_programmes-"))
        with tempfile.TemporaryDirectory() as td:
            bs.write(seeds, td)
            self.assertTrue(os.path.isfile(os.path.join(td, "benchmark_internship_programmes.json")))
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: td}):
                self.assertEqual(len(core.load_generated_seeds("internship_programmes")), 1)

    def test_review_rejected_url_is_not_loaded_even_when_a_generator_admits_it(self):
        items = [item("UN Internship Programme", "https://careers.un.org/internships", cat="internships",
                      region="international"),
                 item("WHO Internship Programme", "https://www.who.int/careers/internship-programme", cat="internships",
                      region="international")]
        seeds, _, _ = run(items)
        with tempfile.TemporaryDirectory() as td:
            bs.write(seeds, td)
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: td}):
                self.assertEqual(len(core.load_generated_seeds("internship_programmes")), 2)
                with open(os.path.join(td, core.REVIEW_REJECTED_FILE), "w") as handle:
                    json.dump([{"official_url": "https://careers.un.org/internships", "reason": "test",
                                "reviewed_at": "2026-12-16"}], handle)
                loaded = core.load_generated_seeds("internship_programmes")
                self.assertEqual([s["official_url"] for s in loaded], ["https://www.who.int/careers/internship-programme"])

    def test_hand_seed_covers_its_item(self):
        it = item("X Internship Scheme", "https://x.gov.in/internship", cat="internships", region="india")
        seeds, report, _ = run([it], existing=self.HAND)
        self.assertEqual((seeds["internships"], report["internships"]["covered"]), ([], 1))

    def test_seed_false_is_board_postings(self):
        it = item("Acme Internships India", "https://careers.acme.com/jobs?q=intern", cat="internships",
                  region="india", seed=False)
        self.assertEqual(bs.skip_reason(it, []), "board_postings")
        seeds, report, _ = run([it])
        self.assertEqual((seeds["internships"], report["internships"]["board_postings"]), ([], 1))

    def test_bare_front_page_needs_deep_link(self):
        it = item("MEA Internship", "https://www.mea.gov.in/", cat="internships", region="india",
                  organiser="Ministry of External Affairs")
        seeds, report, waiting = run([it])
        self.assertEqual(report["internships"]["needs_deep_link"], 1)
        self.assertEqual([w["name"] for w in waiting], ["MEA Internship"])

    def test_committed_postings_items_are_not_seeded(self):
        items = {i["name"]: i for i in bs.coverage.load_benchmarks() if i["category"] == "internships"}
        for name in ("Google Internships India", "Microsoft Internships India", "Amazon Internships India",
                     "Flipkart Internships and GRiD", "EPO Internships"):
            self.assertIs(items[name].get("seed"), False, name)


class LoaderTests(unittest.TestCase):
    def test_generated_files_pass_the_seed_validation(self):
        seeds, _, _ = run(GenerateTests.ITEMS)
        with tempfile.TemporaryDirectory() as td:
            bs.write(seeds, td)
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: td}):
                loaded = core.load_generated_seeds("scholarships")
                startup = core.load_generated_seeds("startup_founder")
        self.assertEqual([s["programme_name"] for s in loaded], ["Alpha Scholarship"])
        self.assertEqual(loaded[0]["region_hint"], "India")
        self.assertEqual(loaded[0]["seed_origin"], "benchmark")
        self.assertEqual(len(startup), 1)

    def test_loader_dedupes_benchmark_against_hub_seed(self):
        hub = {"source_id": "hub-x", "programme_id": "scholarships-hub-x", "programme_name": "Alpha",
               "organizer": "Org", "official_url": "https://alpha.org/apply/", "allowed_path_hints": ["apply"],
               "check_cadence": "monthly"}
        seeds, _, _ = run(GenerateTests.ITEMS)
        with tempfile.TemporaryDirectory() as td:
            bs.write(seeds, td)
            json.dump([hub], open(os.path.join(td, "scholarships.json"), "w"))
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: td}):
                loaded = core.load_generated_seeds("scholarships")
        self.assertEqual([s["source_id"] for s in loaded], ["hub-x"])

    def test_loader_applies_durable_negatives_to_stored_hub_seeds(self):
        def hub(sid, name, url):
            return {"source_id": sid, "programme_id": "scholarships-" + sid, "programme_name": name,
                    "organizer": "Org", "official_url": url, "allowed_path_hints": [""], "check_cadence": "monthly"}
        with tempfile.TemporaryDirectory() as td:
            json.dump([hub("hub-a", "Campus Ambassador Program", "https://a.org/campus-ambassador-program"),
                       hub("hub-b", "Beta Scholarship", "https://b.org/scholarship")],
                      open(os.path.join(td, "scholarships.json"), "w"))
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: td}):
                loaded = core.load_generated_seeds("scholarships")
        self.assertEqual([s["source_id"] for s in loaded], ["hub-b"])

    def test_committed_benchmark_seed_files_are_valid(self):
        for cat, path in bs.seed_files().items():
            if not os.path.isfile(path):
                continue
            seen_ids, seen_urls = set(), set()  # unique within a category (the loader is per category)
            stem = bs.CATEGORY_STEM[cat]
            for seed in json.load(open(path, encoding="utf-8")):
                self.assertTrue(set(core.REQUIRED_SEED_FIELDS) <= set(seed), seed)
                self.assertTrue(all(seed[f] for f in core.REQUIRED_SEED_FIELDS if f != "allowed_path_hints"), seed)
                self.assertTrue({"region_hint", "seed_origin"} <= set(seed), seed)
                self.assertTrue(set(seed) - set(core.REQUIRED_SEED_FIELDS) <= set(core.PASSTHROUGH_SEED_FIELDS), seed)
                self.assertTrue(seed["official_url"].startswith(("https://", "http://")))
                self.assertTrue(seed["source_id"].startswith("bench-" + stem + "-"))
                self.assertTrue(seed["programme_id"].startswith(stem + "-"))
                self.assertIsInstance(seed["allowed_path_hints"], list)
                self.assertNotIn(seed["source_id"], seen_ids)
                self.assertNotIn(seed["official_url"], seen_urls)
                seen_ids.add(seed["source_id"])
                seen_urls.add(seed["official_url"])


if __name__ == "__main__":
    unittest.main()
