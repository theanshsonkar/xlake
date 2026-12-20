"""The single-institution rule (owner decision 2026-12-20, final after the dry run).

Served: entrance awards (``institution_entrants``, ``core.audience.SERVED_INSTITUTION_SCOPES``): labelled, a
reference page, in the site directory (marked ``own``), never featured, not in the open dataset (those last three:
test_ref_directory, test_open_dataset). Not served (``publish_supabase.single_institution``, reason
``single_institution``, a rule removal the sync always applies): awards only one institution's own current students
can apply to, and every row read from a university portal while the portals are off (``university_portals.ENABLED``),
whatever scope its list text gave it. Such rows get no reference page, no fetch in finalize and stay in the lake."""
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


def students_served():
    return mock.patch.object(audience, "SERVED_INSTITUTION_SCOPES", frozenset(audience.INSTITUTION_SCOPES))


def portals_on():
    return mock.patch.object(U, "ENABLED", True)


def campus(scope="institution_students", **kw):
    return prog(**dict({"programme_id": "campus", "programme_name": "Campus Award", "scope": scope}, **kw))


def entrance(**kw):
    return prog(**dict({"programme_id": "entry", "programme_name": "Entrance Award",
                        "scope": "institution_entrants"}, **kw))


def portal_row(scope="institution_entrants", **kw):
    return prog(**dict({"programme_id": "portal", "programme_name": "Incoming Student Award", "scope": scope,
                        "source_mechanism": U.SOURCE_MECHANISM,
                        "official_url": "https://montana.academicworks.com/opportunities/1"}, **kw))


class SwitchTest(unittest.TestCase):
    def test_owner_decision(self):
        self.assertEqual(audience.SERVED_INSTITUTION_SCOPES, frozenset({"institution_entrants"}))
        self.assertFalse(U.ENABLED)

    def test_served_scope(self):
        self.assertTrue(audience.served_scope({}))
        self.assertTrue(audience.served_scope({"scope": "open"}))
        self.assertTrue(audience.served_scope({"scope": "institution_entrants"}))
        self.assertFalse(audience.served_scope({"scope": "institution_students"}))
        with students_served():
            self.assertTrue(audience.served_scope({"scope": "institution_students"}))


class ServingRuleTest(unittest.TestCase):
    def test_students_only_not_served(self):
        row = campus()
        self.assertTrue(ps.single_institution(row))
        self.assertFalse(ps.is_serving(row))
        self.assertEqual(ps.unserved_reason(row), ps.SINGLE_INSTITUTION)
        self.assertEqual(ps.SINGLE_INSTITUTION, "single_institution")

    def test_entrance_awards_are_served(self):
        self.assertFalse(ps.single_institution(entrance()))
        self.assertTrue(ps.is_serving(entrance()))
        self.assertIsNone(ps.unserved_reason(entrance()))

    def test_portal_row_not_served_whatever_its_scope(self):
        for scope in (None, "institution_entrants", "institution_students"):
            row = portal_row(scope)
            self.assertTrue(ps.single_institution(row), scope)
            self.assertEqual(ps.unserved_reason(row), ps.SINGLE_INSTITUTION)
        with portals_on():
            self.assertTrue(ps.is_serving(portal_row()))
            self.assertEqual(ps.unserved_reason(portal_row("institution_students")), ps.SINGLE_INSTITUTION)

    def test_open_rows_are_untouched(self):
        self.assertTrue(ps.is_serving(prog()))
        self.assertTrue(ps.is_serving(prog(scope="open")))

    def test_the_rule_wins_over_liveness(self):
        # A closed single-university row is reported by the rule (always applied), not as a liveness removal.
        self.assertEqual(ps.unserved_reason(campus(lifecycle="closed")), ps.SINGLE_INSTITUTION)

    def test_a_rule_removal(self):
        self.assertEqual(removal_guard.classify(ps.SINGLE_INSTITUTION), removal_guard.RULE)

    def test_route_leaves_out_students_only_and_portal_rows_keeps_entrance_awards(self):
        routed = ex.route([prog(), campus(), entrance(), portal_row()])
        recs = {r["id"]: r for recs in routed.values() for r in recs}
        self.assertEqual(sorted(recs), ["programme:entry", "programme:fellowship-example"])
        self.assertEqual(recs["programme:entry"]["scope"], "institution_entrants")  # the label readers rank by
        with students_served():
            routed = ex.route([prog(), campus()])
        self.assertEqual(sorted(r["id"] for recs in routed.values() for r in recs),
                         ["programme:campus", "programme:fellowship-example"])


class SyncPlanTest(unittest.TestCase):
    def test_only_portal_and_students_only_rows_leave_entrance_awards_stay(self):
        rows = ([entrance(programme_id="e%d" % i, programme_name="Entrance %d Award" % i) for i in range(5)]
                + [portal_row(programme_id="pe%d" % i, programme_name="Portal %d Award" % i) for i in range(3)]
                + [campus(programme_id="c%d" % i, programme_name="Campus %d Award" % i) for i in range(2)])
        recs = [r for recs in ex.route(rows).values() for r in recs]
        existing = {"programme:" + r["programme_id"]: {"id": "programme:" + r["programme_id"], "src": "scholarships",
                                                         "h": "x", "status": "open"} for r in rows}
        st = sd.Stats()
        plan = sd._plan("scholarships", "scholarships", recs, existing, datetime(2026, 12, 20, tzinfo=timezone.utc),
                        set(), st, sd.explain_excluded(rows, {r["id"] for r in recs}))
        deleted = sorted(i["id"] for k, i, _ in plan if k == "delete")
        self.assertEqual(deleted, sorted(["programme:pe0", "programme:pe1", "programme:pe2", "programme:c0",
                                          "programme:c1"]))
        self.assertIn("rule: single_institution=5", st.plan[0]["delete_split"])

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
    def test_reference_doc(self):
        today = date(2026, 12, 20)
        self.assertIsNotNone(rd.reference_doc(prog(), today))
        self.assertIsNotNone(rd.reference_doc(entrance(), today))
        self.assertIsNone(rd.reference_doc(campus(), today))
        self.assertIsNone(rd.reference_doc(portal_row(), today))
        self.assertEqual(list(rd.slugs_for([campus(), portal_row()])), [])
        with students_served():
            self.assertIsNotNone(rd.reference_doc(campus(), today))

    def test_programme_twin_index(self):
        ids = [r["id"] for r in shard_run.programme_twin_records([prog(), campus(), entrance(), portal_row()])]
        self.assertEqual(ids, ["programme:fellowship-example", "programme:entry"])


class FinalizeReadsTest(unittest.TestCase):
    def test_fetching_stages_never_see_single_institution_rows(self):
        import io
        import json
        import tempfile
        from contextlib import redirect_stdout
        rows = [prog(), campus(), entrance(), portal_row()]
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
        self.assertEqual(seen, {k: ["entry", "fellowship-example"] for k in ("links", "facts", "archive", "org_names")})
        self.assertEqual(len(save.call_args[0][1]), 4)  # every row stays in the lake


class PortalScheduleTest(unittest.TestCase):
    def test_portals_are_not_read_while_off(self):
        # Off by their own switch, not by the scope set: entrance awards are served and the portals stay unread.
        self.assertTrue(U.portals())  # the registry and its rule stay
        self.assertEqual(U.listing_specs(), ())
        self.assertFalse([s for s in OL.load_specs("scholarship") if s.get("university_portal")])

    def test_switch_on_schedules_every_confirmed_portal(self):
        with portals_on():
            specs = U.listing_specs()
            self.assertEqual(len(specs), len(U.portals()))
            self.assertEqual(len([s for s in OL.load_specs("scholarship") if s.get("university_portal")]),
                             len(U.portals()))


if __name__ == "__main__":
    unittest.main()
