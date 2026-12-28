"""Quoted facts of a research hand-over become verification records; unquoted ones never do (pipeline.found_records)."""
import json
import os
import tempfile
import unittest
from datetime import date

from pipeline import found_records, found_seeds

URL = "https://fund.example.org/founders"
DAY = date(2026, 12, 28)


def quote(text):
    return {"quote": text, "url": URL}


ENTRY = {"name": "Example Founder Programme", "organiser": "Example Fund", "category": "startup_founder", "official_url": URL,
         "region": "US", "programme_status": "open", "deadline": "2027-03-01", "funding": "$10,000", "eligibility": None,
         "apply_url": URL + "/apply", "summary": "Money for founders.",
         "evidence": {"about": quote("We back founders."), "status": quote("Applications are open."),
                      "deadline": quote("Apply by March 1, 2027."), "funding": None}}


class Build(unittest.TestCase):
    def one(self, recorded=(), **change):
        entry = dict(ENTRY, **change)
        seeds, _ = found_seeds.build([ENTRY], set())
        return found_records.build([entry], seeds, set(recorded), DAY)

    def test_only_quoted_facts_are_recorded(self):
        record = self.one()[0]["startup_founder"][0]
        self.assertEqual((record["programme_status"], record["deadline"], record["application_url"], record["summary"]),
                         ("open", "2027-03-01", URL + "/apply", "Money for founders."))
        self.assertNotIn("funding", record)
        self.assertNotIn("eligibility", record)
        self.assertEqual(record["recheck_after"], "2027-02-11")

    def test_a_bare_dollar_is_the_countrys_own(self):
        for text, country, want in (("up to $5,000", "CA", "up to CAD 5,000"), ("A$10k or US$5k", "AU", "AUD 10k or US$5k"),
                                    ("$120k AUD", "AU", "$120k AUD"), ("CAD $5,000", "CA", "CAD 5,000"),
                                    ("$5,000", "US", "$5,000")):
            self.assertEqual(found_records.own_dollars(text, country), want)
        self.assertEqual(self.one(region="NZ", summary="Grants of $10,000.")[0]["startup_founder"][0]["summary"],
                         "Grants of NZD 10,000.")

    def test_listed_states_no_status(self):
        record = self.one(programme_status="listed")[0]["startup_founder"][0]
        self.assertNotIn("programme_status", record)

    def test_left_out_with_a_reason(self):
        known = self.one()[0]["startup_founder"][0]["programme_id"]
        for want, args in (("already_recorded", {"recorded": [known]}), ("no_seed", {"official_url": URL + "/other"}),
                           ("unknown_category", {"category": "jobs"}), ("no_evidence", {"evidence": {}})):
            self.assertEqual(self.one(**args), ({}, {want: 1}), want)


class Write(unittest.TestCase):
    def test_a_second_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as ops:
            os.mkdir(os.path.join(ops, "generated_seeds"))
            source = os.path.join(ops, "in.jsonl")
            with open(source, "w") as handle:
                handle.write(json.dumps(ENTRY) + "\n")
            found_seeds.main([source, "--seeds-dir", os.path.join(ops, "generated_seeds"), "--write"])
            path = os.path.join(ops, "startup_founder_programme_verifications.json")
            texts = []
            for _ in range(2):
                self.assertEqual(found_records.main([source, "--date", "2026-12-28", "--operations-dir", ops, "--write"]), 0)
                with open(path) as handle:
                    texts.append(handle.read())
            self.assertEqual(texts[0], texts[1])
            self.assertEqual(len(json.loads(texts[0])), 1)


if __name__ == "__main__":
    unittest.main()
