"""The served status reads a row's stated opening, close and wording against today (core.lifecycle.served)."""
import unittest
from datetime import date

from core import deadline_proof, lifecycle, stated_close
from core.opportunity_text import final_date, stated_closed

TODAY = date(2026, 12, 25)


class Transitions(unittest.TestCase):
    def test_every_listed_transition(self):
        self.assertEqual(lifecycle.served("open", lifecycle.OPENS_AHEAD), "upcoming")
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
    def test_will_open_on_a_day_ahead(self):
        self.assertEqual(stated_close.not_yet_open(["Applications for 2028 will open on July 15, 2027."], None, TODAY),
                         (date(2027, 7, 15),))

    def test_will_open_without_a_day(self):
        for text in ("Applications for the next cycle will open soon.", "Applications for Summer 2027 will open in winter 2026/2027."):
            self.assertEqual(stated_close.not_yet_open([text], None, TODAY), (None,))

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


class NotTheApplyingDate(unittest.TestCase):
    def test_referees_and_offers(self):
        for text, day in (("March 1, 2027: Deadline for letters of recommendation submitted through the portal.", date(2027, 3, 1)),
                          ("The deadline for accepting or declining our offer is April 15.", date(2027, 4, 15))):
            self.assertEqual(deadline_proof.judge(day, text), deadline_proof.OTHER_SUBJECT, text)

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
