"""The served status reads a row's stated opening, close and wording against today (core.lifecycle.served)."""
import unittest
from datetime import date

from core import deadline_proof, lifecycle, stated_close
from core.opportunity_text import detect_applicant_windows, ended_quote, final_date, stated_closed

TODAY = date(2026, 12, 25)


class Transitions(unittest.TestCase):
    def test_every_listed_transition(self):
        self.assertEqual(lifecycle.served("open", lifecycle.OPENS_AHEAD), "upcoming")
        self.assertEqual(lifecycle.served("open", lifecycle.OPENS_LATER), "upcoming")
        self.assertEqual(lifecycle.served("listed", lifecycle.OPENS_LATER), "upcoming")
        self.assertEqual(lifecycle.served("listed", lifecycle.OPENS_AHEAD), "upcoming")
        self.assertEqual(lifecycle.served("open", lifecycle.OLD_DATES), "recheck_due")
        self.assertEqual(lifecycle.served("upcoming", lifecycle.OLD_DATES), "recheck_due")
        self.assertEqual(lifecycle.served("open", lifecycle.SAYS_CLOSED), "recheck_due")
        self.assertEqual(lifecycle.served("open", lifecycle.NOT_YET_OPEN), "recheck_due")
        self.assertEqual(lifecycle.served("open", lifecycle.ROLLED_YEAR), "recheck_due")

    def test_other_pairs_keep_the_state(self):
        for state in lifecycle.STATES:
            for evidence in lifecycle.EVIDENCE:
                if (state, evidence) not in lifecycle.SERVED:
                    self.assertEqual(lifecycle.served(state, evidence), state)

    def test_closed_is_never_revived(self):
        for evidence in lifecycle.EVIDENCE:
            self.assertEqual(lifecycle.served("closed", evidence), "closed")

    def test_unknown_evidence_raises(self):
        with self.assertRaises(ValueError):
            lifecycle.served("open", "guess")


class Wording(unittest.TestCase):
    def test_closed_to_new_applicants(self):
        self.assertTrue(stated_closed("The program is closed to new applicants."))
        self.assertIsNone(stated_closed("The office is closed to visitors."))

    def test_no_further_calls_ends_it(self):
        self.assertTrue(ended_quote("No further calls are planned for this scheme."))
        self.assertTrue(ended_quote("No further rounds are expected."))
        self.assertIsNone(ended_quote("There are no further calls for applications this month."))

    def test_will_open_on_a_day_ahead(self):
        self.assertEqual(stated_close.not_yet_open(["Applications for 2028 will open on July 15, 2027."], None, TODAY),
                         (date(2027, 7, 15), False))

    def test_will_open_without_a_day(self):
        for text in ("Applications for the next cycle will open soon.", "Applications for Summer 2027 will open in winter 2026/2027.",
                     "Registration opening soon."):
            self.assertEqual(stated_close.not_yet_open([text], None, TODAY), (None, False), text)

    def test_will_open_in_a_period_ahead(self):
        for text in ("Applications will open in early 2027.", "This application will open again in Spring 2027."):
            self.assertEqual(stated_close.not_yet_open([text], None, TODAY), (None, True), text)
        self.assertEqual(stated_close.not_yet_open(["Applications will open in Fall 2025."], None, TODAY), (None, False))

    def test_no_signal(self):
        for text in ("Applications will open on November 1, 2026.", "Round 2 applications will open in February 2027.",
                     "Applications are now open. Next year's applications will open in May.", "Apply now."):
            self.assertIsNone(stated_close.not_yet_open([text], None, TODAY), text)

    def test_range_opening(self):
        self.assertEqual(stated_close.range_opening("Application deadline: February 15 - April 30.", date(2027, 4, 30)),
                         date(2027, 2, 15))
        self.assertIsNone(stated_close.range_opening("Summer term: February 15 - April 30.", date(2027, 4, 30)))
        self.assertIsNone(stated_close.range_opening("Application deadline: February 15 - April 30.", date(2027, 5, 1)))

    def test_new_closed_sentences(self):
        self.assertTrue(stated_closed("Applications for 2027 Fellowships have now closed."))
        self.assertTrue(stated_closed("NASA is not accepting NPP applications at this time."))
        self.assertIsNone(stated_closed("Once applications have closed, we review them."))
        self.assertIsNone(stated_closed("We are not accepting late applications at this time."))


class FinalDate(unittest.TestCase):
    def later(self, text, day):
        found = final_date(text, day, today=TODAY)
        return found and found[0]

    def test_final_over_priority(self):
        self.assertEqual(self.later("Priority Deadline: February 12, 2027. Final Deadline: March 8, 2027.", date(2027, 2, 12)),
                         date(2027, 3, 8))
        self.assertEqual(self.later("Deadlines: Priority Feb 5 \u2013 Final Mar 19.", date(2027, 2, 5)), date(2027, 3, 19))

    def test_extension(self):
        self.assertEqual(self.later("Deadline: November 2. The deadline has been extended to November 17.", date(2026, 11, 2)),
                         date(2026, 11, 17))

    def test_priority_alone_stays(self):
        self.assertIsNone(self.later("Priority deadline: January 21, 2027.", date(2027, 1, 21)))

    def test_other_final_dates_do_not_count(self):
        self.assertIsNone(self.later("Priority deadline: January 21, 2027. Final decisions: March 8, 2027.", date(2027, 1, 21)))
        self.assertIsNone(self.later("Apply by January 21, 2027. Final report: March 8, 2027.", date(2027, 1, 21)))

    def test_date_first_timetable(self):
        text = "Feb 5, 2027 Priority deadline Mar 19, 2027 Final deadline May 7, 2027 Update sent"
        self.assertIsNone(self.later(text, date(2027, 3, 19)))


class SeveralDeadlinesAYear(unittest.TestCase):
    def later(self, text, day):
        found = final_date(text, day, today=TODAY)
        return found and found[0]

    def test_the_next_one_ahead_applies(self):
        self.assertEqual(self.later("There are four deadlines each year: March 31, June 30, September 30, and December 31.",
                                    date(2027, 3, 31)), date(2026, 12, 31))
        self.assertEqual(self.later("Next deadlines December 15 and January 15.", date(2027, 12, 15)), date(2027, 1, 15))

    def test_a_window_and_the_next_one_stay(self):
        self.assertIsNone(self.later("The deadline window is open between February 1 and March 31 each year.", date(2027, 3, 31)))
        self.assertIsNone(self.later("Deadlines: March 31 and June 30.", date(2027, 3, 31)))


class DateBeforeItsLabel(unittest.TestCase):
    def test_the_final_date_is_the_one_in_front_of_the_label(self):
        found = final_date("Important dates.\nJan 14 2027 Priority Deadline.\nFeb 18 2027 Final Deadline.\nApr 1 2027 Decisions.",
                           date(2027, 1, 14), today=TODAY)
        self.assertEqual(found[0], date(2027, 2, 18))


class ResultsAndPageStamps(unittest.TestCase):
    def state(self, quote, day):
        return deadline_proof.judge(day, quote, today=TODAY, owner=("Summer Internship", "https://x.example/i"))

    def test_the_day_an_answer_comes_is_no_deadline(self):
        self.assertNotEqual(self.state("If you apply for this deadline, you should hear from us before 1st of February.",
                                       date(2027, 2, 1)), deadline_proof.PROVEN)
        self.assertEqual(self.state("Apply before 1st of February to hear from us early.", date(2027, 2, 1)),
                         deadline_proof.PROVEN)

    def years(self, text):
        return [w["end"].year for w in detect_applicant_windows(text, TODAY)]

    def test_a_recent_page_stamp_is_not_the_deadline_year(self):
        self.assertEqual(self.years("Deadline: February 1.\nApply.\nLast modified March 9, 2026, 12:42 pm"), [2027])
        self.assertEqual(self.years("Deadline: February 1.\n\u00a9 Copyright 2026 A Society"), [2027])

    def test_an_old_stamp_and_a_stated_year_stand(self):
        self.assertEqual(self.years("Deadline: February 1.\nLast modified March 9, 2023"), [2023])
        # last year's stamp read in December is nearly two years old: it still dates the page
        self.assertEqual(self.years("Deadline: February 1.\nLast modified March 9, 2025"), [2025])
        self.assertEqual(self.years("The 2026 award. Deadline: February 1."), [2026])


class NotTheApplyingDate(unittest.TestCase):
    def test_referees_and_offers(self):
        for text, day in (("March 1, 2027: Deadline for letters of recommendation submitted through the portal.", date(2027, 3, 1)),
                          ("The deadline for accepting or declining our offer is April 15.", date(2027, 4, 15))):
            self.assertEqual(deadline_proof.judge(day, text), deadline_proof.NOT_OWN, text)

    def test_application_date_beside_letters_stays(self):
        text = "The application deadline is January 5, 2027, with letters of recommendation due by January 12, 2027."
        self.assertEqual(deadline_proof.judge(date(2027, 1, 5), text), deadline_proof.PROVEN)


class Served(unittest.TestCase):
    def row(self, **extra):
        from datetime import datetime, timezone
        row = {"record_type": "programme", "category": "scholarship", "programme_id": "p", "programme_name": "Sample Award",
               "organizer": "Sample University", "official_url": "https://example.edu/award", "lifecycle": "upcoming",
               "programme_status": "upcoming", "last_checked_at": datetime.now(timezone.utc).isoformat()}
        row.update(extra)
        return row

    def test_a_cycle_long_gone_supports_no_upcoming(self):
        from pipeline import rowshape
        out = rowshape.to_standard(self.row(last_deadline="2021-02-01"))
        self.assertEqual((out["status"], out["next_cycle"]), ("recheck_due", None))

    def test_a_quoted_recurring_statement_keeps_it(self):
        from pipeline import rowshape
        out = rowshape.to_standard(self.row(last_deadline="2021-02-01",
                                            deadline_pattern={"month": 2, "day": 1, "quote": "Due every February 1."}))
        self.assertEqual(out["status"], "upcoming")


if __name__ == "__main__":
    unittest.main()


class ReaderKeepsTheFinalDate(unittest.TestCase):
    def test_a_priority_page_reads_the_final_date_and_stays_open(self):
        from datetime import datetime, timezone
        from categories import programme_core
        from categories.scholarships import scholarships
        config = next(v for v in vars(scholarships).values() if isinstance(v, programme_core.ProgrammeConfig))
        html = ("<html><head><title>Sample Scholarship</title></head><body><h1>Sample Scholarship</h1>"
                "<p>The Sample Scholarship supports students. Applications are now open.</p>"
                "<p>Priority Deadline: February 12, 2027</p><p>Final Deadline: March 8, 2027</p>"
                "<p><a href=\"/apply\">Apply now</a></p></body></html>")
        seed = {"programme_id": "s", "source_id": "s", "programme_name": "Sample Scholarship",
                "organizer": "Sample University", "official_url": "https://example.edu/scholarship"}
        record, _ = programme_core.parse_programme(seed, html, datetime(2026, 12, 25, tzinfo=timezone.utc), config=config)
        self.assertEqual((record["programme_status"], record["deadline"]), ("open", "2027-03-08"))
