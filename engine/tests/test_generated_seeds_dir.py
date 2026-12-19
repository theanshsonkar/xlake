import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as core  # noqa: E402


class GeneratedSeedsDirTests(unittest.TestCase):
    """One rule for reading and writing the generated-seed registry: only where the setting points."""

    def _config(self):
        return type("Config", (), {"category": "fellowship"})()

    def test_unset_means_no_read_and_no_write(self):
        with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: ""}):
            self.assertIsNone(core.generated_seeds_dir())
            self.assertEqual(core.load_generated_seeds("fellowships"), ())
            with patch.object(core, "_atomic_json") as write:
                core._update_seed_health(self._config(), [{"official_url": "https://x.example/",
                                                                      "state": "dead", "reason": "http_404"}])
                write.assert_not_called()

    def _health(self, td):
        with open(os.path.join(td, "seed_health", "fellowships.json")) as fh:
            return json.load(fh)

    def test_set_dir_gets_dead_strikes(self):
        with tempfile.TemporaryDirectory() as td:
            seeds = os.path.join(td, "generated_seeds")
            os.makedirs(seeds)
            with open(os.path.join(seeds, "fellowships.json"), "w") as fh:
                json.dump([{"source_id": "hub-a", "official_url": "https://x.example/"}], fh)
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: seeds}):
                core._update_seed_health(self._config(), [{"official_url": "https://x.example/",
                                                           "state": "dead", "reason": "http_404"}])
            self.assertEqual(self._health(td)["https://x.example/"]["dead_strikes"], 1)

    def test_a_read_that_shows_the_programme_stamps_last_confirmed(self):
        with tempfile.TemporaryDirectory() as td:
            seeds = os.path.join(td, "generated_seeds")
            os.makedirs(seeds)
            with open(os.path.join(seeds, "fellowships.json"), "w") as fh:
                json.dump([{"source_id": "hub-a", "official_url": "https://x.example/"},
                           {"source_id": "hub-b", "official_url": "https://y.example/"}], fh)
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: seeds}):
                core._update_seed_health(self._config(), [
                    {"official_url": "https://x.example/", "state": "needs_confirmation", "checked_at": "2026-12-19T08:00:00+00:00"},
                    {"official_url": "https://y.example/", "state": "non_actionable", "checked_at": "2026-12-19T08:00:00+00:00"}])
            health = self._health(td)
            self.assertEqual(health["https://x.example/"]["last_confirmed"], "2026-12-19T08:00:00+00:00")
            self.assertIsNone(health["https://y.example/"]["last_confirmed"])  # no programme shown: the hub alone keeps it


if __name__ == "__main__":
    unittest.main()
