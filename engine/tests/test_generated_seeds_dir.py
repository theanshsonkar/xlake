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
                core._update_generated_dead_strikes(self._config(), [{"official_url": "https://x.example/",
                                                                      "state": "dead", "reason": "http_404"}])
                write.assert_not_called()

    def test_set_dir_gets_dead_strikes(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "fellowships.json")
            with open(path, "w") as fh:
                json.dump([{"source_id": "hub-a", "official_url": "https://x.example/"}], fh)
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: td}):
                core._update_generated_dead_strikes(self._config(), [{"official_url": "https://x.example/",
                                                                      "state": "dead", "reason": "http_404"}])
            with open(path) as fh:
                self.assertEqual(json.load(fh)[0]["dead_strikes"], 1)


if __name__ == "__main__":
    unittest.main()
