"""Plain date, status and money sentences of programme pages: the kinds read, and what must not match."""
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as core  # noqa: E402
from categories import programme_enrich as enrich  # noqa: E402
from core import opportunity_text as ot  # noqa: E402
from core import level_proof, strong_facts  # noqa: E402

TODAY = date(2026, 12, 25)


def windows(text):
    return ot.detect_applicant_windows(text, TODAY)


def status(text):
    return ot.classify_status(text, windows(text), TODAY, True, None)


def spans(text):
    return [(w["start"], w["end"]) for w in windows(text) if not w.get("opening_only")]


def deadlines(text):
    return [w["end"] for w in windows(text) if w.get("deadline_cue")]


class LabelledWindowTests(unittest.TestCase):
    def test_labelled_windows(self):
        for text, start, end in (
                ("Application Window: December 7, 2026-February 1, 2027.", date(2026, 12, 7), date(2027, 2, 1)),
                ("Application window: 12/14/2026 \u2013 02/05/2027.", date(2026, 12, 14), date(2027, 2, 5)),
                ("Submit Applications through the NSF ETAP System (https://etap.nsf.gov/) from 16 November, 2026 "
                 "until 31 January, 2027.", date(2026, 11, 16), date(2027, 1, 31))):
            with self.subTest(text=text):
                self.assertEqual(spans(text), [(start, end)])
                self.assertEqual(status(text), "open")

    def test_a_passed_window_is_a_passed_round(self):
        self.assertEqual(status("Application window: December 15, 2025 \u2013 February 7, 2026."), "closed")

    def test_a_page_slip_is_not_read(self):
        for text in ("Application window: 12/16/2027 - 2/15/2027.",
                     "Submit Applications through the system from 16 November, 2025 until 31 January, 2027.",
                     "Applications: Open 12/16/2027 - 2/15/2027."):
            with self.subTest(text=text):
                self.assertEqual(spans(text), [])
                self.assertEqual(status(text), "non_actionable")


class LettersBesideTheApplicationTests(unittest.TestCase):
    def test_application_deadline_that_names_letters(self):
        for text, day in (
                ("All application materials (including letters of recommendation) are due by February 15, 2027.",
                 date(2027, 2, 15)),
                ("For full consideration, applications and recommendation letters are due Sat, Feb 6, 2027.",
                 date(2027, 2, 6)),
                ("Applications (including reference letters) should be submitted by April 1, 2026.", date(2026, 4, 1))):
            with self.subTest(text=text):
                self.assertEqual(deadlines(text)[:1], [day])

    def test_a_letters_deadline_stays_out(self):
        for text in ("Letters of recommendation are due by February 15, 2027.",
                     "Your two reference letters are due March 1, 2027.",
                     "Recommendation letters for applications are due by March 1, 2027."):
            with self.subTest(text=text):
                self.assertEqual(deadlines(text), [])


class DeadlineWordingTests(unittest.TestCase):
    def test_deadlines(self):
        for text, day in (
                ("Application Due: January 29, 2027.", date(2027, 1, 29)),
                ("Submit your application by Friday, February 5, 2027, at 8:59 p.m. Pacific Time.", date(2027, 2, 5)),
                ("Applications will be accepted at the site: https://etap.nsf.gov/award/1/opportunity/2 through "
                 "Feb. 19, 2027.", date(2027, 2, 19))):
            with self.subTest(text=text):
                self.assertEqual(deadlines(text), [day])
                self.assertEqual(status(text), "open")
        self.assertEqual(status("Applications must be completed by April 1, 2026."), "closed")

    def test_not_deadlines(self):
        for text in ("A portal to submit your application is expected to open by Jan 1, 2027.",
                     "Students must have completed two courses by April 1, 2027.",
                     "Submit your application by mail to the office."):
            with self.subTest(text=text):
                self.assertEqual(deadlines(text), [])

    def test_a_range_stays_a_range(self):
        self.assertEqual(status("Applications will be accepted January 18 through March 15, 2027."), "opening_soon")


class OpeningTests(unittest.TestCase):
    def test_application_opens_label(self):
        text = "Application Opens: Jan. 1, 2027."
        self.assertEqual([(w["start"], w.get("opening_only")) for w in windows(text)], [(date(2027, 1, 1), True)])
        self.assertEqual(status(text), "opening_soon")

    def test_a_passed_opening_day_is_not_opening_soon(self):
        text = ("The application portal will open on December 15th, 2026. Applications Due: February 15, 2027.")
        self.assertEqual(status(text), "open")
        month = "Applications for the 2027 REU will open in November. Application Deadline: February 2, 2027."
        self.assertEqual(status(month), "open")

    def test_an_opening_still_ahead_stays(self):
        self.assertEqual(status("Applications will open on January 15th, 2027. Application Deadline: February 2, 2027."),
                         "opening_soon")
        self.assertEqual(ot._lexical_status("The application portal will open on January 15th, 2027.", TODAY)[0],
                         "opening_soon")

    def test_accepted_beginning_a_day_just_passed(self):
        self.assertEqual(status("Applications for the 2027 REU Program will be accepted via the portal beginning "
                                "December 14, 2026."), "open")
        self.assertEqual(status("Applications for Summer 2026 will be accepted beginning November 15, 2025."),
                         "non_actionable")

    def test_a_yearless_autumn_close_is_before_its_summer(self):
        text = "Applications for the Summer 2027 Program are NOW OPEN and will close on December 1."
        self.assertEqual(deadlines(text), [date(2026, 12, 1)])
        self.assertEqual(status(text), "closed")

    def test_notifications_are_no_rolling_applications(self):
        self.assertFalse(ot.states_rolling("Decision notifications are on a rolling basis."))


class NotRunningTests(unittest.TestCase):
    def test_closed(self):
        for text in ("ATTENTION: We will not be running the REU in summer 2027, but hope to return in summer 2028",
                     "We will not be offering our REU program in 2027.",
                     "This REU Program will not be taking applications for 2027.",
                     "We are currently not accepting applications this year.",
                     "Applications open to students at U.S. institutions. (Applications closed). Explore."):
            with self.subTest(text=text):
                self.assertEqual(ot._lexical_status(text, TODAY)[0], "closed")

    def test_not_closed(self):
        for text in ("If we are not running the program in summer 2027, we will say so here.",
                     "We will not be taking applications for 2027 from international students.",
                     "We will not be offering housing in summer 2027.",
                     "We are not accepting applications for summer 2027 until January.",
                     "We were not running the REU in summer 2021.",
                     "We will not be running the REU in summer 2025."):
            with self.subTest(text=text):
                self.assertIsNone(ot.not_running_quote(text, TODAY))


class WeeklyMoneyTests(unittest.TestCase):
    def test_the_week_is_kept(self):
        for text in ("Participants will receive a stipend ($700/week), lodging and travel.",
                     "Participants will receive a stipend of $700/week.",
                     "Participants receive a weekly stipend of $700.",
                     "Participants will receive a stipend of $700/wk."):
            with self.subTest(text=text):
                shown, usd, _quote = enrich.extract_funding(text)
                self.assertEqual(shown, "$700 stipend per week")
                self.assertIsNone(usd)
                self.assertEqual(enrich.normalise_funding(shown)["funding_period"], "week")

    def test_something_else_weekly_is_no_weekly_stipend(self):
        shown = enrich.extract_funding("Fellows receive a $6,000 stipend and attend weekly seminars.")[0]
        self.assertEqual(shown, "$6,000 stipend")

    def test_strong_facts_drop_an_amount_without_its_period(self):
        page = "Participants receive a stipend of $700/wk."
        self.assertIsNone(strong_facts._only_amount(page, "$700 stipend"))
        self.assertEqual(strong_facts._only_amount(page, "$700 stipend per week"), page)

    def test_a_reu_site_is_for_undergraduates_when_its_page_names_the_programme(self):
        def level(origin, page):
            row = strong_facts.apply({"official_url": "https://x.edu/reu", "official_evidence": {}},
                                     page, "strong", origin)
            judged = level_proof.judge(row, "Summer site", ["undergrad"] if row.get("levels") else [])
            return row.get("levels"), (row["official_evidence"].get("level") or {}).get("quote"), judged.levels
        page = "Our Research Experience for Undergraduates site studies corals."
        self.assertEqual(level("nsf_reu_lead", page),
                         (["undergraduate"], "Research Experience for Undergraduates", ["undergrad"]))
        self.assertEqual(level("nsf_reu_lead", "Apply to our REU site."), (["undergraduate"], "REU", ["undergrad"]))
        self.assertEqual(level("nsf_reu_lead", "Graduate students may apply."), (None, None, []))
        self.assertEqual(level("research_found", page), (None, None, []))


class SourceLineBreakTests(unittest.TestCase):
    def test_a_line_break_in_the_source_is_a_space(self):
        self.assertEqual(core._text("<p>Wednesday, February\n      10, 2027.</p>")[0], "Wednesday, February 10, 2027.")


if __name__ == "__main__":
    unittest.main()
