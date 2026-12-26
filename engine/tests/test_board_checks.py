"""core.board_checks: one state per board, its transitions, due dates, ordering and the file."""
import datetime
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import board_checks as bc  # noqa: E402

TODAY = datetime.date(2026, 12, 26)


def record(state, days_ago=0):
    return {"state": state, "checked_at": (TODAY - datetime.timedelta(days=days_ago)).isoformat()}


class TransitionTest(unittest.TestCase):
    def _enters(self, event):
        for before in [None] + [record(s, 100) for s in bc.STATES]:
            self.assertEqual(bc.transition(before, event, TODAY), record(event), (before, event))

    def test_empty(self):
        self._enters(bc.EMPTY)

    def test_dead(self):
        self._enters(bc.DEAD)

    def test_no_tech(self):
        self._enters(bc.NO_TECH)

    def test_blocked(self):
        self._enters(bc.BLOCKED)

    def test_flagged(self):
        self._enters(bc.FLAGGED)

    def test_admitted_is_forgotten(self):
        for before in [None] + [record(s) for s in bc.STATES]:
            self.assertIsNone(bc.transition(before, bc.ADMITTED, TODAY))

    def test_failures_leave_the_record_alone(self):
        for event in ("read_failed", "rate_limited", "deferred", "covered"):
            self.assertIsNone(bc.transition(None, event, TODAY))
            old = record(bc.DEAD, 90)
            self.assertEqual(bc.transition(old, event, TODAY), old)

    def test_apply_does_not_change_the_input(self):
        before = {"lever:a": record(bc.DEAD, 90), "lever:b": record(bc.EMPTY, 1)}
        after = bc.apply(before, {"lever:a": bc.ADMITTED, "lever:c": bc.EMPTY}, TODAY)
        self.assertEqual(after, {"lever:b": record(bc.EMPTY, 1), "lever:c": record(bc.EMPTY)})
        self.assertIn("lever:a", before)


class DueTest(unittest.TestCase):
    def test_each_state_is_due_on_its_day(self):
        days = {bc.DEAD: 60, bc.EMPTY: 30, bc.NO_TECH: 14, bc.BLOCKED: 14, bc.FLAGGED: 30}
        self.assertEqual(bc.RECHECK_DAYS, days)
        for state, n in days.items():
            self.assertFalse(bc.is_due(record(state, n - 1), TODAY), state)
            self.assertTrue(bc.is_due(record(state, n), TODAY), state)

    def test_no_or_unreadable_record_is_due(self):
        for r in (None, {}, {"state": "other", "checked_at": TODAY.isoformat()},
                  {"state": bc.DEAD, "checked_at": "soon"}):
            self.assertTrue(bc.is_due(r, TODAY), r)


class PlanTest(unittest.TestCase):
    def test_never_checked_first_then_oldest_due_and_hinted_ahead(self):
        records = {"lever:newer": record(bc.NO_TECH, 20), "lever:older": record(bc.NO_TECH, 50),
                   "lever:waiting": record(bc.DEAD, 3)}
        order, remembered = bc.plan("lever", ["newer", "n1", "waiting", "older", "h"], records,
                                    TODAY, hinted={"h"})
        self.assertEqual(order, ["h", "n1", "older", "newer"])
        self.assertEqual(remembered, 1)

    def test_key_is_case_correct(self):
        records = {"lever:Acme": record(bc.DEAD)}
        self.assertEqual(bc.plan("lever", ["Acme", "acme"], records, TODAY), (["acme"], 1))

    def test_never_checked_order_holds_for_a_day_and_moves_between_days(self):
        tokens = ["t{}".format(i) for i in range(50)]
        first = bc.plan("lever", tokens, {}, TODAY)[0]
        self.assertEqual(first, bc.plan("lever", list(reversed(tokens)), {}, TODAY)[0])
        self.assertNotEqual(first, bc.plan("lever", tokens, {}, TODAY + datetime.timedelta(days=1))[0])


class FileTest(unittest.TestCase):
    def test_one_board_per_line_sorted_and_round_trips(self):
        records = {"lever:b": record(bc.DEAD), "ashby:a|x": record(bc.EMPTY)}
        path = os.path.join(tempfile.mkdtemp(), "board_checks.json")
        self.assertEqual(bc.load(path), {})
        bc.save(path, records)
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(lines[1].startswith('"ashby:a|x": '))
        self.assertEqual(bc.load(path), records)
        self.assertEqual(json.loads(bc.dumps({})), {})

    def test_corrupt_file_is_an_error(self):
        path = os.path.join(tempfile.mkdtemp(), "board_checks.json")
        with open(path, "w") as fh:
            fh.write("{")
        with self.assertRaises(ValueError):
            bc.load(path)


if __name__ == "__main__":
    unittest.main()
