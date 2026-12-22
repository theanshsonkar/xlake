"""Every hand-verified hackathon record is quote-backed, links an organiser's own page and is listed once."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core  # noqa: E402
from categories.hackathons import hackathons as hk  # noqa: E402
from core import aggregators  # noqa: E402


class HackathonHandRecordTests(unittest.TestCase):
    def setUp(self):
        self.records = hk.load_verifications()

    def test_records_are_valid_and_official(self):
        for rec in self.records:
            with self.subTest(rec["programme_id"]):
                self.assertEqual(programme_core.validate_verification(rec), (True, ""))
                self.assertFalse(aggregators.is_aggregator_url(rec["official_url"]))
                if rec.get("start_date") and rec.get("end_date"):
                    self.assertLessEqual(rec["start_date"], rec["end_date"])

    def test_ids_are_unique(self):
        ids = [rec["programme_id"] for rec in self.records]
        self.assertEqual(len(ids), len(set(ids)))

    def test_past_edition_is_not_served_as_open(self):
        rec = next(r for r in self.records if r["programme_id"] == "hackathon-cloudfest-hackathon-2027")
        row = hk.apply_verifications([], [rec], "2027-03-20T00:00:00+00:00")[0]
        self.assertNotIn(row["status"], ("open", "upcoming"))


if __name__ == "__main__":
    unittest.main()
