"""A programme posted as a job is one opportunity (core.dedupe programme twins): the job row is hidden as a
duplicate of the served programme when its employer runs the programme and its title is the programme's
name plus programme nouns and edition words only. Fixture: the Hearst Journalism Fellowship (served on
hearstfellowships.com with no stated organiser) and its Greenhouse posting at Hearst, 2026-12-20."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import dedupe  # noqa: E402
from pipeline import shard_run  # noqa: E402
from tests.liveness import lake  # noqa: E402

HEARST_PROGRAMME = {"name": "Hearst Journalism Fellowship", "org": None, "host": "hearstfellowships.com",
                    "url": "https://hearstfellowships.com/",
                    "id": "programme:fellowships-hub-hearstfellowships-com-586f92"}


def job(title="2027 National Hearst Journalism Fellowship Program", company_name="Hearst", **kw):
    r = {"platform": "greenhouse", "token": "hearst", "job_id": "4466325009", "title": title,
         "company_name": company_name, "location": "New York, NY", "lifecycle": "open",
         "url": "https://job-boards.greenhouse.io/hearst/jobs/4466325009",
         "last_seen": "2026-12-19T00:00:00+00:00", "first_seen": "2026-12-01T00:00:00+00:00"}
    r.update(kw)
    return lake(r)


def peers(*records):
    return dedupe.programme_twin_index(records or [HEARST_PROGRAMME], "2026-12-20T00:00:00+00:00")["rows"]


class ProgrammeTwinRuleTest(unittest.TestCase):
    def test_the_hearst_posting_is_the_served_fellowship(self):
        j = job()
        st = dedupe.mark_duplicates([j], peers=peers())
        self.assertEqual(st["by_programme"], 1)
        self.assertEqual(st["total"], 1)
        self.assertTrue(j["is_duplicate"])
        self.assertEqual(j["duplicate_of"], "https://hearstfellowships.com/")

    def test_a_job_that_runs_the_programme_is_a_job(self):
        for title in ("Hearst Journalism Fellowship Program Manager", "Fellowship Program Coordinator",
                      "Hearst Journalism Fellowship Recruiter"):
            j = job(title)
            dedupe.mark_duplicates([j], peers=peers())
            self.assertFalse(j["is_duplicate"], title)

    def test_another_employer_is_not_the_programme(self):
        j = job(company_name="Condé Nast", platform="greenhouse", token="condenast")
        dedupe.mark_duplicates([j], peers=peers())
        self.assertFalse(j["is_duplicate"])

    def test_the_same_organiser_name_or_domain_is_the_employer(self):
        rec = {"name": "Data Science Fellowship", "org": "Acme Labs", "host": "acmefoundation.org",
               "url": "https://acmefoundation.org/fellowship"}
        named = job("Data Science Fellowship 2027", company_name="Acme Labs")
        by_domain = job("Summer Data Science Fellowship", company_name="Acme", company_domain="acmefoundation.org",
                        url="https://job-boards.greenhouse.io/acme/jobs/1")
        dedupe.mark_duplicates([named, by_domain], peers=peers(rec))
        self.assertTrue(named["is_duplicate"])
        self.assertTrue(by_domain["is_duplicate"])

    def test_a_host_named_for_the_employer_plus_other_words_is_not_its_host(self):
        rec = dict(HEARST_PROGRAMME, host="hearstcastle.org")
        j = job()
        dedupe.mark_duplicates([j], peers=peers(rec))
        self.assertFalse(j["is_duplicate"])

    def test_the_title_must_name_a_programme_noun_the_programme_names(self):
        rec = {"name": "Hearst Journalism Scholarship", "org": "Hearst", "host": "hearst.com",
               "url": "https://hearst.com/scholarship"}
        j = job()  # a fellowship, not the scholarship
        dedupe.mark_duplicates([j], peers=peers(rec))
        self.assertFalse(j["is_duplicate"])

    def test_a_bare_organisation_name_is_not_indexed(self):
        self.assertEqual(peers({"name": "Hearst", "org": "Hearst", "host": "hearst.com", "url": "https://hearst.com"}), [])

    def test_a_pending_or_closed_job_twin_is_still_hidden_only_while_served(self):
        closed = job(lifecycle="closed", lifecycle_reason="absent_from_board")
        dedupe.mark_duplicates([closed], peers=peers())
        self.assertFalse(closed["is_duplicate"])  # not a served candidate: nothing to hide

    def test_recomputed_each_run(self):
        j = job()
        dedupe.mark_duplicates([j], peers=peers())
        dedupe.mark_duplicates([j], peers=[])
        self.assertFalse(j["is_duplicate"])
        self.assertIsNone(j["duplicate_of"])


class ProgrammeTwinIndexTest(unittest.TestCase):
    def test_finalize_writes_the_served_programmes_and_the_sweep_loads_them(self):
        rows = [{"record_type": "programme", "category": "fellowship", "programme_id": "fellowships-hub-x",
                 "programme_name": "Hearst Journalism Fellowship", "official_url": "https://hearstfellowships.com/",
                 "lifecycle": "listed", "lifecycle_at": "2026-12-19T00:00:00+00:00",
                 "last_confirmed": "2026-12-19T00:00:00+00:00", "last_seen": "2026-12-19T00:00:00+00:00"},
                {"record_type": "programme", "category": "fellowship", "programme_id": "gone",
                 "programme_name": "Old Fellowship", "official_url": "https://old.example.org/",
                 "lifecycle": "closed", "lifecycle_reason": "deadline_passed"}]
        with tempfile.TemporaryDirectory() as d:
            n = shard_run.write_programme_twin_index("fellowships", [lake(r) for r in rows],
                                                     datetime.now(timezone.utc).isoformat(), d)
            recs = json.load(open(os.path.join(d, "fellowships.json")))["rows"]
            loaded = dedupe.load_peers(d, None)
        self.assertEqual(n, 1)
        self.assertEqual(recs[0]["host"], "hearstfellowships.com")
        self.assertEqual(recs[0]["kind"], "programme")
        self.assertEqual(len(loaded), 1)
        j = job()
        dedupe.mark_duplicates([j], peers=loaded)
        self.assertTrue(j["is_duplicate"])


if __name__ == "__main__":
    unittest.main()
