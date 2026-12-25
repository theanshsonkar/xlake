import io
from datetime import datetime, timezone
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters.boards import BoardResult, Posting  # noqa: E402
from core import filters, job_scope, pacing, roles, write_ledger  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402
from pipeline import sweep, sync_d1  # noqa: E402

ON = job_scope.Rollout(frozenset({"mid", "senior", "lead_staff", "manager", "director_plus"}), 2)


def off():
    """The rollout switched off, whatever the committed setting is."""
    return job_scope.using(job_scope.OFF)


def setUpModule():
    # Tests start from "off"; the committed setting is read only by ConfigTest (job_scope.load).
    setting = off()
    setting.__enter__()
    unittest.addModuleCleanup(setting.__exit__, None, None, None)


def job(title, **kw):
    r = {"url": "https://boards.test/j/%s" % title.replace(" ", "-"), "title": title, "lifecycle": "open",
         "company_name": "Acme"}
    r.update(kw)
    return r


class ConfigTest(unittest.TestCase):
    def test_committed_setting(self):
        # On since 2026-12-22: every level above entry, in the software, data, AI, security, hardware, product and
        # design families, in daily batches.
        on = job_scope.load()
        self.assertEqual(on.levels, frozenset(job_scope.ALLOWED))
        self.assertEqual(roles.TECH_FAMILIES - on.families, {"core_engineering", "research_science", "it_support"})
        self.assertEqual(on.new_rows_per_day, 40000)

    def test_missing_file_is_off_and_bad_values_fail(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(job_scope.load(os.path.join(folder, "missing.json")), job_scope.OFF)
        for bad in ({"levels": ["entry"]}, {"levels": "senior"}, {"new_rows_per_day": -1}, {"new_rows_per_day": "5"},
                    {"families": ["sales"]}, {"families": []}, {"families": "security"}):
            with self.assertRaises(job_scope.ConfigError, msg=bad):
                job_scope.parse(bad)


class ServingTest(unittest.TestCase):
    def test_off_withholds_every_senior_job(self):
        for r in (job("Senior Software Engineer"), job("Software Engineer II", title_senior=True),
                  job("Software Engineer", stage_resolved="senior", experience_min=6)):
            self.assertFalse(ps.is_serving(r), r["title"])
        self.assertTrue(ps.is_serving(job("Software Engineer II")))  # mid rows served before stay served

    def test_families_narrow_the_rollout_only(self):
        some = job_scope.parse({"levels": ["senior"], "new_rows_per_day": 5, "families": ["sde_general", "security"]})
        with job_scope.using(some):
            self.assertTrue(ps.is_serving(job("Senior Software Engineer")))
            self.assertFalse(ps.is_serving(job("Senior Mechanical Engineer")))
            self.assertTrue(ps.is_serving(job("Mechanical Engineer I")))  # early-career jobs keep every tech family
        with job_scope.using(ON):
            self.assertTrue(ps.is_serving(job("Senior Mechanical Engineer")))

    def test_on_serves_named_tech_titles_with_their_level(self):
        with job_scope.using(ON):
            for title, level in (("Senior Software Engineer", "senior"), ("Staff Software Engineer", "lead_staff"),
                                 ("Senior Manager, Software Engineering", "manager"),
                                 ("Director of Data Science", "director_plus")):
                r = job(title, stage_resolved="senior", title_senior=True)
                self.assertTrue(ps.is_serving(r), title)
                self.assertEqual(roles.row_level(r, "job"), level, title)

    def test_on_never_serves_non_tech_other_or_unnamed_titles(self):
        with job_scope.using(ON):
            for title in ("Senior Sales Engineer", "Senior Account Manager", "Nurse Manager", "Store Manager",
                          "Senior Technical Recruiter", "Senior Analyst", "Head of Engineering",
                          "Senior Engineer", "Staff Engineer", "Senior Counsel, AI", "VP - Pre-Sales & AI Solutions",
                          "Senior NDT Services Operator", "Construction Quality Assurance Manager"):
                self.assertFalse(ps.is_serving(job(title, stage_resolved="senior", title_senior=True)), title)

    def test_the_bare_sweep_verdict_is_not_a_level(self):
        with job_scope.using(ON):
            self.assertFalse(ps.is_serving(job("Product Manager", stage_resolved="senior", title_senior=True)))
            self.assertTrue(ps.is_serving(job("Product Manager", stage_resolved="senior", experience_min=6)))

    def test_years_read_from_the_whole_posting_admit_a_tech_job(self):
        text = "Requirements: 5+ years of software development experience. 3+ years of experience with Python."
        with job_scope.using(ON):
            self.assertTrue(ps.is_serving(job("Software Engineer", stage_resolved="senior", description=text)))
            self.assertFalse(ps.is_serving(job("Account Manager", stage_resolved="senior", description=text)))

    def test_only_the_configured_levels(self):
        with job_scope.using(job_scope.Rollout(frozenset({"senior"}), 10)):
            self.assertTrue(ps.is_serving(job("Senior Software Engineer", title_senior=True)))
            self.assertFalse(ps.is_serving(job("Staff Software Engineer", title_senior=True)))

    def test_entry_title_with_senior_experience_is_never_served_as_entry(self):
        with job_scope.using(ON):
            r = job("Software Engineer I", stage_resolved="senior", experience_min=6)
            self.assertFalse(ps.is_serving(r))


class LevelTest(unittest.TestCase):
    def test_leading_early_career_people_is_not_entry(self):
        for title, level in (("Director, Early Careers", "director_plus"), ("Lead, Campus Recruiting", "lead_staff"),
                             ("Manager, University Graduate Programs", "manager"),
                             ("Engineering Manager, L1 Support", "manager")):
            self.assertEqual(roles.level_of(title), level, title)

    def test_learners_stay_entry(self):
        for title in ("Software Engineer, New Grad", "Graduate Engineer Trainee", "Apprentice Team Leader",
                      "Early Careers Software Engineer", "Junior Architect", "Product Manager, University Graduate",
                      "L1 Support Engineer"):
            self.assertEqual(roles.level_of(title), "entry", title)


class ClassifyTest(unittest.TestCase):
    def test_keep_senior_only_lifts_the_seniority_rejection(self):
        self.assertFalse(filters.classify("Senior Software Engineer", "Pune").keep)
        v = filters.classify("Senior Software Engineer", "Pune", keep_senior=True)
        self.assertEqual((v.keep, v.stage), (True, "senior"))
        self.assertFalse(filters.classify("", "Pune", keep_senior=True).keep)

    def test_admits_title(self):
        self.assertFalse(job_scope.admits_title("Senior Software Engineer"))
        with job_scope.using(ON):
            self.assertTrue(job_scope.admits_title("Senior Software Engineer"))
            self.assertTrue(job_scope.admits_title("Software Engineer II"))
            self.assertFalse(job_scope.admits_title("Senior Sales Engineer"))
            self.assertFalse(job_scope.admits_title("Product Manager"))


def rec(i, level, country="US"):
    return {"id": i, "type": "job", "family": "sde_general", "level": json.dumps([level]) if level else "[]",
            "country": country}


class BatchTest(unittest.TestCase):
    def test_level_order_of_inserts(self):
        recs = [rec("s", "senior"), rec("u", None), rec("e", "entry"), rec("m", "mid")]
        order = [r["id"] for r in sync_d1.order_inserts(recs, set())]
        self.assertEqual((order[0], order[-1]), ("e", "s"))

    def test_rollout_ops_go_last_and_inserts_are_capped_while_removals_stay(self):
        def op(kind, i):
            return (kind, {"id": i}, {})
        plan = [op("delete", "r1"), op("touch", "r2"), op("touch", "a"), op("insert", "r3"), op("insert", "b"),
                op("insert", "r4"), op("update", "r5")]
        out, held = sync_d1.defer_rollout(plan, {"r1", "r2", "r3", "r4", "r5"}, 1)
        self.assertEqual([(k, i["id"]) for k, i, _ in out],
                         [("delete", "r1"), ("touch", "a"), ("insert", "b"), ("touch", "r2"), ("update", "r5"),
                          ("insert", "r3")])
        self.assertEqual(held, 1)

    def test_room_is_the_day_less_what_every_leg_sent(self):
        store = {}

        def query(sql, params):
            if sql == write_ledger.ADD_SQL:
                store[params[1]] = store.get(params[1], 0) + params[2]
            elif sql == write_ledger.READ_SQL:
                return [{"key": k, "written": v} for k, v in store.items()]
            return []
        ledger = write_ledger.Ledger(query)
        with job_scope.using(job_scope.Rollout(frozenset({"senior"}), 100)):
            self.assertEqual(sync_d1.rollout_room(ledger, 100), 100)
            ledger.count(sync_d1.ROLLOUT_KEY, 70)
            self.assertEqual(sync_d1.rollout_room(ledger, 100), 30)
            self.assertEqual(sync_d1.rollout_room(None, 100), 100)
        self.assertEqual(write_ledger.spent(store, "d1:x:main").total, 0)  # a count is not a write

    def test_route_marks_rollout_jobs(self):
        rows = [job("Senior Software Engineer", title_senior=True, platform="greenhouse", token="a",
                    record_type=None, last_seen="2026-12-22T00:00:00+00:00"),
                job("Software Engineer, New Grad", platform="greenhouse", token="a")]
        with job_scope.using(ON):
            ids = set()
            routed = ex.route(rows, rollout_ids=ids)
            self.assertEqual(len(routed["jobs"]), 2)
            self.assertEqual(len(ids), 1)
        ids = set()
        self.assertEqual(len(ex.route(rows, rollout_ids=ids)["jobs"]), 1)


class SyncTest(unittest.TestCase):
    NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)  # the rows below are confirmed as of this day

    def test_a_dry_run_holds_rows_over_the_daily_batch_and_removes_nothing(self):
        rows = [job("Senior Software Engineer %s" % w, title_senior=True, platform="greenhouse", token="a",
                    last_seen="2026-12-22T00:00:00+00:00") for w in ("Payments", "Search", "Core")]
        rows.append(job("Software Engineer, New Grad", platform="greenhouse", token="a",
                        last_seen="2026-12-22T00:00:00+00:00"))
        with job_scope.using(job_scope.Rollout(frozenset({"senior"}), 1)):
            st = sync_d1.sync("jobs-greenhouse", None, dry_run=True, rows=rows, now=self.NOW, log=lambda *a: None)
            self.assertEqual((st.c["inserted"], st.c["deleted"], st.rollout_new, st.rollout_held), (2, 0, 1, 2))
            self.assertIn("rollout_new=1 rollout_held=2", st.line("jobs-greenhouse"))
        st = sync_d1.sync("jobs-greenhouse", None, dry_run=True, rows=rows, now=self.NOW, log=lambda *a: None)
        self.assertEqual(st.c["inserted"], 1)
        self.assertNotIn("rollout", st.line("jobs-greenhouse"))


class SweepTest(unittest.TestCase):
    TITLES = ("Senior Software Engineer", "Senior Sales Executive", "Software Engineer, New Grad")

    def run_sweep(self, rollout, td):
        board = BoardResult("greenhouse", "acme", status=200, postings=[
            Posting("greenhouse", "acme", str(i), t, location="Pune, India", url="https://x.test/j/%d" % i,
                    description="About the role. " * 20) for i, t in enumerate(self.TITLES)])
        entry = [{"platform": "greenhouse", "token": "acme", "company": "Acme"}]
        jobs, hidden = os.path.join(td, "jobs.json"), os.path.join(td, "hidden.json")
        with job_scope.using(rollout), \
                mock.patch.object(sweep, "DATA", td), mock.patch.object(sweep, "OUT_JOBS", jobs), \
                mock.patch.object(sweep, "OUT_HIDDEN", hidden), \
                mock.patch.object(sweep, "OUT_RUNS", os.path.join(td, "runs.jsonl")), \
                mock.patch.object(sweep, "list_board", return_value=board), \
                mock.patch.object(sweep, "load_registry", return_value=entry), \
                mock.patch.object(sweep.tiering, "load_tier_state", return_value={}), \
                mock.patch.object(sweep.tiering, "save_tier_state"), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            sweep.sweep(entry, workers=1, budget_seconds=60)
        self.addCleanup(pacing.reset_for_tests)
        with open(jobs) as fh:
            return {r["title"]: r for r in json.load(fh)}

    def test_off_keeps_senior_titles_out_of_the_shard_and_on_keeps_tech_ones(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(set(self.run_sweep(job_scope.OFF, td)), {"Software Engineer, New Grad"})
            rows = self.run_sweep(ON, td)
            self.assertEqual(set(rows), {"Senior Software Engineer", "Software Engineer, New Grad"})
            senior = rows["Senior Software Engineer"]
            self.assertEqual((senior["title_senior"], senior["description"], senior["hidden_reason"]),
                             (True, None, None))
            # Turned off again: the row is not served; the early-career row is untouched.
            rows = self.run_sweep(job_scope.OFF, td)
            self.assertFalse(ps.is_serving(rows["Senior Software Engineer"]))
            self.assertTrue(ps.is_serving(rows["Software Engineer, New Grad"]))


if __name__ == "__main__":
    unittest.main()
