"""sync_d1: a job or internship that was never served is not served for the first time on a
confirmation older than its window; rows a DB already holds are left as they are."""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import sync_d1  # noqa: E402

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)
FRESH, STALE = "2026-12-20T00:00:00+00:00", "2026-11-20T00:00:00+00:00"


def op(kind, id_, checked, type_="internship"):
    return (kind, {"id": id_, "type": type_, "last_checked": checked}, {})


class HoldTest(unittest.TestCase):
    def test_only_a_new_posting_with_an_old_confirmation_is_held(self):
        plan = [op("insert", "new-fresh", FRESH), op("insert", "new-stale", STALE),
                op("insert", "new-job", STALE, "job"), op("insert", "never-checked", None),
                op("update", "served-stale", STALE), op("touch", "served", STALE),
                op("insert", "programme", STALE, "scholarship")]
        kept, held = sync_d1.hold_unconfirmed(plan, {"served-stale", "served"}, NOW)
        self.assertEqual([r["id"] for _k, r, _c in kept],
                         ["new-fresh", "served-stale", "served", "programme"])
        self.assertEqual(held, 3)

    def test_a_row_another_db_holds_still_moves(self):
        kept, held = sync_d1.hold_unconfirmed([op("insert", "moved", STALE)], {"moved"}, NOW)
        self.assertEqual((len(kept), held), (1, 0))

    def test_a_dry_run_counts_what_it_holds(self):
        rows = [{"url": "https://boards.test/j/1", "title": "Software Engineer Intern", "company_name": "Acme",
                 "lifecycle": "open", "platform": "greenhouse", "token": "acme", "is_internship": True,
                 "last_seen": STALE}]
        st = sync_d1.sync("jobs-greenhouse", None, dry_run=True, rows=rows, now=NOW, log=lambda *a: None)
        self.assertEqual((st.c["inserted"], st.c["held_unconfirmed"]), (0, 1))


if __name__ == "__main__":
    unittest.main()
