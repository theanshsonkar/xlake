"""Date rules found by the deadline audit: each test uses the official quote that was wrong.

Root causes (one class each): a nearby year that is not the deadline's, a stated weekday,
"from" inside a label, clock-time sessions, mentor/organisation dates, quotes that cannot
show whose date it is, and stored deadlines their own quote no longer backs (rejudge)."""
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories.scholarships import scholarships  # noqa: E402
from core import date_rejudge, lifecycle  # noqa: E402
from core.opportunity_text import (date_roles, detect_applicant_windows, is_quality_evidence,  # noqa: E402
                                   unbacked_deadline)

NOW = "2026-12-08T20:00:00+00:00"
TODAY = date(2026, 12, 8)


def windows(text, today):
    return [(w["start"], w["end"]) for w in detect_applicant_windows(text, today) if not w.get("opening_only")]


class NearbyYear(unittest.TestCase):
    def test_nearest_year_after_the_date_not_the_last(self):
        # DAAD RISE: no year before the deadline; the nearest after is 2026 ("December 15,
        # 2026"), not the last one in reach ("February/March 2027").
        text = ("RISE Germany deadlines. Applications:. October 15 – extenden Deadline December 2, 11:59 AM, CET). "
                "Letters of reference:. October 15 – December 15, 2026. Ranking by providers:. January 14 – 27, 2027. "
                "Announcement of RISE internship positions:. February/March 2027.")
        self.assertEqual(windows(text, date(2026, 12, 4)), [(date(2026, 12, 2),) * 2])

    def test_year_far_after_the_read_is_not_the_deadlines(self):
        # Sloan: a book's publication year two paragraphs up is not the proposal deadline's year.
        text = ("Her book will be published by Princeton University Press in 2029. Learn More. "
                "Apply. Proposals are reviewed three times per year: for a January 1, May 1 & September 1 deadline.*.")
        found = windows(text, date(2026, 12, 5))
        self.assertTrue(found)
        self.assertTrue(all(end.year <= 2027 for _, end in found), found)

    def test_next_year_still_counts(self):
        self.assertEqual(windows("The 2027 programme. Apply by November 30.", date(2026, 12, 5)),
                         [(date(2027, 11, 30),) * 2])


class StatedWeekday(unittest.TestCase):
    def test_weekday_moves_a_page_year_back(self):
        # BU UROP: "Spring 2027" names the term; Friday, December 11 is 2026's.
        text = "Spring 2027 Application Deadline. Friday, December 11 by 12:00 PM. Please Note:."
        self.assertEqual(windows(text, date(2026, 12, 5)), [(date(2026, 12, 11),) * 2])
        # UAlberta: Wednesday, August 12th is 2026's (2027-08-12 is a Thursday).
        text = ("[links are now inactive as applications for UARE Winter 2027 closed on August 12]. "
                "Deadline for student applicants is at 11:59 PM Mountain Time on Wednesday, August 12th.")
        self.assertEqual(windows(text, date(2026, 12, 5))[0], (date(2026, 8, 12),) * 2)

    def test_weekday_never_moves_a_date_forward(self):
        # CSHL: "Saturday, August 7" fits 2021 or 2027, not 2026: an old page, never next year's.
        item = date_roles("Saturday, August 7.. Applications are now open.", None, date(2026, 11, 14))[0]
        self.assertEqual(item["start"], date(2026, 8, 7))

    def test_matching_or_stated_year_unchanged(self):
        self.assertEqual(windows("Deadline: Thursday, January 14, 2027.", TODAY), [(date(2027, 1, 14),) * 2])
        self.assertEqual(windows("Deadline: Thursday, January 14.", TODAY), [(date(2027, 1, 14),) * 2])


class LabelCues(unittest.TestCase):
    def test_from_inside_a_label_is_not_an_opening(self):
        # MLH Fellowship: "Applicants from all regions" does not make January 4th an opening.
        quote = "Deadline for Applicants from all regions: January 4th, 2027"
        self.assertEqual([(d["role"], d["cue"]) for d in date_roles(quote)], [("deadline", "Deadline")])
        self.assertEqual(windows(quote, TODAY), [(date(2027, 1, 4),) * 2])
        # "from <date>" still opens a period.
        self.assertEqual(date_roles("Applications accepted from: 1 March 2027.")[0]["role"], "opening")

    def test_clock_time_range_is_a_session(self):
        # Jackie Robinson: the Q&A session on December 17 is not an application date.
        text = ("The next session is:. Thursday, December 17, from 7:00-8:00 PM ET. DROP-IN Q&A ROOM. Apply Now. "
                "September 1, 2026. Application Open. Application opens. January 14, 2027. Application Due.")
        roles = {d["start"]: d["role"] for d in date_roles(text, None, TODAY)}
        self.assertEqual(roles[date(2026, 12, 17)], "event")
        self.assertNotIn(date(2026, 12, 17), [end for _, end in windows(text, TODAY)])

    def test_mentor_and_organisation_applications_are_not_applicant_dates(self):
        # SPAR: the fellows' deadline is not the mentors' and organisations' one.
        text = "Mentor and organization applications for Spring 2027 are open until November 30."
        self.assertEqual(windows(text, date(2026, 12, 4)), [])


class QuoteShowsWhoseDate(unittest.TestCase):
    def test_due_date_quote_is_evidence(self):
        # NSF CSGrad4US: served with no quote because "Due Date" was not an evidence word.
        self.assertTrue(is_quality_evidence("Next Required Due Date: February 1, 2027."))
        self.assertFalse(is_quality_evidence("received by May 1."))

    def test_fragment_naming_no_applicant_is_not_a_deadline(self):
        # Beinecke: "received by May 1" is when colleges apply to become participating
        # institutions; the page split the sentence, so the fragment cannot show it.
        seed = dict(getattr(scholarships, "STATIC_SOURCE_REGISTRY", scholarships.SEEDS)[0])
        html = ("<html><body><h1>{}</h1><p>Scholarship program. The program considers applications once a year "
                "from colleges interested in becoming a participating institution. Applications must be submitted "
                "electronically and <b>received by May 1</b>. for consideration at our annual board meeting.</p>"
                "</body></html>").format(seed["programme_name"])
        record, _ = scholarships.parse_programme(seed, html, datetime(2026, 12, 8, tzinfo=timezone.utc))
        self.assertTrue(record is None or record.get("deadline") is None, record and record.get("deadline"))


def stored(quote, deadline, opening=None, read="2026-12-05T11:50:00+00:00", basis="applicant_deadline"):
    return {"record_type": "programme", "source_mechanism": "official_html", "programme_name": "P",
            "programme_id": "p", "deadline": deadline, "opening_date": opening, "programme_status": "open",
            "deadline_basis": basis, "last_checked_at": read, "lifecycle": "open", "lifecycle_at": read,
            "official_url": "https://example.org/p",
            "official_evidence": {"deadline": {"quote": quote, "url": "https://example.org/p"}},
            "cycles": [{"opens": None, "deadline": deadline, "first_seen": "2026-11-13"}]}


class UnbackedStoredDeadline(unittest.TestCase):
    CASES = (
        ("Upcoming Terms and Deadlines: Spring 2027 Software Engineering: Starts January 25th, 2027.",
         date(2027, 1, 25), "label:Starts"),
        ("Last date for submission of re-exam grades: 07/01/2027, Thursday.", date(2027, 7, 1), "label:exam"),
        ("Priority deadline: : Application review starts February 1, and continues until positions are filled.",
         date(2027, 2, 1), "label:review starts"),
        ("Applicants for the January deadline should list a requested start date of May 1 or later.",
         date(2027, 5, 1), "label:start date"),
        ("Mentor and organization applications for Spring 2027 are open until November 30.",
         date(2027, 11, 30), "organizer"),
        ("Up to 90 consecutive calendar days for selected applicants, within the fiscal year following the "
         "application period (April 1 to March 31).", date(2028, 3, 31), "year_period"),
    )

    def test_reasons(self):
        for quote, deadline, why in self.CASES:
            with self.subTest(quote=quote[:40]):
                self.assertEqual(unbacked_deadline(quote, deadline, date(2026, 12, 5)), why)

    def test_backed_unlabelled_or_absent_dates_are_kept(self):
        for quote, deadline in (("Deadline: November 30.", date(2027, 11, 30)),
                                ("Boren Fellowships: January 20, 2027 Boren Scholarships: January 27, 2027",
                                 date(2027, 1, 20)),
                                ("SURF applications are due on March 1.", date(2027, 2, 22)),
                                ("Applications open 1 March and close 30 April.", date(2027, 4, 30))):
            with self.subTest(quote=quote):
                self.assertIsNone(unbacked_deadline(quote, deadline, date(2026, 12, 5)))

    def test_rejudge_clears_and_needs_confirmation(self):
        r = stored(self.CASES[0][0], "2027-01-25")
        stats = date_rejudge.rejudge_dates([r], TODAY, NOW)
        self.assertEqual(stats["not_deadline"], 1)
        self.assertEqual((r["deadline"], r["opening_date"], r["programme_status"]), (None, None, None))
        self.assertEqual((lifecycle.state(r), lifecycle.reason(r)), (lifecycle.RECHECK_DUE, "deadline_unbacked"))
        self.assertEqual(r["cycles"], [])
        self.assertEqual(r["date_rejudged"]["was"]["deadline"], "2027-01-25")
        self.assertIn("no deadline (label:Starts)", stats["examples"][0])
        # Idempotent: the row has no deadline left to re-judge.
        self.assertEqual(date_rejudge.rejudge_dates([r], TODAY, NOW)["checked"], 0)

    def test_rejudge_takes_the_earlier_date_the_deadline_cue_labels(self):
        # UW ISCRM REU and Vidyadhan: a date-first timeline stored with the next cell's date.
        r = stored("January 15, 2027: Application deadline: February 19, 2027: Acceptance decision.", "2027-02-19")
        self.assertEqual(date_rejudge.rejudge_dates([r], TODAY, NOW)["changed"], 1)
        self.assertEqual(r["deadline"], "2027-01-15")
        r = stored("30th November 2026: Application last date: 10th December 2026: Screening Test.", "2026-12-10",
                   read="2026-12-08T01:00:00+00:00")
        stats = date_rejudge.rejudge_dates([r], TODAY, NOW)
        self.assertEqual((stats["changed"], stats["closed"], r["deadline"]), (1, 1, "2026-11-30"))

    def test_rejudge_clears_a_deadline_with_no_evidence_at_all(self):
        # Beinecke: deadline 2027-05-01 stored with every evidence quote empty.
        r = stored("", "2027-05-01", read="2026-12-08T00:03:37+00:00")
        r["official_evidence"] = {"deadline": {}, "programme_status": {}}
        self.assertEqual(date_rejudge.rejudge_dates([r], TODAY, NOW)["not_deadline"], 1)
        self.assertEqual((r["deadline"], r["date_rejudged"]["why"]), (None, "no_evidence"))
        # A status quote still backs it: out of scope, as before.
        r = stored("", "2027-05-01")
        r["official_evidence"] = {"programme_status": {"quote": "Applications are open until May 1.", "url": "u"}}
        self.assertEqual(date_rejudge.rejudge_dates([r], TODAY, NOW)["skipped"], {"no_quote": 1})

    def test_rejudge_keeps_a_deadline_the_quote_backs(self):
        r = stored("Application deadline: January 15, 2027.", "2027-01-15")
        self.assertEqual(date_rejudge.rejudge_dates([r], TODAY, NOW)["unchanged"], 1)
        self.assertEqual(lifecycle.state(r), lifecycle.OPEN)

    def test_rejudge_skips_hand_verified_rows(self):
        r = dict(stored(self.CASES[0][0], "2027-01-25"), verification_basis="manual")
        self.assertEqual(date_rejudge.rejudge_dates([r], TODAY, NOW)["checked"], 0)
        self.assertEqual(r["deadline"], "2027-01-25")


if __name__ == "__main__":
    unittest.main()
