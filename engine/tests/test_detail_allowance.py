import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import sweep  # noqa: E402

A, B = ("oracle", "a"), ("oracle", "b")


class DetailAllowanceTest(unittest.TestCase):
    def reads(self, allowance, board, times):
        got = 0
        with mock.patch.object(sweep, "posting_detail", return_value={"description": "x"}):
            for _ in range(times):
                if allowance.allows(board):
                    allowance.read(board, object())
                    got += 1
        return got

    def test_each_board_has_its_own_count(self):
        d = sweep.DetailAllowance({"oracle": 2})
        self.assertEqual((self.reads(d, A, 5), self.reads(d, B, 5)), (2, 2))
        self.assertFalse(d.allows(("lever", "x")))  # a platform without detail pages

    def test_the_run_stops_reading_details_when_its_time_is_used(self):
        ticks = iter(range(0, 1000, 2))  # every read takes two seconds
        d = sweep.DetailAllowance({"oracle": 15}, seconds=6, clock=lambda: next(ticks))
        self.assertEqual(self.reads(d, A, 15), 3)
        self.assertEqual(self.reads(d, B, 15), 0)

    def test_a_failed_read_still_uses_its_time(self):
        ticks = iter((0, 9))
        d = sweep.DetailAllowance({"oracle": 15}, seconds=6, clock=lambda: next(ticks))
        with mock.patch.object(sweep, "posting_detail", side_effect=OSError), self.assertRaises(OSError):
            d.read(A, object())
        self.assertFalse(d.allows(A))


if __name__ == "__main__":
    unittest.main()
