"""Official-first: no aggregator link is ever served as the url / apply link (offline)."""
import os
import sys
import unittest
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators as A, jobmeta, linkcheck  # noqa: E402
from pipeline import export_d1 as ex, publish_supabase as ps, rowshape, sync_d1  # noqa: E402
from tests.liveness import lake  # noqa: E402

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)


def internship(**kw):
    r = {"platform": "unstop", "is_internship": True, "is_live": True, "title": "Software Engineering Internship",
         "company_name": "Cogniza", "url": "https://unstop.com/internships/marketing-internship-cogniza-1729814",
         "last_checked_at": "2026-12-06T00:00:00+00:00"}
    r.update(kw)
    return lake(r)


def hackathon(**kw):
    r = {"record_type": "hackathon", "category": "hackathons", "hackathon_id": "https://big.devpost.com/",
         "title": "Big Hack", "organizer": "Big Org", "official_url": "https://big.devpost.com/",
         "application_url": "https://big.devpost.com/", "is_live": True, "status": "open",
         "last_checked_at": "2026-12-06T00:00:00+00:00"}
    r.update(kw)
    return lake(r)


class HostRuleTests(unittest.TestCase):
    def test_aggregators_and_subdomains(self):
        for u in ("https://unstop.com/internships/x", "https://www.unstop.com/x", "https://big.devpost.com/",
                  "https://x.devfolio.co/", "https://dorahacks.io/hackathon/1", "https://internshala.com/i/1",
                  "https://in.indeed.com/viewjob?jk=1", "https://WWW.LinkedIn.com/jobs/1", "unstop.com/x"):
            self.assertTrue(A.is_aggregator_url(u), u)

    def test_scholarship_search_directories_are_aggregators(self):
        for u in ("https://www.petersons.com/scholarship/x-111_1.aspx", "https://www.collegescholarships.com/x",
                  "https://www.grantforward.com/index", "https://oedb.org/ilibrarian/fellowships",
                  "https://www.careeronestop.org/toolkit/training/find-scholarships.aspx"):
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

    def test_owner_name_stands_only_on_its_organiser_run_hosts(self):
        for host in A.ORGANISER_RUN_HOSTS:  # every organiser-run host behaves the same way
            for name in A.ORGANISER_RUN_OWNERS[host]:
                self.assertTrue(A.owns_host(name, host), (name, host))
                self.assertFalse(A.is_unofficial_org(name, host), (name, host))
                self.assertFalse(A.is_unofficial_org(name, "https://{}/programs/x".format(host)), (name, host))
        self.assertEqual(jobmeta.real_company("Major League Hacking", "fellowship.mlh.com"), "Major League Hacking")
        # the same name anywhere else is still an aggregator: its listing site, a third party's event page, none
        for host in ("mlh.io", "mlh.com", "https://mlh.io/seasons/2027/events", "hackthenorth.com", ""):
            self.assertTrue(A.is_unofficial_org("Major League Hacking", host), host)
            self.assertEqual(jobmeta.real_company("MLH", host), "", host)
        # an organiser-run host never lends its standing to another aggregator name or a platform host
        self.assertTrue(A.is_unofficial_org("Devpost", "fellowship.mlh.io"))
        self.assertTrue(A.is_unofficial_org("montana.academicworks.com", "fellowship.mlh.io"))
        self.assertFalse(A.owns_host("Cogniza", "fellowship.mlh.io"))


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
        # An unconfirmed candidate site is not a link: the row stays aggregator-only.
        s = rowshape.to_standard(hackathon(official_site="https://bighack.org/"))
        self.assertEqual((s["url"], s["apply_url"]), (None, None))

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
                                                       aggregator_only=1, served_tech=1))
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
            have = self.existing.get(db, [])
            if "_fts" in sql:  # the FTS id -> rowid map (core.fts_rowids): not modelled here
                return [], 0
            if sql == sync_d1.TABLE_SQL:  # every DB has the opportunities table
                return [{"name": params[0]}], 0
            if "src = ?" in sql:
                rows = [r for r in have if r.get("src") == params[0] and r["id"] > params[1]]
            elif "src IS NULL" in sql:
                rows = [r for r in have if r.get("src") is None and r["id"] > params[0]]
            elif "id IN (" in sql:
                rows = [{"id": r["id"]} for r in have if r["id"] in set(params)]
            else:
                rows = [{"id": r["id"]} for r in have if r["id"] > params[0]]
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
        became = internship(official_url="https://acme.org/careers/x", title="QA Intern")
        existing = self._existing(before + [became], "jobs-internships")
        today = before + [internship(title="QA Intern")]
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
    """publish_supabase's >50% soft-retire guard: same classes as sync_d1 (core.removal_guard)."""

    def setUp(self):
        from datetime import date
        from pipeline import publish_supabase as pub
        self.pub = pub
        self.today = date(2026, 12, 6)
        self.serving = {"hackathon:%d" % i for i in range(5)}

    def existing(self, deadline=None, retired=()):
        return {"hackathon:%d" % i: {"id": "hackathon:%d" % i, "deadline": deadline,
                                     "is_live": i not in retired, "needs_confirmation": False}
                for i in range(40)}

    def retire(self, existing, explained):
        return self.pub.plan_retire(existing, self.serving, "hackathons", False, explained, self.today)

    def test_rule_retirements_are_exempt(self):
        explained = {"hackathon:%d" % i: "aggregator_only" for i in range(5, 40)}
        retire, err = self.retire(self.existing(), explained)
        self.assertIsNone(err)
        self.assertEqual(set(retire), set(explained))

    def test_already_hidden_liveness_retirements_are_exempt(self):
        explained = {"hackathon:%d" % i: "closed" for i in range(5, 40)}
        _, err = self.retire(self.existing(deadline="2026-12-01"), explained)
        self.assertIsNone(err)
        _, err = self.retire(self.existing(retired=range(5, 40)), explained)
        self.assertIsNone(err)

    def test_newly_unserved_liveness_retirements_trip_the_guard(self):
        explained = {"hackathon:%d" % i: "deadline_passed" for i in range(5, 40)}
        _, err = self.retire(self.existing(deadline="2026-12-31"), explained)
        self.assertIsNotNone(err)
        self.assertIn("newly_unserved=35 (deadline_passed=35)", err)

    def test_missing_rows_still_trip_the_guard(self):
        explained = {"hackathon:%d" % i: "aggregator_only" for i in range(5, 10)}  # 30 rows simply missing
        _, err = self.retire(self.existing(), explained)
        self.assertIsNotNone(err)
        self.assertIn("present=5 (rule: aggregator_only=5; hidden_already: 0) newly_unserved=0 missing=30", err)

    def test_mixed(self):
        # 15 rule + 10 newly closed + 10 missing: guarded 20 of (40 served - 15 rule) = 25 -> >50%
        explained = {"hackathon:%d" % i: "duplicate_of:x" for i in range(5, 20)}
        explained.update({"hackathon:%d" % i: "closed" for i in range(20, 30)})
        _, err = self.retire(self.existing(), explained)
        self.assertIsNotNone(err)
        # the 10 closed rows already retired in the store, 5 more rule rows: guarded 5 missing of
        # (30 served - 20 rule) = 10 -> not >50%, passes
        explained.update({"hackathon:%d" % i: "aggregator_only" for i in range(30, 35)})
        _, err = self.retire(self.existing(retired=range(20, 30)), explained)
        self.assertIsNone(err)

    def test_plain_id_set_still_works(self):
        retire, err = self.pub.plan_retire({"hackathon:%d" % i for i in range(40)}, self.serving, "hackathons",
                                           False, {"hackathon:%d" % i: "aggregator_only" for i in range(5, 40)})
        self.assertIsNone(err)
        self.assertEqual(len(retire), 35)

    def test_explain_unserved_covers_closed_and_quality_rows(self):
        served = hackathon()
        closed = hackathon(hackathon_id="https://old.org/hack", official_url="https://old.org/hack",
                           application_url="https://old.org/hack", is_live=False, status="closed",
                           lifecycle="closed")
        dup = hackathon(hackathon_id="https://dup.org/hack", official_url="https://dup.org/hack",
                        application_url="https://dup.org/hack")
        ids = {r["hackathon_id"]: self.pub.stable_id(r) for r in (served, closed, dup)}
        out = self.pub.explain_unserved([served, closed, dup], "hackathons", {ids[served["hackathon_id"]]},
                                        {ids[dup["hackathon_id"]]: "duplicate_of:x"})
        self.assertEqual(out, {ids[closed["hackathon_id"]]: "closed", ids[dup["hackathon_id"]]: "duplicate_of:x"})


class RemovalGuardTests(unittest.TestCase):
    def setUp(self):
        from datetime import date
        from core import removal_guard as rg
        self.rg, self.today = rg, date(2026, 12, 6)

    def test_classify_from_lifecycle(self):
        from core import lifecycle
        for why in ("closed", "unverified", "deadline_passed", "source_removed", "closed_deadline_passed",
                    "stale_needs_confirmation", "duplicate_category", "not_serving", None):
            self.assertEqual(self.rg.classify(why), self.rg.LIVENESS, why)
        for why in ("aggregator_only", "duplicate_of:x", "duplicate", "senior_job", "non_tech", "generic_title"):
            self.assertEqual(self.rg.classify(why), self.rg.RULE, why)
        self.assertTrue(lifecycle.NOT_SERVED_HIDDEN <= self.rg.LIVENESS_REASONS)

    def test_already_hidden(self):
        d1, sb = self.rg.already_hidden_d1, self.rg.already_hidden_supabase
        self.assertTrue(d1({"status": "closed"}, self.today))
        self.assertTrue(d1({"status": "open", "deadline": "2026-12-05"}, self.today))
        self.assertFalse(d1({"status": "open", "deadline": "2026-12-06"}, self.today))
        self.assertFalse(d1({"status": "upcoming"}, self.today))
        self.assertFalse(d1({}, self.today))  # nothing read: not assumed hidden
        self.assertTrue(sb({"is_live": False, "needs_confirmation": False}, self.today))
        self.assertFalse(sb({"is_live": False, "needs_confirmation": True}, self.today))
        self.assertTrue(sb({"is_live": True, "deadline": "2026-01-01"}, self.today))
        self.assertFalse(sb({}, self.today))

    def test_split_and_base(self):
        stored = {"c": {"status": "closed"}, "d": {"status": "open"}}
        sp = self.rg.split(["a", "b", "c", "d", "e"], {"a": "aggregator_only", "b": "duplicate_of:z",
                                                       "c": "closed", "d": "closed"},
                           stored, self.rg.already_hidden_d1, self.today)
        self.assertEqual(sp.rule, {"aggregator_only": 1, "duplicate_of": 1})
        self.assertEqual((sp.hidden_already, sp.newly_unserved, sp.missing), (["c"], ["d"], ["e"]))
        self.assertEqual(sp.guarded_ids, ["d", "e"])
        self.assertEqual(self.rg.guard_base(stored.values(), self.rg.already_hidden_d1, self.today, sp), 1)
