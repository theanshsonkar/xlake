"""A successful read with no actionable window lists the programme only on evidence (core.listed_page)."""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories.programme_core import ProgrammeConfig, collect as core_collect, parse_programme  # noqa: E402
from core import lifecycle, listed_page  # noqa: E402

CHECKED = datetime(2026, 12, 19, 8, tzinfo=timezone.utc)
FILLER = "<p>{}</p>".format("We bring together curious people from many countries and backgrounds every year. " * 4)


def seed(name, url="https://www.example.org/programme"):
    return {"source_id": "s-" + name[:8], "programme_id": "research-" + name[:8].lower().replace(" ", "-"),
            "programme_name": name, "organizer": "Example Org", "official_url": url,
            "allowed_path_hints": [], "check_cadence": "monthly"}


def config(seeds=()):
    return ProgrammeConfig(category="research", opportunity_type="research_programme", source_registry=tuple(seeds),
                           observations_path="", verifications_path="", needs_confirmation_floor=True)


def page(title, h1, body):
    return "<html><head><title>{}</title></head><body><h1>{}</h1>{}{}</body></html>".format(title, h1, body, FILLER)


class ProgrammePageTests(unittest.TestCase):
    def test_headline_names_the_programme(self):
        self.assertEqual(listed_page.programme_page("Canada/USA Mathcamp", "Canada/USA Mathcamp", ""), "Canada/USA Mathcamp")
        self.assertEqual(listed_page.programme_page("DebConf Bursaries", "Bursaries - DebConf26", "Applying for a Bursary to DebConf"),
                         "Applying for a Bursary to DebConf")
        self.assertEqual(listed_page.programme_page("Nordic Probabilistic AI School (ProbAI)", "ProbAI — Probabilistic AI School", ""),
                         "Probabilistic AI School")

    def test_headline_without_name_or_noun_names_nothing(self):
        # A parked or hijacked domain, a VC firm's home page, a page about another subject.
        self.assertIsNone(listed_page.programme_page("Accelerator London", "SURGA11 | Daftar Simpel", "Unduh APK"))
        self.assertIsNone(listed_page.programme_page("Antler Residency", "Antler | Where Founders Go Further", "FURTHER"))
        self.assertIsNone(listed_page.programme_page("GGV NextGen Fellowship", "Notable Capital", "We Back Founders"))
        # "school" counts only when the programme's own name says school.
        self.assertIsNone(listed_page.programme_page("Example Fellowship", "Example School of Engineering", ""))

    def test_application_signal(self):
        for text in ("Applications will open on January 11!", "Who can apply?", "How to Apply.",
                     "Submit your application by the end of term.", "Applications are accepted from 20 January - 30 April."):
            self.assertTrue(listed_page.application_signal(text), text)
        for text in ("Terms and conditions apply.", "Researchers develop and apply leading edge methods.",
                     "From Fundamentals to Applications.", "Ansøg om midler til dit projekt.",
                     "We are hiring: apply now for the Senior Engineer vacancy."):
            self.assertIsNone(listed_page.application_signal(text), text)

    def test_undated_windows_and_thin_page(self):
        windows = [{"exact": False, "quote": "a"}, {"exact": True, "quote": "b"}, {"exact": False, "opening_only": True, "quote": "c"}]
        self.assertEqual([w["quote"] for w in listed_page.undated_windows(windows)], ["a"])
        self.assertTrue(listed_page.thin_page("JavaScript required"))
        self.assertFalse(listed_page.thin_page("x" * listed_page.THIN_PAGE_CHARS))


class ParseListedTests(unittest.TestCase):
    def test_named_page_with_application_signal_is_listed_never_open(self):
        s = seed("Canada/USA Mathcamp")
        record, obs = parse_programme(s, page("Canada/USA Mathcamp", "", "<p>Applications will open on January 11!</p>"),
                                      CHECKED, config=config())
        self.assertIsNotNone(record)
        self.assertEqual(record["lifecycle"], lifecycle.LISTED)
        self.assertIsNone(record["deadline"])
        self.assertIsNone(record["opening_date"])
        self.assertNotEqual(record.get("programme_status"), "open")
        self.assertEqual(record["official_evidence"]["application_signal"]["quote"], "Applications will open on January 11!")
        self.assertEqual(obs["state"], "needs_confirmation")

    def test_named_page_without_application_signal_gives_no_row(self):
        s = seed("Eastern European Machine Learning Summer School")
        record, obs = parse_programme(s, page("Home", "Eastern European Machine Learning Summer School",
                                              "<p>12-17 July 2027, Brasov. More information coming soon!</p>"),
                                      CHECKED, config=config())
        self.assertIsNone(record)
        self.assertEqual(obs["state"], "non_actionable")

    def test_unnamed_page_with_apply_gives_no_row(self):
        s = seed("Seedcamp")
        record, _ = parse_programme(s, page("Home - Investors", "By Your Side from Day One", "<p>Apply now.</p>"),
                                    CHECKED, config=config())
        self.assertIsNone(record)

    def test_yearless_window_is_evidence_text_not_a_deadline(self):
        s = seed("IEEE PES Scholarship Plus Initiative")
        record, _ = parse_programme(
            s, page("PES Scholarship Plus Initiative - IEEE PES", "PES Scholarship Plus Initiative",
                    "<p>The scholarship programme supports students.</p><p>Applications are accepted from 20 January - 30 April.</p>"),
            CHECKED, config=config())
        self.assertIsNotNone(record)
        self.assertEqual(record["lifecycle"], lifecycle.LISTED)
        self.assertIsNone(record["deadline"])
        self.assertIsNone(record["opening_date"])
        self.assertEqual(record["official_evidence"]["application_window_no_year"]["quote"],
                         "Applications are accepted from 20 January - 30 April.")
        self.assertNotIn("deadline", record["official_evidence"])

    def test_dated_window_still_decides_status(self):
        s = seed("IEEE PES Scholarship Plus Initiative")
        record, _ = parse_programme(
            s, page("PES Scholarship Plus Initiative", "PES Scholarship Plus Initiative",
                    "<p>The scholarship programme supports students.</p><p>Applications are accepted from 20 January 2027 - 30 April 2027.</p>"),
            CHECKED, config=config())
        self.assertEqual(record["deadline"], "2027-04-30")
        self.assertNotEqual(record.get("lifecycle"), lifecycle.LISTED)
        self.assertEqual(record["programme_status"], "opening_soon")


class ThinPageReadTests(unittest.TestCase):
    def collect(self, html):
        s = seed("Example Data Fellowship")
        with tempfile.TemporaryDirectory() as td, patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            result = core_collect(config([s]), fetch=lambda url: (html, url), recheck_fetch=lambda url: (200, url, "", None),
                                  checked_at=CHECKED, lake_path=os.path.join(td, "lake.json"),
                                  observations_path=os.path.join(td, "obs.json"))
        return result["observations"][0]

    def test_script_shell_is_a_failed_read(self):
        obs = self.collect("<html><head><title>Loading</title></head><body><div id='root'></div>JavaScript required</body></html>")
        self.assertEqual(obs["state"], "failed")
        self.assertIn("empty or unparsable", obs["reason"])

    def test_full_page_without_a_window_stays_a_successful_read(self):
        obs = self.collect("<html><body><h1>Our work</h1>{}</body></html>".format(FILLER))
        self.assertEqual(obs["state"], "non_actionable")


if __name__ == "__main__":
    unittest.main()
