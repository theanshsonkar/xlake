import ast
import os
import subprocess
import sys
import unittest

ENGINE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestSeedFiltersImports(unittest.TestCase):
    def _import(self, first, second):
        code = "import categories.{}; import categories.{}".format(first, second)
        result = subprocess.run([sys.executable, "-c", code], cwd=ENGINE_ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_programme_core_then_hub_seeds(self):
        self._import("programme_core", "hub_seeds")

    def test_hub_seeds_then_programme_core(self):
        self._import("hub_seeds", "programme_core")

    def test_core_module_has_no_category_import(self):
        with open(os.path.join(ENGINE_ROOT, "core", "seed_filters.py"), encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                self.assertNotEqual(module.split(".")[0], "categories", module)

    def test_hub_seeds_reexports_filter(self):
        from categories import hub_seeds
        from core import seed_filters
        self.assertIs(hub_seeds._merge_seed_filter_reason, seed_filters._merge_seed_filter_reason)


if __name__ == "__main__":
    unittest.main()


class TestJobPostingSeeds(unittest.TestCase):
    def test_posting_seeds_rejected_programme_pages_kept(self):
        from categories import hub_seeds
        from core import seed_filters
        posting = "https://www.amazon.jobs/jobs/10604223/sr-research-scientist?cmpid=bsp-amazon-science"
        page = "https://www.amazon.science/academic-engagement/research-internship"
        self.assertEqual(seed_filters._merge_seed_filter_reason("research", "Research Scientist II", posting), "job_posting")
        self.assertEqual(hub_seeds._seed_filter_reason("research", "Research Scientist II", posting), "job_posting")
        self.assertNotEqual(seed_filters._merge_seed_filter_reason("research", "Research Internship Program", page), "job_posting")
        self.assertNotEqual(hub_seeds._seed_filter_reason("research", "Research Internship Program", page), "job_posting")


class TestAggregatorSeeds(unittest.TestCase):
    def test_aggregator_hosts_never_become_seeds(self):
        from categories import hub_seeds
        from core import seed_filters
        directory = "https://www.profellow.com/"
        official = "https://www.gatescambridge.org/"
        self.assertEqual(seed_filters._merge_seed_filter_reason("fellowships", "ProFellow Fellowship Portal", directory),
                         "aggregator")
        self.assertEqual(hub_seeds._seed_filter_reason("fellowships", "ProFellow Fellowship Portal", directory), "aggregator")
        self.assertNotEqual(seed_filters._merge_seed_filter_reason("scholarships", "Gates Cambridge Scholarship", official),
                            "aggregator")
        self.assertNotEqual(hub_seeds._seed_filter_reason("scholarships", "Gates Cambridge Scholarship", official),
                            "aggregator")


class MergeAmbassadorTests(unittest.TestCase):
    def test_ambassador_seed_dropped_outside_community(self):
        from core.seed_filters import _merge_seed_filter_reason
        url = "https://www.geeksforgeeks.org/campus-ambassador-program-by-geeksforgeeks"
        self.assertEqual(_merge_seed_filter_reason("scholarships", "GeeksforGeeks Campus Ambassador Program", url),
                         "ambassador")
        self.assertEqual(_merge_seed_filter_reason("fellowships", "Dell Campus Ambassador",
                                                   "https://example.org/campassadors"), "ambassador")

    def test_ambassador_seed_kept_in_community(self):
        from core.seed_filters import _merge_seed_filter_reason
        self.assertIsNone(_merge_seed_filter_reason("community", "Women Techmakers Ambassadors",
                                                    "https://www.womentechmakers.com/"))

    def test_ordinary_scholarship_kept(self):
        from core.seed_filters import _merge_seed_filter_reason
        self.assertIsNone(_merge_seed_filter_reason("scholarships", "Beinecke Scholarship",
                                                    "https://beineckescholarship.org/beinecke-scholarship/"))
