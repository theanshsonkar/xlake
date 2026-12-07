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

    def test_not_covered_by_unrelated_seed(self):
        seed = {"official_url": "https://b.org/x", "programme_name": "B Award"}
        self.assertEqual(self.reason(item("A Award", "https://a.org/x"), [seed]), "")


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

    def test_b_host_must_contain_a_distinctive_name_token(self):
        self.assertEqual(self.why("CSIR-NCL Summer Training", "https://www.ncl-india.org/"), "host_not_named")
        self.assertEqual(self.why("DBT JRF (BET)", "https://dbtindia.gov.in/"), "host_not_named")
        self.assertEqual(self.why("Dream Award", "https://scholarshipamerica.org/", organiser="Scholarship America",
                                  aliases=["Scholarship America"]), "host_not_named")
        self.assertEqual(self.why("Chevening Scholarships", "https://www.chevening.org/", aliases=["Chevening"]), "")
        self.assertEqual(self.why("Outreachy", "https://www.outreachy.org/"), "")

    def test_c_government_host_must_hold_all_tokens_of_one_name(self):
        self.assertEqual(self.why("Startup India Seed Fund Scheme", "https://www.startupindia.gov.in/"), "gov_partial_name")
        self.assertEqual(self.why("Khelo India Athlete Scholarship", "https://kheloindia.gov.in/"), "gov_partial_name")
        self.assertEqual(self.why("Study in India", "https://studyinindia.gov.in/"), "")
        self.assertEqual(self.why("Barry Goldwater Scholarship", "https://goldwaterscholarship.gov/", aliases=["Goldwater"]), "")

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
        self.assertEqual(report["internships"]["not_programme_category"], 1)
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

    def test_committed_benchmark_seed_files_are_valid(self):
        for cat, path in bs.seed_files().items():
            if not os.path.isfile(path):
                continue
            seen_ids, seen_urls = set(), set()  # unique within a category (the loader is per category)
            stem = bs.CATEGORY_STEM[cat]
            for seed in json.load(open(path, encoding="utf-8")):
                self.assertTrue(set(core.REQUIRED_SEED_FIELDS) <= set(seed), seed)
                self.assertTrue(all(seed[f] for f in core.REQUIRED_SEED_FIELDS if f != "allowed_path_hints"), seed)
                self.assertEqual(set(seed) - set(core.REQUIRED_SEED_FIELDS), {"region_hint", "seed_origin"})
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
