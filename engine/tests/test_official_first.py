"""Official-first: no aggregator link is ever served as the url / apply link (offline)."""
import os
import sys
import unittest
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators as A, jobmeta, linkcheck  # noqa: E402
from pipeline import export_d1 as ex, publish_supabase as ps, rowshape, sync_d1  # noqa: E402

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)


def internship(**kw):
    r = {"platform": "unstop", "is_internship": True, "is_live": True, "title": "Marketing Internship",
         "company_name": "Cogniza", "url": "https://unstop.com/internships/marketing-internship-cogniza-1729814",
         "last_checked_at": "2026-12-06T00:00:00+00:00"}
    r.update(kw)
    return r


def hackathon(**kw):
    r = {"record_type": "hackathon", "category": "hackathons", "hackathon_id": "https://big.devpost.com/",
         "title": "Big Hack", "organizer": "Big Org", "official_url": "https://big.devpost.com/",
         "application_url": "https://big.devpost.com/", "is_live": True, "status": "open",
         "last_checked_at": "2026-12-06T00:00:00+00:00"}
    r.update(kw)
    return r


class HostRuleTests(unittest.TestCase):
    def test_aggregators_and_subdomains(self):
        for u in ("https://unstop.com/internships/x", "https://www.unstop.com/x", "https://big.devpost.com/",
                  "https://x.devfolio.co/", "https://dorahacks.io/hackathon/1", "https://internshala.com/i/1",
                  "https://in.indeed.com/viewjob?jk=1", "https://WWW.LinkedIn.com/jobs/1", "unstop.com/x"):
            self.assertTrue(A.is_aggregator_url(u), u)

    def test_ats_and_official_hosts_are_not_aggregators(self):
        for u in ("https://boards.greenhouse.io/acme/jobs/1", "https://job-boards.greenhouse.io/acme/jobs/1",
                  "https://jobs.lever.co/acme/1", "https://jobs.ashbyhq.com/acme/1",
                  "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1", "https://acme.keka.com/careers/1",
                  "https://apply.workable.com/acme/j/1", "https://jobs.smartrecruiters.com/Acme/1",
                  "https://careers.acme.com/jobs/1", "https://fellowship.mlh.io/", "https://notunstop.com/x",
                  "https://unstop.com.evil.example/x", ""):
            self.assertFalse(A.is_aggregator_url(u), u)

    def test_one_list_behind_every_old_name(self):
        self.assertIs(linkcheck.AGGREGATOR_HOSTS, A.AGGREGATOR_HOSTS)
        self.assertIs(jobmeta._AGGREGATOR_LOGO_HOSTS, A.AGGREGATOR_HOSTS)
        self.assertIs(jobmeta.AGGREGATOR_NAMES, A.AGGREGATOR_NAMES)
        self.assertIs(ps.ORGANISER_RUN_HOSTS, A.ORGANISER_RUN_HOSTS)
        self.assertTrue(linkcheck._is_aggregator("unstop.com"))  # was missing from the logo list before

    def test_names(self):
        self.assertTrue(A.is_aggregator_name("Unstop"))
        self.assertTrue(A.is_aggregator_name("Major League Hacking"))
        self.assertFalse(A.is_aggregator_name("Cogniza"))
        self.assertEqual(jobmeta.real_company("Devfolio"), "")


class OfficialFirstTests(unittest.TestCase):
    def test_official_links_kept(self):
        self.assertEqual(A.official_first("https://acme.org/p", "https://acme.org/apply"),
                         ("https://acme.org/p", "https://acme.org/apply"))

    def test_aggregator_apply_falls_back_to_official_url(self):
        self.assertEqual(A.official_first("https://big.org/", "https://big.devpost.com/"),
                         ("https://big.org/", "https://big.org/"))

    def test_aggregator_url_replaced_by_official_link(self):
        self.assertEqual(A.official_first("https://unstop.com/x", None, ["https://unstop.com/x",
                                                                          "https://jobs.lever.co/acme/1"]),
                         ("https://jobs.lever.co/acme/1", "https://jobs.lever.co/acme/1"))

    def test_aggregator_only_has_no_link(self):
        self.assertEqual(A.official_first("https://unstop.com/x", "https://unstop.com/x"), (None, None))
        self.assertTrue(A.aggregator_only(internship()))
        self.assertFalse(A.aggregator_only(internship(official_url="https://cogniza.in/careers")))
        self.assertFalse(A.aggregator_only({"record_type": "hackathon"}))  # no links: not this rule


class RowshapeTests(unittest.TestCase):
    def test_internship_with_official_link_serves_it(self):
        s = rowshape.to_standard(internship(official_url="https://cogniza.in/careers/marketing"))
        self.assertEqual((s["url"], s["apply_url"]), ("https://cogniza.in/careers/marketing",) * 2)
        self.assertEqual(s["id"], ps.stable_id(internship()))  # id unchanged

    def test_aggregator_only_internship_has_no_url(self):
        s = rowshape.to_standard(internship())
        self.assertIsNone(s["url"])
        self.assertIsNone(s["apply_url"])

    def test_hackathon_listing_apply_replaced_by_organiser_site(self):
        s = rowshape.to_standard(hackathon(official_url="https://bighack.org/"))
        self.assertEqual((s["url"], s["apply_url"]), ("https://bighack.org/", "https://bighack.org/"))
        s = rowshape.to_standard(hackathon(official_site="https://bighack.org/"))  # site not yet promoted
        self.assertEqual((s["url"], s["apply_url"]), ("https://bighack.org/", "https://bighack.org/"))

    def test_logo_and_org_guards(self):
        s = rowshape.to_standard(internship(company_name="Unstop", logo_url="https://unstop.com/logo.png",
                                            official_url="https://cogniza.in/careers"))
        self.assertIsNone(s["org"])
        self.assertIsNone(s["logo"])
        self.assertIsNone(rowshape.clean_logo("https://cdn.devpost.com/x.png"))


class ProjectionTests(unittest.TestCase):
    def test_route_withholds_aggregator_only_and_reports(self):
        rows = [internship(), internship(url="https://jobs.lever.co/acme/1", title="Data Intern"),
                internship(url="https://unstop.com/internships/y", official_url="https://acme.org/careers/y",
                           title="Design Intern"),
                hackathon(), hackathon(hackathon_id="https://s.org/", official_url="https://s.org/",
                                       application_url="https://s.devpost.com/", title="S Hack")]
        report = {}
        routed = ex.route(rows, report=report)
        urls = sorted(r["url"] for r in routed["internships"])
        self.assertEqual(urls, ["https://acme.org/careers/y", "https://jobs.lever.co/acme/1"])
        self.assertEqual([(r["url"], r["apply_url"]) for r in routed["hackathons"]],
                         [("https://s.org/", "https://s.org/")])
        for recs in routed.values():
            for r in recs:
                self.assertFalse(A.is_aggregator_url(r["url"]) or A.is_aggregator_url(r["apply_url"]), r)
        self.assertEqual(report["internships"], Counter(served=2, served_official_over_aggregator=1,
                                                        aggregator_only=1))
        self.assertEqual(report["hackathons"], Counter(served=1, served_official_over_aggregator=1,
                                                       aggregator_only=1))
        self.assertTrue(any("withheld: aggregator_only=1" in line for line in ex.format_report(report)))

    def test_supabase_never_publishes_aggregator_links(self):
        kept = ps.build_serving([internship(), hackathon(official_url="https://bighack.org/")])
        self.assertEqual(len(kept), 1)
        m = kept[0]
        self.assertEqual(m["url"], "https://bighack.org/")
        self.assertNotIn("application_url", m["extra"])  # the devpost listing stays discovery only
        self.assertEqual(m["extra"]["official_url"], "https://bighack.org/")


class FakeClient:
    """In-memory D1: existing rows per database; records every write."""

    def __init__(self, existing):
        self.existing, self.sql = existing, []

    def query(self, db, sql, params=None):
        if sql.startswith("SELECT"):
            if "src = ?" in sql:
                rows = [r for r in self.existing.get(db, []) if r["id"] > params[1]]
            else:
                rows = [{"id": r["id"]} for r in self.existing.get(db, []) if r["id"] > params[0]]
            return sorted(rows, key=lambda r: r["id"]), 0
        self.sql.append((db, sql))
        return [], 0


class SyncDeleteTests(unittest.TestCase):
    def _existing(self, rows, shard):
        out = {}
        for recs in ex.route(rows).values():
            for rec in recs:
                db = sync_d1.db_title(ex._TYPE_DB[rec["type"]])
                out.setdefault(db, []).append(dict(rec, src=shard, h=sync_d1.rec_hash(rec)))
        return out

    def test_row_that_became_aggregator_only_is_deleted(self):
        before = [internship(url="https://jobs.lever.co/acme/%d" % i, title="Intern %d" % i) for i in range(3)]
        # served yesterday from its official link (an older rule); today only the Unstop link is left
        became = internship(official_url="https://acme.org/careers/x", title="Ops Intern")
        existing = self._existing(before + [became], "jobs-internships")
        today = before + [internship(title="Ops Intern")]
        gone = rowshape.to_standard(became)["id"]
        client = FakeClient(existing)
        logs = []
        st = sync_d1.sync("jobs-internships", client, now=NOW, rows=today, log=logs.append)
        deletes = [sql for _, sql in client.sql if sql.startswith("DELETE FROM opportunities ")]
        self.assertEqual(len(deletes), 1)
        self.assertIn(gone, deletes[0])
        self.assertEqual(st.c["deleted"], 1)
        self.assertGreaterEqual(st.c["aggregator_only"], 1)
        self.assertTrue(any("withheld: aggregator_only=1" in line for line in logs), logs)

    def test_rule_deletes_bypass_the_sharp_drop_guard(self):
        # 30 official rows stay; 40 Unstop rows (57%) became aggregator-only: all removed, guard not tripped
        keep = [internship(url="https://jobs.lever.co/acme/%d" % i, title="Intern %d" % i) for i in range(30)]
        agg = [internship(url="https://unstop.com/internships/u-%d" % i, title="U %d" % i,
                          official_url="https://acme.org/u/%d" % i) for i in range(40)]
        existing = self._existing(keep + agg, "jobs-internships")
        today = keep + [dict(r, official_url=None) for r in agg]
        st = sync_d1.sync("jobs-internships", FakeClient(existing), dry_run=True, now=NOW, rows=today,
                          log=lambda *_: None)
        self.assertEqual(st.c["deleted"], 40)
        self.assertNotIn("guarded_deletes", st.c)

    def test_missing_rows_still_guarded(self):
        keep = [internship(url="https://jobs.lever.co/acme/%d" % i, title="Intern %d" % i) for i in range(30)]
        existing = self._existing(keep, "jobs-internships")
        st = sync_d1.sync("jobs-internships", FakeClient(existing), dry_run=True, now=NOW, rows=keep[:5],
                          log=lambda *_: None)
        self.assertEqual(st.c["deleted"], 0)
        self.assertEqual(st.c["guarded_deletes"], 25)


if __name__ == "__main__":
    unittest.main()


class SupabaseRuleAwareRetireGuardTests(unittest.TestCase):
    """publish_supabase's >50% soft-retire guard ignores rule-withheld rows (like sync_d1)."""

    def setUp(self):
        from pipeline import publish_supabase as pub
        self.pub = pub
        self.existing = {"hackathon:%d" % i for i in range(40)}

    def test_rule_withheld_retirements_do_not_trip_the_guard(self):
        serving = {"hackathon:%d" % i for i in range(5)}
        withheld = {"hackathon:%d" % i for i in range(5, 40)}
        retire, err = self.pub.plan_retire(self.existing, serving, "hackathons", False, withheld)
        self.assertIsNone(err)
        self.assertEqual(set(retire), withheld)

    def test_missing_rows_still_trip_the_guard(self):
        serving = {"hackathon:%d" % i for i in range(5)}
        withheld = {"hackathon:%d" % i for i in range(5, 10)}  # 30 rows simply missing
        _, err = self.pub.plan_retire(self.existing, serving, "hackathons", False, withheld)
        self.assertIsNotNone(err)

    def test_rule_withheld_picks_only_rule_reasons(self):
        dropped = {"a": "aggregator_only", "b": "link_aggregator", "c": "duplicate_of:x"}
        self.assertEqual(self.pub.rule_withheld(dropped), {"a"})
