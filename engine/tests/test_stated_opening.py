"""A stated next opening with month and year and no day ("Applications will open in January
2027"): the detector (opportunity_text.detect_stated_opening), the row's year-bound
opens_pattern, the lifecycle (open -> upcoming), the expected opening (core.cycles, never
rolled to another year), the closed -> predicted path, hand-record quotes and the finalize
re-judge of stored status quotes (date_rejudge.rejudge_stated_openings). Offline."""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as pc  # noqa: E402
from core import cycles, date_rejudge, lifecycle as L  # noqa: E402
from core.opportunity_text import detect_next_opening, detect_stated_opening  # noqa: E402

TODAY = date(2026, 12, 9)
NOW = "2026-12-09T03:00:00+00:00"
URL = "https://www.example-fellowship.org/apply"

KHS = ("The KHS application to join the 2027 cohort is now closed. "
       "The KHS application to join the 2028 cohort will open in June 2027.")
STSCI = "Applications will open in January 2027."
HFSP = "The application site will open mid-March 2027, with the following deadlines:."
REUTERS = ("Applications are now closed for Fellowships for the 2026-27 academic year. "
           "They will open again in January 2027.")
SCHWARZMAN = ("The application window for the class of 2027-2028 is now closed. The U.S. and Global "
              "application for the class of 2028-2029 will be open from April 2027 to September 2027.")


def row(quote=STSCI, **kw):
    """A crawled programme row served as open on a lexical "will open" quote."""
    r = {"record_type": "programme", "source_mechanism": "official_html", "programme_id": "p",
         "programme_name": "Example Fellowship", "organizer": "Example", "official_url": URL,
         "programme_status": "opening_soon", "deadline": None, "opening_date": None,
         "last_checked_at": "2026-12-05T11:50:00+00:00",
         "official_evidence": {"programme_status": {"quote": quote, "url": URL}},
         "lifecycle": L.OPEN, "lifecycle_at": "2026-12-05"}
    r.update(kw)
    return r


def stated(quote=STSCI, month=1, year=2027):
    return {"month": month, "day": None, "year": year, "quote": quote, "url": URL}


class DetectorTest(unittest.TestCase):
    def test_the_five_official_sentences(self):
        for text, month, quote in (
                (KHS, 6, "The KHS application to join the 2028 cohort will open in June 2027."),
                (STSCI, 1, STSCI),
                (HFSP, 3, HFSP),
                (REUTERS, 1, REUTERS),
                (SCHWARZMAN, 4, "The U.S. and Global application for the class of 2028-2029 will be open "
                                "from April 2027 to September 2027.")):
            got = detect_stated_opening(text, URL, TODAY)
            self.assertEqual(got, {"month": month, "day": None, "year": 2027, "quote": quote, "url": URL}, text)

    def test_negatives(self):
        for text in ("Applications opened in January 2026.",
                     "Applications open in January 2026.",  # a past month
                     "The fellowship begins in September 2027.",  # programme start
                     "Submit your application by 1 March 2027 and the fellowship begins in September 2027.",
                     "Results will be announced in March 2027.",
                     "Applications will open and decisions will be announced in March 2027.",
                     "Applications will open on 15 June 2027.",  # a day: the dated path
                     "Applications will open June 15, 2027.",
                     "Applications open every June.",  # recurring: detect_opens_pattern
                     "Applications open each year in June 2027.",
                     "Applications close in March 2027 and open in June 2027.",  # cue first
                     "Applications will open in June 2029."):  # far beyond the read year
            self.assertIsNone(detect_stated_opening(text, URL, TODAY), text)

    def test_without_today_no_past_check(self):
        self.assertEqual(detect_stated_opening("Applications open in January 2026.", URL)["year"], 2026)

    def test_stated_wins_over_recurring_and_recurring_is_kept_otherwise(self):
        both = detect_next_opening("Applications open every September. " + STSCI, URL, TODAY)
        self.assertEqual((both["month"], both["year"]), (1, 2027))
        only = detect_next_opening("Applications open every September.", URL, TODAY)
        self.assertEqual(only["month"], 9)
        self.assertNotIn("year", only)


class LifecycleTest(unittest.TestCase):
    def test_open_to_upcoming_when_the_page_states_a_future_opening_month(self):
        r = row(opens_pattern=stated())
        L.reconcile([r], TODAY, NOW)
        self.assertEqual(L.state(r), L.UPCOMING)

    def test_current_cycle_open_with_deadline_before_the_stated_opening_stays_open(self):
        r = row(programme_status="open", deadline="2027-01-31",
                opens_pattern=stated("Applications for the next cohort will open in June 2027.", 6))
        L.reconcile([r], TODAY, NOW)
        self.assertEqual(L.state(r), L.OPEN)

    def test_deadline_after_the_stated_opening_is_the_next_cycle(self):
        r = row(programme_status="open", deadline="2027-05-31", opens_pattern=stated("x", 3))
        L.reconcile([r], TODAY, NOW)
        self.assertEqual(L.state(r), L.UPCOMING)

    def test_passed_stated_month_leaves_the_row_open(self):
        r = row(opens_pattern=stated(month=11, year=2026))
        L.reconcile([r], TODAY, NOW)
        self.assertEqual(L.state(r), L.OPEN)

    def test_recurring_pattern_does_not_make_a_row_upcoming(self):
        r = row(opens_pattern={"month": 1, "day": None, "quote": "Applications open every January.", "url": URL})
        L.reconcile([r], TODAY, NOW)
        self.assertEqual(L.state(r), L.OPEN)


class ExpectedOpeningTest(unittest.TestCase):
    def test_upcoming_row_gains_expected_opens_and_year_bound_text(self):
        r = row(opens_pattern=stated(KHS, 6), programme_status="upcoming", lifecycle=L.UPCOMING)
        cycles.finalize([r], TODAY)
        self.assertEqual((r["expected_opens"], r["expected_opens_precision"]), ("2027-06-01", "month"))
        self.assertEqual(r["expected_opens_evidence"], {"quote": KHS, "url": URL})
        self.assertEqual(r["next_cycle_hint"], "Opens June 2027 (official page)")

    def test_expected_opening_expires_after_its_month_without_rolling(self):
        pat = stated(KHS, 6)
        self.assertEqual(cycles._pattern_opens(pat, date(2027, 5, 31)), ("2027-06-01", "month"))
        self.assertEqual(cycles._pattern_opens(pat, date(2027, 6, 1)), (None, None))
        self.assertEqual(cycles._pattern_opens(pat, date(2027, 7, 1)), (None, None))
        r = row(opens_pattern=pat, programme_status="upcoming", lifecycle=L.UPCOMING)
        cycles.finalize([r], date(2027, 7, 1))
        self.assertIsNone(r.get("expected_opens"))

    def test_year_bound_statement_is_not_recurring_evidence(self):
        self.assertIsNone(cycles.recurring_evidence(row(opens_pattern=stated()), TODAY))

    def test_closed_row_is_predicted_from_the_stated_opening_then_expires(self):
        r = row(REUTERS, programme_status="closed", lifecycle=L.CLOSED, lifecycle_reason="unknown",
                opens_pattern=stated(REUTERS, 1))
        self.assertEqual(cycles.settle_prediction(r, TODAY, NOW), ("predicted", None))
        pred = r["cycle_prediction"]
        self.assertEqual((pred["expected_opens"], pred["opens_stated_year"]), ("2027-01-01", 2027))
        self.assertTrue(cycles.statement_holds(pred))
        self.assertEqual(cycles.prediction_text(r),
                         "Predicted: next cycle opens January 2027 (official page states the next opening)")
        self.assertEqual(cycles.settle_prediction(r, date(2027, 2, 1), NOW)[0], "expired")
        self.assertEqual(L.state(r), L.CLOSED)


class ReadPathsTest(unittest.TestCase):
    def test_hand_record_quote_sets_year_bound_pattern(self):
        r = row(KHS, programme_status="upcoming", lifecycle=L.UPCOMING)
        verification = {"official_evidence": {"status": {"quote": KHS, "url": URL}}}
        pc._dates_from_verified_quote(r, verification, "upcoming", TODAY)
        self.assertEqual((r["opens_pattern"]["month"], r["opens_pattern"]["year"]), (6, 2027))

    def test_rejudge_sets_pattern_from_stored_status_quote(self):
        live, unverified = row(HFSP), row(HFSP, lifecycle=L.UNVERIFIED)
        aggregator = row(HFSP, official_evidence={"programme_status": {"quote": HFSP, "url": "https://unstop.com/x"}})
        stats = date_rejudge.rejudge_stated_openings([live, unverified, aggregator], TODAY)
        self.assertEqual((stats["set"], stats["skipped"], stats["none"]), (1, 1, 1))
        self.assertEqual(live["opens_pattern"], stated(HFSP, 3))
        self.assertNotIn("opens_pattern", unverified)
        self.assertEqual(date_rejudge.rejudge_stated_openings([live], TODAY)["unchanged"], 1)


if __name__ == "__main__":
    unittest.main()
