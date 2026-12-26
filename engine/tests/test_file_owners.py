"""One writer per committed operational file (core.file_owners), and every workflow commits through it."""
import glob
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import file_owners as fo  # noqa: E402

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(ENGINE)
OPS_DIR = os.path.join(ENGINE, "data", "operations")
WORKFLOWS = os.path.join(REPO, ".github", "workflows")


def _read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _committed_files():
    out = []
    for root, _, files in os.walk(OPS_DIR):
        for name in files:
            out.append(os.path.relpath(os.path.join(root, name), REPO).replace(os.sep, "/"))
    return out


def _pattern_samples():
    """One concrete path per pattern (``*`` filled in), so an overlap shows even before the file exists."""
    return [pattern.replace("*", "sample") for entry in fo.all_owners() for pattern in entry.patterns]


class OwnershipTableTests(unittest.TestCase):
    def test_no_path_has_two_owners(self):
        for path in _committed_files() + _pattern_samples() + [p.replace("*", "sample") for p in fo.HAND_EDITED]:
            self.assertLessEqual(len(fo.owners_of(path)), 1, (path, fo.owners_of(path)))

    def test_hand_edited_files_have_no_owner(self):
        for path in ("generated_seeds/finder_fellowships.json", "generated_seeds/review_rejected.json"):
            self.assertEqual(fo.owners_of(fo.OPS + path), [], path)

    def test_known_files_map_to_their_owner(self):
        expected = {
            "fellowship_programmes_observations.json": "category:fellowships",
            "fellowship_programmes_deadline_followups.json": "category:fellowships",
            "fellowship_programme_verifications.json": "category:fellowships",
            "org_names/fellowships.json": "category:fellowships",
            "seed_health/fellowships.json": "category:fellowships",
            "nsp_schemes.json": "category:scholarships",
            "programmes_observations.json": "category:open_source",
            "programme_verifications.json": "category:open_source",
            "seed_health/open_source.json": "category:open_source",
            "org_names/startup.json": "category:startup",
            "seed_health/startup_founder.json": "category:startup",
            "internship_programmes_observations.json": "category:internship_programmes",
            "generated_seeds/fellowships.json": "hub-seeds",
            "generated_seeds/research.json": "hub-seeds",
            "generated_seeds/internship_programmes.json": "hub-seeds",
            "generated_seeds/startup_founder.json": "hub-seeds",
            "generated_seeds/list_scholarships.json": "list-leads",
            "list_leads.json": "list-leads",
            "generated_seeds/cc_research.json": "cc-discovery",
            "cc_discovery_cache.json": "cc-discovery",
            "generated_seeds/reu_research.json": "reu-leads",
            "generated_seeds/uni_research.json": "university-programmes",
            "university_scan.json": "university-programmes",
            "generated_seeds/benchmark_grants.json": "deep-links",
            "deep_links.json": "deep-links",
            "runs.jsonl": "sweep",
            "tier_state.json": "sweep",
            "pagereader_state.json": "page-reader",
            "health_history.json": "data-health",
            "registry.json": "discovery-refresh",
            "discovery_review.json": "discovery-refresh",
            "board_checks.json": "discovery-refresh",
            "rendered_cache/abc.json": "rendered-pages",
        }
        for name, owner in expected.items():
            self.assertEqual(fo.owners_of(fo.OPS + name), [owner], name)

    def test_category_runs_own_no_seed_file(self):
        for category in fo.CATEGORIES:
            entry = fo.owner("category", category)
            self.assertFalse(any("generated_seeds/" in p for p in entry.patterns), category)

    def test_every_hub_seed_stem_is_a_hub_seeds_choice(self):
        from categories import hub_seeds
        source = _read(hub_seeds.__file__)
        for stem in fo.HUB_LIST_STEMS:
            self.assertIn('"{}"'.format(stem), source)

    def test_every_route_target_seed_file_is_owned_by_hub_seeds(self):
        from categories import hub_seeds
        for target in hub_seeds.ROUTE_TARGETS:
            self.assertEqual(fo.owners_of(fo.OPS + "generated_seeds/{}.json".format(target)), ["hub-seeds"], target)
        self.assertEqual(fo.owners_of(fo.OPS + "seed_health/internship_programmes.json"),
                         ["category:internship_programmes"])

    def test_every_generator_category_file_has_its_generator_as_owner(self):
        from core import cc_discovery
        from pipeline import list_leads
        for stem in cc_discovery.CATEGORIES:
            self.assertEqual(fo.owners_of(fo.OPS + "generated_seeds/cc_{}.json".format(stem)), ["cc-discovery"])
        for stem in list_leads.STEMS:
            self.assertEqual(fo.owners_of(fo.OPS + "generated_seeds/list_{}.json".format(stem)), ["list-leads"])

    def test_unknown_owner_or_category(self):
        with self.assertRaises(KeyError):
            fo.owner("nobody")
        with self.assertRaises(KeyError):
            fo.owner("category", "nope")


class SelectTests(unittest.TestCase):
    def test_owned_changes_commit_and_others_are_skipped(self):
        entry = fo.owner("category", "fellowships")
        changes = [("modified", fo.OPS + "fellowship_programmes_observations.json"),
                   ("modified", fo.OPS + "generated_seeds/fellowships.json"),
                   ("added", "engine/data/lake/shards/fellowships.json")]
        commit, skipped, refused = fo.select(entry, changes)
        self.assertEqual(commit, changes[:1])
        self.assertEqual(skipped, changes[1:])
        self.assertEqual(refused, [])

    def test_deletions_only_for_owners_that_propagate_them(self):
        gone = ("deleted", fo.OPS + "generated_seeds/benchmark_x.json")
        self.assertEqual(fo.select(fo.owner("deep-links"), [gone])[0], [gone])
        gone = ("deleted", fo.OPS + "fellowship_programmes_observations.json")
        self.assertEqual(fo.select(fo.owner("category", "fellowships"), [gone]), ([], [gone], []))

    def test_explicit_paths_refuse_unowned_files(self):
        entry = fo.owner("hub-seeds")
        mine, theirs = fo.OPS + "generated_seeds/grants.json", fo.OPS + "generated_seeds/list_grants.json"
        changes = [("modified", mine), ("modified", theirs)]
        self.assertEqual(fo.select(entry, changes, [mine]), ([("modified", mine)], [], []))
        self.assertEqual(fo.select(entry, changes, [mine, theirs])[2], [("modified", theirs)])


class WorkflowCommitTests(unittest.TestCase):
    def test_every_workflow_commits_through_commit_owned(self):
        owners = {entry.name for entry in fo.all_owners()} | {"category"}
        seen = set()
        for path in sorted(glob.glob(os.path.join(WORKFLOWS, "*.yml"))):
            text = _read(path)
            name = os.path.basename(path)
            self.assertNotRegex(text, r"\bgit (push|commit)\b", name)
            for owner in re.findall(r"pipeline\.commit_owned --owner (\S+)", text):
                self.assertIn(owner, owners, name)
                seen.add(owner)
        self.assertEqual(seen, owners - {"category:" + c for c in fo.CATEGORIES})

    def test_no_category_run_generates_seeds(self):
        for path in glob.glob(os.path.join(WORKFLOWS, "*.yml")):
            self.assertNotIn("generate_seeds", _read(path), path)


if __name__ == "__main__":
    unittest.main()
