"""Seed read facts (core.seed_health): owned by the category run, read by the loader and by hub-seeds."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import seed_health  # noqa: E402
from categories import programme_core as core  # noqa: E402
from categories.hub_seeds import merge_generated_seeds  # noqa: E402

URL = "https://x.example/fellowship"


def _seed(url=URL, **extra):
    seed = {"source_id": "hub-" + url.rsplit("/", 1)[-1], "programme_id": "p-" + url.rsplit("/", 1)[-1],
            "programme_name": "Useful Fellowship", "organizer": "x.example", "official_url": url,
            "allowed_path_hints": ["fellowship"], "check_cadence": "monthly"}
    seed.update(extra)
    return seed


def _obs(state, reason="", checked_at=None, url=URL):
    return {"official_url": url, "state": state, "reason": reason, "checked_at": checked_at}


class UpdateRuleTests(unittest.TestCase):
    def test_dead_read_for_a_strike_reason_adds_a_strike(self):
        for reason in ("http_404", "dns"):
            out = seed_health.update({}, [_seed()], [_obs("dead", reason)])
            self.assertEqual(out[URL]["dead_strikes"], 1, reason)

    def test_dead_read_for_another_reason_resets(self):
        out = seed_health.update({URL: {"dead_strikes": 1}}, [_seed()], [_obs("dead", "http_410")])
        self.assertEqual(out[URL]["dead_strikes"], 0)

    def test_failed_read_keeps_strikes(self):
        out = seed_health.update({URL: {"dead_strikes": 1}}, [_seed()], [_obs("failed", "timeout")])
        self.assertEqual(out[URL]["dead_strikes"], 1)

    def test_any_other_read_resets_strikes(self):
        out = seed_health.update({URL: {"dead_strikes": 3}}, [_seed()], [_obs("non_actionable")])
        self.assertEqual(out[URL]["dead_strikes"], 0)

    def test_confirming_read_stamps_last_confirmed(self):
        for state in seed_health.CONFIRMING_STATES:
            out = seed_health.update({}, [_seed()], [_obs(state, checked_at="2026-12-19T08:00:00+00:00")])
            self.assertEqual(out[URL]["last_confirmed"], "2026-12-19T08:00:00+00:00", state)
        out = seed_health.update({}, [_seed()], [_obs("non_actionable", checked_at="2026-12-19T08:00:00+00:00")])
        self.assertIsNone(out[URL]["last_confirmed"])

    def test_migration_carries_legacy_in_seed_values(self):
        legacy = _seed(dead_strikes=1, last_confirmed="2026-11-01T00:00:00+00:00")
        out = seed_health.update({}, [legacy], [_obs("dead", "http_404")])
        self.assertEqual(out[URL], {"dead_strikes": 2, "last_confirmed": "2026-11-01T00:00:00+00:00"})
        # No read this run: the legacy values are still carried over (strikes are never reset by the move).
        self.assertEqual(seed_health.update({}, [legacy], [])[URL]["dead_strikes"], 1)

    def test_health_entry_wins_over_legacy_values(self):
        legacy = _seed(dead_strikes=2, last_confirmed="2026-01-01T00:00:00+00:00")
        health = {URL: {"dead_strikes": 0, "last_confirmed": "2026-12-01T00:00:00+00:00"}}
        self.assertEqual(seed_health.facts(legacy, health), (0, "2026-12-01T00:00:00+00:00"))
        self.assertEqual(seed_health.facts(legacy, {}), (2, "2026-01-01T00:00:00+00:00"))
        self.assertEqual(seed_health.update(health, [legacy], [])[URL]["dead_strikes"], 0)

    def test_only_tracked_seeds_are_kept(self):
        other = "https://y.example/gone"
        out = seed_health.update({other: {"dead_strikes": 1}}, [_seed()], [_obs("dead", "dns", url=other)])
        self.assertEqual(list(out), [URL])

    def test_overlay(self):
        legacy = _seed(dead_strikes=2)
        self.assertNotIn("dead_strikes", seed_health.overlay(legacy, {URL: {"dead_strikes": 0}}))
        self.assertEqual(seed_health.overlay(_seed(), {URL: {"dead_strikes": 1}})["dead_strikes"], 1)
        self.assertIs(seed_health.overlay(legacy, {}), legacy)

    def test_paths_and_stems(self):
        self.assertEqual(seed_health.health_path("/r/engine/data/operations/generated_seeds", "grants"),
                         "/r/engine/data/operations/seed_health/grants.json")
        self.assertEqual(seed_health.stem_for_category("fellowship"), "fellowships")
        self.assertEqual(seed_health.stem_for_category("research"), "research")


class _Layout:
    """generated_seeds/ and seed_health/ side by side, as in data/operations."""

    def __init__(self, td):
        self.seeds = os.path.join(td, "generated_seeds")
        os.makedirs(self.seeds)
        self.health = os.path.join(td, "seed_health")

    def write_seeds(self, stem, seeds):
        path = os.path.join(self.seeds, stem + ".json")
        with open(path, "w") as fh:
            json.dump(seeds, fh)
        return path

    def write_health(self, stem, value):
        os.makedirs(self.health, exist_ok=True)
        with open(os.path.join(self.health, stem + ".json"), "w") as fh:
            json.dump(value, fh)

    def read_health(self, stem):
        with open(os.path.join(self.health, stem + ".json")) as fh:
            return json.load(fh)


class CategoryRunTests(unittest.TestCase):
    def _config(self):
        return type("Config", (), {"category": "fellowship"})()

    def test_category_run_writes_the_health_file_and_never_the_seed_file(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _Layout(td)
            path = layout.write_seeds("fellowships", [_seed(dead_strikes=1)])
            before = Path(path).read_bytes()
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: layout.seeds}):
                core._update_seed_health(self._config(), [_obs("dead", "http_404")])
            self.assertEqual(Path(path).read_bytes(), before)
            self.assertEqual(layout.read_health("fellowships")[URL]["dead_strikes"], 2)

    def test_loader_sees_the_health_file_values(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _Layout(td)
            other = "https://y.example/fellowship"
            layout.write_seeds("fellowships", [_seed(dead_strikes=1), _seed(other, dead_strikes=1)])
            layout.write_health("fellowships", {URL: {"dead_strikes": 0, "last_confirmed": None}})
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: layout.seeds}):
                loaded = {s["official_url"]: s for s in core.load_generated_seeds("fellowships")}
            self.assertNotIn("dead_strikes", loaded[URL])  # the health file wins
            self.assertEqual(loaded[other]["dead_strikes"], 1)  # no entry: the legacy value


class HubMergeReadsHealthTests(unittest.TestCase):
    NOW = datetime(2026, 10, 10, tzinfo=timezone.utc)

    def test_health_strikes_suppress_and_legacy_strikes_are_overridden(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _Layout(td)
            dead, alive = _seed("https://x.example/dead"), _seed("https://x.example/alive", dead_strikes=2)
            path = layout.write_seeds("research", [dead, alive])
            layout.write_health("research", {dead["official_url"]: {"dead_strikes": 2},
                                             alive["official_url"]: {"dead_strikes": 0}})
            merged, stats = merge_generated_seeds("research", [dead, alive], Path(path), now=self.NOW)
        self.assertEqual([m["official_url"] for m in merged], ["https://x.example/alive"])
        self.assertEqual(stats["dead_skipped"], 1)

    def test_health_last_confirmed_spares_the_hub_expiry(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _Layout(td)
            old = (self.NOW - timedelta(days=60)).isoformat()
            seed = _seed(last_seen=old)
            path = layout.write_seeds("fellowships", [seed])
            layout.write_health("fellowships", {URL: {"dead_strikes": 0,
                                                      "last_confirmed": (self.NOW - timedelta(days=2)).isoformat()}})
            merged, stats = merge_generated_seeds("fellowships", [], Path(path), now=self.NOW)
        self.assertEqual(len(merged), 1)
        self.assertEqual(stats["expired"], 0)


if __name__ == "__main__":
    unittest.main()
