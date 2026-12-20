"""A seed whose own scope is one institution's students/entrants is not scheduled while
``core.audience.SERVE_INSTITUTION_SCOPES`` is off (``programme_core._due_seeds``); its lake row
stays as it is and unserved, and no orphan/retire guard counts it."""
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
# 10 of 12 seeds (as the award-database seeds today: entrant-only): far past retire_orphans' 40% guard.
INSTITUTION = [_seed(i, audience.SCOPE_INSTITUTION_ENTRANTS) for i in range(2, 12)]


class InstitutionSeedScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lake = os.path.join(self.tmp.name, "lake.json")
        self.obs = os.path.join(self.tmp.name, "observations.json")
        self.config = ProgrammeConfig(
            category="test", opportunity_type="scholarship", source_registry=tuple(OPEN + INSTITUTION),
            observations_path=self.obs, verifications_path="", needs_confirmation_floor=True,
        )
        env = patch.dict(os.environ, {"XLAKE_RECHECK_ALL": "1"})  # every seed due by cadence: only the rule skips
        env.start()
        self.addCleanup(env.stop)
        robots = patch("categories.programme_core.robots.allowed", return_value=(True, "ok"))
        robots.start()
        self.addCleanup(robots.stop)

    def _run(self, serve_institutions):
        fetched = []
        by_url = {seed["official_url"]: seed for seed in OPEN + INSTITUTION}

        def fetch(url):
            fetched.append(url)
            seed = by_url.get(url)
            if seed is None:
                raise RuntimeError("no page")
            return PAGE.format(name=seed["programme_name"]), url

        out = io.StringIO()
        with patch.object(audience, "SERVE_INSTITUTION_SCOPES", serve_institutions), redirect_stdout(out):
            collect(self.config, fetch=fetch, checked_at=CHECKED_AT, lake_path=self.lake, observations_path=self.obs)
        return fetched, out.getvalue()

    def _rows(self):
        return {row["programme_id"]: row for row in shards.read_rows(self.lake) if row.get("programme_id")}

    def test_switch_off_skips_institution_seeds_and_logs_the_count(self):
        fetched, log = self._run(serve_institutions=False)
        self.assertEqual(set(fetched), {seed["official_url"] for seed in OPEN})
        self.assertIn("seeds test: skipped_single_institution=10", log)

    def test_students_scope_seed_is_skipped_too(self):
        self.config = ProgrammeConfig(
            category="test", opportunity_type="scholarship",
            source_registry=(OPEN[0], _seed(2, audience.SCOPE_INSTITUTION_STUDENTS)),
            observations_path=self.obs, verifications_path="", needs_confirmation_floor=True,
        )
        fetched, log = self._run(serve_institutions=False)
        self.assertEqual(fetched, [OPEN[0]["official_url"]])
        self.assertIn("seeds test: skipped_single_institution=1", log)

    def test_switch_on_schedules_them_again(self):
        fetched, log = self._run(serve_institutions=True)
        self.assertEqual(set(fetched), {seed["official_url"] for seed in OPEN + INSTITUTION})
        self.assertIn("seeds test: skipped_single_institution=0", log)

    def test_existing_rows_of_skipped_seeds_stay_in_the_lake_unserved_and_unretired(self):
        self._run(serve_institutions=True)  # rows written while institution scopes were read
        before = {pid: (lifecycle.state(row), row.get("hidden_reason")) for pid, row in self._rows().items()}
        self.assertEqual(len(before), 12)
        fetched, log = self._run(serve_institutions=False)
        self.assertEqual(set(fetched), {seed["official_url"] for seed in OPEN})
        rows = self._rows()
        for seed in INSTITUTION:
            row = rows[seed["programme_id"]]
            self.assertEqual(row.get("scope"), audience.SCOPE_INSTITUTION_ENTRANTS)
            self.assertNotEqual(row.get("hidden_reason"), "source_removed")
            self.assertEqual((lifecycle.state(row), row.get("hidden_reason")), before[seed["programme_id"]])
            self.assertEqual(publish_supabase.unserved_reason(row), publish_supabase.SINGLE_INSTITUTION)
        # Skipped by rule, not removed: nothing is an orphan, so the retire guard has nothing to count.
        self.assertIn("retire_orphans test: retired=0 kept=12", log)
        self.assertNotIn("skipped guard", log)
        for seed in OPEN:
            self.assertNotEqual(publish_supabase.unserved_reason(rows[seed["programme_id"]]),
                                publish_supabase.SINGLE_INSTITUTION)


if __name__ == "__main__":
    unittest.main()
