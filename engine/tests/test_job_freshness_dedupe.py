import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from core import dedupe, lifecycle, retire, shards  # noqa: E402
from pipeline import sweep  # noqa: E402
from tests.liveness import lake, live, pending  # noqa: E402

NOW = "2026-10-18T00:00:00+00:00"


def row(url, title="Software Engineer", loc="Austin, TX", platform="greenhouse", token="acme",
        last_seen="2026-10-17T00:00:00+00:00", **kw):
    r = {"platform": platform, "token": token, "job_id": url[-4:], "title": title, "location": loc,
         "url": url, "is_live": True, "last_seen": last_seen, "first_seen": last_seen}
    r.update(kw)
    return lake(r)


class RetireGuardTest(unittest.TestCase):
    def go(self, rows, read=(), attempted=(), registry=None):
        return retire.apply(rows, set(), set(read), set(attempted), registry, NOW)

    @staticmethod
    def finalize(rows):
        """shard_run finalize: the confirmation window (lifecycle.reconcile)."""
        from datetime import datetime
        return lifecycle.reconcile(rows, datetime.fromisoformat(NOW).date(), NOW)

    def test_absent_from_clean_board_retires_and_clears_needs_confirmation(self):
        r = row("https://a/1", needs_confirmation=True)
        st = self.go([r], read=[("greenhouse", "acme")])
        self.assertEqual(st["absent_from_board"], 1)
        self.assertFalse(live(r))
        self.assertFalse(pending(r))

    def test_failed_board_never_retires_even_when_ancient(self):
        r = row("https://a/1", last_seen="2025-01-01T00:00:00+00:00")
        st = self.go([r], attempted=[("greenhouse", "acme")], registry={("greenhouse", "acme")})
        self.assertFalse(lifecycle.is_closed(r))
        self.finalize([r])
        self.assertTrue(pending(r))  # not confirmed within 7 days: recheck_due, never closed
        self.assertEqual(lifecycle.state(r), lifecycle.RECHECK_DUE)
        self.assertEqual(st["blocked_failed_board"], 1)

    def test_orphan_board_retires_only_after_21_days(self):
        old = row("https://a/1", token="gone", last_seen="2026-09-01T00:00:00+00:00")
        fresh = row("https://a/2", token="gone", last_seen="2026-10-10T00:00:00+00:00")
        undated = row("https://a/3", token="gone", last_seen="")
        reg = {("greenhouse", "acme")}
        self.go([old, fresh, undated], registry=reg)
        self.assertFalse(live(old))
        self.assertEqual(old.get("lifecycle_reason"), "board_gone_unconfirmed_21d")
        self.assertTrue(live(fresh))
        self.assertTrue(live(undated))

    def test_unknown_registry_never_orphans_and_self_managed_kept(self):
        r = row("https://a/1", token="gone", last_seen="2025-01-01T00:00:00+00:00")
        self.go([r], registry=None)
        self.assertFalse(lifecycle.is_closed(r))
        self.finalize([r])
        self.assertTrue(pending(r))  # not orphaned, but unconfirmed: recheck_due
        z = row("https://a/2", platform="zshah101-list", token="us-tech-internships",
                last_seen="2025-01-01T00:00:00+00:00")
        self.go([z], registry={("greenhouse", "acme")})
        self.assertTrue(live(z))

    def test_confirmed_rows_untouched(self):
        r = row("https://a/1")
        retire.apply([r], {id(r)}, {("greenhouse", "acme")}, set(), None, NOW)
        self.assertTrue(live(r))


class DedupeTest(unittest.TestCase):
    def test_same_canonical_url_and_same_company_title_location(self):
        a = row("https://jobs.lever.co/acme/123?lever-source=x", last_seen="2026-10-01")
        b = row("https://jobs.lever.co/acme/123/apply", last_seen="2026-10-05")
        c = row("https://x/job/9", title="Software Engineer", loc="Austin, TX", last_seen="2026-10-17")
        d = row("https://x/job/10", title="Software Engineer", loc="Denver, CO", last_seen="2026-10-17")
        rows = [a, b, c, d]
        st = dedupe.mark_duplicates(rows)
        self.assertEqual(st["by_url"], 1)
        self.assertTrue(a["is_duplicate"])          # older twin of the same URL
        self.assertFalse(c["is_duplicate"])         # freshest of the Austin group
        self.assertTrue(b["is_duplicate"])          # b ~ c by company/title/location, c fresher
        self.assertEqual(b["duplicate_of"], c["url"])
        self.assertFalse(d["is_duplicate"])         # different location is not a duplicate

    def test_ids_untouched_and_idempotent_and_unmarks(self):
        a = row("https://x/1"); b = row("https://x/2", last_seen="2026-10-18")
        dedupe.mark_duplicates([a, b])
        self.assertTrue(a["is_duplicate"])
        self.assertEqual(a["url"], "https://x/1")
        dedupe.mark_duplicates([a])  # twin gone: no longer a duplicate
        self.assertFalse(a["is_duplicate"])
        self.assertIsNone(a["duplicate_of"])

    def test_dead_and_non_job_rows_ignored(self):
        dead = row("https://x/1", is_live=False)
        live = row("https://x/2")
        prog = {"record_type": "programme", "title": "Software Engineer"}
        dedupe.mark_duplicates([dead, live, prog])
        self.assertFalse(live["is_duplicate"])
        self.assertNotIn("is_duplicate", prog)

    def test_company_domain_groups_across_tokens(self):
        a = row("https://x/1", token="acme-a", company_domain="acme.com", last_seen="2026-10-01")
        b = row("https://x/2", token="acme-b", company_domain="acme.com", last_seen="2026-10-09")
        dedupe.mark_duplicates([a, b])
        self.assertTrue(a["is_duplicate"])
        self.assertFalse(b["is_duplicate"])


class CrossBoardDedupeTest(unittest.TestCase):
    """One employer on two career sites of one Workday tenant serves a posting once."""
    WD = "https://salesforce.wd12.myworkdayjobs.com/{}/job/California---Palo-Alto/{}"

    def wd(self, site, slug, job_id, title="Summer 2027 Intern - AI Research", loc="California - Palo Alto",
           last_seen="2026-10-17"):
        return row(self.WD.format(site, slug), title=title, loc=loc, platform="workday",
                   token="salesforce.wd12.myworkdayjobs.com|salesforce|" + site, job_id=job_id,
                   company="salesforce" + site.lower(), last_seen=last_seen)

    def test_same_requisition_on_two_sites_is_one_row(self):
        a = self.wd("External_Career_Site", "Summer-2027-Intern---AI-Research_JR365111-1", "JR365111",
                    loc="2 Locations", last_seen="2026-10-16")
        b = self.wd("Futureforce_Internships", "Summer-2027-Intern---AI-Research_JR365111", "JR365111",
                    title="Summer 2027 Intern, AI Research")
        st = dedupe.mark_duplicates([a, b])
        self.assertEqual(st["by_requisition"], 1)
        self.assertTrue(a["is_duplicate"])
        self.assertEqual(a["duplicate_of"], b["url"])
        self.assertFalse(b["is_duplicate"])

    def test_same_title_and_location_on_two_sites_is_one_row(self):
        a = self.wd("External_Career_Site", "AI-Research_JR1-1", "Spotlight Job", last_seen="2026-10-16")
        b = self.wd("Futureforce_Internships", "AI-Research_JR1", "JR1")
        dedupe.mark_duplicates([a, b])
        self.assertTrue(a["is_duplicate"])

    def test_different_requisitions_in_different_cities_stay_two_rows(self):
        a = self.wd("External_Career_Site", "Firmware-Engineer_JR102987", "JR102987", title="Firmware Engineer",
                    loc="2 Locations")
        b = row("https://salesforce.wd12.myworkdayjobs.com/Futureforce_Internships/job/Texas-Austin/Firmware-Engineer_JR103101",
                title="Firmware Engineer", loc="2 Locations", platform="workday",
                token="salesforce.wd12.myworkdayjobs.com|salesforce|Futureforce_Internships", job_id="JR103101")
        dedupe.mark_duplicates([a, b])
        self.assertFalse(a["is_duplicate"])
        self.assertFalse(b["is_duplicate"])

    def test_a_label_job_id_is_not_a_requisition(self):
        a = self.wd("External_Career_Site", "Data-Analyst_JR5", "Spotlight Job", title="Data Analyst")
        b = self.wd("External_Career_Site", "Firmware-Engineer_JR6", "Spotlight Job", title="Firmware Engineer")
        st = dedupe.mark_duplicates([a, b])
        self.assertEqual(st["total"], 0)

    def test_two_tenants_are_two_employers(self):
        a = self.wd("External", "AI-Research_JR7", "JR7")
        b = row("https://other.wd1.myworkdayjobs.com/External/job/California---Palo-Alto/AI-Research_JR7",
                title=a["title"], loc=a["location"], platform="workday",
                token="other.wd1.myworkdayjobs.com|other|External", job_id="JR7")
        dedupe.mark_duplicates([a, b])
        self.assertFalse(a["is_duplicate"] or b["is_duplicate"])

    def test_company_board_beats_a_fresher_aggregator_listing(self):
        board = row("https://jobs.lever.co/acme/1", platform="lever", token="acme", company="acme",
                    last_seen="2026-10-01")
        listing = row("https://unstop.com/internships/acme-1", platform="unstop", token="", company="acme",
                      last_seen="2026-10-17")
        dedupe.mark_duplicates([board, listing])
        self.assertTrue(listing["is_duplicate"])
        self.assertFalse(board["is_duplicate"])


class ShardRoutingTest(unittest.TestCase):
    def test_job_rows_route_by_platform(self):
        self.assertEqual(shards.shard_of({"platform": "workable"}), "jobs-workable")
        self.assertEqual(shards.shard_of({"platform": "unstop", "is_internship": True}), "jobs-internships")
        self.assertEqual(shards.shard_of({"platform": "zshah101-list"}), "jobs-internships")
        self.assertEqual(shards.shard_of({"platform": "successfactors"}), "jobs-other")
        self.assertEqual(shards.shard_of({"record_type": "hackathon"}), "hackathons")

    def test_roundtrip_with_job_shards(self):
        rows = [{"platform": p, "url": "u" + p} for p in
                ("workable", "greenhouse", "lever", "ashby", "workday", "keka", "unstop", "eightfold")]
        parts = shards.split_rows(rows)
        back = shards.combine(parts.pop("main"), parts)
        self.assertEqual(sorted(r["url"] for r in back), sorted(r["url"] for r in rows))


class SweepIntegrationTest(unittest.TestCase):
    """Sweep a mocked board end to end: meta, gating, retire guard, dedupe."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.paths = {"OUT_JOBS": os.path.join(d, "opps.json"), "OUT_HIDDEN": os.path.join(d, "hidden.json"),
                      "OUT_RUNS": os.path.join(d, "runs.jsonl"), "DATA": d,
                      "REGISTRY": os.path.join(d, "registry.json")}
        self.patches = [mock.patch.object(sweep, k, v) for k, v in self.paths.items()]
        for p in self.patches:
            p.start()
        json.dump([{"platform": "workable", "token": "good", "company": "Good Co"},
                   {"platform": "workable", "token": "bad", "company": "Bad Co"}],
                  open(self.paths["REGISTRY"], "w"))
        self.tier = mock.patch.object(sweep.tiering, "save_tier_state").start()

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    @staticmethod
    def board(token, postings, error=None):
        r = boards.BoardResult("workable", token, error=error)
        r.postings = postings
        return r

    @staticmethod
    def posting(token, jid, title, desc, **meta):
        return boards.Posting("workable", token, jid, title, "Austin, TX, United States",
                              "https://apply.workable.com/j/" + jid, "2026-10-10",
                              description=desc, meta=meta)

    def run_sweep(self, results):
        with mock.patch.object(sweep, "list_board", side_effect=lambda p, t: results[t]):
            return sweep.sweep(sweep.load_registry(), workers=1)

    def test_meta_flows_thin_posting_gated_and_duplicates_marked(self):
        long_desc = "We build things and pay $100,000 - $120,000 per year. " * 5
        results = {
            "good": self.board("good", [
                self.posting("good", "A1", "Software Engineer Intern", long_desc, employment_type="internship",
                             posted_at="2026-10-10", company_domain="good.co", company_display_name="Good Co"),
                self.posting("good", "A2", "Software Engineer Intern", long_desc, employment_type="internship",
                             posted_at="2026-10-11"),
                self.posting("good", "A3", "Backend Developer Intern", "short"),  # thin: gated
            ]),
            "bad": self.board("bad", []),
        }
        self.run_sweep(results)
        rows = json.load(open(self.paths["OUT_JOBS"]))
        hidden = json.load(open(self.paths["OUT_HIDDEN"]))
        by_id = {r["job_id"]: r for r in rows}
        self.assertEqual(set(by_id), {"A1", "A2"})
        self.assertTrue(any(h["hidden_reason"] == "thin_posting" and h["job_id"] == "A3" for h in hidden))
        r = by_id["A1"]
        self.assertEqual(r["employment_type"], "internship")
        self.assertEqual(r["company_domain"], "good.co")
        self.assertEqual(r["region"], "us")
        self.assertTrue(r["is_internship"])
        self.assertEqual(sum(1 for x in rows if x.get("is_duplicate")), 1)
        cov = sweep.coverage(rows)
        self.assertEqual(cov["live"], 2)
        self.assertEqual(cov["duplicates"], 1)

    def test_failed_board_keeps_rows_and_clean_board_retires_absent(self):
        desc = "x" * 200
        first = {"good": self.board("good", [self.posting("good", "A1", "Software Intern", desc)]),
                 "bad": self.board("bad", [self.posting("bad", "B1", "Data Intern", desc)])}
        self.run_sweep(first)
        second = {"good": self.board("good", [self.posting("good", "A9", "ML Intern", desc)]),
                  "bad": self.board("bad", [], error="http_503")}
        self.run_sweep(second)
        alive = {r["job_id"]: live(r) for r in json.load(open(self.paths["OUT_JOBS"]))}
        self.assertFalse(alive["A1"])   # absent from a clean read: retired
        self.assertTrue(alive["A9"])
        self.assertTrue(alive["B1"])    # board fetch failed: never retired

    def _tier_state(self, token, hours_ago):
        from datetime import datetime, timedelta, timezone
        ts = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
        return {"workable|" + token: sweep.tiering.BoardHistory(
            platform="workable", token=token, total_qualifying_ever=1,
            qualifying_last_30d=0, sweeps_run=3, last_swept_at=ts)}  # warm: 72h

    def _live(self):
        return {r["job_id"]: live(r) for r in json.load(open(self.paths["OUT_JOBS"]))}

    def _two_sweeps(self, state, env=None):
        desc = "x" * 200
        self.run_sweep({"good": self.board("good", [self.posting("good", "A1", "Software Intern", desc)]),
                        "bad": self.board("bad", [self.posting("bad", "B1", "Data Intern", desc)])})
        second = {"good": self.board("good", []), "bad": self.board("bad", [])}
        with mock.patch.object(sweep.tiering, "load_tier_state", return_value=state), \
                mock.patch.dict(os.environ, env or {}):
            self.run_sweep(second)

    def test_not_due_board_skipped_and_rows_not_retired(self):
        # good swept 1h ago (not due); bad has no record (due).
        self._two_sweeps(self._tier_state("good", 1))
        live = self._live()
        self.assertTrue(live["A1"])    # skipped: neither attempted nor read
        self.assertFalse(live["B1"])   # swept clean and absent: retired

    def test_board_without_tier_state_is_swept(self):
        self._two_sweeps({})
        live = self._live()
        self.assertFalse(live["A1"])
        self.assertFalse(live["B1"])

    def test_sweep_all_env_disables_skipping(self):
        self._two_sweeps(self._tier_state("good", 1), {"XLAKE_SWEEP_ALL": "1"})
        self.assertFalse(self._live()["A1"])


if __name__ == "__main__":
    unittest.main()
