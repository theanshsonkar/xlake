"""``programme_core._due_seeds`` schedules a seed only when its scope is served (``core.audience.served_scope``,
owner decision 2026-12-20): entrance-award seeds are read, a seed for one institution's own current students is
not; that seed's row carries its scope (``parse_programme``), stays in the lake as it is and unserved, and no
orphan/retire guard counts it."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import audience, lifecycle, shards  # noqa: E402
from categories.programme_core import ProgrammeConfig, collect  # noqa: E402
from pipeline import publish_supabase  # noqa: E402

CHECKED_AT = datetime(2026, 8, 16, tzinfo=timezone.utc)
PAGE = "<h1>{name}</h1><p>Official scholarship programme information. Applications are due October 6, 2026.</p>"


def _seed(index, scope=None):
    seed = {
        "source_id": "test-{}".format(index), "programme_id": "test-scholarship-{}".format(index),
        "programme_name": "Example {} Scholarship".format(index), "organizer": "Example Foundation {}".format(index),
        "official_url": "https://example{}.test/scholarship".format(index),
        "allowed_path_hints": ["/scholarship"], "check_cadence": "weekly",
    }
    if scope:
        seed["scope"] = scope
    return seed


OPEN = [_seed(0), _seed(1, audience.SCOPE_OPEN)]
ENTRANTS = [_seed(2, audience.SCOPE_INSTITUTION_ENTRANTS), _seed(3, audience.SCOPE_INSTITUTION_ENTRANTS)]
# 8 of 12 seeds students-only: far past retire_orphans' 40% guard.
STUDENTS = [_seed(i, audience.SCOPE_INSTITUTION_STUDENTS) for i in range(4, 12)]
ALL = OPEN + ENTRANTS + STUDENTS


class InstitutionSeedScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lake = os.path.join(self.tmp.name, "lake.json")
        self.obs = os.path.join(self.tmp.name, "observations.json")
        self.config = ProgrammeConfig(
            category="test", opportunity_type="scholarship", source_registry=tuple(ALL),
            observations_path=self.obs, verifications_path="", needs_confirmation_floor=True,
        )
        env = patch.dict(os.environ, {"XLAKE_RECHECK_ALL": "1"})  # every seed due by cadence: only the rule skips
        env.start()
        self.addCleanup(env.stop)
        robots = patch("categories.programme_core.robots.allowed", return_value=(True, "ok"))
        robots.start()
        self.addCleanup(robots.stop)

    def _run(self, serve_students=False):
        fetched = []
        by_url = {seed["official_url"]: seed for seed in ALL}

        def fetch(url):
            fetched.append(url)
            seed = by_url.get(url)
            if seed is None:
                raise RuntimeError("no page")
            return PAGE.format(name=seed["programme_name"]), url

        served = frozenset(audience.INSTITUTION_SCOPES if serve_students else {audience.SCOPE_INSTITUTION_ENTRANTS})
        out = io.StringIO()
        with patch.object(audience, "SERVED_INSTITUTION_SCOPES", served), redirect_stdout(out):
            collect(self.config, fetch=fetch, checked_at=CHECKED_AT, lake_path=self.lake, observations_path=self.obs)
        return fetched, out.getvalue()

    def _rows(self):
        return {row["programme_id"]: row for row in shards.read_rows(self.lake) if row.get("programme_id")}

    def test_entrant_seeds_are_scheduled_students_only_seeds_are_not(self):
        fetched, log = self._run()
        self.assertEqual(set(fetched), {seed["official_url"] for seed in OPEN + ENTRANTS})
        self.assertIn("seeds test: skipped_single_institution=8", log)
        rows = self._rows()
        for seed in ENTRANTS:
            row = rows[seed["programme_id"]]
            self.assertEqual(row.get("scope"), audience.SCOPE_INSTITUTION_ENTRANTS)
            self.assertFalse(publish_supabase.single_institution(row))

    def test_students_scope_served_schedules_them_again(self):
        fetched, log = self._run(serve_students=True)
        self.assertEqual(set(fetched), {seed["official_url"] for seed in ALL})
        self.assertIn("seeds test: skipped_single_institution=0", log)

    def test_students_only_seed_row_carries_its_scope(self):
        # parse_programme copies any institution scope from the seed, so the row is labelled and unserved.
        self._run(serve_students=True)
        row = self._rows()[STUDENTS[0]["programme_id"]]
        self.assertEqual(row.get("scope"), audience.SCOPE_INSTITUTION_STUDENTS)
        self.assertEqual(publish_supabase.unserved_reason(row), publish_supabase.SINGLE_INSTITUTION)
        self.assertNotIn("scope", self._rows()[OPEN[0]["programme_id"]])
        self.assertNotIn("scope", self._rows()[OPEN[1]["programme_id"]])

    def test_existing_rows_of_skipped_seeds_stay_in_the_lake_unserved_and_unretired(self):
        self._run(serve_students=True)  # rows written while students-only seeds were read
        before = {pid: (lifecycle.state(row), row.get("hidden_reason")) for pid, row in self._rows().items()}
        self.assertEqual(len(before), 12)
        fetched, log = self._run()
        self.assertEqual(set(fetched), {seed["official_url"] for seed in OPEN + ENTRANTS})
        rows = self._rows()
        for seed in STUDENTS:
            row = rows[seed["programme_id"]]
            self.assertEqual(row.get("scope"), audience.SCOPE_INSTITUTION_STUDENTS)
            self.assertNotEqual(row.get("hidden_reason"), "source_removed")
            self.assertEqual((lifecycle.state(row), row.get("hidden_reason")), before[seed["programme_id"]])
            self.assertEqual(publish_supabase.unserved_reason(row), publish_supabase.SINGLE_INSTITUTION)
        # Skipped by rule, not removed: nothing is an orphan, so the retire guard has nothing to count.
        self.assertIn("retire_orphans test: retired=0 kept=12", log)
        self.assertNotIn("skipped guard", log)
        for seed in OPEN + ENTRANTS:
            self.assertNotEqual(publish_supabase.unserved_reason(rows[seed["programme_id"]]),
                                publish_supabase.SINGLE_INSTITUTION)


if __name__ == "__main__":
    unittest.main()
