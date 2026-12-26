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

    def test_other_lengths_on_the_page_are_not_the_awards(self):
        for text in (
            "Students may attend any accredited U.S. 2-year community college or 4-year college or university of their choice.",
            "Planning to attend a 2- or 4-year accredited college/university or a vocational school.",
            "Be enrolled full-time at a 2- or 4-year Colorado post-secondary institution.",
            "Freshman (with one semester completed at a 2 or 4-year college) at the time of application.",
            "Applicants have legally resided in the state of Texas for the past 12 months.",
            "Employees who have worked at least 500 hours over the last 12 months.",
            "Grants are valid for 12 months from the date of the offer letter.",
            "Verification process takes 4-6 weeks from submission date.",
            "Our 10.5 weeks REU program will provide financial support.",
            "Students enrolled at a 2-year, 4-year, or graduate program may apply.",
            "However, students graduating from a 2-year program interested in transferring are eligible to apply.",
            "The background check is required for all volunteers and can take 6-8 weeks.",
            "Interns commit to a minimum of 3 weeks between June 22 and August 21.",
            "Internships can range from 3 months to one year depending on the needs.",
        ):
            self.assertIsNone(pe.extract_duration(text), text)

    def test_the_sentence_is_kept(self):
        self.assertEqual(pe.duration_statement("About us. Recipients may receive this scholarship for up to 4 years total."),
                         ("4 years", "Recipients may receive this scholarship for up to 4 years total."))

    def test_a_scholarships_length_needs_its_sentence(self):
        row = {"category": "scholarship", "duration": "4 years"}
        self.assertIsNone(pe.served_duration(row))
        quoted = dict(row, official_evidence={"duration": {"quote": "for up to 4 years"}})
        self.assertEqual(pe.served_duration(quoted), "4 years")
        other = dict(row, duration="3 months", official_evidence={"duration": {"quote": "There is a 3-month probationary period."}})
        self.assertIsNone(pe.served_duration(other))
        self.assertEqual(pe.served_duration(dict(row, category="research", duration="10 weeks")), "10 weeks")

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
