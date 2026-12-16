"""Status recall: more programme rows get a dated status from the official page's own words.

Rules (each with negative cases):
- a range whose year is stated only after its end ("November 1st to February 15th 2027") starts
  the year before (``opportunity_text.parse_dates``);
- "applications ... are open from <date> to <date>" is an applicant window (``_OPEN_FROM``), also
  when the applications are "for next academic year";
- "Applications: Due <date>" and "Submit(ted) before <date>" are deadline cues; appeals are not;
- "Applications are currently closed" / "Applications for the 2027 X Award are closed" is a closed
  status (``_CLOSED_PATTERNS``);
- applications (proposals, nominations) "accepted all year round" / "due on the 1st of each month"
  are rolling (``states_rolling``), never past tense, negated or about something else;
- a same-host page whose slug extends the official page's own slug of two or more words names the
  same programme (``deadline_followup.names_programme``), so the deadline follow-up can read it.
"""
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as pc  # noqa: E402
from categories.programme_core import ProgrammeConfig, collect as core_collect  # noqa: E402
from core import deadline_followup as fu  # noqa: E402
from core import lifecycle  # noqa: E402
from core import opportunity_text as ot  # noqa: E402

TODAY = date(2026, 12, 16)
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "status_recall")


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


def windows(text, today=TODAY):
    return ot.detect_applicant_windows(text, today)


def config(seed, category="fellowship"):
    return ProgrammeConfig(category=category, opportunity_type=category, source_registry=(seed,),
                           observations_path="", verifications_path="", needs_confirmation_floor=True,
                           next_cycle=True)


class RangeYearAfterTheEnd(unittest.TestCase):
    def test_start_after_the_end_is_the_year_before(self):
        found = ot.parse_dates("open from November 1st to February 15th 2027", None, TODAY)
        self.assertEqual((found[0]["start"], found[0]["end"]), (date(2026, 11, 1), date(2027, 2, 15)))

    def test_a_range_inside_one_year_is_unchanged(self):
        found = ot.parse_dates("March 1 - April 30, 2027", None, TODAY)
        self.assertEqual((found[0]["start"], found[0]["end"]), (date(2027, 3, 1), date(2027, 4, 30)))


class OpenFromWindow(unittest.TestCase):
    def test_yearless_open_from_range_is_the_current_window(self):
        text = "Applications are open from october 21st to February 7th."
        w = windows(text)
        self.assertEqual((w[0]["start"], w[0]["end"]), (date(2026, 10, 21), date(2027, 2, 7)))
        self.assertEqual(ot.classify_status(text, w, TODAY, True, None), "open")
        self.assertEqual(w[0]["quote"], text)

    def test_applications_for_next_academic_year(self):
        w = windows("The applications for next academic year are open from November 1st to February 15th 2027.")
        self.assertEqual((w[0]["start"], w[0]["end"]), (date(2026, 11, 1), date(2027, 2, 15)))

    def test_a_past_window_is_closed_never_open(self):
        text = "Applications are open from 1 March 2026 to 30 April 2026."
        w = windows(text)
        self.assertEqual(ot.classify_status(text, w, TODAY, True, None), "closed")

    def test_past_tense_is_not_the_open_from_cue(self):
        self.assertEqual(windows("Applications were open from March 1 to April 30, 2025 for the last cohort."), [])

    def test_an_exhibition_open_from_is_not_an_applicant_window(self):
        self.assertEqual(windows("The exhibition is open from 1 May to 30 June 2027."), [])

    def test_a_fiscal_year_is_still_not_a_window(self):
        self.assertEqual(windows("Academic year: September 1 to June 15."), [])
        self.assertEqual(windows("The fiscal year is open from April 1 to March 31."), [])


class LabelAndSubmitCues(unittest.TestCase):
    def test_applications_label_due(self):
        w = windows("Applications: Due February 3.")
        self.assertEqual((w[0]["end"], w[0]["deadline_cue"]), (date(2027, 2, 3), True))

    def test_other_dues_are_not_application_deadlines(self):
        self.assertEqual(windows("Reports: Due February 3."), [])
        self.assertEqual(windows("Tuition payment: due February 3."), [])

    def test_submit_before_is_a_deadline(self):
        w = windows("Submit before 13:00 CET on 8 January 2027 for an Erasmus Mundus scholarship.")
        self.assertEqual((w[0]["end"], w[0]["deadline_cue"]), (date(2027, 1, 8), True))

    def test_appeals_and_references_submitted_before_are_not(self):
        self.assertEqual(windows("All appeals must be submitted before April 9, 2027."), [])
        self.assertEqual(windows("Reference letters must be submitted before 10 January 2027."), [])
        self.assertEqual(windows("Submit before the information session on 10 January 2027."), [])


class ClosedWording(unittest.TestCase):
    def test_closed_statements(self):
        for sentence in ("Applications for the 2027 Example Award are closed.",
                         "Applications are currently closed, but we recruit annually."):
            self.assertEqual(ot._lexical_status(sentence, TODAY), ("closed", sentence))

    def test_not_closed(self):
        for sentence in ("The office is closed for the holidays.", "Applications for 2027 are not closed yet.",
                         "Applications for the 2027 programme will be closed to late entries."):
            self.assertEqual(ot._lexical_status(sentence, TODAY)[0], None, sentence)

    def test_a_dated_window_wins_over_an_old_closed_sentence(self):
        text = ("Applications for the 2026 cohort are closed. "
                "Applications are open from 1 January 2027 to 31 January 2027.")
        w = windows(text)
        self.assertEqual(ot.classify_status(text, w, TODAY, True, None), "opening_soon")

    def test_closed_page_gives_no_live_record(self):
        seed = {"source_id": "x", "programme_id": "x", "programme_name": "Example Award Scholarship",
                "organizer": "Example Foundation", "official_url": "https://award.example.org/"}
        record, observation = pc.parse_programme(seed, fixture("closed_statement.html"), NOW,
                                                 config=config(seed, "scholarship"))
        self.assertIsNone(record)
        self.assertEqual(observation["state"], "closed")
        self.assertEqual(observation["official_evidence"]["programme_status"]["quote"],
                         "Applications for the 2027 Example Award are closed.")


class RollingWording(unittest.TestCase):
    def test_always_open_statements(self):
        for sentence in ("Elevate proposals are now accepted all year round.",
                         "The nominations for the Example Fellowship are accepted throughout the year.",
                         "Applications are due on the 1st of each month.",
                         "The programme invites applicants now to apply all year round."):
            self.assertTrue(ot.states_rolling(sentence), sentence)
            self.assertEqual(ot.rolling_quote(sentence), sentence)

    def test_not_always_open(self):
        for sentence in ("Donations are accepted all year round.",
                         "Applications were accepted throughout the year until 2020.",
                         "Applications are no longer accepted all year round.",
                         "Our offices are open all year round.",
                         "Reports are due on the 1st of each month."):
            self.assertFalse(ot.states_rolling(sentence), sentence)

    def test_rolling_page_with_an_apply_link(self):
        seed = {"source_id": "e", "programme_id": "e", "programme_name": "Elevate Postdoctoral Fellowship",
                "organizer": "Example Research Network", "official_url": "https://example.org/elevate/"}
        record, _obs = pc.parse_programme(seed, fixture("rolling_proposals.html"), NOW, config=config(seed))
        self.assertEqual((record["programme_status"], record["deadline"], record["deadline_basis"]),
                         ("rolling", None, "rolling"))
        self.assertEqual(record["official_evidence"]["programme_status"]["quote"],
                         "Elevate proposals are now accepted all year round.")
        self.assertNotEqual(record.get("status_dated"), False)

    def test_rolling_wording_without_an_apply_link_is_not_rolling(self):
        seed = {"source_id": "e", "programme_id": "e", "programme_name": "Elevate Postdoctoral Fellowship",
                "organizer": "Example Research Network", "official_url": "https://example.org/elevate/"}
        html = fixture("rolling_proposals.html").replace('<a href="https://apply.example.org/elevate">Apply here</a>', "")
        record, _obs = pc.parse_programme(seed, html, NOW, config=config(seed))
        self.assertTrue(record is None or record.get("programme_status") != "rolling")


class SiblingSlug(unittest.TestCase):
    OFFICIAL = "https://commission.example.org/fellowships/research-fellowships"

    def names(self, url, official=None):
        return fu.names_programme("<title>Frequently Asked Questions</title>", url,
                                  "Example Commission Research Fellowships", "Example Commission",
                                  official or self.OFFICIAL)

    def test_a_page_extending_the_slug_is_the_same_programme(self):
        self.assertTrue(self.names("https://commission.example.org/research-fellowships-frequently-asked-questions"))

    def test_other_slugs_hosts_and_one_word_slugs_are_not(self):
        self.assertFalse(self.names("https://commission.example.org/research-grants-faq"))
        self.assertFalse(self.names("https://other.example.net/research-fellowships-faq"))
        self.assertFalse(self.names("https://aid.example.org/scholarships-faq", "https://aid.example.org/scholarships"))


class FollowupThroughTheSiblingPage(unittest.TestCase):
    SEED = {"source_id": "rf", "programme_id": "fellowship-example-rf",
            "programme_name": "Example Commission Research Fellowships", "organizer": "Example Commission",
            "official_url": "https://commission.example.org/fellowships/research-fellowships"}
    FAQ = "https://commission.example.org/research-fellowships-frequently-asked-questions"

    def run_collect(self, pages):
        def fetch(url):
            if url in pages:
                return pages[url], url
            raise AssertionError("unexpected fetch " + url)

        with tempfile.TemporaryDirectory() as td, \
                patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            result = core_collect(config(self.SEED), fetch=fetch, checked_at=NOW,
                                  lake_path=os.path.join(td, "lake.json"),
                                  observations_path=os.path.join(td, "fellowship_observations.json"),
                                  pdf_fetch=lambda url: (_ for _ in ()).throw(AssertionError(url)))
        return result["records"][0]

    def test_the_faq_deadline_makes_the_row_open_with_its_quote(self):
        record = self.run_collect({self.SEED["official_url"]: fixture("research_fellowships.html"),
                                   self.FAQ: fixture("research_fellowships_faq.html")})
        self.assertEqual(record["deadline"], "2027-01-20")
        self.assertEqual(record["official_url"], self.SEED["official_url"])
        evidence = record["official_evidence"]["deadline"]
        self.assertEqual(evidence["url"], self.FAQ)
        self.assertIn("20 January 2027", evidence["quote"])
        self.assertLessEqual(len(evidence["quote"]), 300)
        self.assertEqual(lifecycle.infer(record, TODAY), lifecycle.OPEN)

    def test_a_past_cycle_and_a_webinar_never_make_it_open(self):
        record = self.run_collect({self.SEED["official_url"]: fixture("research_fellowships.html"),
                                   self.FAQ: fixture("research_fellowships_faq_past.html")})
        self.assertNotEqual(record.get("deadline"), "2027-01-14")
        self.assertFalse(record.get("programme_status") == "open" and record.get("status_dated") is not False
                         and record.get("deadline"))
        self.assertNotEqual(lifecycle.infer(record, TODAY) if record.get("lifecycle") else None, lifecycle.OPEN)

    def test_another_programmes_dates_page_does_not_count(self):
        seed = dict(self.SEED, official_url="https://aid.example.org/programs/parttime-grant",
                    programme_name="Example Part-Time Grant", organizer="Example Office of Student Aid")
        html = ("<html><head><title>Example Part-Time Grant</title></head><body><h1>Example Part-Time Grant</h1>"
                "<p>The grant programme helps part-time undergraduate students.</p>"
                "<p><a href='/students/important-dates'>Important Dates</a></p></body></html>")
        pages = {seed["official_url"]: html,
                 "https://aid.example.org/students/important-dates": fixture("other_programme_dates.html")}

        def fetch(url):
            return pages[url], url

        with tempfile.TemporaryDirectory() as td, \
                patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            result = core_collect(config(seed, "scholarship"), fetch=fetch, checked_at=NOW,
                                  lake_path=os.path.join(td, "lake.json"),
                                  observations_path=os.path.join(td, "scholarship_observations.json"),
                                  pdf_fetch=lambda url: (_ for _ in ()).throw(AssertionError(url)))
        record = result["records"][0]
        self.assertIsNone(record.get("deadline"))
        self.assertTrue(lifecycle.is_unverified(record) or record.get("status_dated") is False)


class OpenFromPage(unittest.TestCase):
    def test_masters_page_is_open_with_the_window_quote(self):
        seed = {"source_id": "m", "programme_id": "m", "programme_name": "Example Joint Master in Photonics",
                "organizer": "Example consortium", "official_url": "https://master.example.eu/"}
        record, _obs = pc.parse_programme(seed, fixture("masters_open_from.html"), NOW,
                                          config=config(seed, "scholarship"))
        self.assertEqual((record["programme_status"], record["opening_date"], record["deadline"]),
                         ("open", "2026-10-21", "2027-02-07"))
        self.assertEqual(record["official_evidence"]["deadline"]["quote"],
                         "Applications are open from october 21st to February 7th.")


if __name__ == "__main__":
    unittest.main()
