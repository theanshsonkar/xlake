"""Reviewed research hand-overs become seeds; facts are never taken from them (pipeline.found_seeds)."""
import json
import os
import tempfile
import unittest
from unittest import mock

from categories import programme_core
from core import list_leads
from pipeline import found_seeds

ENTRY = {"name": "Example State Scholarship", "organiser": "Example State Aid Agency", "category": "scholarships",
         "official_url": "https://aid.example.gov/scholarship", "region": "US", "status": "open", "deadline": "2027-03-01"}


class Build(unittest.TestCase):
    def one(self, taken=(), **change):
        return found_seeds.build([dict(ENTRY, **change)], set(taken))

    def test_a_seed_carries_no_fact(self):
        seeds, skipped = self.one()
        seed = seeds["scholarships"][0]
        self.assertEqual(skipped, {})
        self.assertFalse({"status", "deadline", "levels"} & set(seed))
        self.assertEqual((seed["programme_name"], seed["region_hint"]), (ENTRY["name"], "US"))

    def test_left_out_with_a_reason(self):
        page = list_leads.page_identity(ENTRY["official_url"])
        for want, args in (("already_a_seed", {"taken": [page]}), ("not_official", {"official_url": "https://unstop.com/o/1"}),
                           ("source_terms", {"official_url": "https://www.techstars.com/x"}), ("incomplete", {"organiser": ""}),
                           ("unknown_category", {"category": "jobs"})):
            seeds, skipped = self.one(**args)
            self.assertEqual((seeds, skipped), ({}, {want: 1}), want)

    def test_two_entries_on_one_page_make_one_seed(self):
        seeds, skipped = found_seeds.build([ENTRY, dict(ENTRY, name="Another Scholarship")], set())
        self.assertEqual(len(seeds["scholarships"]), 1)
        self.assertEqual(skipped, {"same_page": 1})


class WriteAndLoad(unittest.TestCase):
    def test_written_once_and_read_by_the_collector(self):
        with tempfile.TemporaryDirectory() as folder:
            seeds_dir = os.path.join(folder, "seeds")
            os.mkdir(seeds_dir)
            source = os.path.join(folder, "in.jsonl")
            with open(source, "w") as handle:
                handle.write(json.dumps(ENTRY) + "\n")
            for _ in range(2):
                self.assertEqual(found_seeds.main([source, "--seeds-dir", seeds_dir, "--write"]), 0)
            with open(os.path.join(seeds_dir, "found_scholarships.json")) as handle:
                self.assertEqual(len(json.load(handle)), 1)
            with mock.patch.object(programme_core, "generated_seeds_dir", return_value=seeds_dir):
                loaded = programme_core.load_generated_seeds("scholarships")
            self.assertEqual([s["official_url"] for s in loaded], [ENTRY["official_url"]])


if __name__ == "__main__":
    unittest.main()
