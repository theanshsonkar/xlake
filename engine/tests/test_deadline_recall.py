"""Deadline recall: open-through cues, official weekday rules, opening/deadline pairing,
dates from a hand record's own quote, "deadlines vary" statements, the coverage classifier
and the deadline follow-up (date pages of the same official site)."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as pc  # noqa: E402
from categories.programme_core import ProgrammeConfig, collect as core_collect  # noqa: E402
from core import deadline_followup as fu  # noqa: E402
from core import lifecycle  # noqa: E402
from core import opportunity_text as ot  # noqa: E402
from pipeline import coverage, deadline_audit  # noqa: E402

TODAY = date(2026, 12, 8)
GOLDWATER = ("Explore the Scholarship. Application opens. First Tuesday in September. Nomination deadline. "
             "Last Friday in January · 5:00 p.m. Central Time. Scholars announced. Last Friday in March.")


def windows(text, today=TODAY):
    return ot.detect_applicant_windows(text, today)


class OpenThroughCue(unittest.TestCase):
    def test_open_through_date_is_the_deadline(self):
        text = "The Hollings undergraduate scholarship application is open through January 31, 2027, 11:59 p.m. Eastern Time."
        w = windows(text)
        self.assertEqual(w[0]["end"], date(2027, 1, 31))
        self.assertTrue(w[0]["deadline_cue"])
        self.assertEqual(ot.classify_status(text, w, TODAY, True, None), "open")
        role = [d for d in ot.date_roles(text) if d["start"] == date(2027, 1, 31)][0]
        self.assertEqual(role["role"], "deadline")

    def test_accepted_throughout_the_year_is_not_a_cue(self):
        matches = [m[2] for m in ot._deadline_cue_matches("Applications accepted throughout the year.")]
        self.assertNotIn("accepted through", matches)

    def test_closing_of_registration_is_a_deadline(self):
        w = windows("Opening of Online Registration. February 02, 2027. Closing of Online Registration. February 22, 2027.")
        self.assertEqual(w[0]["end"], date(2027, 2, 22))


class WeekdayRules(unittest.TestCase):
    def test_rule_date(self):
        rule = lambda nth, wd, m: {"nth": nth, "weekday": wd, "month": m}  # noqa: E731
        self.assertEqual(ot.rule_date(rule(1, 1, 9), 2026), date(2026, 9, 1))     # first Tuesday in September
        self.assertEqual(ot.rule_date(rule(-1, 4, 1), 2027), date(2027, 1, 29))   # last Friday in January
        self.assertEqual(ot.rule_date(rule(2, 0, 10), 2026), date(2026, 10, 12))  # second Monday in October
        self.assertEqual(ot.rule_date(rule(-1, 4, 12), 2026), date(2026, 12, 25))  # last Friday of December

    def test_parse_dates_reads_rules_with_a_year_source_only(self):
        found = ot.parse_dates("Deadline: last Friday of January", None, TODAY)
        self.assertEqual([(d["start"], d["rule"]["nth"]) for d in found], [(date(2027, 1, 29), -1)])
        self.assertTrue(found[0]["inferred"])
        self.assertEqual(ot.parse_dates("second Monday in October", 2026)[0]["start"], date(2026, 10, 12))
        self.assertEqual(ot.parse_dates("first Tuesday in September 2025")[0]["start"], date(2025, 9, 2))
        self.assertEqual(ot.parse_dates("first Tuesday in September"), [])

    def test_infer_rule_places_the_current_cycle(self):
        rule = {"nth": -1, "weekday": 4, "month": 1}
        self.assertEqual(ot.infer_rule(rule, date(2026, 12, 8)), date(2027, 1, 29))
        self.assertEqual(ot.infer_rule(rule, date(2027, 2, 5)), date(2027, 1, 29))   # just passed: this cycle
        self.assertEqual(ot.infer_rule(rule, date(2027, 6, 1)), date(2028, 1, 28))   # long passed: next year

    def test_an_opening_rule_is_never_a_deadline(self):
        text = "Applications open first Tuesday in September."
        w = windows(text, date(2026, 8, 1))
        self.assertTrue(all(x.get("opening_only") for x in w))
        self.assertFalse(any(x.get("deadline_cue") for x in w))
        self.assertEqual([x for x in windows(text) if x.get("deadline_cue")], [])

    def test_goldwater_block_is_one_window_and_status_follows_the_dates(self):
        cases = {date(2026, 12, 8): ("open", date(2026, 9, 1), date(2027, 1, 29)),
                 date(2027, 2, 5): ("closed", date(2026, 9, 1), date(2027, 1, 29)),
                 date(2027, 6, 1): ("opening_soon", date(2027, 9, 7), date(2028, 1, 28))}
        for today, (status, opens, closes) in cases.items():
            w = windows(GOLDWATER, today)
            self.assertEqual((w[0]["start"], w[0]["end"]), (opens, closes), today)
            self.assertEqual(w[0]["basis"], "official_recurring_rule")
            self.assertTrue(w[0]["opening_paired"])
            self.assertEqual(ot.classify_status(GOLDWATER, w, today, True, None), status, today)
        self.assertNotIn("Scholars announced", windows(GOLDWATER)[0]["quote"])

    def test_announcement_rule_is_an_event(self):
        roles = ot.date_roles(GOLDWATER, None, TODAY)
        self.assertEqual([d["role"] for d in roles], ["opening", "deadline", "event"])


class OpeningPairing(unittest.TestCase):
    def test_pairs_an_applicant_opening_in_the_same_sentence(self):
        w = windows("The application opens on November 1 and closes on February 1.")
        self.assertEqual((w[0]["start"], w[0]["end"]), (date(2026, 11, 1), date(2027, 2, 1)))
        self.assertTrue(w[0]["opening_paired"])

    def test_no_pairing_without_an_applicant_subject(self):
        w = windows("The office opens on November 1. Application deadline: February 1, 2027.")
        self.assertEqual(w[0]["start"], w[0]["end"])
        self.assertNotIn("opening_paired", w[0])

    def test_event_date_is_not_paired(self):
        w = windows("Orientation starts on November 1. Application deadline: February 1, 2027.")
        self.assertEqual(w[0]["start"], date(2027, 2, 1))

    def test_record_keeps_the_paired_opening(self):
        seed = {"source_id": "g", "programme_id": "g", "programme_name": "Barry Goldwater Scholarship",
                "organizer": "Goldwater Foundation", "official_url": "https://goldwater.example/"}
        html = "<h1>Barry Goldwater Scholarship</h1><p>Application opens</p><p>First Tuesday in September</p>" \
               "<p>Nomination deadline</p><p>Last Friday in January</p>"
        cfg = ProgrammeConfig(category="scholarship", opportunity_type="scholarship", source_registry=(seed,),
                              observations_path="", verifications_path="", needs_confirmation_floor=True)
        record, _obs = pc.parse_programme(seed, html, datetime(2026, 12, 8, tzinfo=timezone.utc), config=cfg)
        self.assertEqual((record["programme_status"], record["opening_date"], record["deadline"]),
                         ("open", "2026-09-01", "2027-01-29"))
        self.assertEqual(record["deadline_basis"], "official_recurring_rule")
        self.assertEqual(lifecycle.infer(record, TODAY), lifecycle.OPEN)


class HandRecordQuote(unittest.TestCase):
    CONFIG = ProgrammeConfig(category="scholarship", opportunity_type="scholarship", source_registry=(),
                             observations_path="", verifications_path="")
    QUOTE = "Application opens First Tuesday in September Nomination deadline Last Friday in January"

    def _apply(self, **fields):
        rec = {"programme_id": "p", "verified_at": "2026-10-19T00:00:00Z", "programme_status": "upcoming",
               "official_url": "https://goldwater.example/", "title": "Barry Goldwater Scholarship",
               "official_evidence": {"status": {"quote": self.QUOTE, "url": "https://goldwater.example/"}}}
        rec.update(fields)
        return pc.apply_verifications([], [rec], "2026-12-08T03:00:00+00:00", config=self.CONFIG)[0]

    def test_status_quote_dates_make_the_row_open(self):
        row = self._apply()
        self.assertEqual((row["programme_status"], row["opening_date"], row["deadline"]), ("open", "2026-09-01", "2027-01-29"))
        self.assertEqual(row["deadline_basis"], "official_recurring_rule")
        self.assertEqual(row["official_evidence"]["deadline"]["quote"], self.QUOTE)
        self.assertEqual(lifecycle.state(row), lifecycle.OPEN)

    def test_a_record_that_states_dates_is_left_alone(self):
        row = self._apply(deadline="2027-02-01", official_evidence={
            "status": {"quote": self.QUOTE, "url": "https://goldwater.example/"},
            "deadline": {"quote": "Deadline February 1, 2027", "url": "https://goldwater.example/"}})
        self.assertEqual((row["programme_status"], row["deadline"]), ("upcoming", "2027-02-01"))

    def test_a_single_future_deadline_keeps_the_record_status(self):
        row = self._apply(official_evidence={"status": {"quote": "Nomination deadline: last Friday in January.",
                                                        "url": "https://goldwater.example/"}})
        self.assertEqual((row["programme_status"], row["deadline"]), ("upcoming", "2027-01-29"))
        self.assertEqual(lifecycle.state(row), lifecycle.UPCOMING)

    def test_a_closed_record_is_left_alone(self):
        row = self._apply(programme_status="closed")
        self.assertIsNone(row.get("deadline"))
        self.assertEqual(lifecycle.state(row), lifecycle.CLOSED)


class DeadlineVaries(unittest.TestCase):
    def test_detects_by_country_statements(self):
        for text in ("Information on application deadlines and scholarship available by country of origin will be published here.",
                     "Application deadlines vary by country.",
                     "Each host university sets its own deadline."):
            self.assertTrue(ot.detect_deadline_varies(text), text)

    def test_ignores_other_deadlines_and_plain_deadlines(self):
        for text in ("Recommendation letter deadlines vary by university.",
                     "The application deadline is 15 January 2027.",
                     "Students from any country may apply."):
            self.assertIsNone(ot.detect_deadline_varies(text), text)

    def test_parse_marks_an_undated_record(self):
        seed = {"source_id": "s", "programme_id": "s", "programme_name": "Swiss Government Excellence Scholarships",
                "organizer": "SERI", "official_url": "https://swiss.example/"}
        html = ("<h1>Swiss Government Excellence Scholarships</h1><p>Applications are open starting August 20, 2026.</p>"
                "<p>Application deadlines vary by country of origin.</p>")
        cfg = ProgrammeConfig(category="scholarship", opportunity_type="scholarship", source_registry=(seed,),
                              observations_path="", verifications_path="")
        record, _ = pc.parse_programme(seed, html, datetime(2026, 12, 8, tzinfo=timezone.utc), config=cfg)
        self.assertIsNone(record["deadline"])
        self.assertEqual(record["deadline_basis"], "varies")
        self.assertIn("vary by country", record["official_evidence"]["deadline_varies"]["quote"])


class CoverageNoDeadline(unittest.TestCase):
    ITEM = {"name": "X", "domain": "x.example", "closes_month": 1}

    def row(self, **kw):
        base = {"record_type": "programme", "official_url": "https://x.example/p", "deadline": None, "lifecycle": "open"}
        base.update(kw)
        return base

    def test_open_row_without_deadline_is_wrong(self):
        self.assertEqual(coverage.wrong_reason(self.ITEM, self.row()), "wrong:no_deadline")

    def test_upcoming_without_a_cycle_basis_is_wrong(self):
        self.assertEqual(coverage.wrong_reason(self.ITEM, self.row(lifecycle="upcoming", programme_status="upcoming")),
                         "wrong:no_deadline")

    def test_next_cycle_rows_are_honest(self):
        for extra in ({"last_deadline": "2026-10-16"}, {"next_cycle_hint": "Opens in August"},
                      {"deadline_basis": "next_cycle"}, {"lifecycle_basis": "predicted"}):
            row = self.row(lifecycle="upcoming", programme_status="upcoming", **extra)
            self.assertEqual(coverage.wrong_reason(self.ITEM, row), "", extra)
            self.assertTrue(coverage.no_deadline_basis(row))

    def test_last_deadline_on_an_open_row_is_not_enough(self):
        self.assertEqual(coverage.wrong_reason(self.ITEM, self.row(last_deadline="2026-10-16")), "wrong:no_deadline")

    def test_varies_and_rolling_are_honest(self):
        self.assertEqual(coverage.wrong_reason(self.ITEM, self.row(deadline_basis="varies")), "")
        self.assertEqual(coverage.wrong_reason(self.ITEM, self.row(programme_status="rolling")), "")


class AuditRules(unittest.TestCase):
    def test_rule_deadline_is_ok_in_the_current_cycle(self):
        row = {"deadline": "2027-01-29", "last_checked_at": "2026-12-08T00:00:00+00:00",
               "official_evidence": {"deadline": {"quote": HandRecordQuote.QUOTE}}}
        self.assertEqual(deadline_audit.classify(row, TODAY)["cls"], "ok")
        row["deadline"] = "2028-01-28"
        self.assertEqual(deadline_audit.classify(row, TODAY)["cls"], "year_rolled")


class FollowupRules(unittest.TestCase):
    BASE = "https://www.alpha.example/programme"

    def test_date_links_rank_dates_then_apply_then_faq(self):
        links = [("FAQ", "/faq"), ("How to apply", "/apply"), ("Key dates", "/key-dates"), ("About", "/about"),
                 ("News", "/news/deadline-extended"), ("Deadline story", "/events-and-news/deadline"),
                 ("Timeline", "https://other.example/timeline"), ("Dates", "https://portal.alpha.example/dates"),
                 ("Guide", "/guide.pdf")]
        self.assertEqual(fu.date_links(links, self.BASE, 5), [
            "https://portal.alpha.example/dates", "https://www.alpha.example/key-dates",
            "https://www.alpha.example/apply", "https://www.alpha.example/faq"])
        self.assertEqual(len(fu.date_links(links, self.BASE)), fu.DATE_PAGES)

    def test_same_site(self):
        self.assertTrue(fu.same_site("https://surge.iitk.ac.in/x", "https://www.iitk.ac.in/"))
        self.assertTrue(fu.same_site("https://alpha.example/x", "https://www.alpha.example/"))
        self.assertFalse(fu.same_site("https://a.go.kr/x", "https://b.go.kr/"))
        self.assertFalse(fu.same_site("https://other.example/x", "https://alpha.example/"))

    def test_names_programme(self):
        page = "<title>Important Dates | SURGE</title><h1>Important Dates</h1>"
        self.assertTrue(fu.names_programme(page, "https://surge.iitk.ac.in/important-dates", "IIT Kanpur SURGE",
                                           "IIT Kanpur", "https://surge.iitk.ac.in/"))
        ship = "<title>SHIP Application and Selection Process | NIST</title>"
        self.assertFalse(fu.names_programme(ship, "https://www.nist.gov/ship/apply",
                                            "NIST Summer Undergraduate Research Fellowship (SURF)", "NIST",
                                            "https://www.nist.gov/surf"))
        self.assertTrue(fu.names_programme("<h1>Apply</h1>", "https://www.nist.gov/surf/surf-application",
                                           "NIST Summer Undergraduate Research Fellowship (SURF)", "NIST",
                                           "https://www.nist.gov/surf"))

    def test_retry_state_transitions(self):
        day = date(2026, 12, 8)
        self.assertTrue(fu.due(None, day))
        found = fu.next_record("found", day, url="https://a.example/dates")
        self.assertEqual((found["retry_after"], found["url"]), ("2026-12-09", "https://a.example/dates"))
        self.assertFalse(fu.due(found, day))
        self.assertTrue(fu.due(found, date(2026, 12, 9)))
        self.assertEqual(fu.next_record("not_found", day)["retry_after"], "2026-12-22")
        failed = None
        for days in (1, 2, 4, 8, 14, 14):
            failed = fu.next_record("fetch_failed", day, failed)
            self.assertEqual(failed["retry_after"], (day.fromordinal(day.toordinal() + days)).isoformat())
        self.assertEqual(fu.next_record("blocked", day)["fail_count"], 1)
        self.assertNotIn("fail_count", fu.next_record("found", day, failed))
        with self.assertRaises(ValueError):
            fu.next_record("closed", day)


class FollowupCollect(unittest.TestCase):
    SEED = {"source_id": "a", "programme_id": "alpha-fellowship", "programme_name": "Alpha Beta Fellowship",
            "organizer": "Alpha Org", "official_url": "https://alpha.example/programme"}
    FIRST = "<h1>Alpha Beta Fellowship</h1><p>Official fellowship programme information.</p>{}"

    def run_collect(self, pages, td, links="<a href='/key-dates'>Key dates</a>", when=datetime(2026, 12, 8, tzinfo=timezone.utc)):
        calls = []

        def fetch(url):
            calls.append(url)
            if url == self.SEED["official_url"]:
                return self.FIRST.format(links), url
            page = pages.get(url)
            if isinstance(page, Exception):
                raise page
            if page is None:
                raise AssertionError(url)
            return page, url

        cfg = ProgrammeConfig(category="fellowship", opportunity_type="fellowship", source_registry=(self.SEED,),
                              observations_path="", verifications_path="", needs_confirmation_floor=True,
                              next_cycle=True)
        with patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            result = core_collect(cfg, fetch=fetch, checked_at=when, lake_path=os.path.join(td, "lake.json"),
                                  observations_path=os.path.join(td, "fellowship_observations.json"))
        with open(os.path.join(td, "fellowship_deadline_followups.json")) as handle:
            state = json.load(handle)
        return result["records"][0], state.get("alpha-fellowship"), calls

    def test_found_deadline_with_quote_and_url(self):
        page = "<title>Key dates | Alpha Beta Fellowship</title><p>Application deadline: January 15, 2027.</p>"
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({"https://alpha.example/key-dates": page}, td)
        self.assertEqual(record["deadline"], "2027-01-15")
        self.assertEqual(record["official_url"], self.SEED["official_url"])
        self.assertEqual(record["official_evidence"]["deadline"]["url"], "https://alpha.example/key-dates")
        self.assertEqual(state["outcome"], "found")

    def test_passed_deadline_gives_the_next_cycle(self):
        page = "<title>Alpha Beta Fellowship dates</title><p>Fellowship application deadline: November 1, 2026.</p>"
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({"https://alpha.example/key-dates": page}, td)
        self.assertEqual((record["programme_status"], record["last_deadline"]), ("upcoming", "2026-11-01"))
        self.assertIsNone(record["deadline"])
        self.assertEqual(state["outcome"], "found")

    def test_news_page_with_a_date_is_never_read(self):
        page = "<title>Alpha Beta Fellowship news</title><p>Application deadline: January 15, 2027.</p>"
        with tempfile.TemporaryDirectory() as td:
            record, state, calls = self.run_collect({"https://alpha.example/news/deadline": page}, td,
                                                    links="<a href='/news/deadline'>Deadline announced</a>")
        self.assertEqual(calls, [self.SEED["official_url"]])
        self.assertIsNone(record["deadline"])
        self.assertEqual(state["outcome"], "not_found")

    def test_other_programme_page_does_not_count(self):
        page = "<title>Key dates | Gamma Delta Prize</title><h1>Gamma Delta Prize</h1><p>Application deadline: January 15, 2027.</p>"
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({"https://alpha.example/key-dates": page}, td)
        self.assertIsNone(record["deadline"])
        self.assertEqual(state["outcome"], "not_found")

    def test_failed_read_changes_nothing_and_backs_off(self):
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({"https://alpha.example/key-dates": TimeoutError("slow")}, td)
        self.assertIsNone(record["deadline"])
        self.assertTrue(lifecycle.is_unverified(record))
        self.assertEqual((state["outcome"], state["retry_after"], state["fail_count"]), ("fetch_failed", "2026-12-09", 1))

    def test_not_found_waits_two_weeks(self):
        page = "<title>Key dates | Alpha Beta Fellowship</title><p>Dates will be announced.</p>"
        pages = {"https://alpha.example/key-dates": page}
        with tempfile.TemporaryDirectory() as td:
            _, state, _ = self.run_collect(pages, td)
            self.assertEqual((state["outcome"], state["retry_after"]), ("not_found", "2026-12-22"))
            _, state, _ = self.run_collect(pages, td, when=datetime(2026, 12, 9, tzinfo=timezone.utc))
            self.assertEqual(state["checked_on"], "2026-12-08")  # not due: the follow-up did not run
            _, state, _ = self.run_collect(pages, td, when=datetime(2026, 12, 22, tzinfo=timezone.utc))
            self.assertEqual(state["checked_on"], "2026-12-22")

    def test_an_opening_date_page_is_not_a_deadline(self):
        page = "<title>Key dates | Alpha Beta Fellowship</title><p>Applications open first Tuesday in September.</p>"
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({"https://alpha.example/key-dates": page}, td)
        self.assertIsNone(record["deadline"])

    def test_followups_path(self):
        self.assertEqual(pc.followups_path("/d/fellowship_programmes_observations.json"),
                         "/d/fellowship_programmes_deadline_followups.json")
        self.assertIsNone(pc.followups_path(""))


if __name__ == "__main__":
    unittest.main()
