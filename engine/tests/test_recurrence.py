"""A closed programme that states it comes round again is served as upcoming, never open."""
import json
import unittest
from datetime import date, datetime, timezone

from categories import programme_core
from categories.programme_enrich import is_discontinued
from core import cycles, lifecycle
from pipeline import rowshape
from core.opportunity_text import classify_status, curated_opening, detect_applicant_windows, detect_recurrence, ended_quote, official_opening_quote, stops_recurring

TODAY = date(2026, 12, 22)
NOW = "2026-12-22T00:00:00+00:00"
URL = "https://example.org/fellowship"


def closed_row(**extra):
    row = {"record_type": "programme", "category": "fellowship", "programme_id": "fellowship-x",
           "programme_name": "X Fellowship", "official_url": URL, "programme_status": "closed",
           "lifecycle": lifecycle.CLOSED, "official_evidence": {}}
    row.update(extra)
    return row


def statement(quote, **extra):
    return dict({"quote": quote, "url": URL}, **extra)


class DetectRecurrence(unittest.TestCase):
    def test_recurs(self):
        for quote in (
            "Applications are currently closed, but we recruit annually.",
            "We accept proposals once annually.",
            "The application is open annually from early April to mid-October.",
            "CFR awards eight to ten fellowships each year.",
            "One to two fellowships are awarded each year.",
            "70 fellowships are awarded annually.",
            "We welcome application submissions from prospective fellows and hosts on an annual call "
            "cycle running from fall throughout winter.",
        ):
            self.assertEqual(detect_recurrence(quote), quote, quote)

    def test_one_off_money_events_and_past_years(self):
        for quote in (
            "The 2026 call for applications is now closed.",
            "Applications closed for 2026.",
            "Fellows receive a stipend of $50,000 each year.",
            "Fellows participate in an Annual Global Good Fund Summit each spring.",
            "Partners offer additional scholarships and every year, some go unfilled.",
            "Annual Reports.",
            "The fellowship begins in September and lasts for twelve months.",
        ):
            self.assertIsNone(detect_recurrence(quote), quote)

    def test_ended_wins(self):
        for text in (
            "We are no longer accepting applications for the Banting Postdoctoral Fellowships program. "
            "70 fellowships are awarded annually.",
            "The Vanier Canada Graduate Scholarships is no longer accepting applications.",
        ):
            self.assertTrue(stops_recurring(text), text)
            self.assertIsNone(detect_recurrence(text))
        self.assertFalse(stops_recurring("We are no longer accepting applications for the 2027 fellowships."))

    def test_discontinued_is_about_the_programme(self):
        self.assertFalse(is_discontinued("Open to students in their final year of study."))
        self.assertFalse(is_discontinued("The application period has ended."))
        self.assertFalse(is_discontinued("The program will not run in 2023-24."))
        self.assertTrue(is_discontinued("The current CIFellows cycle has ended. There are no plans to accept more."))
        self.assertTrue(is_discontinued("This is the final cohort."))

    def test_curated_opening_keeps_the_day(self):
        found = curated_opening("The 2027 call is scheduled to open on 7 April 2027.", URL)
        self.assertEqual((found["year"], found["month"], found["day"]), (2027, 4, 7))
        found = curated_opening("Applications will reopen in August of 2027.", URL)
        self.assertEqual((found["year"], found["month"], found["day"]), (2027, 8, None))
        self.assertIsNone(curated_opening("Next competition opens 2028.", URL))


class ClosedToUpcoming(unittest.TestCase):
    def settle(self, row):
        cycles.record(row, TODAY)
        return cycles.settle_prediction(row, TODAY, NOW)

    def test_one_past_cycle_and_a_stated_opening(self):
        row = closed_row(deadline="2026-09-09")
        cycles.attach_recurrence(row, statement("The 2027 call is scheduled to open on 7 April 2027.",
                                                checked_on="2026-12-22"))
        self.assertEqual(self.settle(row)[0], "predicted")
        cycles.apply_prediction(row, TODAY)
        self.assertEqual(lifecycle.state(row), lifecycle.UPCOMING)
        self.assertIsNone(row["deadline"])
        self.assertEqual(row["last_deadline"], "2026-09-09")
        self.assertEqual((row["expected_opens"], row["expected_deadline"]), ("2027-04-07", "2027-09-09"))

    def test_statement_alone_gives_no_date(self):
        row = closed_row(recurrence=statement("We recruit annually for applications."))
        self.assertEqual(self.settle(row)[0], "predicted")
        cycles.apply_prediction(row, TODAY)
        self.assertEqual((row["expected_deadline"], row.get("expected_opens"), row.get("deadline")),
                         (None, None, None))
        self.assertIn("Runs again", row["next_cycle_hint"])
        # A later closed read keeps it; a statement gone from the page withdraws it.
        lifecycle.transition(row, lifecycle.SEEN_CLOSED, NOW)
        self.assertEqual(self.settle(row)[0], "kept")
        del row["recurrence"]
        self.assertEqual(self.settle(row)[0], "withdrawn")
        self.assertEqual(lifecycle.state(row), lifecycle.CLOSED)

    def test_stays_closed(self):
        said = "We recruit annually for applications."
        ended = {"programme_status": statement("The final call of X closed on October 1st 2024.")}
        for row in (
            closed_row(deadline="2026-09-09"),  # past year only
            closed_row(recurrence=statement(said), official_evidence=ended),
            closed_row(recurrence=statement(said), discontinued=True),
            closed_row(recurrence=statement(said), last_deadline="2020-01-01"),  # stale page
            closed_row(recurrence=statement(said, checked_on="2025-01-01")),  # check lapsed
            closed_row(recurrence={"quote": said, "url": "https://devpost.com/x"}),
        ):
            self.assertIsNone(self.settle(row)[0], row)
            self.assertEqual(lifecycle.state(row), lifecycle.CLOSED)


class CuratedList(unittest.TestCase):
    def test_entries_are_complete(self):
        with open(programme_core.RECURRENCE_PATH) as handle:
            entries = json.load(handle)
        for programme_id, entry in entries.items():
            self.assertTrue(entry["url"].startswith("https://"), programme_id)
            self.assertIsNone(ended_quote(entry["quote"]), programme_id)
            self.assertLessEqual(len(entry["quote"]), 300)
            date.fromisoformat(entry["checked_on"])

    def test_applies_to_a_hand_verified_closed_row(self):
        row = closed_row(programme_id="fellowship-msca-postdoctoral", deadline="2026-09-09")
        programme_core._attach_curated_recurrence([row], "fellowship", TODAY)
        cycles.record(row, TODAY)
        self.assertEqual(cycles.settle_prediction(row, TODAY, NOW)[0], "predicted")


class PageReader(unittest.TestCase):
    def test_a_closed_page_keeps_its_recurrence_sentence(self):
        from categories.fellowships import fellowships
        seed = {"source_id": "x", "programme_id": "fellowship-x", "programme_name": "X Fellowship",
                "organizer": "X Foundation", "official_url": URL}
        html = ("<h1>X Fellowship</h1><p>Applications are now closed.</p>"
                "<p>Each year we select 20 fellows.</p>")
        record, _ = programme_core.parse_programme(seed, html, datetime(2026, 12, 22, tzinfo=timezone.utc),
                                                   config=fellowships.FELLOWSHIP_CONFIG)
        self.assertEqual(record["recurrence"]["quote"], "Each year we select 20 fellows.")


class ServedText(unittest.TestCase):
    def test_a_row_with_no_expected_date_is_served_with_the_pages_sentence(self):
        said = "The application window is now closed and will reopen in late 2027."
        row = closed_row(recurrence=statement(said, checked_on="2026-12-22"))
        self.assertEqual(cycles.settle_prediction(row, date(2026, 12, 22))[0], "predicted")
        served = rowshape.to_standard(row)
        self.assertEqual((served["status"], served["deadline"]), ("upcoming", None))
        self.assertIn(said, served["next_cycle"])


class TimetableRowOpening(unittest.TestCase):
    def test_the_whole_label_of_a_timetable_row_is_read(self):
        for quote, opens in (
            ("March 15 - 18:00 UTC GSoC contributor application period begins", True),
            ("March 15 GSoC contributor application period begins", True),
            ("March 15 - 18:00 UTC GSoC contributor application deadline", False),
            ("March 15 - 18:00 UTC Mentoring organization application period ends", False),
            ("March 15 - 18:00 UTC GSoC contributor coding officially begins", False),
        ):
            self.assertEqual(bool(official_opening_quote(quote, "2027-03-15")), opens, quote)


class OneDayLabelledAsTheClose(unittest.TestCase):
    TODAY = date(2026, 12, 22)

    def test_the_close_is_the_deadline_not_the_opening(self):
        for quote, close in (
            ("Apply now. Applications are now open and will close on 25 January 2027 at 1400 UK time.", date(2027, 1, 25)),
            ("Apply now. Applications close on Monday 11 January 2027 at 12 noon.", date(2027, 1, 11)),
            ("Applications are open until January 15, 2027.", date(2027, 1, 15)),
            ("Please complete an application form by Monday 3rd May 2027. Apply Now.", date(2027, 5, 3)),
        ):
            window = detect_applicant_windows(quote, self.TODAY)[0]
            self.assertTrue(window.get("deadline_cue"), quote)
            self.assertEqual(window["end"], close)
            self.assertEqual(classify_status(quote, [window], self.TODAY, True, URL), "open" if "now open" in quote or "are open" in quote else "opening_soon")

    def test_a_fee_day_an_award_notice_and_an_opening_are_not(self):
        for quote in (
            "Apply now!. Fees. The fee for the module is 999 (Early Bird Registration Fee) if paid by 1st April 2027.",
            "Award notification for those who have completed by March 1st 2027. Apply now.",
            "Apply now. Applications open 7 January 2027.",
        ):
            self.assertFalse(any(w.get("deadline_cue") for w in detect_applicant_windows(quote, self.TODAY)), quote)


class CuratedPredictionIsStable(unittest.TestCase):
    def test_every_curated_statement_gives_the_same_state_on_the_next_run(self):
        with open(programme_core.RECURRENCE_PATH) as handle:
            statements = json.load(handle)
        for programme_id, said in statements.items():
            row = closed_row(programme_id=programme_id)
            cycles.attach_recurrence(row, said)
            first = cycles.settle_prediction(row, date(2026, 12, 22))[0]
            cycles.attach_recurrence(row, said)
            self.assertEqual(cycles.settle_prediction(row, date(2026, 12, 23))[0], "kept" if first == "predicted" else None, programme_id)

    def test_it_ends_once_the_statement_is_too_old(self):
        said = statement("They will reopen on January 1st, 2028.", checked_on="2026-12-22")
        row = closed_row()
        cycles.attach_recurrence(row, said)
        self.assertEqual(cycles.settle_prediction(row, date(2026, 12, 22))[0], "predicted")
        self.assertIn(cycles.settle_prediction(row, date(2028, 3, 1))[0], ("expired", "withdrawn"))


if __name__ == "__main__":
    unittest.main()
