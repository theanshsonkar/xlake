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
from core import cycles  # noqa: E402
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
        rec = {"programme_id": "p", "verified_at": "2026-10-19T00:00:00Z", "recheck_after": "2027-01-31", "programme_status": "upcoming",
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

    def test_an_upcoming_record_moves_a_passed_deadline_to_history(self):
        row = self._apply(deadline="2026-09-09", official_evidence={
            "status": {"quote": "Applications are closed. Applications for the next class open in the spring.",
                       "url": "https://goldwater.example/"},
            "deadline": {"quote": "The deadline was September 9, 2026.", "url": "https://goldwater.example/"}})
        self.assertIsNone(row.get("deadline"))
        self.assertEqual(row["last_deadline"], "2026-09-09")
        self.assertEqual((row["programme_status"], lifecycle.state(row)), ("upcoming", lifecycle.UPCOMING))

    def test_an_upcoming_record_keeps_a_future_deadline(self):
        row = self._apply(deadline="2027-02-01", official_evidence={
            "status": {"quote": self.QUOTE, "url": "https://goldwater.example/"},
            "deadline": {"quote": "Deadline February 1, 2027", "url": "https://goldwater.example/"}})
        self.assertEqual(row["deadline"], "2027-02-01")
        self.assertIsNone(row.get("last_deadline"))

    def test_a_rolling_record_moves_a_passed_deadline_to_history(self):
        row = self._apply(programme_status="rolling", official_evidence={
            "status": {"quote": "There are no deadlines for applications to this scheme. Applications can be submitted at any time.",
                       "url": "https://goldwater.example/"}})
        existing = dict(row, deadline="2026-09-23", programme_status="closed")
        rec = {"programme_id": "p", "verified_at": "2026-12-08T00:00:00Z", "recheck_after": "2027-01-31",
               "programme_status": "rolling", "official_url": "https://goldwater.example/", "title": "Barry Goldwater Scholarship",
               "official_evidence": {"status": {"quote": "Applications can be submitted at any time.", "url": "https://goldwater.example/"}}}
        row = pc.apply_verifications([existing], [rec], "2026-12-08T03:00:00+00:00", config=self.CONFIG)[0]
        self.assertIsNone(row.get("deadline"))
        self.assertEqual(row["last_deadline"], "2026-09-23")
        self.assertEqual(lifecycle.state(row), lifecycle.OPEN)

    NSP_URL = "https://portal.example/"
    NSP_CLOSING = "Closing dates for student application is 31-10-2026 and closing date for institute verification is : 15-11-2026"

    def _next_cycle_row(self, **extra):
        """A crawled next-cycle read (programme_core's closed+formal+next_cycle branch)."""
        row = {"record_type": "programme", "category": "scholarship", "programme_id": "p", "programme_name": "Portal",
               "official_url": self.NSP_URL, "programme_status": "upcoming", "deadline": None,
               "last_deadline": "2026-10-31", "deadline_basis": "next_cycle", "source_mechanism": "official_html",
               "official_evidence": {"last_deadline": {"quote": self.NSP_CLOSING, "url": self.NSP_URL}}}
        lifecycle.initial(row, lifecycle.UPCOMING)
        row.update(extra)
        return row

    def _open_record(self):
        return {"programme_id": "p", "verified_at": "2026-12-08T00:00:00Z", "recheck_after": "2027-01-22",
                "programme_status": "open", "official_url": self.NSP_URL, "title": "Portal",
                "official_evidence": {"status": {"quote": "The Portal is open for Academic year 2026-27 from 1'st June 2026 onwards.",
                                                 "url": self.NSP_URL}}}

    def _assert_open_without_deadline(self, row):
        self.assertEqual(row["programme_status"], "open")
        self.assertIsNone(row.get("deadline"))
        self.assertEqual(row["last_deadline"], "2026-10-31")
        self.assertEqual(lifecycle.state(row), lifecycle.OPEN)
        self.assertNotEqual(row.get("deadline_basis"), "next_cycle")
        self.assertNotIn("deadline", row["official_evidence"])

    def test_an_open_record_without_deadline_keeps_a_next_cycle_read_open(self):
        row = pc.apply_verifications([self._next_cycle_row()], [self._open_record()],
                                     "2026-12-11T01:00:00+00:00", config=self.CONFIG)[0]
        self._assert_open_without_deadline(row)

    def test_an_open_record_without_deadline_never_closes_on_a_deadline_it_does_not_state(self):
        # The lake row still carries a past deadline an earlier version of the record stated (or
        # an earlier read): the record now states none, so that date is the closed cycle's history.
        stale = self._next_cycle_row(deadline="2026-10-31")
        stale["official_evidence"]["deadline"] = {"quote": self.NSP_CLOSING, "url": self.NSP_URL}
        row = pc.apply_verifications([stale], [self._open_record()], "2026-12-11T01:00:00+00:00", config=self.CONFIG)[0]
        self._assert_open_without_deadline(row)
        self.assertEqual(row["official_evidence"]["last_deadline"]["quote"], self.NSP_CLOSING)

    def test_an_open_record_keeps_an_unstated_deadline_still_ahead(self):
        row = pc.apply_verifications([self._next_cycle_row(deadline="2027-01-31")], [self._open_record()],
                                     "2026-12-11T01:00:00+00:00", config=self.CONFIG)[0]
        self.assertEqual((row["deadline"], lifecycle.state(row)), ("2027-01-31", lifecycle.OPEN))

    def test_an_open_record_with_its_own_deadline_drops_a_next_cycle_basis(self):
        rec = dict(self._open_record(), deadline="2027-02-15")
        rec["official_evidence"] = dict(rec["official_evidence"], deadline={"quote": "Deadline: February 15, 2027", "url": self.NSP_URL})
        row = pc.apply_verifications([self._next_cycle_row()], [rec], "2026-12-11T01:00:00+00:00", config=self.CONFIG)[0]
        self.assertEqual((row["deadline"], row["last_deadline"], lifecycle.state(row)), ("2027-02-15", "2026-10-31", lifecycle.OPEN))
        self.assertNotEqual(row.get("deadline_basis"), "next_cycle")

    def test_an_open_record_that_states_a_passed_deadline_closes(self):
        rec = dict(self._open_record(), deadline="2026-10-31")
        rec["official_evidence"] = dict(rec["official_evidence"], deadline={"quote": self.NSP_CLOSING, "url": self.NSP_URL})
        row = pc.apply_verifications([self._next_cycle_row()], [rec], "2026-12-11T01:00:00+00:00", config=self.CONFIG)[0]
        self.assertEqual(row["deadline"], "2026-10-31")
        self.assertTrue(lifecycle.is_closed(row))

    def test_a_closed_record_is_left_alone(self):
        row = self._apply(programme_status="closed")
        self.assertIsNone(row.get("deadline"))
        self.assertEqual(lifecycle.state(row), lifecycle.CLOSED)


class YearlyStatements(unittest.TestCase):
    """Official yearly statements ("annually", "each year", "every year", "once a year") are
    recurring evidence: once the cycle closes, core.cycles serves the next one as predicted."""
    CONFIG = ProgrammeConfig(category="scholarship", opportunity_type="scholarship", source_registry=(),
                             observations_path="", verifications_path="")
    ROBERTSON = "The application opens annually on the 15th of August and is due on the 15th of November."
    EPFL = ("Applications are received once a year (deadline on the Sunday closest to the 1st December, "
            "each year). The applications may open as late as a couple of weeks before the deadline.")
    URL = "https://scholars.example/apply/"

    def _apply(self, quote, rows=(), status="needs_confirmation"):
        rec = {"programme_id": "p", "verified_at": "2026-10-19T00:00:00Z", "recheck_after": "2027-01-31", "programme_status": status,
               "official_url": self.URL, "title": "Example Scholars Program",
               "official_evidence": {"status": {"quote": quote, "url": self.URL}}}
        return pc.apply_verifications([dict(r) for r in rows], [rec], "2026-12-08T03:00:00+00:00", config=self.CONFIG)[0]

    def test_patterns(self):
        self.assertEqual(ot.detect_deadline_pattern(self.ROBERTSON, self.URL)["month:day".split(":")[0]], 11)
        self.assertEqual((ot.detect_deadline_pattern(self.ROBERTSON, self.URL) or {}).get("day"), 15)
        epfl = ot.detect_deadline_pattern(self.EPFL, self.URL)
        self.assertEqual((epfl["month"], epfl["day"]), (12, None))  # "closest to 1 December": the month only
        self.assertEqual(ot.detect_deadline_pattern("Applications are due once a year on 1 March.", self.URL)["month"], 3)

    def test_an_approximate_anchor_is_no_date(self):
        self.assertEqual(ot.parse_dates("deadline on the Sunday closest to the 1st December", None, TODAY), [])
        self.assertEqual(windows("Applications close around March 3 each year."), [])
        self.assertEqual(len(windows("Applications are due on or before January 8, 2027.")), 1)

    def test_robertson_is_served_as_the_predicted_next_cycle(self):
        row = self._apply(self.ROBERTSON)
        self.assertEqual((row["deadline"], row["programme_status"]), ("2026-11-15", "closed"))
        self.assertEqual(row["deadline_pattern"]["quote"], self.ROBERTSON)
        for _ in range(2):  # stable across runs: the next run re-reads the same quote
            cycles.finalize([row], TODAY, "2026-12-08T03:00:00+00:00")
            self.assertTrue(lifecycle.is_predicted(row), row.get("lifecycle"))
            self.assertEqual(lifecycle.state(row), lifecycle.UPCOMING)
            self.assertEqual(row["cycle_prediction"]["basis"], "official_statement")
            self.assertEqual(row["cycle_prediction"]["evidence"], {"quote": self.ROBERTSON, "url": self.URL})
            # The same sentence states the opening ("opens annually on the 15th of August"): the
            # prediction leads with it and keeps the stated deadline.
            self.assertEqual((row["cycle_prediction"]["expected_opens"], row["cycle_prediction"]["expected_deadline"]),
                             ("2027-08-15", "2027-11-15"))
            self.assertEqual(cycles.prediction_text(row), "Predicted: next cycle opens around August 2027 "
                                                          "(official page states the yearly cycle)")
            row = self._apply(self.ROBERTSON, rows=[row])

    def test_epfl_keeps_a_dated_next_deadline(self):
        dated = {"programme_id": "p", "record_type": "programme", "category": "scholarship",
                 "official_url": self.URL, "programme_status": "opening_soon", "deadline": "2027-11-28",
                 "official_evidence": {"deadline": {"quote": "Next Deadline: 28th November 2027.", "url": self.URL}}}
        row = self._apply(self.EPFL, rows=[dated], status="opening_soon")
        self.assertEqual((row["deadline"], row["programme_status"]), ("2027-11-28", "opening_soon"))
        self.assertEqual((row["deadline_pattern"]["month"], row["deadline_pattern"]["day"]), (12, None))

    def test_epfl_without_a_dated_deadline_is_predicted_around_december(self):
        row = self._apply(self.EPFL, status="closed")
        row["deadline_pattern"] = ot.detect_deadline_pattern(self.EPFL, self.URL)
        row.update(last_deadline="2026-11-29")
        cycles.finalize([row], TODAY, "2026-12-08T03:00:00+00:00")
        self.assertTrue(lifecycle.is_predicted(row))
        self.assertEqual(cycles.prediction_text(row), "Predicted: next cycle closes around December 2027 "
                                                      "(official page states the yearly cycle)")
        self.assertIsNone(row.get("deadline"))  # no invented day


class HandRecordNeverOrphaned(unittest.TestCase):
    """A hand-verified record is its own source: retire_orphans never withdraws its row."""
    SEEDS = tuple({"source_id": c, "programme_id": "seed-" + c, "programme_name": "Seed %s Fellowship" % c.upper(),
                   "organizer": "Org", "official_url": "https://%s.example/fellowship" % c} for c in "abc")
    HAND_URL = "https://hand.example/doctoral/"

    def test_predicted_hand_row_without_a_seed_is_kept(self):
        hand = {"programme_id": "hand", "verified_at": "2026-10-19T00:00:00Z", "recheck_after": "2027-01-31", "programme_status": "closed",
                "official_url": self.HAND_URL, "title": "Hand Doctoral Fellowship",
                "official_evidence": {"status": {"quote": "Applications closed on July 1, 2026.", "url": self.HAND_URL}}}
        row = {"programme_id": "hand", "record_type": "programme", "category": "fellowship",
               "programme_name": "Hand Doctoral Fellowship", "official_url": self.HAND_URL,
               "programme_status": "closed", "last_deadline": "2026-07-01"}
        lifecycle.transition(row, lifecycle.SEEN_CLOSED, "2026-12-01T00:00:00+00:00")
        row["cycle_prediction"] = {"status": lifecycle.PREDICTED, "expected_deadline": "2027-07-01",
                                   "expires_after": "2027-07-01"}
        lifecycle.transition(row, lifecycle.CYCLE_PREDICTED, "2026-12-01T00:00:00+00:00")
        page = "<h1>{}</h1><p>Official fellowship programme. Applications open now; apply by January 15, 2027.</p>"
        with tempfile.TemporaryDirectory() as td:
            lake = os.path.join(td, "lake.json")
            ver = os.path.join(td, "fellowship_verifications.json")
            with open(ver, "w") as handle:
                json.dump([hand], handle)
            cfg = ProgrammeConfig(category="fellowship", opportunity_type="fellowship", source_registry=self.SEEDS,
                                  observations_path="", verifications_path=ver)
            names = {s["official_url"]: s["programme_name"] for s in self.SEEDS}
            fetch = lambda url: (page.format(names[url]), url)  # noqa: E731
            offline = lambda url: (None, url, "", "offline")  # noqa: E731  (a failed re-check read)
            with patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
                core_collect(cfg, fetch=fetch, checked_at=datetime(2026, 12, 7, tzinfo=timezone.utc), lake_path=lake,
                             observations_path=os.path.join(td, "fellowship_observations.json"),
                             recheck_fetch=offline)
                with open(lake) as handle:
                    rows = json.load(handle)
                rows = [r for r in (rows if isinstance(rows, list) else rows["records"]) if r.get("programme_id") != "hand"]
                rows.append(row)
                with open(lake, "w") as handle:
                    json.dump(rows, handle)
                result = core_collect(cfg, fetch=fetch, checked_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
                                      lake_path=lake, observations_path=os.path.join(td, "fellowship_observations.json"),
                                      recheck_fetch=offline)
            with open(lake) as handle:
                stored = json.load(handle)
        stored = stored if isinstance(stored, list) else stored["records"]
        kept = next(r for r in stored if r.get("programme_id") == "hand")
        self.assertNotEqual(lifecycle.reason(kept), "source_removed")
        self.assertIsNone(kept.get("hidden_reason"))
        self.assertTrue(lifecycle.is_predicted(kept) or lifecycle.state(kept) == lifecycle.CLOSED)
        self.assertNotIn("source_removed", json.dumps(result.get("stats", {})))

    def test_a_page_without_a_programme_noun_never_retires_the_row(self):
        # MaxSIP: a hub seed whose page read lacked the programme noun on one run (a consent,
        # error or partial page) is not a removed source.
        seed = {"source_id": "hub-fellowships-maxsip", "programme_id": "fellowships-hub-maxsip",
                "programme_name": "MaxSIP", "organizer": "imprs.example",
                "official_url": "https://imprs.example/en/maxsip_application_info"}
        seeds = self.SEEDS + (seed,)
        good = "<h1>{}</h1><p>Official fellowship programme. Applications open now; apply by January 15, 2027.</p>"
        names = {s["official_url"]: s["programme_name"] for s in seeds}
        with tempfile.TemporaryDirectory() as td:
            lake = os.path.join(td, "lake.json")
            cfg = ProgrammeConfig(category="fellowship", opportunity_type="fellowship", source_registry=seeds,
                                  observations_path="", verifications_path="")
            with patch("categories.programme_core.robots.allowed", return_value=(True, "ok")), \
                    patch.dict(os.environ, {"XLAKE_RECHECK_ALL": "1"}):
                core_collect(cfg, fetch=lambda url: (good.format(names[url]), url),
                             checked_at=datetime(2026, 12, 7, tzinfo=timezone.utc), lake_path=lake,
                             observations_path=os.path.join(td, "fellowship_observations.json"))
                bad = lambda url: (("<title>Cookies</title><p>Please accept cookies.</p>"  # noqa: E731
                                    if url == seed["official_url"] else good.format(names[url])), url)
                result = core_collect(cfg, fetch=bad, checked_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
                                      lake_path=lake, observations_path=os.path.join(td, "fellowship_observations.json"))
            self.assertEqual(result["stats"]["page_noun_dropped"], 1)
            with open(lake) as handle:
                stored = json.load(handle)
        stored = stored if isinstance(stored, list) else stored["records"]
        kept = next(r for r in stored if r.get("official_url") == seed["official_url"])
        self.assertNotEqual(lifecycle.reason(kept), "source_removed")
        self.assertIsNone(kept.get("hidden_reason"))

    def test_verification_source_urls_need_a_valid_record(self):
        good = {"programme_id": "a", "official_url": "https://a.example/"}
        bad = {"programme_id": "b", "official_url": "https://b.example/", "deadline": "2027-01-01"}
        self.assertEqual(pc.verification_source_urls([good, bad, "x", {}]), ["https://a.example/"])


class HandRecordOnUpcomingRow(unittest.TestCase):
    """A hand record whose deadline has passed, on a next-cycle (upcoming) row: never
    DEADLINE_PASSED (not allowed from upcoming); a closed read through the lifecycle
    table, which keeps a prediction it agrees with (PREDICTED_OVERRIDES)."""
    CONFIG = ProgrammeConfig(category="research", opportunity_type="research", source_registry=(),
                             observations_path="", verifications_path="")
    URL = "https://rise.example/"
    QUOTE = "The internship database is open between October 15 to November 30, 2026."
    CUED = "Application deadline: November 30, 2026."
    NOW = "2026-12-08T06:45:00+00:00"

    def _row(self, predicted):
        row = {"programme_id": "p", "record_type": "programme", "category": "research",
               "official_url": self.URL, "programme_status": "closed", "deadline": "2026-11-30"}
        lifecycle.transition(row, lifecycle.SEEN_CLOSED, "2026-12-01T00:00:00+00:00")
        row.update(deadline=None, last_deadline="2026-11-30")
        if predicted:
            row["cycle_prediction"] = {"status": lifecycle.PREDICTED, "expected_opens": "2027-10-15",
                                       "expected_deadline": "2027-11-30", "based_on": "2026-11-30",
                                       "expires_after": "2027-11-14"}
            lifecycle.transition(row, lifecycle.CYCLE_PREDICTED, "2026-12-01T00:00:00+00:00")
        else:
            row["programme_status"] = "upcoming"
            lifecycle.transition(row, lifecycle.SEEN_OPEN, "2026-12-01T00:00:00+00:00")
        self.assertEqual(lifecycle.state(row), lifecycle.UPCOMING)
        return row

    def _apply(self, row, quote=None, **fields):
        rec = {"programme_id": "p", "verified_at": "2026-08-25T00:00:00Z", "recheck_after": "2027-01-31", "programme_status": "opening_soon",
               "official_url": self.URL, "title": "Example RISE",
               "official_evidence": {"status": {"quote": quote or self.QUOTE, "url": self.URL}}}
        rec.update(fields)
        return pc.apply_verifications([row], [rec], self.NOW, config=self.CONFIG)[0]

    def test_predicted_row_with_a_dated_passed_record_keeps_the_prediction(self):
        rec_dates = {"opening_date": "2026-10-15", "deadline": "2026-11-30",
                     "official_evidence": {"status": {"quote": self.QUOTE, "url": self.URL},
                                           "deadline": {"quote": self.QUOTE, "url": self.URL}}}
        row = self._apply(self._row(predicted=True), **rec_dates)
        self.assertTrue(lifecycle.is_predicted(row))
        self.assertEqual((row["deadline"], row["last_deadline"], row["programme_status"]), (None, "2026-11-30", "closed"))

    def test_predicted_row_with_a_quote_of_the_passed_cycle_keeps_the_prediction(self):
        row = self._apply(self._row(predicted=True), quote=self.CUED)
        self.assertTrue(lifecycle.is_predicted(row))
        self.assertIsNone(row.get("deadline"))
        self.assertEqual(row["last_deadline"], "2026-11-30")

    def test_closed_record_on_predicted_row_never_leaves_a_past_deadline(self):
        # Fulbright-Nehru Doctoral: a closed hand record ("July 1, 2026 Application deadline")
        # applied to the row the prediction already serves. SEEN_CLOSED before the expected
        # opening keeps the prediction, so the passed date is history: never the deadline.
        quote = "July 1, 2026 Application deadline"
        rec = {"programme_status": "closed", "deadline": "2026-11-30",
               "official_evidence": {"status": {"quote": "Application Deadline: Closed", "url": self.URL},
                                     "deadline": {"quote": quote, "url": self.URL}}}
        row = self._apply(self._row(predicted=True), **rec)
        self.assertTrue(lifecycle.is_predicted(row))
        self.assertEqual((row["deadline"], row["last_deadline"], row["programme_status"]), (None, "2026-11-30", "closed"))
        # Same answer when the record is applied again (the next run) and when core.cycles runs after it.
        row = self._apply(row, **rec)
        cycles.settle_predictions([row], date(2026, 12, 8), self.NOW)
        self.assertTrue(lifecycle.is_predicted(row))
        self.assertEqual((row["deadline"], row["last_deadline"]), (None, "2026-11-30"))

    def test_kept_prediction_moves_a_past_deadline_to_history(self):
        # Whatever wrote it, a predicted row keeps no past deadline once cycles has run.
        row = self._row(predicted=True)
        row["deadline"] = "2026-11-30"
        out = cycles.settle_predictions([row], date(2026, 12, 8), self.NOW)
        self.assertEqual(out["kept"], 1)
        self.assertEqual((row["deadline"], row["last_deadline"]), (None, "2026-11-30"))
        # A future deadline on it is left alone.
        row["deadline"] = "2027-11-30"
        cycles.settle_predictions([row], date(2026, 12, 8), self.NOW)
        self.assertEqual(row["deadline"], "2027-11-30")

    def test_a_newer_closed_cycle_ends_the_prediction(self):
        row = self._row(predicted=True)
        row["cycle_prediction"]["based_on"] = "2025-11-30"
        row = self._apply(row, quote=self.CUED)
        self.assertEqual(lifecycle.state(row), lifecycle.CLOSED)  # core.cycles re-judges it

    def test_observed_next_cycle_row_is_not_closed_by_its_past_cycle_quote(self):
        row = self._apply(self._row(predicted=False), quote=self.CUED, programme_status="upcoming")
        self.assertIsNone(row.get("deadline"))
        self.assertEqual(lifecycle.state(row), lifecycle.UPCOMING)

    def test_observed_next_cycle_row_with_a_dated_passed_record_is_a_closed_read(self):
        row = self._apply(self._row(predicted=False), deadline="2026-11-30", official_evidence={
            "status": {"quote": self.QUOTE, "url": self.URL}, "deadline": {"quote": self.QUOTE, "url": self.URL}})
        self.assertEqual(lifecycle.state(row), lifecycle.CLOSED)


class DeadlineVaries(unittest.TestCase):
    def test_detects_by_country_statements(self):
        for text in ("Information on application deadlines and scholarship available by country of origin will be published here.",
                     "Application deadlines vary by country.",
                     "Each host university sets its own deadline.",
                     "Deadlines for the AMS differ per Faculty or Graduate School."):
            self.assertTrue(ot.detect_deadline_varies(text), text)

    def test_ignores_other_deadlines_and_plain_deadlines(self):
        for text in ("Recommendation letter deadlines vary by university.",
                     "The application deadline is 15 January 2027.",
                     "Students from any country may apply.",
                     "The Faculty of Science application deadline is 1 February 2027."):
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

    def test_date_links_prefer_the_programme_subtree(self):
        # A site-wide menu links other programmes' schedules (Caltech WAVE).
        base = "https://sfp.example.edu/programs/wave"
        links = [("Schedule", "/recruitment/other-programme/schedule"),
                 ("Application information", "/programs/wave/application_information"),
                 ("Recruitment schedule", "/programs/wave/recruitment-schedule")]
        self.assertEqual(fu.date_links(links, base), [
            "https://sfp.example.edu/programs/wave/recruitment-schedule",
            "https://sfp.example.edu/programs/wave/application_information"])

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


    def test_not_found_by_an_older_method_is_due_again(self):
        day = date(2026, 12, 8)
        old = {"outcome": "not_found", "checked_on": "2026-12-07", "retry_after": "2026-12-21"}  # no method: v1
        self.assertTrue(fu.due(old, day))
        current = fu.next_record("not_found", day)
        self.assertEqual(current["method"], fu.METHOD)
        self.assertFalse(fu.due(current, day))
        failed_old = {"outcome": "fetch_failed", "checked_on": "2026-12-07", "retry_after": "2026-12-09", "fail_count": 2}
        self.assertFalse(fu.due(failed_old, day))  # backoff of a failed read is kept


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

    def test_info_page_read_for_facts_states_the_dates(self):
        # No date-named link: an info page under the programme read for facts (Caltech WAVE's
        # application information) gives the dates, as before the follow-up, with no extra request.
        page = ("<title>Eligibility</title><p>The fellowship is open to undergraduates. "
                "Applications are due on or before January 8, 2027.</p>")
        url = "https://alpha.example/programme/eligibility"
        with tempfile.TemporaryDirectory() as td:
            record, _, calls = self.run_collect({url: page}, td, links="<a href='/programme/eligibility'>Eligibility</a>")
        self.assertEqual(record["deadline"], "2027-01-08")
        self.assertEqual(record["official_url"], self.SEED["official_url"])
        self.assertEqual(record["official_evidence"]["deadline"]["url"], url)
        self.assertEqual(calls.count(url), 1)

    def test_info_page_of_another_programme_gives_no_dates(self):
        page = ("<title>Gamma Delta Prize eligibility</title><p>The fellowship is open to undergraduates. "
                "Applications are due on or before January 8, 2027.</p>")
        with tempfile.TemporaryDirectory() as td:
            record, _, _ = self.run_collect({"https://alpha.example/eligibility": page}, td,
                                            links="<a href='/eligibility'>Eligibility</a>")
        self.assertIsNone(record["deadline"])

    def test_followups_path(self):
        self.assertEqual(pc.followups_path("/d/fellowship_programmes_observations.json"),
                         "/d/fellowship_programmes_deadline_followups.json")
        self.assertIsNone(pc.followups_path(""))


if __name__ == "__main__":
    unittest.main()
