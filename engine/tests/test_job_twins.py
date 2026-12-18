"""Twins across platforms and shards (core.dedupe): the same employer requisition on a
blocked Workday board and on the employer's own career site (Eightfold, Phenom) is one
posting; the live row wins, the stale twin is hidden; shards share a twin index."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from core import dedupe  # noqa: E402
from pipeline import shard_run, sweep  # noqa: E402
from tests.liveness import lake  # noqa: E402

WD_TOKEN = "micron.wd1.myworkdayjobs.com|micron|External"


def wd_row(req, last_seen="2026-11-28T00:00:00+00:00", lifecycle="recheck_due", **kw):
    r = {"platform": "workday", "token": WD_TOKEN, "job_id": req, "title": "Process Engineer",
         "location": "Boise, ID", "lifecycle": lifecycle, "lifecycle_reason": "unconfirmed_7d",
         "url": "https://micron.wd1.myworkdayjobs.com/External/job/Boise-ID/Process-Engineer_" + req,
         "last_seen": last_seen, "first_seen": "2026-10-01T00:00:00+00:00"}
    r.update(kw)
    return lake(r)


def ef_row(req, jid="43655920", **kw):
    r = {"platform": "eightfold", "token": "micron|micron.com", "job_id": jid, "title": "Process Engineer",
         "location": "Boise, Idaho, United States of America", "lifecycle": "open",
         "url": "https://micron.eightfold.ai/careers/job/" + jid, "requisition": req,
         "company_domain": "micron.com", "last_seen": "2026-12-18T00:00:00+00:00",
         "first_seen": "2026-12-01T00:00:00+00:00"}
    r.update(kw)
    return lake(r)


class CrossPlatformTwinTest(unittest.TestCase):
    def test_the_live_career_site_row_hides_its_stale_workday_twin(self):
        wd, ef = wd_row("JR1", company_domain="micron.com"), ef_row("JR1")
        st = dedupe.mark_duplicates([wd, ef])
        self.assertEqual(st["by_requisition"], 1)
        self.assertTrue(wd["is_duplicate"])
        self.assertEqual(wd["duplicate_of"], ef["url"])
        self.assertFalse(ef["is_duplicate"])

    def test_without_the_employer_domain_the_workday_row_is_its_own_employer(self):
        wd, ef = wd_row("JR1"), ef_row("JR1")
        dedupe.mark_duplicates([wd, ef])
        self.assertFalse(wd["is_duplicate"] or ef["is_duplicate"])

    def test_different_requisitions_stay_two_rows(self):
        wd, ef = wd_row("JR1", company_domain="micron.com"), ef_row("JR2")
        dedupe.mark_duplicates([wd, ef])
        self.assertFalse(wd["is_duplicate"] or ef["is_duplicate"])


class PeerIndexTest(unittest.TestCase):
    def index_of(self, rows, made="2026-12-18T00:00:00+00:00"):
        return dedupe.twin_index(rows, made)

    def test_index_holds_served_rows_with_an_employer_domain_requisition(self):
        idx = self.index_of([ef_row("JR1"), ef_row("JR2", jid="2", lifecycle="closed"),
                             wd_row("JR3"), ef_row("", jid="3")])
        self.assertEqual([r["key"] for r in idx["rows"]], [["d:micron.com", "jr1"]])
        self.assertEqual(idx["generated_at"], "2026-12-18T00:00:00+00:00")

    def test_a_peer_hides_the_local_stale_twin_and_is_never_marked(self):
        peers = self.index_of([ef_row("JR1")])["rows"]
        wd = wd_row("JR1", company_domain="micron.com")
        other = wd_row("JR9", company_domain="micron.com")
        st = dedupe.mark_duplicates([wd, other], peers=peers)
        self.assertTrue(wd["is_duplicate"])
        self.assertEqual(wd["duplicate_of"], "https://micron.eightfold.ai/careers/job/43655920")
        self.assertFalse(other["is_duplicate"])
        self.assertEqual(st["by_peer"], 1)

    def test_a_local_live_row_beats_a_stale_peer(self):
        peers = self.index_of([wd_row("JR1", company_domain="micron.com")])["rows"]
        ef = ef_row("JR1")
        dedupe.mark_duplicates([ef], peers=peers)
        self.assertFalse(ef["is_duplicate"])

    def test_both_shards_agree_on_the_winner(self):
        a = wd_row("JR1", company_domain="micron.com", lifecycle="open", last_seen="2026-12-18T00:00:00+00:00")
        b = ef_row("JR1")  # same liveness and last_seen: the URL decides, the same way twice
        dedupe.mark_duplicates([a], peers=self.index_of([b])["rows"])
        dedupe.mark_duplicates([b], peers=self.index_of([wd_row("JR1", company_domain="micron.com",
                                                                lifecycle="open",
                                                                last_seen="2026-12-18T00:00:00+00:00")])["rows"])
        self.assertNotEqual(a["is_duplicate"], b["is_duplicate"])

    def test_load_peers_skips_own_shard_stale_and_unreadable_indexes(self):
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            fresh = self.index_of([ef_row("JR1")], now.isoformat())
            old = self.index_of([ef_row("JR2")], (now - timedelta(days=4)).isoformat())
            json.dump(fresh, open(os.path.join(d, "jobs-other.json"), "w"))
            json.dump(fresh, open(os.path.join(d, "jobs-workday.json"), "w"))
            json.dump(old, open(os.path.join(d, "jobs-greenhouse.json"), "w"))
            open(os.path.join(d, "jobs-lever.json"), "w").write("{not json")
            peers = dedupe.load_peers(d, "jobs-workday", now)
            self.assertEqual([p["key"][1] for p in peers], ["jr1"])
            self.assertEqual(dedupe.load_peers(os.path.join(d, "missing"), "x", now), [])

    def test_finalize_writes_the_shard_twin_index(self):
        with tempfile.TemporaryDirectory() as d:
            n = shard_run.write_twin_index("jobs-other", [ef_row("JR1")], "2026-12-18T00:00:00+00:00", d)
            self.assertEqual(n, 1)
            self.assertEqual(json.load(open(os.path.join(d, "jobs-other.json")))["rows"][0]["platform"],
                             "eightfold")


class EightfoldRequisitionTest(unittest.TestCase):
    def test_ats_job_id_is_the_requisition(self):
        payload = {"data": {"count": 1, "positions": [{
            "id": 43655920, "displayJobId": "JR103802", "atsJobId": "JR103802", "name": "Engineer",
            "locations": ["Boise, Idaho, United States of America"], "postedTs": 1796256000}]}}
        with mock.patch.object(boards, "_request", return_value=(200, payload, None)):
            r = boards.list_board("eightfold", "micron|micron.com")
        self.assertEqual(r.postings[0].meta["requisition"], "JR103802")
        self.assertEqual(r.postings[0].meta["company_domain"], "micron.com")


class SweepTwinTest(unittest.TestCase):
    """The workday shard's sweep: a blocked board's stale rows take the registry's
    employer domain and lose to the live peer row on the employer's own site."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.paths = {"OUT_JOBS": os.path.join(d, "opps.json"), "OUT_HIDDEN": os.path.join(d, "hidden.json"),
                      "OUT_RUNS": os.path.join(d, "runs.jsonl"), "DATA": d,
                      "REGISTRY": os.path.join(d, "registry.json"), "TWINS_DIR": os.path.join(d, "twins")}
        for k, v in self.paths.items():
            mock.patch.object(sweep, k, v).start()
        mock.patch.object(sweep.tiering, "save_tier_state").start()
        json.dump([{"platform": "workday", "token": WD_TOKEN, "company": "Micron",
                    "company_domain": "micron.com"}], open(self.paths["REGISTRY"], "w"))
        json.dump([wd_row("JR1"), wd_row("JR2")], open(self.paths["OUT_JOBS"], "w"))
        os.makedirs(self.paths["TWINS_DIR"])
        made = datetime.now(timezone.utc).isoformat(timespec="seconds")
        json.dump(dedupe.twin_index([ef_row("JR1")], made),
                  open(os.path.join(self.paths["TWINS_DIR"], "jobs-other.json"), "w"))

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def test_stale_workday_twin_hidden_behind_the_live_career_site_row(self):
        blocked = boards.BoardResult("workday", WD_TOKEN, error="paced_deferred_exhausted_challenge")
        with mock.patch.object(sweep, "list_board", return_value=blocked):
            sweep.sweep(sweep.load_registry(), workers=1, shard="jobs-workday")
        rows = {r["job_id"]: r for r in json.load(open(self.paths["OUT_JOBS"]))}
        self.assertEqual(rows["JR1"]["company_domain"], "micron.com")
        self.assertTrue(rows["JR1"]["is_duplicate"])
        self.assertFalse(rows["JR2"]["is_duplicate"])


if __name__ == "__main__":
    unittest.main()
