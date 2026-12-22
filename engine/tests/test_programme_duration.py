import unittest

from categories import programme_enrich as pe
from core import aggregators


class DurationTest(unittest.TestCase):
    def test_history_and_age_are_not_durations(self):
        for text in (
            "For 30 years the programme has supported founders.",
            "We have been running this accelerator for over 25 years.",
            "The travel awards have run for the past 5 years.",
            "Over the last 5 years, fellows have published widely.",
            "The school brings together 25 years of research in astrophysics.",
            "Fellows are typically 24-45 years old at the start of the term.",
        ):
            self.assertIsNone(pe.extract_duration(text), text)

    def test_stated_tenure_is_read(self):
        for text, want in (
            ("The fellowship lasts 2 years.", "2 years"),
            ("This is a 3-year PhD programme.", "3 years"),
            ("Funding is provided for up to 5 years.", "5 years"),
            ("The duration of the award is 4 years.", "4 years"),
            ("Fellows join a 10-week summer research programme.", "10 weeks"),
            ("The appointment is for 2 years of funding.", "2 years"),
        ):
            self.assertEqual(pe.extract_duration(text), want, text)

    def test_stored_values_longer_than_any_award_are_not_served(self):
        self.assertIsNone(pe.plausible_duration("30 years"))
        self.assertIsNone(pe.plausible_duration("24-45 years"))
        self.assertEqual(pe.plausible_duration("5 years"), "5 years")
        self.assertEqual(pe.plausible_duration("12 months"), "12 months")


class ThirdPartyListTest(unittest.TestCase):
    def test_degree_guides_are_not_official_pages(self):
        for url in ("https://www.computerscience.org/scholarships-overview",
                    "https://www.edumed.org/resources/summer-research-opportunities"):
            self.assertTrue(aggregators.is_aggregator_url(url), url)


if __name__ == "__main__":
    unittest.main()
