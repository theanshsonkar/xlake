"""An apply link for something other than the programme (helping run it, housing, enrolling) is not served."""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import apply_label, opportunity_text as ot  # noqa: E402
from pipeline import rowshape  # noqa: E402


class ApplyPurpose(unittest.TestCase):
    def serve(self, href, page, label, name):
        return rowshape.programme_apply_url(href, page, label, name, None)

    def test_a_mentor_form_is_not_the_fellows_application(self):
        page = "https://www.matsprogram.org/"
        form = "https://dashboard.matsprogram.org/open/forms/mentor_expression_of_interest"
        self.assertEqual(self.serve(form, page, "Apply to mentor Summer and Autumn 2027 cohorts are open.", "MATS Fellowship"), page)
        self.assertEqual(self.serve(form, page, None, "MATS Fellowship"), page)
        self.assertEqual(self.serve(form, page, "Apply to mentor", "MATS Mentor Programme"), form)

    def test_housing_and_the_universitys_own_admissions_page(self):
        page = "https://www.auckland.ac.nz/en/study/scholarships-and-awards/find-a-scholarship/nicola-crowley.html"
        self.assertEqual(self.serve("https://www.auckland.ac.nz/en/on-campus/accommodation/how-to-apply.html", page,
                                    "How to apply", "Nicola Crowley Memorial Scholarship"), page)
        page = "https://www.uvic.ca/safa/scholarships/entrance-scholarships/women-engineering.php"
        self.assertEqual(self.serve("https://www.uvic.ca/admissions/uvic-admissions/index.php", page, "Apply",
                                    "UVic Women in Engineering and Computer Science Entrance Scholarship"), page)

    def test_a_real_application_stays(self):
        self.assertIsNone(apply_label.foreign("Apply to be a mentee", "https://apsanet.org/x/apply-to-be-a-mentee/",
                                              "https://apsanet.org/x/", "APSA Mentoring Program"))
        form = "https://x.smapply.io/prog/fellows/"
        self.assertEqual(self.serve(form, "https://x.org/fellows", "Apply now", "X Fellows"), form)

    def test_when_a_cohort_takes_place_is_not_a_deadline(self):
        text = "Summer cohort will take place from June 1st to August 20th in Berkeley and London. Apply now."
        self.assertEqual([w for w in ot.detect_applicant_windows(text, date(2026, 12, 22)) if not w.get("opening_only")], [])

    def test_a_day_and_a_time_are_not_a_range_of_days(self):
        text = ("March 15 - 18:00 UTC GSoC contributor application period begins. "
                "March 30 - 18:00 UTC GSoC contributor application deadline.")
        self.assertEqual([(d["start"], d["end"]) for d in ot.parse_dates(text, 2027)],
                         [(date(2027, 3, 15), date(2027, 3, 15)), (date(2027, 3, 30), date(2027, 3, 30))])
        self.assertEqual(ot.parse_dates("March 15 - 18, 2027")[0]["end"], date(2027, 3, 18))

    def test_a_timeline_with_the_date_before_its_label(self):
        lines = ("2027 Timeline\nFebruary 18 - 18:00 UTC\nList of accepted mentoring organizations\nMarch 15 - 18:00 UTC\n"
                 "GSoC contributor application period begins\nMarch 30 - 18:00 UTC\nGSoC contributor application deadline\n"
                 "April 20 - 18:00 UTC\nGSoC contributor proposal rankings due")
        for text in (lines.replace("UTC\n", "UTC "),):
            found = [w for w in ot.detect_applicant_windows(text, date(2026, 12, 22)) if w.get("deadline_cue")]
            self.assertEqual([w["end"] for w in found], [date(2027, 3, 30)], text)

        unclear = [w for w in ot.detect_applicant_windows(lines, date(2026, 12, 22)) if w.get("deadline_cue")]
        self.assertEqual(unclear, [])  # one line per cell does not say which date the label names


if __name__ == "__main__":
    unittest.main()
