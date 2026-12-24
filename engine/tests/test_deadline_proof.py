"""A served deadline is proven by its own quote: one test per rule (offline)."""
import unittest
from datetime import date

from core import deadline_proof as dp
from pipeline import rowshape

URL = "https://example.org/award"
DAY = date(2027, 3, 31)


class States(unittest.TestCase):
    def test_proven_in_other_languages_and_forms(self):
        for quote in ("Apply by March 31, 2027.", "Aanmelden kan tot 31 maart 2027", "bis zum 31. März 2027",
                      "Anmeldeschluss 31.3.2027", "Registration ends: 2027-03-31T18:30:00+00:00", "Apply by March 31"):
            self.assertEqual(dp.judge(DAY, quote), dp.PROVEN, quote)

    def test_a_period_is_no_deadline_though_another_sentence_speaks_of_applications(self):
        for quote in ("Spring Term: March 1st - March 31st. Mentee applications open on the platform in January.",
                      "The internship ends March 31. Apply online."):
            self.assertEqual(dp.judge(DAY, quote), dp.OTHER_SUBJECT, quote)
        for quote in ("Spring Term: March 1st - March 31st. Applications close March 31.",
                      "Spring term. Apply by March 31.", "Application period: March 1 - March 31."):
            self.assertEqual(dp.judge(DAY, quote), dp.PROVEN, quote)

    def test_quote_without_the_date_or_with_another_year(self):
        for quote in ("Apply now", "Report Submission Deadline: 31 March 2026Results Declaration."):
            self.assertEqual(dp.judge(DAY, quote), dp.UNSHOWN, quote)

    def test_question_is_no_proof(self):
        self.assertEqual(dp.judge(DAY, "What if I miss the March 31 deadline?"), dp.QUESTION)

    def test_events_own_day_is_no_deadline(self):
        span = (date(2027, 3, 30), date(2027, 3, 31))
        self.assertEqual(dp.judge(DAY, "March 30-31, 2027", event=span), dp.EVENT_DATE)
        self.assertEqual(dp.judge(DAY, "Apply by March 31, 2027", event=span), dp.PROVEN)

    def test_a_date_about_something_else(self):
        for quote in ("The mentorship term ends March 31, 2027.", "Results announced on March 31, 2027."):
            self.assertEqual(dp.judge(DAY, quote), dp.OTHER_SUBJECT, quote)

    def test_programme_dates_beside_an_apply_button(self):
        self.assertEqual(dp.judge(DAY, "Apply Now. January 20 - March 31. Join us underground."), dp.OTHER_SUBJECT)
        self.assertEqual(dp.judge(DAY, "Application timeline: January 20 - March 31, 2027"), dp.PROVEN)

    def test_long_quote_keeps_the_sentence_with_the_date(self):
        quote = "How to apply. " * 40 + "Application deadline 31 March 2027. More text."
        self.assertEqual(dp.excerpt(DAY, quote, None, 300), "Application deadline 31 March 2027.")

    def test_window_that_opens_and_closes(self):
        self.assertEqual(dp.judge(DAY, "Applications will be open from 15 January to 31 March 2027."), dp.PROVEN)

    def test_the_first_proving_quote_is_chosen(self):
        items = [{"quote": "Apply now"}, {"quote": "Apply by March 31, 2027"}]
        self.assertEqual(dp.choose(DAY, items), (items[1], dp.PROVEN))
        self.assertEqual(dp.choose(DAY, items[:1]), (None, dp.UNSHOWN))


class Served(unittest.TestCase):
    def hackathon(self, start, end, period, **evidence):
        return {"record_type": "hackathon", "hackathon_id": URL, "title": "Example Hack 2027", "official_url": URL,
                "start_date": start, "end_date": end, "registration_deadline": end,
                "official_evidence": dict({"submission_period_dates": period}, **evidence)}

    def test_sprint_submission_period_is_the_event(self):
        std = rowshape.to_standard(self.hackathon("2027-04-10", "2027-04-11", "Apr 10 - 11, 2027",
                                                  event_dates={"quote": "April 10-11, 2027", "url": URL}))
        self.assertIsNone(std["deadline"])

    def test_long_submission_window_closes_on_its_last_day(self):
        std = rowshape.to_standard(self.hackathon("2027-03-01", "2027-04-11", "Mar 01 - Apr 11, 2027"))
        self.assertEqual(std["deadline"], "2027-04-11")
        self.assertEqual(std["proof"]["quote"], "Submission period: Mar 01 - Apr 11, 2027")

    def test_a_dotted_date_is_not_a_phone_number(self):
        quote = "Submission deadline: 02.02.2027 17:00 CET."
        self.assertEqual(rowshape.scrub(quote), quote)


if __name__ == "__main__":
    unittest.main()
