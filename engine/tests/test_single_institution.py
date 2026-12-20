"""Programmes only one institution's own students can apply to are not served (owner decision 2026-12-20).

One switch (``core.audience.SERVE_INSTITUTION_SCOPES``, off): the serving rule (``publish_supabase.is_serving``,
reason ``single_institution``, a rule removal the sync always applies), no reference page, not in the directory,
featured list, open dataset or programme twin index, and the university portals that list only such awards are
not read. Switched on, today's behaviour before the decision comes back."""
import os
import sys
import unittest
from datetime import date, datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import audience, removal_guard  # noqa: E402
from core import university_portals as U  # noqa: E402
from categories import official_listings as OL  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402
from pipeline import reference_doc as rd  # noqa: E402
from pipeline import shard_run  # noqa: E402
from pipeline import sync_d1 as sd  # noqa: E402
from tests.test_reference_doc import prog  # noqa: E402


def switched_on():
    return mock.patch.object(audience, "SERVE_INSTITUTION_SCOPES", True)


def campus(scope="institution_students", **kw):
    return prog(**dict({"programme_id": "campus", "programme_name": "Campus Award", "scope": scope}, **kw))


class SwitchTest(unittest.TestCase):
    def test_off_by_owner_decision(self):
        self.assertFalse(audience.SERVE_INSTITUTION_SCOPES)

    def test_served_scope(self):
        self.assertTrue(audience.served_scope({}))
        self.assertTrue(audience.served_scope({"scope": "open"}))
        for scope in audience.INSTITUTION_SCOPES:
            self.assertFalse(audience.served_scope({"scope": scope}))
            with switched_on():
                self.assertTrue(audience.served_scope({"scope": scope}))


class ServingRuleTest(unittest.TestCase):
    def test_not_served_with_the_switch_off(self):
        for scope in audience.INSTITUTION_SCOPES:
            row = campus(scope)
            self.assertFalse(ps.is_serving(row))
            self.assertEqual(ps.unserved_reason(row), ps.SINGLE_INSTITUTION)
            self.assertEqual(ps.SINGLE_INSTITUTION, "single_institution")

    def test_served_with_the_switch_on(self):
        with switched_on():
            self.assertTrue(ps.is_serving(campus()))
            self.assertIsNone(ps.unserved_reason(campus()))

    def test_open_rows_are_untouched(self):
        self.assertTrue(ps.is_serving(prog()))
        self.assertTrue(ps.is_serving(prog(scope="open")))

    def test_the_rule_wins_over_liveness(self):
        # A closed single-university row is reported by the rule (always applied), not as a liveness removal.
        self.assertEqual(ps.unserved_reason(campus(lifecycle="closed")), ps.SINGLE_INSTITUTION)

    def test_a_rule_removal(self):
        self.assertEqual(removal_guard.classify(ps.SINGLE_INSTITUTION), removal_guard.RULE)

    def test_route_leaves_it_out(self):
        routed = ex.route([prog(), campus()])
        self.assertEqual([r["id"] for recs in routed.values() for r in recs], ["programme:fellowship-example"])
        with switched_on():
            routed = ex.route([prog(), campus()])
        self.assertEqual(sorted(r["id"] for recs in routed.values() for r in recs),
                         ["programme:campus", "programme:fellowship-example"])


class SyncPlanTest(unittest.TestCase):
    def test_served_rows_are_removed_by_the_rule_past_the_guard_ratio(self):
        # 60 of 100 served rows turn single-university: far past the delete guard, still all removed.
        rows = [prog(programme_id="p%d" % i, programme_name="Programme %d Fellowship" % i,
                     scope="institution_students" if i < 60 else None) for i in range(100)]
        recs = [r for recs in ex.route(rows).values() for r in recs]
        self.assertEqual(len(recs), 40)
        explained = sd.explain_excluded(rows, {r["id"] for r in recs})
        self.assertEqual({why for _, why in explained.values()}, {"single_institution"})
        existing = {"programme:p%d" % i: {"id": "programme:p%d" % i, "src": "fellowships", "h": "x",
                                          "status": "open"} for i in range(100)}
        st = sd.Stats()
        plan = sd._plan("fellowships", "fellowships", recs, existing, datetime(2026, 12, 20, tzinfo=timezone.utc),
                        set(), st, explained)
        deleted = sorted(i["id"] for k, i, _ in plan if k == "delete")
        self.assertEqual(deleted, sorted("programme:p%d" % i for i in range(60)))
        self.assertNotIn("guarded_deletes", st.c)
        self.assertIn("rule: single_institution=60", st.plan[0]["delete_split"])
        self.assertIn("guarded=0", st.plan[0]["delete_split"])

    def test_not_a_budget_shared_scope_removal(self):
        # Product-scope removals that share the budget are jobs-only (SCOPE_REASONS); these go first.
        self.assertNotIn(ps.SINGLE_INSTITUTION, sd.SCOPE_REASONS)


class DerivedTest(unittest.TestCase):
    def test_no_reference_doc(self):
        today = date(2026, 12, 20)
        self.assertIsNotNone(rd.reference_doc(prog(), today))
        for scope in audience.INSTITUTION_SCOPES:
            self.assertIsNone(rd.reference_doc(campus(scope), today))
        self.assertEqual(list(rd.slugs_for([campus()])), [])
        with switched_on():
            self.assertIsNotNone(rd.reference_doc(campus(), today))

    def test_not_in_the_programme_twin_index(self):
        ids = [r["id"] for r in shard_run.programme_twin_records([prog(), campus()])]
        self.assertEqual(ids, ["programme:fellowship-example"])


class FinalizeReadsTest(unittest.TestCase):
    def test_fetching_stages_never_see_single_institution_rows(self):
        import io
        import json
        import tempfile
        from contextlib import redirect_stdout
        rows = [prog(), campus(), campus("institution_entrants", programme_id="entry", programme_name="Entry Award")]
        seen = {}

        def stage(name, counts):
            def run(rs, *a, **k):
                seen[name] = sorted(r["programme_id"] for r in rs)
                return counts
            return run
        with tempfile.TemporaryDirectory() as d:
            lake_path = os.path.join(d, "opportunities.json")
            with open(lake_path, "w") as fh:
                json.dump(rows, fh)
            stub = mock.MagicMock(return_value="-")
            with mock.patch.object(shard_run, "OPPORTUNITIES_PATH", lake_path), \
                    mock.patch.object(shard_run, "PREV_COUNT", os.path.join(d, "prev")), \
                    mock.patch.object(shard_run.shards, "load_shard", return_value=[]), \
                    mock.patch.object(shard_run.shards, "save_shard") as save, \
                    mock.patch.object(shard_run, "write_programme_twin_index"), \
                    mock.patch.object(shard_run.official_links, "recover", stage("links", {})), \
                    mock.patch.object(shard_run.official_links, "summary_line", stub), \
                    mock.patch.object(shard_run.official_facts, "run", stage("facts", {})), \
                    mock.patch.object(shard_run.official_facts, "summary_line", stub), \
                    mock.patch.object(shard_run.archive_cycles, "run", stage("archive", {})), \
                    mock.patch.object(shard_run.archive_cycles, "summary_line", stub), \
                    mock.patch.object(shard_run.org_names, "run", stage("org_names", {})), \
                    mock.patch.object(shard_run.org_names, "summary_line", stub), \
                    mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}), redirect_stdout(io.StringIO()):
                self.assertEqual(shard_run.main(["finalize", "--category", "fellowships"]), 0)
        self.assertEqual(seen, {k: ["fellowship-example"] for k in ("links", "facts", "archive", "org_names")})
        self.assertEqual(len(save.call_args[0][1]), 3)  # every row stays in the lake


class PortalScheduleTest(unittest.TestCase):
    def test_portals_are_not_read_while_off(self):
        self.assertTrue(U.portals())  # the registry and its rule stay
        self.assertEqual(U.listing_specs(), ())
        self.assertFalse([s for s in OL.load_specs("scholarship") if s.get("university_portal")])

    def test_switch_on_schedules_every_confirmed_portal(self):
        with switched_on():
            specs = U.listing_specs()
            self.assertEqual(len(specs), len(U.portals()))
            self.assertEqual(len([s for s in OL.load_specs("scholarship") if s.get("university_portal")]),
                             len(U.portals()))


if __name__ == "__main__":
    unittest.main()
