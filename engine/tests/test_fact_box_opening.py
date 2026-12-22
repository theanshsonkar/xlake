"""An opening stated in a fact box, under or above its deadline, keeps the programme from showing as open."""
import unittest
from datetime import date

from core.opportunity_text import DAY_FIRST, detect_applicant_windows


def first(text):
    w = detect_applicant_windows(text, order=DAY_FIRST)[0]
    return w["start"], w["end"], bool(w.get("opening_paired"))


class FactBoxOpening(unittest.TestCase):
    def test_under_the_deadline(self):
        self.assertEqual(first("Deadline. 01.04.2027 - 16:00. Frequency. Yearly. Opens: 01.02.2027. Amount. Salary."),
                         (date(2027, 2, 1), date(2027, 4, 1), True))

    def test_call_opens_before_the_deadline(self):
        self.assertEqual(first("Call opens: 1 February 2027. Deadline: 1 April 2027, 16:00."),
                         (date(2027, 2, 1), date(2027, 4, 1), True))

    def test_not_paired(self):
        alone = (date(2027, 4, 1), date(2027, 4, 1), False)
        for text in ("Deadline. 01.04.2027. Frequency. Yearly. Opens: 01.05.2027.",       # after the deadline
                     "Deadline. 01.04.2027. Frequency. Yearly. Opens: the main building.",  # no date
                     "Deadline. 01.04.2027. One. Two. Three. Opens: 01.02.2027.",          # too far
                     "Deadline. 01.04.2027. Exhibition opens: 01.02.2027."):               # something else opens
            self.assertEqual(first(text), alone, text)


if __name__ == "__main__":
    unittest.main()
