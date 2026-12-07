"""A hackathon's deadline is only a stated registration/submission deadline. Event
dates (MLH lists only those) stay in start_date/end_date: the row is served with no
deadline while the event is ahead and closes when it ends."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories.hackathons.hackathons import merge_hackathons, normalize_mlh  # noqa: E402
from core import lifecycle  # noqa: E402
from pipeline import publish_supabase as ps, rowshape  # noqa: E402
from pipeline import deadline_audit as da  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixtures", "hackathons")
CHECKED_AT = "2026-08-21T00:00:00+00:00"


def mlh_row():
    with open(os.path.join(FIXTURES, "mlh_rich.html")) as handle:
        rows = {r["title"]: r for r in normalize_mlh(handle.read(), CHECKED_AT)}
    return rows["HackPrix Season 3"]  # event 2026-09-13 .. 2026-09-14


def merge(rows, lake_rows, now, today):
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "lake.json")
        with open(path, "w") as handle:
            json.dump(lake_rows, handle)
        return merge_hackathons(rows, {"mlh"}, path, now=now, today=today)


class HackathonEventDatesTests(unittest.TestCase):
    def test_event_end_is_not_the_deadline(self):
        row = mlh_row()
        self.assertIsNone(row["deadline"])
        self.assertIsNone(row["registration_deadline"])
        self.assertEqual((row["start_date"], row["end_date"]), ("2026-09-13", "2026-09-14"))

    def test_served_without_deadline_while_event_ahead(self):
        merged = merge([mlh_row()], [], "2026-08-21T00:00:00+00:00", date(2026, 8, 21))
        row = merged[0]
        self.assertTrue(lifecycle.is_live_state(row))
        self.assertTrue(ps.is_serving(row))
        self.assertIsNone(ps.quality_reason(row))
        shaped = rowshape.to_standard(row)
        self.assertIsNone(shaped["deadline"])
        self.assertIn(shaped["status"], ("open", "upcoming"))

    def test_old_lake_deadline_from_event_end_is_cleared(self):
        old = dict(mlh_row(), deadline="2026-09-14", registration_deadline="2026-09-14", deadline_basis="event_end")
        merged = merge([mlh_row()], [old], "2026-08-21T00:00:00+00:00", date(2026, 8, 21))
        self.assertEqual(len(merged), 1)
        self.assertIsNone(merged[0]["deadline"])
        self.assertIsNone(merged[0]["registration_deadline"])
        self.assertIsNone(merged[0]["deadline_basis"])

    def test_closed_after_the_event_ends(self):
        merged = merge([mlh_row()], [], "2026-09-15T00:00:00+00:00", date(2026, 9, 15))
        self.assertEqual(merged[0]["status"], "ended")
        self.assertEqual(lifecycle.reason(merged[0]), "event_ended")
        self.assertFalse(ps.is_serving(merged[0]))

    def test_audit_does_not_check_rows_without_a_deadline(self):
        merged = merge([mlh_row()], [], "2026-08-21T00:00:00+00:00", date(2026, 8, 21))
        self.assertEqual(da.audit_rows(merged, date(2026, 8, 21))["n"], 0)


if __name__ == "__main__":
    unittest.main()
