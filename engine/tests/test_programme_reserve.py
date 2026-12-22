"""The part of the Turso day kept for programmes (core.write_ledger, TURSO_PROGRAMME_RESERVE)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import write_ledger as wl  # noqa: E402

CAP, KEEP = wl.TURSO_DAILY_CAP, wl.TURSO_PROGRAMME_RESERVE
JOBS, INTERNS = "turso:jobs-other:main", "turso:jobs-ashby:xlake-internships"
GRANTS, REF = "turso:grants:main", "turso:ref:grants"


def room(day, key, cap=CAP):
    return wl.room(wl.spent(day, key), 10 ** 9, cap, key)


class ProgrammeReserve(unittest.TestCase):
    def test_which_keys_are_postings(self):
        self.assertTrue(all(wl.is_posting(k) for k in (JOBS, INTERNS)))
        self.assertFalse(any(wl.is_posting(k) for k in (GRANTS, REF, "turso:internships-programmes:xlake-internships")))

    def test_postings_stop_before_the_reserve(self):
        self.assertEqual(room({}, JOBS), CAP - KEEP)
        self.assertEqual(room({JOBS: CAP - KEEP}, INTERNS), 0)

    def test_programmes_keep_their_reserve_after_a_day_of_job_loads_over_the_cap(self):
        day = {JOBS: 449_000}
        self.assertEqual(room(day, GRANTS), KEEP)
        self.assertEqual(room({**day, REF: 5_000}, GRANTS), KEEP - 5_000)
        self.assertEqual(room({**day, REF: KEEP}, GRANTS), 0)

    def test_programmes_may_use_the_whole_day_when_postings_do_not(self):
        self.assertEqual(room({}, GRANTS), CAP)
        self.assertEqual(room({REF: 100_000}, JOBS), CAP - 100_000)

    def test_the_two_together_never_pass_the_cap(self):
        for spent_first in (0, 30_000, KEEP, 150_000):
            jobs = room({GRANTS: spent_first}, JOBS)
            left = room({GRANTS: spent_first, JOBS: jobs}, REF)
            self.assertLessEqual(spent_first + jobs + left, CAP)

    def test_a_zero_cap_stops_both_and_d1_has_no_reserve(self):
        self.assertEqual((room({}, JOBS, 0), room({}, GRANTS, 0)), (0, 0))
        self.assertEqual(room({"d1:jobs-x:main": 90_000}, "d1:jobs-x:main", 95_000), 5_000)


if __name__ == "__main__":
    unittest.main()
