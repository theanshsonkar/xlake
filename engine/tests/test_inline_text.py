"""Inline markup never splits a sentence in the programme page text.

Burger King Scholars printed "will be open until December 15th, </strong><strong>2026": the
page text read "December 15th,. 2026", the year was lost and the deadline was placed a year
off (labelled next cycle). Inline elements (strong, span, sup, a, ...) join their text as a
browser shows it; block elements (p, div, li, td, h1-h6, br) still separate sentences.
"""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as core  # noqa: E402
from categories.scholarships import scholarships  # noqa: E402

NOW = datetime(2026, 12, 9, tzinfo=timezone.utc)
SEED = {"programme_id": "bk", "source_id": "bk", "programme_name": "Burger King Scholars",
        "organizer": "Burger King Foundation", "official_url": "https://www.example.org/programs/scholars"}


def text(html):
    return core._text(html)[0]


def parse(body):
    html = ("<html><head><title>Burger King Scholars</title></head><body><h1>Burger King Scholars</h1>"
            "<p>The scholarship program helps high school seniors pay for college.</p>{}"
            "<p><a href='https://www.example.org/apply'>Apply now</a></p></body></html>")
    return scholarships.parse_programme(dict(SEED), html.format(body), NOW)[0]


class InlineJoinTests(unittest.TestCase):
    def test_inline_tags_join_as_rendered(self):
        self.assertEqual(text("<p>December 15th<span>,</span> 2026</p>"), "December 15th, 2026")
        self.assertEqual(text("<p>15<sup>th</sup> December 2026</p>"), "15th December 2026")
        self.assertEqual(text("<p><strong>Deadline:</strong> 1 March 2027</p>"), "Deadline: 1 March 2027")
        self.assertEqual(text("<p>until December 15th, </strong><strong>2026</strong></p>"), "until December 15th, 2026")

    def test_blocks_still_separate(self):
        self.assertEqual(text("<p>Apply now</p><p>Deadline</p>"), "Apply now. Deadline")
        self.assertEqual(text("<ul><li>One</li><li>Two</li></ul>"), "One. Two")
        self.assertEqual(text("<td>Deadline</td><td>1 March 2027</td>"), "Deadline. 1 March 2027")
        self.assertEqual(text("<p>Line one<br>Line two</p>"), "Line one. Line two")
        self.assertEqual(text("<div>A<div>B</div>C</div>"), "A. B. C")

    def test_stacked_date_badge_keeps_a_space(self):
        # Boston University UROP "Key Dates" badge: month and day are two spans with no space.
        self.assertEqual(text("<p><span>Dec.</span><span>11</span></p>"), "Dec. 11")
        self.assertEqual(text("<p><span>Dec</span><span>11</span></p>"), "Dec 11")
        self.assertEqual(text("<p><a>Home</a><a>About</a></p>"), "Home About")
        self.assertEqual(text("<p><b>A</b>pply by 1 May<b>.</b></p>"), "Apply by 1 May.")

    def test_hidden_text_stays_out(self):
        self.assertEqual(text("<p>Open <span hidden>secret</span>now<script>x()</script></p>"), "Open now")


class OrdinalYearTests(unittest.TestCase):
    def test_year_in_separate_strong(self):
        # Burger King Scholars (official scholars page, Dec 2026).
        record = parse("<p><strong>The application period for the </strong><strong>2027-2028</strong>"
                       "<strong> cycle opens on October 15th, 2026 and will be open until December 15th, </strong>"
                       "<strong>2026</strong><strong>.</strong></p>")
        self.assertEqual(record["deadline"], "2026-12-15")
        self.assertEqual(record["opening_date"], "2026-10-15")
        self.assertEqual(record["programme_status"], "open")

    def test_ordinal_suffix_in_sup(self):
        record = parse("<p>Application deadline: 15<sup>th</sup> December 2026.</p>")
        self.assertEqual(record["deadline"], "2026-12-15")

    def test_comma_in_span(self):
        record = parse("<p>Applications close on December 15th<span>,</span> 2026.</p>")
        self.assertEqual(record["deadline"], "2026-12-15")


class InstitutionDatesTests(unittest.TestCase):
    """Read whole, "Applications must be submitted electronically and <b>received by May 1</b>"
    is a full sentence: the sentence before says colleges apply, so it is not the student's date."""

    def test_institution_application_date_is_not_a_deadline(self):
        from core.opportunity_text import detect_applicant_windows
        text_ = ("The program considers applications once a year from colleges interested in becoming a "
                 "participating institution. Applications must be submitted electronically and received by May 1.")
        self.assertEqual(detect_applicant_windows(text_, NOW.date()), [])

    def test_student_deadline_next_to_institution_text_is_kept(self):
        from core.opportunity_text import detect_applicant_windows
        text_ = ("Participating institutions nominate one junior each year. The student application deadline "
                 "is February 1, 2027.")
        windows = detect_applicant_windows(text_, NOW.date())
        self.assertEqual([w["end"].isoformat() for w in windows], ["2027-02-01"])


class WholeSentenceNotApplicantTests(unittest.TestCase):
    """Sentences inline markup used to cut, now read whole, whose date is someone else's."""

    def windows(self, sentence):
        from core.opportunity_text import detect_applicant_windows
        return detect_applicant_windows(sentence, NOW.date())

    def test_holder_change_requests(self):
        # Stipendium Hungaricum FAQ: current scholarship holders' study-programme change requests.
        self.assertEqual(self.windows("The deadline for submitting the requests to Tempus Public Foundation is "
                                      "1 December (for Spring Semester) and 15 May (for Fall Semester) in every "
                                      "school year."), [])

    def test_supervisor_confirmation(self):
        # PRL summer internship: the proposed supervisor confirms by this date, not the applicant.
        self.assertEqual(self.windows("After submitting the ONLINE application form, the proposed PRL supervisor "
                                      "will receive an e-mail and will be required to submit their confirmation "
                                      "to the supervisor before the last date, 03 April 2026."), [])

    def test_host_offers(self):
        # DAAD RISE worldwide: host labs submit internship offers; students apply later.
        self.assertEqual(self.windows("Deadlines - RISE Worldwide: Submit an offer from: August 15 - "
                                      "September 30, 2026."), [])
        self.assertEqual(self.windows("Deadlines - RISE Worldwide. Submit an offer from: August 15 - "
                                      "September 30, 2026."), [])


if __name__ == "__main__":
    unittest.main()
