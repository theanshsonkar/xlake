"""The daily write budgets the workflows set, in effective rows written per UTC day, and the
arithmetic against the account caps (owner 2026-12-19: programme categories 15,000 a day,
hackathons 12,000, inside Turso's 300k a day). Read from the workflow files, so a change to
one number shows up here."""
import os
import re
import unittest

from core import backends, write_ledger

WF = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".github", "workflows")


def wf(name):
    with open(os.path.join(WF, name + ".yml"), encoding="utf-8") as f:
        return f.read()


def num(text, key):
    m = re.search(r"^\s+%s:\s*(\d+)" % key, text, re.M)
    return int(m.group(1)) if m else 0


PROGRAMME = {"fellowships": "fellowships", "scholarships": "scholarships", "grants": "grants",
             "research": "research", "startup": "startup"}
MULT = int(backends.DEFAULT_MULTIPLIER)
# Sweep legs (sweep.yml case table): jobs-DB budget B + internships-DB budget BI, in D1 rows, x multiplier.
SWEEP_D1_PER_DAY = 29_000 + 23_300


def daily(name):
    t = wf(name)
    return num(t, "turso_max_writes") * max(1, num(t, "d1_runs_per_day"))


class DailyBudgetTest(unittest.TestCase):
    # Scholarships: 50,000 (and 15,000 for reference docs) until 2026-12-24 while the university portal awards land
    # (owner 2026-12-20); 15,000 / 5,000 again afterwards. Change both numbers here together with the workflow.
    SCHOLARSHIPS_TEMPORARY = (50_000, 15_000)

    def test_programme_categories_get_15000_turso_rows_a_day(self):
        for name in PROGRAMME:
            self.assertEqual(daily(name), self.SCHOLARSHIPS_TEMPORARY[0] if name == "scholarships" else 15_000, name)
        self.assertEqual(num(wf("scholarships"), "turso_ref_max_writes"), self.SCHOLARSHIPS_TEMPORARY[1])

    def test_hackathons_get_12000_a_day_over_four_runs(self):
        self.assertEqual(daily("hackathons"), 12_000)
        self.assertEqual(num(wf("hackathons"), "d1_runs_per_day"), 4)

    def test_internship_programmes_pool_and_open_source(self):
        self.assertEqual(num(wf("internships-programmes"), "turso_max_internship_writes"), 15_000)
        self.assertIn("'36000'", wf("open-source"))  # the old 12,000 x 3, now explicit

    def test_community_stays_on_d1_and_is_bounded(self):
        t = wf("community")
        self.assertEqual(num(t, "d1_max_writes"), 10_000)
        self.assertNotIn("turso_max_writes", t)
        self.assertIn("xlake-community", backends.PINNED_D1)

    def test_programme_runs_may_take_an_hour(self):
        # Scholarships holds about 17,800 rows since the university portals: collect and finalize take about an
        # hour on their own, so that run may take two.
        for name in list(PROGRAMME) + ["hackathons", "community", "open-source", "internships-programmes"]:
            self.assertEqual(num(wf(name), "timeout"), 120 if name == "scholarships" else 60, name)

    def test_the_worst_case_sum_is_known_and_the_ledger_cap_is_the_stop(self):
        programmes = sum(daily(n) for n in PROGRAMME) + daily("hackathons") + 36_000 + 15_000
        ref = 7 * 5_000 + self.SCHOLARSHIPS_TEMPORARY[1]  # reference docs: eight categories on Turso (community's are on D1)
        sweeps = SWEEP_D1_PER_DAY * MULT
        total = sweeps + programmes + ref
        self.assertEqual((sweeps, programmes, ref), (156_900, 138_000 + 35_000, 40_000 + 10_000))
        # Only if every pool of every job is spent on one day: over the cap by under 85k while the temporary
        # scholarships numbers hold (under 40k normally); real use is far lower and the ledger cap is the stop.
        self.assertLess(total - write_ledger.TURSO_DAILY_CAP, 85_000)
        # 300k a day x 31 days stays inside Turso's 10M a month
        self.assertLess(write_ledger.TURSO_DAILY_CAP * 31, 10_000_000)

    def test_d1_side_worst_case_fits_its_cap(self):
        d1 = 10_000 + 5_000 + 4 * 2_000  # community opportunities, its reference docs, crawler pages
        d1 += 4_000  # the ledger's own rows for Turso chunks (2 each), generously
        self.assertLess(d1, write_ledger.ACCOUNT_DAILY_CAP - 60_000)


if __name__ == "__main__":
    unittest.main()
