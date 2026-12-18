import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.opportunity_text import _quote_with  # noqa: E402

TEXT = ("Behavioral Health Workforce Scholarship Program. State Program Applications. "
        "The Massachusetts Part-Time Grant program gives need-based awards to part-time undergraduates.")


class OfficialPageQuote(unittest.TestCase):
    def test_sentence_naming_the_programme_wins_over_menu_items(self):
        q = _quote_with(TEXT, ("program",), prefer_relevant=True, name="Massachusetts Part-Time Grant")
        self.assertTrue(q.startswith("The Massachusetts Part-Time Grant"))

    def test_without_name_first_candidate_as_before(self):
        self.assertEqual(_quote_with(TEXT, ("program",), prefer_relevant=True),
                         "Behavioral Health Workforce Scholarship Program.")

    def test_name_with_only_kind_words_changes_nothing(self):
        self.assertEqual(_quote_with(TEXT, ("program",), prefer_relevant=True, name="Scholarship Program"),
                         "Behavioral Health Workforce Scholarship Program.")


if __name__ == "__main__":
    unittest.main()
