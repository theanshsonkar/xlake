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
        # Both serving in their own shard: same liveness, incumbency and last_seen, so the
        # URL decides, the same way in both shards.
        a = wd_row("JR1", company_domain="micron.com", lifecycle="open",
                   last_seen="2026-12-18T00:00:00+00:00", is_duplicate=False)
        b = ef_row("JR1", is_duplicate=False)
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


class RealMicronRowsTest(unittest.TestCase):
    """Real lake rows (tests/fixtures/twins/micron_rows.json): a stale Micron Workday
    posting and the Micron Eightfold row of the same requisition."""

    def setUp(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "twins", "micron_rows.json")
        with open(path, encoding="utf-8") as fh:
            fx = json.load(fh)
        self.wd, self.ef = lake(fx["workday"]), lake(fx["eightfold"])

    def test_a_row_read_before_the_requisition_field_gives_no_peer(self):
        # The CI dry run of 2026-12-18 matched 0 twins: both Micron Eightfold boards answer
        # runners with HTTP 403 since 2026-12-13, so no Micron row carries a requisition.
        self.assertNotIn("requisition", self.ef)
        self.assertEqual(dedupe.twin_index([self.ef])["rows"], [])

    def test_once_read_with_its_requisition_the_live_row_hides_the_stale_twin(self):
        ef = dict(self.ef, requisition=self.wd["job_id"], is_duplicate=False)  # adapter: atsJobId
        peers = dedupe.twin_index([ef], "2026-12-18T00:00:00+00:00")["rows"]
        self.assertEqual(peers[0]["key"], ["d:micron.com", self.wd["job_id"].lower()])
        wd = dict(self.wd, company_domain="micron.com")  # stamped from the registry by the sweep
        st = dedupe.mark_duplicates([wd], peers=peers)
        self.assertEqual(st["by_peer"], 1)
        self.assertEqual(wd["duplicate_of"], ef["url"])


class StableWinnerTest(unittest.TestCase):
    def test_the_serving_row_keeps_serving_against_an_equal_twin(self):
        a = wd_row("JR1", url="https://micron.wd1.myworkdayjobs.com/External/job/Boise/X_JR1", is_duplicate=False)
        b = wd_row("JR1", url="https://micron.wd1.myworkdayjobs.com/Campus/job/Boise/X_JR1", is_duplicate=True)
        dedupe.mark_duplicates([b, a])
        self.assertFalse(a["is_duplicate"])  # the URL alone would pick b
        self.assertTrue(b["is_duplicate"])

    def test_a_live_twin_still_beats_the_serving_stale_row(self):
        a = wd_row("JR1", url="https://micron.wd1.myworkdayjobs.com/External/job/Boise/X_JR1", is_duplicate=False)
        b = wd_row("JR1", url="https://micron.wd1.myworkdayjobs.com/Campus/job/Boise/X_JR1", is_duplicate=True,
                   lifecycle="open", last_seen="2026-12-18T00:00:00+00:00")
        dedupe.mark_duplicates([a, b])
        self.assertTrue(a["is_duplicate"])
        self.assertFalse(b["is_duplicate"])

    def test_an_old_index_rank_counts_as_a_serving_row(self):
        old = {"key": ["d:micron.com", "jr1"], "url": "https://micron.eightfold.ai/careers/job/1",
               "rank": [True, False, "2026-11-28T00:00:00+00:00", "", "", "https://micron.eightfold.ai/careers/job/1"]}
        wd = wd_row("JR1", company_domain="micron.com", is_duplicate=False)
        dedupe.mark_duplicates([wd], peers=[old])
        self.assertFalse(wd["is_duplicate"])  # equal liveness, both serving: last_seen then URL


class GlobalPostingIdTest(unittest.TestCase):
    """The same ATS posting under two URL forms (internships job:b895e5edad2fa84c23e4 and
    job:08e286ea24c0126445ea: Bask Health on its Workable board and on an internship list) is one posting;
    two requisitions in two cities (CACI 333046 Springfield / 334812 Sterling, Convegenius keka 168231 /
    154131) stay two rows."""

    def row(self, url, platform="workable", token="bask-health-1", **kw):
        r = {"platform": platform, "token": token, "job_id": url.rstrip("/").rsplit("/", 1)[-1],
             "title": "Machine Learning Engineering Intern", "location": "United States", "lifecycle": "open",
             "url": url, "last_seen": "2026-12-17T00:00:00+00:00", "first_seen": "2026-11-13T00:00:00+00:00"}
        r.update(kw)
        return lake(r)

    def test_posting_key(self):
        self.assertEqual(dedupe.posting_key({"url": "https://apply.workable.com/j/71AEBBCADE"}),
                         ("p:workable", "71aebbcade"))
        self.assertEqual(dedupe.posting_key({"url": "https://apply.workable.com/bask-health-1/j/71AEBBCADE/"}),
                         ("p:workable", "71aebbcade"))
        self.assertEqual(dedupe.posting_key({"url": "https://boards.greenhouse.io/acme/jobs/4012345?gh_src=x"}),
                         ("p:greenhouse", "4012345"))
        for url in ("https://caci.wd1.myworkdayjobs.com/external/job/Sterling-VA-US/Cyber_334812",
                    "https://convegenius.keka.com/careers/jobdetails/168231", "https://apply.workable.com/acme/", ""):
            self.assertIsNone(dedupe.posting_key({"url": url}), url)

    def test_same_posting_two_url_forms_one_row(self):
        board = self.row("https://apply.workable.com/bask-health-1/j/71AEBBCADE/",
                         location="United States; Spain; Brazil; Argentina; Egypt (Remote)")
        listed = self.row("https://apply.workable.com/j/71AEBBCADE", platform="zshah101-list", token="list",
                          last_seen="2026-12-19T00:00:00+00:00")
        st = dedupe.mark_duplicates([board, listed])
        self.assertEqual(st["by_requisition"], 1)
        self.assertEqual([board["is_duplicate"], listed["is_duplicate"]], [False, True])  # the employer's own board serves

    def test_across_shards_by_twin_index(self):
        board = self.row("https://apply.workable.com/bask-health-1/j/71AEBBCADE/")
        listed = self.row("https://apply.workable.com/j/71AEBBCADE", platform="zshah101-list", token="list",
                          last_seen="2026-12-19T00:00:00+00:00")
        idx = dedupe.twin_index([board], "2026-12-19T00:00:00+00:00")
        self.assertEqual([r["key"] for r in idx["rows"]], [["p:workable", "71aebbcade"]])
        st = dedupe.mark_duplicates([listed], peers=idx["rows"])
        self.assertTrue(listed["is_duplicate"])
        self.assertEqual(st["by_peer"], 1)

    def test_the_employers_board_beats_a_lists_fresher_serving_copy(self):
        url = "https://apply.workable.com/bask-health-1/j/71AEBBCADE/"
        board = self.row(url, is_duplicate=False)
        listed = self.row(url, platform="zshah101-list", token="us-tech-internships", is_duplicate=False,
                          last_seen="2026-12-18T00:00:00+00:00")
        peer = dedupe.twin_index([listed])["rows"][0]
        older = dict(peer, rank=peer["rank"][:2] + peer["rank"][3:])  # an index written before this rule
        for p in (peer, older):
            dedupe.mark_duplicates([board], peers=[p])
            self.assertFalse(board["is_duplicate"])
        dedupe.mark_duplicates([listed], peers=dedupe.twin_index([board])["rows"])
        self.assertTrue(listed["is_duplicate"])

    def test_two_requisitions_in_two_cities_stay_two_rows(self):
        a = self.row("https://caci.wd1.myworkdayjobs.com/external/job/Springfield-VA-US/Cyber-Security-Intern---Summer-2027_333046",
                     platform="workday", token="caci.wd1.myworkdayjobs.com|caci|external", job_id="333046",
                     title="Cyber Security Intern - Summer 2027", location="Springfield, VA, US")
        b = self.row("https://caci.wd1.myworkdayjobs.com/external/job/Sterling-VA-US/Cyber-Security-Intern---Summer-2027_334812",
                     platform="workday", token="caci.wd1.myworkdayjobs.com|caci|external", job_id="334812",
                     title="Cyber Security Intern - Summer 2027", location="Sterling, VA, US")
        dedupe.mark_duplicates([a, b])
        self.assertFalse(a["is_duplicate"] or b["is_duplicate"])
