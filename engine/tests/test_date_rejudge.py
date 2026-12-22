"""core.date_rejudge: stored programme dates judged with the current date rules."""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import date_rejudge, lifecycle  # noqa: E402
from core.opportunity_text import detect_applicant_windows  # noqa: E402

NOW = "2026-12-08T20:00:00+00:00"
TODAY = date(2026, 12, 8)


def row(quote, deadline, read="2026-12-05T11:50:00+00:00", basis="applicant_deadline_inferred_year",
        opening=None, status="opening_soon", **extra):
    r = {"record_type": "programme", "source_mechanism": "official_html", "programme_name": "P",
         "programme_id": "p", "deadline": deadline, "opening_date": opening, "programme_status": status,
         "deadline_basis": basis, "last_checked_at": read, "lifecycle": "open", "lifecycle_at": read,
         "official_url": "https://example.org/p",
         "official_evidence": {"deadline": {"quote": quote, "url": "https://example.org/p"}},
         "cycles": [{"opens": None, "deadline": deadline, "first_seen": "2026-11-13"}]}
    r.update(extra)
    return r


def run(*rows):
    return date_rejudge.rejudge_dates(list(rows), TODAY, NOW)


class TestRejudge(unittest.TestCase):
    def test_rolled_deadline_becomes_the_past_one_and_closes(self):
        r = row("Applications are rolling, apply by October 18 to be considered for our January cohort.", "2027-10-18")
        stats = run(r)
        self.assertEqual((stats["changed"], stats["closed"]), (1, 1))
        self.assertEqual(r["deadline"], "2026-10-18")
        self.assertEqual(r["date_rejudged"]["was"]["deadline"], "2027-10-18")
        self.assertEqual(r["date_rejudged"]["read_on"], "2026-12-05")
        self.assertEqual(r["cycles"], [])  # the rolled date was never a past cycle
        lifecycle.reconcile([r], TODAY, NOW)
        self.assertEqual((r["lifecycle"], r["lifecycle_reason"], r["programme_status"]),
                         ("closed", "deadline_passed", "closed"))
        self.assertTrue(stats["examples"][0].strip().startswith("P | 2027-10-18 -> 2026-10-18 (passed)"))

    def test_correct_row_unchanged(self):
        r = row("Apply by November 17.", "2026-11-17", read="2026-11-01T10:00:00+00:00")
        before = dict(r)
        self.assertEqual(run(r)["unchanged"], 1)
        self.assertEqual(r, before)

    def test_unparseable_quote_left_as_is(self):
        r = row("Applications for the next cohort open soon.", "2027-10-18")
        before = dict(r)
        self.assertEqual(run(r)["unparsed"], 1)
        self.assertEqual(r, before)

    def test_hand_verified_row_follows_its_record(self):
        for extra in ({"verification_basis": "manual"}, {"verification_basis": "auto_reconfirmed"},
                      {"source_mechanism": "manual-verification"}):
            r = row("Deadline: November 30.", "2027-11-30", **extra)
            stats = run(r)
            self.assertEqual(stats["checked"], 0)
            self.assertEqual(r["deadline"], "2027-11-30")

    def test_listing_closed_and_predicted_rows_skipped(self):
        listing = row("Deadline: November 30.", "2027-11-30", listing_id="nsp")
        closed = row("Deadline: November 30.", "2027-11-30", lifecycle="closed")
        stats = run(listing, closed)
        self.assertEqual(stats["skipped"], {"listing": 1, "closed": 1})
        self.assertEqual((listing["deadline"], closed["deadline"]), ("2027-11-30", "2027-11-30"))

    def test_stated_year_in_quote_wins(self):
        r = row("Application deadline: November 30, 2027.", "2027-11-30", basis="applicant_deadline")
        self.assertEqual(run(r)["unchanged"], 1)
        self.assertEqual(r["deadline"], "2027-11-30")

    def test_year_from_the_page_wins(self):
        # Not inferred at parse: the page stated 2027 near the quote; same quote, same rule.
        r = row("Deadline: November 30.", "2027-11-30", basis="applicant_deadline")
        self.assertEqual(run(r)["page_year"], 1)
        self.assertEqual(r["deadline"], "2027-11-30")

    def test_older_than_120_days_still_rolls_to_next_year(self):
        r = row("Apply by: August 1.", "2027-08-01", read="2026-12-05T10:00:00+00:00")
        self.assertEqual(run(r)["unchanged"], 1)  # passed 126 days before the read
        self.assertEqual(r["deadline"], "2027-08-01")

    def test_read_date_anchors_the_rule_not_today(self):
        # Read on 2026-07-01 the date was ahead (2026-10-18): the stored next-year date is
        # rolled, and the current-cycle one is earlier.
        r = row("Apply by October 18.", "2027-10-18", read="2026-07-01T10:00:00+00:00")
        run(r)
        self.assertEqual(r["deadline"], "2026-10-18")
        # Read long after the date (> 120 days) the next year's date is the current cycle.
        r = row("Apply by October 18.", "2027-10-18", read="2027-03-01T10:00:00+00:00")
        self.assertEqual(run(r)["unchanged"], 1)

    def test_dates_never_move_later(self):
        # A stale read date that would now place the date later never revives a row.
        r = row("Apply by October 18.", "2026-10-18", read="2027-03-01T10:00:00+00:00")
        stats = run(r)
        self.assertEqual(stats["later"], 1)
        self.assertEqual(r["deadline"], "2026-10-18")

    def test_window_moves_into_the_current_cycle_and_opens(self):
        r = row("Application Period: November 1 – February 10", "2028-02-10", basis="application_window",
                opening="2027-11-01", lifecycle="upcoming")
        stats = run(r)
        self.assertEqual((stats["changed"], stats["closed"]), (1, 0))
        self.assertEqual((r["opening_date"], r["deadline"], r["programme_status"]), ("2026-11-01", "2027-02-10", "open"))
        lifecycle.reconcile([r], TODAY, NOW)
        self.assertEqual(r["lifecycle"], "open")

    def test_window_explained_by_a_page_year_left(self):
        r = row("Application period: August 3 – September 3.", "2027-09-03", basis="application_window",
                opening="2027-08-03")
        self.assertEqual(run(r)["page_year"], 1)
        self.assertEqual(r["deadline"], "2027-09-03")

    def test_past_tense_closed_beats_a_page_year(self):
        r = row("Applications closed on Wednesday, 2 December at 14:00 PM Eastern Time.", "2027-12-02",
                read="2026-12-08T00:03:00+00:00", basis="applicant_deadline")
        stats = run(r)
        self.assertEqual((stats["changed"], stats["closed"]), (1, 1))
        self.assertEqual(r["deadline"], "2026-12-02")

    def test_idempotent(self):
        r = row("Apply by: December 1.", "2027-12-01", read="2026-12-06T05:00:00+00:00")
        run(r)
        self.assertEqual(r["deadline"], "2026-12-01")
        self.assertEqual(run(r)["unchanged"], 1)

    def test_summary_line(self):
        stats = run(row("Apply by October 18.", "2027-10-18"), row("x", "2027-01-01", listing_id="l"))
        line = date_rejudge.summary_line("fellowships", stats).splitlines()[0]
        self.assertEqual(line, "rejudge_dates category=fellowships checked=1 changed=1 reordered=0 closed=1 not_deadline=0 "
                               "unchanged=0 page_year=0 unparsed=0 later=0 other_programme=0 skipped: listing=1")


class TestCueRules(unittest.TestCase):
    def _windows(self, text, today=TODAY, page_year=None):
        return [(w["start"], w["end"]) for w in detect_applicant_windows(text, today, page_year)]

    def test_closed_deadline_never_after_the_read(self):
        text = "Applications for the 2027 World Fellows program have closed. Applications closed on Wednesday, 2 December."
        self.assertEqual(self._windows(text)[0], (date(2026, 12, 2), date(2026, 12, 2)))
        # A future-tense or extended deadline keeps the page's year.
        self.assertEqual(self._windows("The 2027 call. The deadline was extended to December 20.")[0],
                         (date(2027, 12, 20), date(2027, 12, 20)))

    def test_page_year_used_only_where_the_quote_has_none(self):
        self.assertEqual(self._windows("Deadline: November 30.", page_year=2027)[0], (date(2027, 11, 30),) * 2)
        self.assertEqual(self._windows("Deadline: November 30, 2026.", page_year=2027)[0], (date(2026, 11, 30),) * 2)

    def test_day_dash_month_is_a_date(self):
        self.assertEqual(self._windows("Deadline is 3-Feb every year.", date(2026, 12, 5))[0], (date(2027, 2, 3),) * 2)
        self.assertEqual(self._windows("Deadline: 15-Mar-2027.")[0], (date(2027, 3, 15),) * 2)

    def test_date_first_timeline_one_line_per_cell(self):
        text = "Important dates\n30th November 2026:\nApplication last date:\n10th December 2026:\nScreening Test."
        self.assertEqual(self._windows(text), [(date(2026, 11, 30),) * 2])
        text = "January 15, 2027:\nApplication deadline:\nFebruary 19, 2027:\nAcceptance decision."
        self.assertEqual(self._windows(text), [(date(2027, 1, 15),) * 2])
        # Label-first blocks keep the date after the cue.
        text = "Applications Open. Aug 28. Applications close. Sep 26. Decisions & Onboarding."
        self.assertEqual(self._windows(text, date(2026, 8, 1))[0], (date(2026, 8, 28), date(2026, 9, 26)))
        text = "Opens\n1 March 2027.\nApplication deadline: 15 March 2027.\nResults."
        self.assertEqual(self._windows(text), [(date(2027, 3, 15),) * 2])

    def test_whole_year_range_is_not_a_window(self):
        nims = ("Up to 90 consecutive calendar days for selected applicants, within the fiscal year "
                "following the application period (April 1 to March 31).")
        self.assertEqual(self._windows(nims, date(2026, 12, 7)), [])
        self.assertEqual(self._windows("Application period: July 1 – June 30, 2027."), [])
        self.assertEqual(self._windows("Fiscal year: application period May 1 - June 30."), [(date(2027, 5, 1), date(2027, 6, 30))])
        # An ordinary window (under ~330 days) stays.
        self.assertEqual(self._windows("Application Period: November 1 – February 10", date(2026, 12, 5)),
                         [(date(2026, 11, 1), date(2027, 2, 10))])

    def test_fiscal_year_label_is_not_a_window(self):
        self.assertEqual(self._windows("Application period for the financial year (May 1 - June 30)."), [])

    def test_academic_year_span_does_not_pin_one_year(self):
        uncf = ("Scholarship of the Month 2026-2027 Dr. Erogers Hykes Scholarship provides one-time scholarships. "
                "Deadline: November 30 Remember")
        self.assertEqual(self._windows(uncf, date(2026, 12, 5)), [(date(2026, 11, 30),) * 2])  # passed <= 120 days
        self.assertEqual(self._windows("AY 2026-27 programme. Apply by November 30.", date(2026, 12, 5)),
                         [(date(2026, 11, 30),) * 2])
        # Passed > 120 days ago: rolls to next year only while that stays inside the span.
        self.assertEqual(self._windows("AY 2026–27 programme. Apply by August 1.", date(2026, 12, 5)),
                         [(date(2027, 8, 1),) * 2])
        self.assertEqual(self._windows("2025/26 programme. Apply by August 1.", date(2026, 12, 5)),
                         [(date(2026, 8, 1),) * 2])
        # A single stated year still wins.
        self.assertEqual(self._windows("The 2027 programme. Apply by November 30.", date(2026, 12, 5)),
                         [(date(2027, 11, 30),) * 2])
        # An ISO date is not a span.
        self.assertEqual(self._windows("Updated 2026-12-01. Apply by November 30.", date(2026, 12, 5)),
                         [(date(2026, 11, 30),) * 2])

    def test_rejudge_clears_a_whole_year_range(self):
        # NIMS: the fiscal-year sentence is never an applicant window; the stored window it
        # gave under an older rule is cleared, not kept (a re-read with no dates keeps it).
        r = row("Up to 90 consecutive calendar days for selected applicants, within the fiscal year following the "
                "application period (April 1 to March 31).", "2028-03-31", read="2026-12-07T13:10:02+00:00",
                basis="application_window", opening="2027-04-01")
        self.assertEqual(run(r)["not_deadline"], 1)
        self.assertEqual((r["opening_date"], r["deadline"]), (None, None))
        self.assertEqual(r["date_rejudged"]["why"], "year_period")


class TestCloseStoredAsOpening(unittest.TestCase):
    CLOSE = "Apply now. Applications are now open and will close on 25 January 2027 at 1400 UK time."

    def one(self, quote, **extra):
        r = row(quote, None, basis="application_window", opening="2027-01-25", cycles=[], **extra)
        stats = date_rejudge.rejudge_openings([r], TODAY, NOW)
        return stats["moved"], r

    def test_moves_to_the_deadline_and_opens(self):
        moved, r = self.one(self.CLOSE, lifecycle="upcoming")
        self.assertEqual((moved, r["deadline"], r["opening_date"], r["programme_status"]), (1, "2027-01-25", None, "open"))
        self.assertEqual(r["date_rejudged"]["was"]["opening_date"], "2027-01-25")
        lifecycle.reconcile([r], TODAY, NOW)
        self.assertEqual(r["lifecycle"], "open")
        self.assertEqual(date_rejudge.rejudge_openings([r], TODAY, NOW)["moved"], 0)

    def test_real_openings_and_out_of_scope_rows_stay(self):
        for quote, extra in (("Applications open 25 January 2027. Apply now.", {}),
                             ("Application period: 25 January 2027 to 28 February 2027.", {}),
                             (self.CLOSE, {"lifecycle": "closed"}), (self.CLOSE, {"verification_basis": "manual"})):
            moved, r = self.one(quote, **extra)
            self.assertEqual((moved, r["opening_date"], r["deadline"]), (0, "2027-01-25", None), quote)


if __name__ == "__main__":
    unittest.main()
