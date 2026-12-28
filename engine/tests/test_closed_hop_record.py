"""A followed page that says "closed" with a date but no year: the last such day, never a crash."""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core
from categories.fellowships.fellowships import FELLOWSHIP_CONFIG

URL = "https://centre.example/fellowship/apply"
SEED = {"source_id": "x", "programme_id": "x", "programme_name": "Computational Science Fellowship", "organizer": "Centre",
        "official_url": "https://centre.example/fellowship", "allowed_path_hints": [], "check_cadence": "monthly"}


class ClosedHop(unittest.TestCase):
    def record(self, deadline, window=""):
        evidence = {"deadline": {"quote": deadline, "url": URL}, "application_window": {"quote": window, "url": URL}}
        return programme_core._closed_hop_record(SEED, {"official_evidence": evidence},
                                                 datetime(2026, 12, 28, tzinfo=timezone.utc), URL, FELLOWSHIP_CONFIG)

    def test_day_without_a_year_is_the_last_one_passed(self):
        record = self.record("Applications were due February 9.", "Applications opened January 5.")
        self.assertEqual((record["programme_status"], record["opening_date"], record["deadline"]),
                         ("closed", "2026-01-05", "2026-02-09"))

    def test_stated_year_is_kept(self):
        self.assertEqual(self.record("Applications closed on February 9, 2025.")["deadline"], "2025-02-09")

    def test_no_date_no_record(self):
        self.assertIsNone(self.record("Applications are closed."))


if __name__ == "__main__":
    unittest.main()
