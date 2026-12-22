"""The hand record for Google Summer of Code states the contributor application window only."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from categories import programme_core as core  # noqa: E402
from categories.open_source import programmes  # noqa: E402

TIMELINE = "https://developers.google.com/open-source/gsoc/timeline"


# Trimmed from the official timeline page as read on 2026-12-22.
PAGE = """<p>The timeline for Google Summer of Code can shift a bit each year.</p>
<h2 id="2027_timeline">2027 Timeline</h2>
<h3>February 2 - 18:00 UTC</h3>
<ul><li>Mentoring organization application deadline</li></ul>
<h3>March 15 - 18:00 UTC</h3>
<ul><li>GSoC contributor application period begins</li></ul>
<h3>March 30 - 18:00 UTC</h3>
<ul><li>GSoC contributor application deadline</li></ul>
<h3>July 9 - 18:00 UTC</h3>
<ul><li>Midterm evaluation deadline (standard coding period)</li></ul>
<h3>November 1 - 18:00 UTC</h3>
<ul><li>Final date for all GSoC contributors to submit their final work product and final evaluation</li></ul>
"""


def gsoc():
    return next(r for r in programmes.load_verifications() if r["programme_id"] == "google-summer-of-code")


class GsocTimelineTests(unittest.TestCase):
    def test_record_carries_the_contributor_window(self):
        row = programmes.apply_verifications([], [gsoc()], "2026-12-23T00:00:00Z")[0]
        self.assertEqual(row["programme_status"], "upcoming")
        self.assertEqual((row["opening_date"], row["deadline"]), ("2027-03-15", "2027-03-30"))

    def test_date_quotes_are_contributor_application_lines_on_the_timeline(self):
        body = core._recheck_body(PAGE)
        evidence = gsoc()["official_evidence"]
        for key in ("status", "opening_date", "deadline"):
            self.assertEqual(evidence[key]["url"], TIMELINE)
            self.assertIn(core._recheck_quote(evidence[key]["quote"]), body)
        for key in ("opening_date", "deadline"):
            self.assertIn("contributor application", evidence[key]["quote"])


if __name__ == "__main__":
    unittest.main()
