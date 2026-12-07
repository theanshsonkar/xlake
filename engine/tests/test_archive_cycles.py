"""Past cycles from archived copies of official pages (core/archive_cycles + pipeline/archive_cycles),
and official recurring deadline statements (opportunity_text.detect_deadline_pattern). Offline:
fake CDX index and fake capture HTML."""
import copy
import json
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import archive_cycles as ac, cycles, lifecycle as L  # noqa: E402
from core.opportunity_text import detect_deadline_pattern, detect_opens_pattern  # noqa: E402
from pipeline import archive_cycles as runner  # noqa: E402

TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc)
URL = "https://www.example-scholarship.org/apply"
CDX_HEAD = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]


def closed_row(**kw):
    """Closed by its 2026-10-15 deadline, one recorded cycle, on its official page."""
    r = {"record_type": "programme", "programme_id": "p1", "category": "scholarship",
         "programme_name": "Example Scholarship", "organizer": "Example Foundation", "official_url": URL,
         "programme_status": "closed", "deadline": "2026-10-15",
         "cycles": [{"opens": None, "deadline": "2026-10-15", "first_seen": "2026-09-01"}],
         "official_evidence": {"deadline": {"quote": "Applications close 15 October 2026.", "url": URL}},
         "lifecycle": L.CLOSED, "lifecycle_at": "2026-10-15", "lifecycle_reason": "deadline_passed"}
    r.update(kw)
    return r


def page(deadline_text="The application deadline is 15 October 2025.", name="Example Scholarship"):
    return "<html><title>%s</title><body><h1>%s</h1><p>%s</p></body></html>" % (name, name, deadline_text)


def cdx(*stamps, original=URL):
    return json.dumps([CDX_HEAD] + [["k", ts, original, "text/html", "200", "d", "1"] for ts in stamps])


class FakeWeb:
    """Answers CDX queries and capture URLs; records every URL asked."""

    def __init__(self, cdx_body=None, pages=None, cdx_status=200, page_status=200, err=None):
        self.cdx_body = cdx(["20251001120000"][0]) if cdx_body is None else cdx_body
        self.pages = pages if pages is not None else {}
        self.cdx_status, self.page_status, self.err = cdx_status, page_status, err
        self.asked = []

    def __call__(self, url):
        self.asked.append(url)
        if self.err:
            return None, url, "", self.err
        if url.startswith(ac.CDX_ENDPOINT):
            return self.cdx_status, url, self.cdx_body if self.cdx_status == 200 else "", None
        if self.page_status != 200:
            return self.page_status, url, "", "http_%d" % self.page_status
        for key, html in self.pages.items():
            if key in url:
                return 200, url, html, None
        return 200, url, page(), None


def go(rows, web, cap=25, sleeps=None):
    return runner.run(rows, "scholarships", fetch=web, cap=cap, delay=2.0, now=NOW,
                      sleep=(sleeps.append if sleeps is not None else (lambda s: None)))


class OutcomeTest(unittest.TestCase):
    def test_found_adds_archived_cycle(self):
        r = closed_row()
        c = go([r], FakeWeb())
        self.assertEqual((c["looked_up"], c["found"]), (1, 1))
        self.assertEqual(r["archive_lookup"]["outcome"], ac.FOUND)
        self.assertIsNone(r["archive_lookup"]["retry_after"])
        arch = [x for x in r["cycles"] if cycles.is_archived(x)]
        self.assertEqual(len(arch), 1)
        self.assertEqual(arch[0]["deadline"], "2025-10-15")
        ev = arch[0]["evidence"]
        self.assertEqual(ev["source"], cycles.ARCHIVED_SOURCE)
        self.assertEqual(ev["original_url"], URL)
        self.assertEqual(ev["captured_at"], "2025-10-01")
        self.assertEqual(ev["url"], "https://web.archive.org/web/20251001120000id_/" + URL)
        self.assertIn("15 October 2025", ev["quote"])
        self.assertLessEqual(len(ev["quote"]), 300)

    def test_found_is_never_looked_up_again(self):
        r = closed_row()
        go([r], FakeWeb())
        r["cycles"] = r["cycles"][-1:]  # even if history were lost
        web = FakeWeb()
        c = go([r], web)
        self.assertEqual((c["looked_up"], web.asked), (0, []))

    def test_no_capture_empty_index(self):
        for body in ("", "[]", cdx()):
            r = closed_row()
            c = go([r], FakeWeb(cdx_body=body))
            self.assertEqual(c["no_capture"], 1, body)
            self.assertEqual(r["archive_lookup"]["retry_after"], "2027-06-05")  # 180 days

    def test_no_capture_when_captures_are_another_url_or_outside_window(self):
        body = json.dumps([CDX_HEAD, ["k", "20251001000000", "https://other.org/apply", "text/html", "200", "d", "1"],
                           ["k", "20250301000000", URL, "text/html", "200", "d", "1"]])
        r = closed_row()
        self.assertEqual(go([r], FakeWeb(cdx_body=body))["no_capture"], 1)

    def test_no_match_when_page_does_not_name_programme(self):
        r = closed_row()
        c = go([r], FakeWeb(pages={"id_/": page(name="Another Award")}))
        self.assertEqual(c["no_match"], 1)
        self.assertEqual(r["archive_lookup"]["outcome"], ac.NO_MATCH)
        self.assertFalse(any(cycles.is_archived(x) for x in r["cycles"]))

    def test_no_match_on_event_or_result_date(self):
        r = closed_row()
        html = page("Results will be announced on 15 October 2025. The ceremony is on 20 October 2025.")
        self.assertEqual(go([r], FakeWeb(pages={"id_/": html}))["no_match"], 1)

    def test_fetch_failed_backs_off(self):
        r = closed_row()
        c = go([r], FakeWeb(page_status=404))
        self.assertEqual(c["failed"], 1)
        rec = r["archive_lookup"]
        self.assertEqual((rec["outcome"], rec["fail_count"], rec["retry_after"]), (ac.FETCH_FAILED, 1, "2026-12-08"))
        r["archive_lookup"]["retry_after"] = "2026-12-07"
        go([r], FakeWeb(page_status=404))
        self.assertEqual((r["archive_lookup"]["fail_count"], r["archive_lookup"]["retry_after"]), (2, "2026-12-09"))
        self.assertEqual(ac.backoff_days(9), 30)

    def test_robots_blocks_and_stops_run(self):
        rows = [closed_row(programme_id="a"), closed_row(programme_id="b")]
        web = FakeWeb(err="robots_disallow")
        c = go(rows, web)
        self.assertEqual((c["blocked"], c["deferred"], c["stopped"], len(web.asked)), (1, 1, "cdx:robots", 1))
        self.assertEqual(rows[0]["archive_lookup"]["outcome"], ac.BLOCKED)
        self.assertNotIn("archive_lookup", rows[1])

    def test_403_is_blocked_never_retried(self):
        rows = [closed_row(programme_id="a"), closed_row(programme_id="b")]
        web = FakeWeb(cdx_status=403)
        c = go(rows, web)
        self.assertEqual((c["blocked"], c["stopped"], len(web.asked)), (1, "cdx:http_403", 1))

    def test_429_and_5xx_stop_the_run(self):
        for status in (429, 503):
            rows = [closed_row(programme_id="a"), closed_row(programme_id="b")]
            web = FakeWeb(page_status=status)
            c = go(rows, web)
            self.assertEqual((c["failed"], c["deferred"], c["stopped"]), (1, 1, "web:http_%d" % status))
            self.assertEqual(len(web.asked), 2)  # CDX + one capture, then stop

    def test_unknown_outcome_raises(self):
        with self.assertRaises(ValueError):
            ac.record_outcome(closed_row(), "maybe", "x", TODAY)


class DiagnosisTest(unittest.TestCase):
    """What the first live dry runs showed: CDX timeouts, a redirected capture, the deadline's page."""

    def test_cdx_timeouts_are_named_and_stop_after_three_in_a_row(self):
        rows = [closed_row(programme_id=str(i)) for i in range(5)]
        web = FakeWeb(err="URLError: <urlopen error timed out>")
        c = go(rows, web)
        self.assertEqual((c["failed"], c["deferred"], c["stopped"], len(web.asked)), (3, 2, "cdx_failing", 3))
        self.assertEqual(rows[0]["archive_lookup"]["reason"], "cdx:timeout")
        self.assertEqual(c["fail_reasons"], [("cdx:timeout", 3)])
        self.assertIn("stopped=cdx_failing fail_reasons=cdx:timeout:3", runner.summary_line("x", c))

    def test_a_good_lookup_resets_the_cdx_failure_run(self):
        rows = [closed_row(programme_id=str(i)) for i in range(4)]
        calls = {"n": 0}

        def web(url):
            calls["n"] += 1
            if url.startswith(ac.CDX_ENDPOINT) and calls["n"] in (1, 2, 5):
                return None, url, "", "TimeoutError: The read operation timed out"
            return FakeWeb()(url)
        c = go(rows, web)
        self.assertEqual((c["failed"], c["found"], c["stopped"]), (3, 1, None))

    def test_tls_reason(self):
        r = closed_row()
        go([r], FakeWeb(err="tls: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED]>"))
        self.assertEqual(r["archive_lookup"]["reason"], "cdx:tls")

    def test_redirect_to_nearby_timestamp_of_same_page_is_read(self):
        def web(url):
            if url.startswith(ac.CDX_ENDPOINT):
                return 200, url, cdx("20251001120000"), None
            return 200, "https://web.archive.org/web/20251003080000id_/http://example-scholarship.org/apply/", page(), None
        r = closed_row()
        self.assertEqual(go([r], web)["found"], 1)

    def test_redirect_away_from_the_page_is_not_read(self):
        for final in ("https://web.archive.org/web/20251003080000id_/https://other.org/",
                      "https://web.archive.org/web/20251003080000/" + URL,      # not the raw form
                      "https://www.example-scholarship.org/apply"):
            def web(url, final=final):
                if url.startswith(ac.CDX_ENDPOINT):
                    return 200, url, cdx("20251001120000"), None
                return 200, final, page(), None
            r = closed_row()
            go([r], web)
            self.assertEqual((r["archive_lookup"]["outcome"], r["archive_lookup"]["reason"]),
                             (ac.FETCH_FAILED, "web:redirect_off_capture"), final)

    def test_looks_up_the_page_the_deadline_was_quoted_from(self):
        deep = "https://www.example-scholarship.org/programmes/graduate"
        r = closed_row(official_url="https://www.example-scholarship.org/programs/",
                       official_evidence={"deadline": {"quote": "Deadline 15 October 2026.", "url": deep}})
        self.assertEqual(ac.lookup_url(r), deep)
        web = FakeWeb(cdx_body=cdx("20251001120000", original=deep))
        self.assertEqual(go([r], web)["found"], 1)
        self.assertIn("graduate", web.asked[0])
        for other in ("https://unstop.com/x", "https://another-site.org/deadline"):
            r2 = closed_row(official_evidence={"deadline": {"quote": "q", "url": other}})
            self.assertEqual(ac.lookup_url(r2), URL, other)

    def test_default_fetch_gives_cdx_a_long_timeout_and_exact_mode(self):
        from unittest import mock
        with mock.patch("core.webfetch.fetch_page", return_value=(200, "u", "[]", None)) as fp:
            runner.default_fetch(ac.cdx_query(URL, "2026-10-15"))
            runner.default_fetch(ac.capture_url("20251001120000", URL))
        self.assertEqual(fp.call_args_list[0].kwargs, {"exact": True, "timeout": runner.CDX_TIMEOUT})
        self.assertEqual(fp.call_args_list[1].kwargs, {"exact": True, "timeout": None})

    def test_cdx_query_asks_one_capture_per_day_and_few_fields(self):
        q = ac.cdx_query(URL, "2026-10-15")
        self.assertIn("collapse=timestamp%3A8", q)
        self.assertIn("fl=timestamp%2Coriginal%2Cmimetype%2Cstatuscode", q)
        body = json.dumps([["timestamp", "original", "mimetype", "statuscode"],
                           ["20251001120000", URL, "text/html", "200"]])
        self.assertEqual(ac.parse_cdx(body, URL, "2026-10-15"), [("20251001120000", URL)])


class GapRuleTest(unittest.TestCase):
    def _found(self, archived_deadline):
        d = date.fromisoformat(archived_deadline)
        text = "The application deadline is %d %s %d." % (d.day, d.strftime("%B"), d.year)
        r = closed_row()
        go([r], FakeWeb(pages={"id_/": page(text)}))
        return r["archive_lookup"]["outcome"]

    def test_330_to_400_days(self):
        # recorded 2026-10-15
        self.assertEqual(self._found("2025-11-19"), ac.FOUND)    # 330 days
        self.assertEqual(self._found("2025-09-10"), ac.FOUND)    # 400 days
        self.assertEqual(self._found("2025-11-20"), ac.NO_MATCH)  # 329 days
        self.assertEqual(self._found("2025-09-09"), ac.NO_MATCH)  # 401 days

    def test_match_cycle_prefers_closest_to_a_year(self):
        ws = [{"end": date(2025, 9, 12)}, {"end": date(2025, 10, 14)}]
        self.assertEqual(ac.match_cycle(ws, "2026-10-15")["end"], date(2025, 10, 14))


class SelectionTest(unittest.TestCase):
    def test_aggregator_url_is_never_looked_up(self):
        r = closed_row(official_url="https://unstop.com/scholarships/example-123")
        web = FakeWeb()
        c = go([r], web)
        self.assertEqual((c["looked_up"], web.asked), (0, []))
        self.assertIsNone(ac.recorded_deadline(r, TODAY))

    def test_cdx_query_is_the_official_url_a_year_before(self):
        q = ac.cdx_query(URL, "2026-10-15")
        self.assertTrue(q.startswith("https://web.archive.org/cdx/search/cdx?"))
        self.assertIn("url=https%3A%2F%2Fwww.example-scholarship.org%2Fapply", q)
        self.assertIn("from=20250801", q)   # 2025-10-15 - 75 days
        self.assertIn("to=20251229", q)     # 2025-10-15 + 75 days
        self.assertIn("filter=statuscode%3A200", q)

    def test_only_closed_rows_with_exactly_one_recent_cycle(self):
        self.assertEqual(ac.recorded_deadline(closed_row(), TODAY), "2026-10-15")
        two = closed_row(cycles=[{"deadline": "2025-10-15"}, {"deadline": "2026-10-15"}])
        self.assertIsNone(ac.recorded_deadline(two, TODAY))
        old = closed_row(deadline="2025-11-01", cycles=[{"deadline": "2025-11-01"}])
        self.assertIsNone(ac.recorded_deadline(old, TODAY))  # next cycle already past
        live = closed_row(lifecycle=L.OPEN, lifecycle_reason=None, deadline="2027-01-01", cycles=[])
        self.assertIsNone(ac.recorded_deadline(live, TODAY))
        for kw in ({"discontinued": True}, {"is_duplicate": True}, {"lifecycle_reason": "removed"},
                   {"opens_pattern": {"month": 9, "quote": "q", "url": URL}}, {"record_type": "hackathon"}):
            self.assertIsNone(ac.recorded_deadline(closed_row(**kw), TODAY), kw)

    def test_cap_limits_lookups(self):
        rows = [closed_row(programme_id=str(i)) for i in range(3)]
        sleeps = []
        c = go(rows, FakeWeb(), cap=2, sleeps=sleeps)
        self.assertEqual((c["looked_up"], c["found"], c["deferred"]), (2, 2, 1))
        self.assertTrue(sleeps and all(s >= 2.0 for s in sleeps))

    def test_delay_has_a_two_second_floor(self):
        old = os.environ.get("XLAKE_ARCHIVE_DELAY")
        try:
            os.environ["XLAKE_ARCHIVE_DELAY"] = "0.1"
            self.assertEqual(runner.lookup_delay(), 2.0)
            os.environ["XLAKE_ARCHIVE_LOOKUPS"] = "bad"
            self.assertEqual(runner.lookup_cap(), 25)
        finally:
            os.environ.pop("XLAKE_ARCHIVE_LOOKUPS", None)
            if old is None:
                os.environ.pop("XLAKE_ARCHIVE_DELAY", None)
            else:
                os.environ["XLAKE_ARCHIVE_DELAY"] = old

    def test_not_due_is_skipped(self):
        r = closed_row(archive_lookup={"outcome": ac.NO_MATCH, "retry_after": "2027-03-01"})
        web = FakeWeb()
        self.assertEqual(go([r], web)["skipped_until"], 1)
        self.assertEqual(web.asked, [])


class HistoryOnlyTest(unittest.TestCase):
    def test_archived_page_never_sets_current_status_or_deadline(self):
        r = closed_row()
        before = {k: copy.deepcopy(r.get(k)) for k in
                  ("lifecycle", "lifecycle_at", "lifecycle_reason", "deadline", "last_deadline",
                   "programme_status", "opening_date", "official_url", "official_evidence")}
        html = page("Applications are now open! The application deadline is 15 October 2025.")
        go([r], FakeWeb(pages={"id_/": html}))
        self.assertEqual(r["archive_lookup"]["outcome"], ac.FOUND)
        self.assertEqual({k: r.get(k) for k in before}, before)

    def test_prediction_says_one_cycle_is_archived(self):
        r = closed_row()
        go([r], FakeWeb())
        nc = cycles.finalize([r], TODAY, NOW.isoformat())["next_cycle"]
        self.assertEqual(nc["predicted"], 1)
        p = r["cycle_prediction"]
        self.assertEqual((p["basis"], p["cycles_seen"], p["cycles_archived"]), ("cycle_history", 2, 1))
        self.assertEqual(p["expected_deadline"], "2027-10-15")
        self.assertEqual(p["evidence"]["url"], URL)  # the live official page, not the archive
        self.assertEqual(p["archive_evidence"][0]["original_url"], URL)
        self.assertEqual(cycles.prediction_text(r),
                         "Predicted: next cycle closes around October 2027 "
                         "(based on 2 past cycles (one from an archived copy of the official page))")

    def test_one_cycle_without_archive_is_still_not_predicted(self):
        r = closed_row()
        self.assertEqual(cycles.judge(r, TODAY), (None, "one_cycle"))


class DeadlinePatternTest(unittest.TestCase):
    POSITIVE = (("The deadline is 15 January each year.", 1, 15),
                ("Applications close annually in March.", 3, None),
                ("Nominations are due every year on 1 June.", 6, 1),
                ("Applications open every September and close in November each year.", 11, None))
    NEGATIVE = ("The deadline this year is 15 January.",
                "The application deadline for 2026 is March 1.",
                "Applications are due annually on 1 March 2026.",
                "The conference is held every year in March.",
                "Results are announced each year in May; the application deadline is in March.",
                "Our office closes every year in December.",
                "The award ceremony takes place annually in June, after the deadline.")

    def test_positive(self):
        for text, month, day in self.POSITIVE:
            got = detect_deadline_pattern(text, URL)
            self.assertIsNotNone(got, text)
            self.assertEqual((got["month"], got["day"], got["url"]), (month, day, URL), text)
            self.assertEqual(got["quote"], text)

    def test_negative(self):
        for text in self.NEGATIVE:
            self.assertIsNone(detect_deadline_pattern(text, URL), text)

    def test_opens_pattern_unchanged(self):
        self.assertEqual(detect_opens_pattern("Applications open every September.", URL)["month"], 9)
        self.assertIsNone(detect_opens_pattern("Applications open every September and close in November.", URL))

    def test_deadline_statement_predicts(self):
        r = closed_row(cycles=[], deadline=None, last_deadline="2026-01-15", official_evidence={},
                       deadline_pattern={"month": 1, "day": 15, "url": URL,
                                         "quote": "The deadline is 15 January each year."})
        p, why = cycles.judge(r, date(2026, 11, 1))
        self.assertIsNone(why)
        self.assertEqual((p["basis"], p["expected_opens"], p["expected_deadline"]),
                         ("official_statement", None, "2027-01-15"))
        self.assertEqual(p["evidence"]["quote"], "The deadline is 15 January each year.")

    def test_month_only_deadline_is_month_end(self):
        r = closed_row(cycles=[], deadline=None, official_evidence={},
                       deadline_pattern={"month": 3, "day": None, "url": URL,
                                         "quote": "Applications close annually in March."})
        p = cycles.predict_next(r, TODAY)
        self.assertEqual(p["expected_deadline"], "2027-03-31")
        self.assertEqual(cycles.next_cycle_text(p), "Closes around March each year (official page)")

    def test_deadline_statement_from_aggregator_is_refused(self):
        r = closed_row(cycles=[], deadline=None, official_evidence={},
                       deadline_pattern={"month": 3, "day": 31, "url": "https://unstop.com/x",
                                         "quote": "Applications close annually in March."})
        self.assertEqual(cycles.judge(r, TODAY), (None, "no_quote"))


if __name__ == "__main__":
    unittest.main()
