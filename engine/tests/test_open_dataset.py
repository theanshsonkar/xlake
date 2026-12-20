import csv
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import open_dataset as od  # noqa: E402
from pipeline import ref_directory as rdir  # noqa: E402
from pipeline import sync_ref_d1 as sr  # noqa: E402
from tests.test_reference_doc import prog  # noqa: E402
from tests.test_sync_ref_d1 import FakeD1, T0, rows  # noqa: E402

FORBIDDEN = ("deadline", "status", "state", "quote", "summary", "opens", "eligibility", "funding", "proof",
             "last_checked", "last_confirmed", "lifecycle")


def directories():
    return {
        "scholarships": [{"name": "Alpha Scholarship", "org": "Alpha Trust", "country": "IN",
                          "url": "https://alpha.org/", "slug": "alpha-scholarship"},
                         {"name": "Portal Award", "org": None, "country": None, "url": "https://uni.edu/a",
                          "slug": None}],
        "open_source": [{"name": "Summer of Code", "org": "Code Org", "country": None, "url": "https://soc.org/",
                         "slug": "summer-of-code"}],
        "internship_programmes": [{"name": "Explore", "org": "Big Co", "country": "US", "url": "https://big.co/x",
                                   "slug": None, "deadline": "2027-01-01", "summary": "never copied"}],
    }


class BuildTest(unittest.TestCase):
    def test_rows_have_exactly_the_columns(self):
        rows, meta = od.build(directories(), "2026-12-20")
        for r in rows:
            self.assertEqual(tuple(r), od.COLUMNS)
            for f in FORBIDDEN:
                self.assertNotIn(f, r)
        self.assertEqual(rows[0], {"name": "Alpha Scholarship", "organiser": "Alpha Trust", "category": "scholarships",
                                   "country": "IN", "official_url": "https://alpha.org/",
                                   "xlake_url": "https://xlake.site/scholarships/alpha-scholarship"})
        self.assertEqual(rows[1]["xlake_url"], "")
        self.assertEqual(rows[1]["organiser"], "")

    def test_site_paths(self):
        rows, _ = od.build(directories(), "2026-12-20")
        by_name = {r["name"]: r for r in rows}
        self.assertEqual(by_name["Summer of Code"]["xlake_url"], "https://xlake.site/open-source/summer-of-code")
        self.assertEqual(by_name["Explore"]["category"], "internships")
        self.assertEqual(set(od.SITE_PATH), set(sr.rd.CATEGORIES))

    def test_metadata(self):
        _, meta = od.build(directories(), "2026-12-20")
        self.assertEqual(meta["generated"], "2026-12-20")
        self.assertEqual(meta["rows"], 4)
        self.assertEqual(meta["rows_per_category"]["scholarships"], 2)
        self.assertEqual(meta["rows_per_category"]["startups"], 0)
        self.assertEqual(meta["licence"], "CC BY 4.0 — Data by Xlake (xlake.site)")
        self.assertEqual(meta["columns"], list(od.COLUMNS))

    def test_files(self):
        rows, meta = od.build(directories(), "2026-12-20")
        with tempfile.TemporaryDirectory() as d:
            paths = od.write(d, rows, meta)
            self.assertEqual([os.path.basename(p) for p in paths],
                             ["xlake-db.csv", "xlake-db.json", "metadata.json"])
            with open(paths[0], encoding="utf-8") as fh:
                got = list(csv.DictReader(io.StringIO(fh.read())))
            self.assertEqual(got, rows)
            with open(paths[1], encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), rows)
            with open(paths[2], encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), meta)
            with open(paths[0], encoding="utf-8") as fh:
                header = fh.readline().strip()
            self.assertEqual(header, "name,organiser,category,country,official_url,xlake_url")


class SourcesTest(unittest.TestCase):
    def test_from_rows_matches_the_stored_directory(self):
        rs = rows(3) + [prog(programme_id="portal", programme_name="Dean's Award",
                             source_mechanism="university_portal", scope="institution_students")]
        d1 = FakeD1()
        reg = {}

        def save(r):
            reg.update(r)
        sr.sync("fellowships", d1, now=T0, rows=rs, registry={}, save_registry=save, log=lambda *_: None)
        stored = od.from_store(d1, "fellowships")
        offline = od.from_rows("fellowships", rs, reg, date(2026, 12, 8))
        self.assertEqual(stored, offline)
        self.assertEqual(len(stored), 3)  # the single-university award is not served
        for c in d1.dbs.values():
            c.close()

    def test_from_store_none_without_a_complete_directory(self):
        d1 = FakeD1()
        d1.query("xlake-fellowships", sr.ex.REF_SCHEMA)
        self.assertIsNone(od.from_store(d1, "fellowships"))
        d1.query("xlake-fellowships", sr.INDEX_SQL, [rdir.meta_key("fellowships"), json.dumps({"pages": 2, "total": 1}),
                                                     "h", "t"])
        self.assertIsNone(od.from_store(d1, "fellowships"))  # page rows missing
        for c in d1.dbs.values():
            c.close()

    def test_main_refuses_a_missing_category(self):
        with tempfile.TemporaryDirectory() as shards_dir, tempfile.TemporaryDirectory() as out:
            self.assertEqual(od.main(["--out", out, "--shards", shards_dir]), 1)
            self.assertEqual(os.listdir(out), [])


if __name__ == "__main__":
    unittest.main()


class OpenProgrammesOnlyTest(unittest.TestCase):
    def test_single_university_awards_are_left_out(self):
        # Students-only awards are not served; entrance awards are served and in the directory with ``own``,
        # and the open file leaves them out (owner 2026-12-20: open programmes only).
        rs = [prog(programme_id="open", programme_name="Open Award"),
              prog(programme_id="campus", programme_name="Campus Award", scope="institution_students"),
              prog(programme_id="entry", programme_name="Entrance Award", scope="institution_entrants")]
        es = rdir.entries(rdir.served_records(rs), {})
        self.assertEqual(sorted((e["name"], bool(e.get("own"))) for e in es),
                         [("Entrance Award", True), ("Open Award", False)])
        rows_, meta = od.build({"scholarships": es}, "2026-12-20")
        self.assertEqual([r["name"] for r in rows_], ["Open Award"])
        self.assertEqual(meta["rows_per_category"]["scholarships"], 1)
