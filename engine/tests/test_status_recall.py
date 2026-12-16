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
from core import programme_site  # noqa: E402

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

    def test_closed_page_gives_a_closed_record(self):
        seed = {"source_id": "x", "programme_id": "x", "programme_name": "Example Award Scholarship",
                "organizer": "Example Foundation", "official_url": "https://award.example.org/"}
        record, observation = pc.parse_programme(seed, fixture("closed_statement.html"), NOW,
                                                 config=config(seed, "scholarship"))
        self.assertEqual((record["programme_status"], record["lifecycle"]), ("closed", lifecycle.CLOSED))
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


def collect_one(seed, pages, category="fellowship"):
    """``collect`` of one seed over ``pages`` ({url: html}); robots allowed, no PDFs."""
    def fetch(url):
        if url in pages:
            return pages[url], url
        raise RuntimeError("http_404")

    with tempfile.TemporaryDirectory() as td, \
            patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
        result = core_collect(config(seed, category), fetch=fetch, checked_at=NOW,
                              lake_path=os.path.join(td, "lake.json"),
                              observations_path=os.path.join(td, "x_observations.json"),
                              pdf_fetch=lambda url: (_ for _ in ()).throw(RuntimeError("http_404")))
    return result["records"][0] if result["records"] else None


class ProgrammeSite(unittest.TestCase):
    CNE = "Erasmus Mundus scholarships: Chemical Nano-Engineering (CNE)"
    CNE_ORG = "CNE consortium (Erasmus Mundus Joint Master, European Commission)"

    def test_rules(self):
        self.assertEqual(programme_site.programme_site("master-cne.eu", self.CNE, self.CNE_ORG, "scholarship"),
                         "degree_acronym")
        self.assertEqual(programme_site.programme_site("www.gatescambridge.org", "Gates Cambridge Scholarship",
                                                       "Gates Cambridge Trust", "scholarships"), "run_together")

    def test_not_a_programme_site(self):
        # a bare acronym may be the organisation; another programme's acronym; a grant; a company
        self.assertIsNone(programme_site.programme_site("iisc.ac.in", "IISc Research Fellowship (IISC)",
                                                        "Indian Institute of Science", "fellowship"))
        self.assertIsNone(programme_site.programme_site("master-abc.eu", self.CNE, self.CNE_ORG, "scholarship"))
        self.assertIsNone(programme_site.programme_site("master-cne.eu", self.CNE, self.CNE_ORG, "grant"))
        self.assertIsNone(programme_site.programme_site("packard.org", "Packard Fellowships",
                                                        "David and Lucile Packard Foundation", "fellowship"))

    def test_one_same_programme_check_for_followup_and_info_hops(self):
        official = "https://master-cne.eu/"
        url = "https://master-cne.eu/index.php/application-information"
        self.assertTrue(fu.same_programme_url(url, official, self.CNE, self.CNE_ORG, "scholarship"))
        self.assertTrue(fu.names_programme("<title>Application Information</title>", url, self.CNE, self.CNE_ORG,
                                           official, "scholarship"))
        seed = {"programme_name": self.CNE, "organizer": self.CNE_ORG, "official_url": official}
        self.assertTrue(pc._hop_page_matches_seed(seed, url, "<p>Application information</p>", "scholarship"))
        # an organisation's front page: every page on it is not the programme's
        self.assertFalse(fu.same_programme_url("https://www.packard.org/grantees/funding-opportunties/",
                                               "https://www.packard.org/", "Packard Fellowships",
                                               "David and Lucile Packard Foundation", "fellowship"))

    def test_cne_homepage_seed_reads_its_application_page(self):
        seed = {"source_id": "cne", "programme_id": "scholarship-emjm-cne", "programme_name": self.CNE,
                "organizer": self.CNE_ORG, "official_url": "https://master-cne.eu/"}
        record = collect_one(seed, {"https://master-cne.eu/": fixture("cne_home.html"),
                                    "https://master-cne.eu/index.php/application-information":
                                        fixture("cne_application.html")}, "scholarship")
        self.assertEqual((record["opening_date"], record["deadline"]), ("2026-11-01", "2027-02-15"))
        self.assertEqual(record["official_evidence"]["deadline"]["url"],
                         "https://master-cne.eu/index.php/application-information")
        self.assertEqual(lifecycle.infer(record, TODAY), lifecycle.OPEN)


class StatedNextOpening(unittest.TestCase):
    SEED = {"source_id": "s", "programme_id": "scholarship-example-scholars", "programme_name": "Example Scholars",
            "organizer": "Example Scholars", "official_url": "https://scholars.example.org/"}

    def stated(self, text):
        return pc.stated_next_opening(text, self.SEED, TODAY)

    def test_future_opening_of_this_programme(self):
        found = self.stated("The application for the class of 2028-2029 will be open from April 2027 to September 2027.")
        self.assertEqual((found["month"], found["year"]), (4, 2027))
        self.assertTrue(self.stated("Applications for Example Scholars will open in March 2027."))

    def test_negative_openings(self):
        for text in ("The application for the class of 2027-2028 was open from April 2026 to September 2026.",
                     "Applications will open in April 2026.",                  # past
                     "Applications will open in December 2026.",               # this month: not ahead
                     "Applications for the Summer School will open in March 2027.",  # another programme
                     "Registration for the information webinar will open in January 2027.",
                     "Applications for the Example Scholars alumni event will open in March 2027."):
            self.assertIsNone(self.stated(text), text)

    def test_undated_page_stating_the_next_opening_is_upcoming_never_open(self):
        sentence = "The application for Example Scholars will be open from March 2027 to May 2027."
        html = fixture("scholars_home.html").replace("</body>", "<p>{}</p></body>".format(sentence))
        record, observation = pc.parse_programme(self.SEED, html, NOW, config=config(self.SEED, "scholarship"))
        self.assertEqual((record["programme_status"], record["deadline"], record["opening_date"]),
                         ("upcoming", None, None))
        self.assertEqual(record["lifecycle"], lifecycle.UPCOMING)
        self.assertEqual(lifecycle.infer(record, TODAY), lifecycle.UPCOMING)
        self.assertEqual(record["official_evidence"]["next_opening"]["quote"], sentence)
        self.assertEqual(observation["state"], "actionable")
        # The older lexical "will open" path is upcoming through lifecycle too, never open.
        html = fixture("scholars_home.html").replace(
            "</body>", "<p>Applications for Example Scholars will open in March 2027.</p></body>")
        record, _obs = pc.parse_programme(self.SEED, html, NOW, config=config(self.SEED, "scholarship"))
        self.assertEqual(lifecycle.infer(record, TODAY), lifecycle.UPCOMING)

    def test_past_or_other_programme_opening_stays_unverified(self):
        for sentence in ("Applications for Example Scholars opened in March 2026.",
                         "Applications for the Summer School will open in March 2027."):
            html = fixture("scholars_home.html").replace("</body>", "<p>{}</p></body>".format(sentence))
            record, _obs = pc.parse_programme(self.SEED, html, NOW, config=config(self.SEED, "scholarship"))
            self.assertEqual(record.get("lifecycle"), lifecycle.UNVERIFIED, sentence)
            self.assertNotIn(record.get("programme_status"), ("upcoming", "opening_soon", "open"), sentence)

    def test_closed_page_with_next_opening_is_upcoming(self):
        record, _obs = pc.parse_programme(self.SEED, fixture("admissions_closed_next.html"), NOW,
                                          config=config(self.SEED, "scholarship"))
        self.assertEqual((record["programme_status"], record["lifecycle"]), ("upcoming", lifecycle.UPCOMING))
        self.assertIn("now closed", record["official_evidence"]["programme_status"]["quote"])
        self.assertIn("April 2027", record["official_evidence"]["next_opening"]["quote"])

    def test_closed_page_with_a_past_opening_stays_closed(self):
        html = fixture("admissions_closed_next.html").replace("April 2027 to September 2027", "April 2026 to September 2026")
        record, _obs = pc.parse_programme(self.SEED, html, NOW, config=config(self.SEED, "scholarship"))
        self.assertEqual(record["lifecycle"], lifecycle.CLOSED)

    def test_followup_promotes_the_admissions_page_as_upcoming(self):
        record = collect_one(self.SEED, {"https://scholars.example.org/": fixture("scholars_home.html"),
                                         "https://scholars.example.org/admissions/":
                                             fixture("admissions_closed_next.html")}, "scholarship")
        self.assertEqual(record["programme_status"], "upcoming")
        self.assertEqual(record["official_url"], self.SEED["official_url"])
        self.assertEqual(record["official_evidence"]["next_opening"]["url"], "https://scholars.example.org/admissions/")
        self.assertEqual(lifecycle.infer(record, TODAY), lifecycle.UPCOMING)


class DeadlineIsNotAnOpening(unittest.TestCase):
    def test_faq_deadline_sets_no_opening_date(self):
        seed = {"source_id": "rf", "programme_id": "rf", "programme_name": "Example Commission Research Fellowships",
                "organizer": "Example Commission",
                "official_url": "https://commission.example.org/research-fellowships-frequently-asked-questions"}
        record, _obs = pc.parse_programme(seed, fixture("research_fellowships_faq.html"), NOW, config=config(seed))
        self.assertEqual((record["deadline"], record["opening_date"]), ("2027-01-20", None))

    def test_a_labelled_opening_is_kept(self):
        seed = {"source_id": "w", "programme_id": "w", "programme_name": "Example Winter Fellowship",
                "organizer": "Example Lab", "official_url": "https://lab.example.org/winter-fellowship"}
        html = ("<h1>Example Winter Fellowship</h1><p>The fellowship programme for students.</p>"
                "<p>Applications open on 10 January 2027 and close on 10 February 2027.</p>")
        record, _obs = pc.parse_programme(seed, html, NOW, config=config(seed))
        self.assertEqual((record["opening_date"], record["deadline"]), ("2027-01-10", "2027-02-10"))


if __name__ == "__main__":
    unittest.main()
