"""A date and its label in one small block are read together (block structure decides).

Pages that print each date before its label ("October 15, 2026" / "Application Opens" /
"February 15, 2027" / "Application Deadline") were read one slot off: Georgia Tech SURE
(date headings, label paragraphs) served the decision date as the deadline, APIA Scholars
(two-column date cards) served the May 31 notification date. The text extractor now pairs a
date cell with its label cell when they share a small block (a card, row or list item) or sit
in an alternating date/label run under one parent, and writes the pair label first.
"""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as core  # noqa: E402
from categories.research import research  # noqa: E402
from categories.scholarships import scholarships  # noqa: E402
from core import opportunity_text as ot  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "date_cells")
NOW = datetime(2026, 12, 9, tzinfo=timezone.utc)


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


def seed(name, url):
    return {"programme_id": "p", "source_id": "p", "programme_name": name, "organizer": "Example",
            "official_url": url}


def text(html):
    return core._text(html)[0]


class CellKindTests(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(ot.cell_kind("February 15, 2027"), "date")
        self.assertEqual(ot.cell_kind("January 15, 2027 at 11:59pm ET"), "date")
        self.assertEqual(ot.cell_kind("No later than May 31, 2027"), "date")
        self.assertEqual(ot.cell_kind("Application Deadline"), "label")
        self.assertEqual(ot.cell_kind("Decisions on or before"), "label")
        self.assertIsNone(ot.cell_kind("Application deadline: February 15, 2027"))  # labels itself
        self.assertIsNone(ot.cell_kind("2027 Dates"))
        self.assertIsNone(ot.cell_kind("Scholarship Distribution"))
        self.assertIsNone(ot.cell_kind("The application deadline is in February for all students who apply."))


class PairTextTests(unittest.TestCase):
    def test_date_heading_run_pairs_each_date_with_the_label_below(self):
        out = text(fixture("sure_headings.html"))
        self.assertIn("2027 Dates. Application Opens: October 15, 2026. Application Deadline: February 15, 2027. "
                      "Decisions on or before: April 1, 2027. 2027 Program Dates: May 23 - July 30, 2027.", out)

    def test_card_rows_pair_their_two_cells(self):
        out = text(fixture("apia_cards.html"))
        self.assertIn("APIA Scholarship application opens: November 15, 2026 at 12am ET. "
                      "APIA Scholarship application closes: January 15, 2027 at 11:59pm ET. "
                      "Scholar Notification: No later than May 31, 2027. Summer 2027. Scholarship Distribution", out)

    def test_label_first_cells_keep_their_order(self):
        out = text(fixture("label_first_cells.html"))
        self.assertIn("Application Opens: October 15, 2026. Application Deadline: February 15, 2027. "
                      "Decisions: April 1, 2027", out)
        self.assertIn("Program start: June 1, 2027", out)

    def test_lone_date_heading_is_not_paired_with_body_text(self):
        html = ("<div><h3>March 1, 2027</h3><p>Applications open soon</p><p>Read about the programme history "
                "and the people who run it.</p></div>")
        self.assertEqual(text(html), "March 1, 2027. Applications open soon. Read about the programme history "
                                     "and the people who run it.")

    def test_unrelated_neighbours_are_not_paired(self):
        # A date paragraph and a label paragraph in a long article (many units in the block).
        html = ("<article><p>Posted on March 1, 2027</p><p>Results announced</p><p>Our scholars met in Miami "
                "for the annual celebration.</p><p>More news.</p></article>")
        self.assertNotIn(": ", text(html))


class ParseTests(unittest.TestCase):
    def test_sure_date_headings(self):
        record, _ = research.parse_programme(seed("SURE Summer Undergraduate Research Experience",
                                                  "https://example.edu/sure"), fixture("sure_headings.html"), NOW)
        self.assertEqual((record["opening_date"], record["deadline"], record["programme_status"]),
                         ("2026-10-15", "2027-02-15", "open"))
        self.assertIn("Application Deadline: February 15, 2027", record["official_evidence"]["deadline"]["quote"])

    def test_apia_date_cards(self):
        record, _ = scholarships.parse_programme(seed("APIA Scholarship", "https://example.org/apia"),
                                                 fixture("apia_cards.html"), NOW)
        self.assertEqual((record["opening_date"], record["deadline"], record["programme_status"]),
                         ("2026-11-15", "2027-01-15", "open"))

    def test_label_first_cells(self):
        record, _ = research.parse_programme(seed("Summer Research Program", "https://example.edu/research"),
                                             fixture("label_first_cells.html"), NOW)
        self.assertEqual((record["opening_date"], record["deadline"], record["programme_status"]),
                         ("2026-10-15", "2027-02-15", "open"))


if __name__ == "__main__":
    unittest.main()
