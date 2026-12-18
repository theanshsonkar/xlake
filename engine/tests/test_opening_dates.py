"""Expected openings for opening_soon: a closed cycle's stated opening (last_opening_date,
archived windows, the stored last_deadline re-judged), recurring evidence, the projection to
the next cycle (month only), refining a kept prediction, and archive targeting / discovery.
Offline."""
import json
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import archive_cycles as ac, cycles, date_rejudge, lifecycle as L  # noqa: E402
from core.opportunity_text import detect_opens_pattern, official_opening_quote  # noqa: E402
from pipeline import archive_cycles as runner  # noqa: E402

TODAY = date(2026, 12, 9)
NOW = "2026-12-09T03:00:00+00:00"
URL = "https://www.example-fellowship.org/apply"
GOOGLE = ("Application status. Applications are currently closed for the 2026 cycle.. Applications open. "
          "March 5, 2026. Applications close. April 30, 2026. Notifications")


def next_cycle_row(quote=GOOGLE, last="2026-03-05", read="2026-12-05T11:50:00+00:00", **kw):
    """An upcoming next-cycle row as the crawler stores it (one past deadline)."""
    r = {"record_type": "programme", "source_mechanism": "official_html", "programme_id": "p",
         "programme_name": "Example Fellowship", "organizer": "Example", "official_url": URL,
         "programme_status": "upcoming", "deadline": None, "last_deadline": last,
         "deadline_basis": "next_cycle", "last_checked_at": read,
         "next_cycle_hint": "Last deadline %s; next cycle expected around March 2027" % last,
         "official_evidence": {"last_deadline": {"quote": quote, "url": URL},
                               "programme_status": {"quote": quote, "url": URL}},
         "cycles": [{"opens": None, "deadline": last, "first_seen": "2026-11-13"}],
         "lifecycle": L.UPCOMING, "lifecycle_at": "2026-11-13"}
    r.update(kw)
    return r


class OpeningQuoteTest(unittest.TestCase):
    def test_open_and_close_in_one_sentence_is_an_opening(self):
        q = "Applications for 2027-28 open on 4 January 2027 and close on 15 March 2027."
        self.assertEqual(official_opening_quote(q, "2027-01-04"), q)
        self.assertIsNone(official_opening_quote(q, "2027-03-15"))
        self.assertIsNone(official_opening_quote("Applications close on 4 January 2027.", "2027-01-04"))
        # "and close" must lead to a LATER date of the same window
        self.assertIsNone(official_opening_quote(
            "Applications open on 4 January 2027 and results on 15 March 2027.", "2027-01-04"))

    def test_opens_pattern_needs_an_application_word(self):
        self.assertIsNone(detect_opens_pattern(
            "There is one fellowship position available each year, which usually begins on July 1.", URL))
        got = detect_opens_pattern("The application opens annually on the 15th of August and is due on "
                                   "the 15th of November.", URL)
        self.assertEqual((got["month"], got["day"]), (8, 15))


class LastDeadlineRejudgeTest(unittest.TestCase):
    def run_one(self, r):
        return date_rejudge.rejudge_last_deadlines([r], TODAY, NOW)

    def test_opening_stored_as_deadline_is_moved_to_the_paired_deadline(self):
        r = next_cycle_row()
        stats = self.run_one(r)
        self.assertEqual(stats["changed"], 1)
        self.assertEqual((r["last_deadline"], r["last_opening_date"]), ("2026-04-30", "2026-03-05"))
        self.assertEqual(r["official_evidence"]["last_opening_date"], {"quote": GOOGLE, "url": URL})
        self.assertEqual(r["cycles"], [])  # the wrong entry; record() adds the right one
        self.assertIsNone(r["next_cycle_hint"])  # it was built on the wrong date
        self.assertEqual(L.state(r), L.UPCOMING)
        cycles.record(r, TODAY)
        self.assertEqual(r["cycles"][0]["deadline"], "2026-04-30")
        self.assertEqual((r["cycles"][0]["opens"], r["cycles"][0]["opens_url"]), ("2026-03-05", URL))

    def test_lone_opening_is_not_a_deadline_and_needs_confirmation(self):
        r = next_cycle_row(quote="ROTC scholarship applications open on June 14, 2026.", last="2026-06-14")
        stats = self.run_one(r)
        self.assertEqual((stats["not_deadline"], stats["recheck_due"]), (1, 1))
        self.assertIsNone(r["last_deadline"])
        self.assertEqual((L.state(r), r["lifecycle_reason"]), (L.RECHECK_DUE, date_rejudge.UNBACKED_REASON))
        self.assertEqual(r["cycles"], [])

    def test_closed_row_with_a_lone_opening_stays_closed(self):
        r = next_cycle_row(quote="Applications opened January 5, 2026.", last="2026-01-05",
                           lifecycle=L.CLOSED, lifecycle_reason="deadline_passed", deadline_basis=None)
        self.assertEqual(self.run_one(r)["not_deadline"], 1)
        self.assertEqual((L.state(r), r["last_deadline"]), (L.CLOSED, None))

    def test_backed_deadline_gains_its_stated_opening(self):
        q = "Application opens. 01 September 2026. Application submission deadline: 12 October 2026, 23:59 CET."
        r = next_cycle_row(quote=q, last="2026-10-12")
        self.assertEqual(self.run_one(r)["opening_added"], 1)
        self.assertEqual((r["last_deadline"], r["last_opening_date"]), ("2026-10-12", "2026-09-01"))
        self.assertEqual(r["cycles"], [{"opens": None, "deadline": "2026-10-12", "first_seen": "2026-11-13"}])

    def test_backed_deadline_without_opening_is_unchanged(self):
        r = next_cycle_row(quote="Applications will be accepted until: February 16, 2026.", last="2026-02-16")
        before = json.loads(json.dumps(r))
        self.assertEqual(self.run_one(r)["unchanged"], 1)
        self.assertEqual(r, before)

    def test_live_window_on_a_closed_row_is_left(self):
        q = "Applications for summer 2027: application deadline January 27, 2027; portal opens November 9, 2026."
        r = next_cycle_row(quote=q, last="2026-11-09", lifecycle=L.CLOSED, lifecycle_reason="deadline_passed")
        stats = self.run_one(r)
        self.assertEqual(stats["unparsed"] + stats["unchanged"], 1)
        self.assertEqual(r["last_deadline"], "2026-11-09")

    def test_scope(self):
        for kw in ({"lifecycle": L.OPEN}, {"verification_basis": "manual"}, {"listing_id": "nsp"},
                   {"source_mechanism": "manual-verification"}, {"deadline": "2027-01-01"},
                   {"lifecycle_basis": L.PREDICTED}):
            r = next_cycle_row(**kw)
            stats = self.run_one(r)
            self.assertEqual(stats["checked"], 0, kw)
        self.assertIn("rejudge_last_deadlines category=x checked=0",
                      date_rejudge.last_summary_line("x", self.run_one(next_cycle_row(lifecycle=L.OPEN))))


class RecurringEvidenceTest(unittest.TestCase):
    def test_bases(self):
        one = next_cycle_row(quote="Deadline: February 16, 2026.", last="2026-02-16")
        self.assertIsNone(cycles.recurring_evidence(one, TODAY))  # a single past cycle is not evidence
        two = dict(one, cycles=[{"deadline": "2025-02-15"}, {"deadline": "2026-02-16"}])
        self.assertEqual(cycles.recurring_evidence(two, TODAY), "cycle_history")
        spaced = dict(one, cycles=[{"deadline": "2025-09-15"}, {"deadline": "2026-02-16"}])
        self.assertIsNone(cycles.recurring_evidence(spaced, TODAY))
        stated = dict(one, deadline_pattern={"month": 2, "day": 16, "quote": "q", "url": URL})
        self.assertEqual(cycles.recurring_evidence(stated, TODAY), "official_statement")
        agg = dict(one, deadline_pattern={"month": 2, "day": 16, "quote": "q", "url": "https://unstop.com/x"})
        self.assertIsNone(cycles.recurring_evidence(agg, TODAY))
        quoted = dict(one, official_evidence={"status": {
            "quote": "The scholarship is open for applications once every year.", "url": URL}})
        self.assertEqual(cycles.recurring_evidence(quoted, TODAY), "recurring_quote")
        award = dict(one, official_evidence={"funding": {"quote": "Stipends are paid annually.", "url": URL}})
        self.assertIsNone(cycles.recurring_evidence(award, TODAY))


def with_opening(**kw):
    """A next-cycle row whose 2026 cycle opened 2026-03-05 (quoted) and closed 2026-04-30."""
    r = next_cycle_row(last="2026-04-30", last_opening_date="2026-03-05", next_cycle_hint=None)
    r["official_evidence"]["last_opening_date"] = {"quote": GOOGLE, "url": URL}
    r["cycles"] = []
    r.update(kw)
    cycles.record(r, TODAY)
    return r


class ProjectionTest(unittest.TestCase):
    def test_single_cycle_opening_is_not_projected(self):
        r = with_opening()
        cycles.apply_prediction(r, TODAY)
        self.assertIsNone(r.get("expected_opens"))
        self.assertEqual(r["expected_deadline"], "2027-04-30")  # the crawler's next-cycle guess, as before

    def test_opening_projected_month_only_with_a_second_cycle(self):
        r = with_opening()
        r["cycles"].insert(0, {"opens": None, "deadline": "2025-05-15", "first_seen": "x"})
        cycles.apply_prediction(r, TODAY)
        self.assertEqual((r["expected_opens"], r["expected_opens_precision"]), ("2027-03-05", "month"))
        self.assertEqual(r["expected_opens_evidence"], {"quote": GOOGLE[:200], "url": URL})

    def test_opening_projected_with_a_recurring_quote(self):
        r = with_opening()
        r["official_evidence"]["status"] = {"quote": "Applications open once a year.", "url": URL}
        cycles.apply_prediction(r, TODAY)
        self.assertEqual(r["expected_opens"], "2027-03-05")

    def test_newer_unquoted_opening_blocks_an_older_quoted_one(self):
        r = with_opening()
        r["cycles"] = [{"opens": "2025-04-10", "deadline": "2025-05-15", "first_seen": "x",
                        "opens_quote": "Applications open April 10, 2025.", "opens_url": URL},
                       {"opens": "2026-03-05", "deadline": "2026-04-30", "first_seen": "x"}]
        self.assertIsNone(cycles.expected_opening(r, date(2027, 4, 30), TODAY))

    def test_unquoted_opening_is_never_projected(self):
        r = with_opening()
        r["cycles"] = [{"opens": "2025-04-10", "deadline": "2025-05-15", "first_seen": "x"},
                       {"opens": "2026-03-05", "deadline": "2026-04-30", "first_seen": "x"}]
        self.assertIsNone(cycles.expected_opening(r, date(2027, 4, 30), TODAY))

    def test_last_opening_must_precede_its_deadline(self):
        r = next_cycle_row(last="2026-04-30", last_opening_date="2026-05-05")
        r["official_evidence"]["last_opening_date"] = {"quote": GOOGLE, "url": URL}
        self.assertEqual(cycles.last_opening(r), (None, None, None))
        r["last_opening_date"] = "2026-03-05"
        r["official_evidence"]["last_opening_date"]["url"] = "https://unstop.com/x"
        self.assertEqual(cycles.last_opening(r), (None, None, None))


def predicted_row(**pred):
    p = {"status": L.PREDICTED, "basis": "cycle_history", "expected_opens": None,
         "expected_deadline": "2027-04-30", "cycles_seen": 2, "evidence": {"quote": "Applications close April 30, 2026",
                                                                          "url": URL},
         "based_on": "2026-04-30", "predicted_on": "2026-12-01", "expires_after": "2027-04-30"}
    p.update(pred)
    r = with_opening(lifecycle=L.UPCOMING, lifecycle_basis=L.PREDICTED, programme_status="closed",
                     deadline_basis=None, cycle_prediction=p)
    r["cycles"].insert(0, {"opens": None, "deadline": "2025-05-15", "first_seen": "x"})
    return r


class RefineTest(unittest.TestCase):
    def test_kept_prediction_gains_the_opening(self):
        r = predicted_row()
        self.assertEqual(cycles.settle_prediction(r, TODAY, NOW), ("kept", None))
        p = r["cycle_prediction"]
        self.assertEqual((p["expected_opens"], p["expected_opens_precision"]), ("2027-03-05", "month"))
        self.assertEqual(p["opens_evidence"]["url"], URL)
        self.assertEqual(p["expires_after"], "2027-04-04")  # 30 days after the expected opening
        self.assertEqual(p["expected_deadline"], "2027-04-30")
        cycles.apply_prediction(r, TODAY)
        self.assertEqual(r["expected_opens"], "2027-03-05")
        self.assertTrue(cycles.prediction_text(r).startswith("Predicted: next cycle opens around March 2027"))

    def test_opening_already_past_is_not_added(self):
        r = predicted_row()
        self.assertFalse(cycles.refine_opening(r, date(2027, 3, 10)))
        self.assertIsNone(r["cycle_prediction"]["expected_opens"])

    def test_statement_that_no_longer_passes_withdraws(self):
        quote = "There is one fellowship position available each year, which usually begins on July 1."
        r = predicted_row(basis="official_statement", expected_opens="2027-07-01", expected_deadline=None,
                          cycles_seen=0, evidence={"quote": quote, "url": URL}, expires_after="2027-07-31")
        self.assertEqual(cycles.settle_prediction(r, TODAY, NOW), ("withdrawn", None))
        self.assertEqual((L.state(r), r["cycle_prediction"]["status"]), (L.CLOSED, "withdrawn"))

    def test_statement_that_still_passes_is_kept(self):
        quote = "The application opens annually on the 15th of August and is due on the 15th of November."
        r = predicted_row(basis="official_statement", expected_opens=None, expected_deadline="2027-11-15",
                          cycles_seen=0, evidence={"quote": quote, "url": URL}, expires_after="2027-11-15")
        self.assertEqual(cycles.settle_prediction(r, TODAY, NOW), ("kept", None))


AV_HEAD = "https://archive.org/wayback/available"


def closed_row(**kw):
    r = {"record_type": "programme", "programme_id": "p1", "category": "fellowship",
         "programme_name": "Example Fellowship", "organizer": "Example Foundation", "official_url": URL,
         "programme_status": "closed", "deadline": "2026-10-15",
         "cycles": [{"opens": None, "deadline": "2026-10-15", "first_seen": "2026-09-01"}],
         "official_evidence": {"deadline": {"quote": "Applications close 15 October 2026.", "url": URL}},
         "lifecycle": L.CLOSED, "lifecycle_at": "2026-10-15", "lifecycle_reason": "deadline_passed"}
    r.update(kw)
    return r


def snapshot(ts, original=URL, status="200"):
    return {"archived_snapshots": {"closest": {"status": status, "available": True, "timestamp": ts,
                                               "url": "http://web.archive.org/web/%s/%s" % (ts, original)}}}


class Web:
    def __init__(self, avail=None, html=None):
        self.avail, self.asked = avail, []
        self.html = html or ("<html><title>Example Fellowship</title><body><h1>Example Fellowship</h1>"
                             "<p>Applications open 1 September 2025. Application deadline: 15 October 2025.</p>"
                             "</body></html>")

    def __call__(self, url):
        self.asked.append(url)
        if url.startswith(ac.AVAILABLE_ENDPOINT):
            return 200, url, json.dumps(self.avail or {"archived_snapshots": {}}), None
        if url.startswith(ac.CDX_ENDPOINT):
            return 200, url, json.dumps([["timestamp", "original", "mimetype", "statuscode"],
                                         ["20251001120000", URL, "text/html", "200"]]), None
        return 200, url, self.html, None


def go(rows, web):
    return runner.run(rows, "fellowships", fetch=web, cap=25, delay=0, now=datetime(2026, 12, 9, 3, tzinfo=timezone.utc),
                      sleep=lambda s: None)


class ArchiveTest(unittest.TestCase):
    def test_availability_hit_skips_the_cdx_index(self):
        r = closed_row()
        web = Web(avail=snapshot("20251010000000"))
        c = go([r], web)
        self.assertEqual(c["found"], 1)
        self.assertFalse(any(u.startswith(ac.CDX_ENDPOINT) for u in web.asked))
        self.assertTrue(web.asked[0].startswith(AV_HEAD) and "timestamp=20251015" in web.asked[0])

    def test_availability_miss_falls_back_to_the_cdx_index(self):
        for avail in (None, snapshot("20251010000000", status="302"),
                      snapshot("20251010000000", original="https://other.org/apply")):
            r = closed_row()
            web = Web(avail=avail)
            self.assertEqual(go([r], web)["found"], 1, avail)
            self.assertTrue(any(u.startswith(ac.CDX_ENDPOINT) for u in web.asked), avail)

    def test_closest_capture_outside_the_window_means_none_in_it(self):
        r = closed_row()
        web = Web(avail=snapshot("20250301000000"))
        self.assertEqual(go([r], web)["no_capture"], 1)
        self.assertFalse(any(u.startswith(ac.CDX_ENDPOINT) for u in web.asked))

    def test_archived_window_keeps_its_opening(self):
        r = closed_row()
        go([r], Web(avail=snapshot("20251010000000")))
        arch = [c for c in r["cycles"] if cycles.is_archived(c)][0]
        self.assertEqual((arch["deadline"], arch["opens"]), ("2025-10-15", "2025-09-01"))
        self.assertTrue(arch["opens_url"].startswith("https://web.archive.org/web/20251010000000id_/"))
        self.assertIn("1 September 2025", arch["opens_quote"])

    def test_next_cycle_rows_are_looked_up_after_closed_rows(self):
        up = next_cycle_row(quote="Applications close 15 October 2026.", last="2026-10-15",
                            programme_id="a", official_url="https://www.example-fellowship.org/a",
                            official_evidence={})
        closed = closed_row(programme_id="z", official_url="https://www.example-fellowship.org/z",
                            official_evidence={})
        self.assertEqual(ac.target_kind(up), ac.NEXT_CYCLE_TARGET)
        self.assertEqual(ac.target_kind(closed), ac.CLOSED_TARGET)
        self.assertEqual(ac.recorded_deadline(up, TODAY), "2026-10-15")
        web = Web()
        go([up, closed], web)
        first = [u for u in web.asked if u.startswith(AV_HEAD)][0]
        self.assertIn("example-fellowship.org%2Fz", first)
        for kw in ({"lifecycle_basis": L.PREDICTED}, {"deadline_basis": None}, {"deadline": "2027-01-10"},
                   {"opens_pattern": {"month": 9, "quote": "q", "url": URL}}):
            self.assertIsNone(ac.target_kind(dict(up, **kw)), kw)

    def test_parse_available(self):
        self.assertEqual(ac.parse_available(json.dumps(snapshot("20251010000000")), URL, "2026-10-15"),
                         [("20251010000000", URL)])
        for bad in ("", "{}", "not json", json.dumps(snapshot("20251010000000", status="404"))):
            self.assertEqual(ac.parse_available(bad, URL, "2026-10-15"), [], bad)


if __name__ == "__main__":
    unittest.main()
