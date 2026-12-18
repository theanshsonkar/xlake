"""A lake written before the single lifecycle field (legacy flags and dead stamps)
enters the engine through every lake entry point with no legacy key left: each
loader runs ``lifecycle.migrate``. Offline; temp files only."""
import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ENGINE)

from core import lifecycle, shards  # noqa: E402
from categories import programme_core as P  # noqa: E402
from categories.hackathons import hackathons as H  # noqa: E402
from categories.internships import lists as LI  # noqa: E402
from categories.open_source import contributions as C  # noqa: E402
from pipeline import export_d1, preview, sweep, sync_d1  # noqa: E402
from tests.test_sync_d1 import FakeClient  # noqa: E402

LEGACY = set(lifecycle.LEGACY_KEYS)
NOW = "2026-11-20T00:00:00+00:00"
DEAD = "2026-10-15T00:00:00+00:00"

FLAGS = [
    {"is_live": True},
    {"is_live": True, "needs_confirmation": True},  # stale pending on a live row
    {"is_live": False, "needs_confirmation": True, "liveness_reason": "not_reconfirmed"},
    {"is_live": False, "needs_confirmation": False, "went_dead_at": DEAD,
     "liveness_reason": "ended_or_removed", "closed_reason": "ended_or_removed", "closed_at": DEAD},
    {"needs_confirmation": False, "lifecycle": "upcoming"},  # no flag verdict, old finalize stamp
]
# The state each FLAGS entry migrates to (None: no verdict, never served).
EXPECTED = ["open", "open", "recheck_due", "closed", None]  # not_reconfirmed: a doubt reason


def legacy_lake():
    """One pre-phase-4 lake file: every record type in every legacy flag shape."""
    rows = []
    for n, flags in enumerate(FLAGS):
        rows.append(dict(flags, platform="greenhouse", token="acme", job_id="j%d" % n, title="Engineer %d" % n,
                         company_name="Acme", url="https://boards.greenhouse.io/acme/jobs/%d" % n,
                         last_seen=NOW, location="Bengaluru", level="entry"))
        rows.append(dict(flags, record_type="programme", category="grant", programme_id="p%d" % n,
                         programme_name="Grant %d" % n, organizer="Org", official_url="https://org.test/p%d" % n,
                         application_url="https://org.test/apply%d" % n, last_checked_at=NOW))
        rows.append(dict(flags, record_type="hackathon", hackathon_id="h%d" % n, status="open", source="devpost",
                         last_seen=NOW, last_checked_at=NOW, url="https://hack.test/%d" % n))
        rows.append(dict(flags, record_type="contribution", contribution_id="https://github.com/o/r/issues/%d" % n,
                         repo="o/r", last_seen=NOW, updated_at=NOW))
        rows.append(dict(flags, platform=LI.PLATFORM, source_mechanism="community-list",
                         url="https://list.test/job%d" % n, last_seen=NOW))
    return rows


def write(path, rows):
    with open(path, "w", encoding="utf-8") as h:
        json.dump(rows, h)
    return path


def read(path):
    with open(path, encoding="utf-8") as h:
        return json.load(h)


class EntryPointsMigrateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.path = write(os.path.join(self.dir, "lake.json"), legacy_lake())

    def assertMigrated(self, rows, where):
        rows = [r for r in rows if isinstance(r, dict)]
        self.assertTrue(rows, where)
        for r in rows:
            self.assertFalse(LEGACY & set(r), (where, r))
            self.assertIn(r.get("lifecycle"), (None,) + lifecycle.STATES, (where, r))

    def test_fixture_is_legacy(self):
        self.assertTrue(all(LEGACY & set(r) for r in read(self.path)))

    def test_read_rows_maps_each_legacy_shape(self):
        rows = shards.read_rows(self.path)
        self.assertMigrated(rows, "read_rows")
        for n, want in enumerate(EXPECTED):
            got = {r.get("lifecycle") for r in rows
                   if r.get("job_id") == "j%d" % n or r.get("programme_id") == "p%d" % n}
            self.assertEqual(got, {want}, n)

    def test_shard_loaders(self):
        sdir = os.path.join(self.dir, "shards")
        os.makedirs(sdir)
        write(shards.shard_path("grants", sdir), legacy_lake())
        self.assertMigrated(shards.load_shard("grants", sdir), "load_shard")
        self.assertMigrated(shards.load_whole_lake(self.path, sdir), "load_whole_lake")

    def test_export_d1(self):
        sdir = os.path.join(self.dir, "shards")
        os.makedirs(sdir)
        write(os.path.join(sdir, "grants.json"), legacy_lake())
        loaded = export_d1.load_rows(sdir)
        self.assertMigrated(loaded, "export_d1.load_rows")
        # route() migrates rows handed in directly: same output as from migrated rows.
        self.assertEqual(export_d1.route(legacy_lake()), export_d1.route(loaded))

    def test_sync_d1_and_preview_migrate_rows_handed_in(self):
        rows = legacy_lake()
        with contextlib.redirect_stdout(io.StringIO()):
            sync_d1.sync("grants", FakeClient(), dry_run=True, rows=rows,
                         now=datetime(2026, 11, 20, tzinfo=timezone.utc), log=lambda *_: None)
        self.assertMigrated(rows, "sync_d1.sync")
        rows = legacy_lake()
        with contextlib.redirect_stdout(io.StringIO()):
            preview.preview_shard("grants", rows, d1=FakeClient())
        self.assertMigrated(rows, "preview.preview_shard")

    def _quiet(self, fn, *a, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(*a, **kw)

    def test_programme_merge(self):
        merged = self._quiet(P.merge_programmes, [], [], self.path, os.path.join(self.dir, "obs.json"), NOW)
        self.assertMigrated(merged, "programme_core.merge_programmes")

    def test_hackathon_merge(self):
        merged = self._quiet(H.merge_hackathons, {}, set(), lake_path=self.path, now=NOW, today="2026-11-20")
        self.assertMigrated(merged, "merge_hackathons")
        self.assertMigrated(read(self.path), "merge_hackathons (written)")

    def test_contribution_merge(self):
        merged = self._quiet(C.merge_contributions, {}, set(), lake_path=self.path, now=NOW)
        self.assertMigrated(merged, "merge_contributions")

    def test_list_merge(self):
        self._quiet(LI.merge_lists, [], False, lake_path=self.path, now=NOW)
        self.assertMigrated(read(self.path), "merge_lists (written)")

    def test_sweep_merge_store(self):
        merged = self._quiet(sweep._merge_store, self.path, [], set())
        self.assertMigrated(merged, "sweep._merge_store")

    def test_sweep_reconcile_with_hidden(self):
        hidden = [{"platform": "greenhouse", "token": "acme", "job_id": "j0",
                   "url": "https://boards.greenhouse.io/acme/jobs/0", "hidden_reason": "senior"}]
        self.assertEqual(sweep._reconcile_jobs_with_hidden(hidden, jobs_path=self.path), 1)
        self.assertMigrated(read(self.path), "sweep._reconcile_jobs_with_hidden (written)")

    def test_migrate_is_idempotent_on_a_loaded_lake(self):
        once = shards.read_rows(self.path)
        self.assertEqual(lifecycle.migrate_rows(copy.deepcopy(once)), once)


if __name__ == "__main__":
    unittest.main()
