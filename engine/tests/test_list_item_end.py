"""core/level_proof._LIST_ITEM_END: the end of a list item, in one pass over any text."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import level_proof  # noqa: E402


class ListItemEnd(unittest.TestCase):
    def test_the_joining_word_and_marks_become_one_stop(self):
        for text, want in (("a degree; and.", "a degree."), ("a degree , or", "a degree."), ("a degree ;", "a degree."),
                           ("a degree;and;or.", "a degree."), ("a degree", "a degree"), ("a, b and c", "a, b and c"),
                           ("a degree. and more", "a degree. and more")):
            self.assertEqual(level_proof._LIST_ITEM_END.sub(".", text), want)

    def test_a_contents_line_with_a_long_row_of_dots_is_quick(self):
        page = "To be eligible, applicants must be:\nCompany Eligibility Criteria {} 12\nStudents.".format("." * 400)
        start = time.monotonic()
        list(level_proof._candidates(page))
        self.assertLess(time.monotonic() - start, 5)


if __name__ == "__main__":
    unittest.main()
