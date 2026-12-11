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


def own_row(i, **kw):
    """A row on its own official page (rows on one page share lookups)."""
    url = "https://www.example-scholarship.org/apply/%s" % i
    return closed_row(programme_id=str(i), official_url=url,
                      official_evidence={"deadline": {"quote": "Applications close 15 October 2026.", "url": url}},
                      **kw)


def page(deadline_text="The application deadline is 15 October 2025.", name="Example Scholarship"):
    return "<html><title>%s</title><body><h1>%s</h1><p>%s</p></body></html>" % (name, name, deadline_text)


def cdx(*stamps, original=URL):
    return json.dumps([CDX_HEAD] + [["k", ts, original, "text/html", "200", "d", "1"] for ts in stamps])


class FakeWeb:
    """Answers CDX queries and capture URLs; records every URL asked."""

    def __init__(self, cdx_body=None, pages=None, cdx_status=200, page_status=200, err=None, avail=None):
        self.cdx_body = cdx_body  # None: one capture of the page asked for
        self.pages = pages if pages is not None else {}
        self.cdx_status, self.page_status, self.err = cdx_status, page_status, err
        self.avail = avail  # availability API answer (dict); None: no snapshot (the CDX index is asked)
        self.asked = []

    def __call__(self, url):
        self.asked.append(url)
        if url.startswith(ac.AVAILABLE_ENDPOINT):
            return 200, url, json.dumps(self.avail if self.avail is not None else {"archived_snapshots": {}}), None
        if self.err:
            return None, url, "", self.err
        if url.startswith(ac.CDX_ENDPOINT):
            from urllib.parse import parse_qs, urlsplit
            body = self.cdx_body if self.cdx_body is not None else \
                cdx("20251001120000", original=parse_qs(urlsplit(url).query)["url"][0])
            return self.cdx_status, url, body if self.cdx_status == 200 else "", None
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
        # a failure is the archive's, not the page's: never parked for more than a week
        self.assertEqual([ac.backoff_days(n) for n in range(1, 10)], [1, 2, 4, 7, 7, 7, 7, 7, 7])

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

    def test_a_persisting_429_stops_the_run(self):
        rows = [own_row("a"), own_row("b")]
        web = FakeWeb(page_status=429)
        c = go(rows, web)
        self.assertEqual((c["failed"], c["deferred"], c["stopped"]), (1, 1, "web:http_429"))
        self.assertEqual(len(web.asked), 3)  # availability + CDX + one capture (webfetch waited), then stop
        self.assertNotIn("archive_lookup", rows[1])  # deferred rows are not recorded

    def test_5xx_is_retried_then_a_failed_lookup_not_a_stop(self):
        for status, tries in ((500, 3), (502, 3), (503, 1)):  # 503: webfetch already waited on Retry-After
            rows = [own_row("a"), own_row("b")]
            web = FakeWeb(page_status=status)
            sleeps = []
            c = go(rows, web, sleeps=sleeps)
            self.assertEqual((c["failed"], c["deferred"], c["stopped"]), (2, 0, None), status)
            caps = [u for u in web.asked if "id_/" in u]
            self.assertEqual(len(caps), 2 * tries, status)
            self.assertEqual(c["retries"], 2 * (tries - 1), status)
            self.assertEqual(rows[0]["archive_lookup"]["reason"], "web:http_%d" % status)

    def test_unknown_outcome_raises(self):
        with self.assertRaises(ValueError):
            ac.record_outcome(closed_row(), "maybe", "x", TODAY)


class DiagnosisTest(unittest.TestCase):
    """What the first live dry runs showed: CDX timeouts, a redirected capture, the deadline's page."""

    def test_cdx_timeouts_are_retried_named_and_stop_after_four_lookups_in_a_row(self):
        rows = [own_row(i) for i in range(6)]
        web = FakeWeb(err="URLError: <urlopen error timed out>")
        sleeps = []
        c = go(rows, web, sleeps=sleeps)
        cdx_asked = [u for u in web.asked if u.startswith(ac.CDX_ENDPOINT)]
        self.assertEqual((c["failed"], c["deferred"], c["stopped"]), (4, 2, "archive_failing"))
        self.assertEqual(len(cdx_asked), 4 * 3)  # each query tried 3 times
        self.assertEqual(c["retries"], 4 * 2)
        self.assertEqual(sorted(set(s for s in sleeps if s > 2.0)), list(runner.RETRY_WAITS))
        self.assertEqual(rows[0]["archive_lookup"]["reason"], "cdx:timeout")
        self.assertEqual(c["fail_reasons"], [("cdx:timeout", 4)])
        self.assertIn("stopped=archive_failing fail_reasons=cdx:timeout:4", runner.summary_line("x", c))

    def test_a_good_lookup_resets_the_failure_run(self):
        calls = {"n": 0}

        def web(url):
            if url.startswith(ac.CDX_ENDPOINT):
                calls["n"] += 1
                if calls["n"] <= 9 or 11 <= calls["n"] <= 13:  # lookups 1-3 and 5 fail (3 tries each)
                    return None, url, "", "TimeoutError: The read operation timed out"
            return FakeWeb()(url)
        rows = [own_row(i) for i in range(6)]
        c = go(rows, web)
        self.assertEqual((c["failed"], c["found"], c["stopped"]), (4, 2, None))
        self.assertEqual([r["archive_lookup"]["outcome"] for r in rows],
                         [ac.FETCH_FAILED] * 3 + [ac.FOUND, ac.FETCH_FAILED, ac.FOUND])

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
        self.assertEqual(fp.call_args_list[1].kwargs, {"exact": True, "timeout": runner.PAGE_TIMEOUT})

    def test_cdx_query_asks_one_capture_per_day_and_few_fields(self):
        q = ac.cdx_query(URL, "2026-10-15")
        self.assertIn("collapse=timestamp%3A8", q)
        self.assertIn("fl=timestamp%2Coriginal%2Cmimetype%2Cstatuscode", q)
        body = json.dumps([["timestamp", "original", "mimetype", "statuscode"],
                           ["20251001120000", URL, "text/html", "200"]])
        self.assertEqual(ac.parse_cdx(body, URL, "2026-10-15"), [("20251001120000", URL)])


class FakeClock:
    """A clock that the fake sleep (and each request) moves forward."""

    def __init__(self, per_request=0.0):
        self.t, self.per_request = 1000.0, per_request

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class ResilienceTest(unittest.TestCase):
    """Retries with backoff, the time budget, per-page exclusions and the stop rules."""

    def test_a_timeout_then_an_answer_is_retried_after_a_wait(self):
        calls = {"n": 0}

        def web(url):
            if url.startswith(ac.CDX_ENDPOINT):
                calls["n"] += 1
                if calls["n"] == 1:
                    return None, url, "", "TimeoutError: The read operation timed out"
            return FakeWeb()(url)
        r, sleeps = closed_row(), []
        c = go([r], web, sleeps=sleeps)
        self.assertEqual((c["found"], c["retries"], c["failed"]), (1, 1, 0))
        self.assertIn(runner.RETRY_WAITS[0], sleeps)

    def test_connection_errors_and_exceptions_are_retried(self):
        for err in ("URLError: <urlopen error [Errno 111] Connection refused>",
                    "ConnectionResetError: [Errno 104] Connection reset by peer", ConnectionResetError("reset")):
            calls = {"n": 0}

            def web(url, err=err):
                calls["n"] += url.startswith(ac.CDX_ENDPOINT)
                if calls["n"] <= 2 and url.startswith(ac.CDX_ENDPOINT):
                    if isinstance(err, Exception):
                        raise err
                    return None, url, "", err
                return FakeWeb()(url)
            r = closed_row()
            c = go([r], web)
            self.assertEqual((c["found"], c["retries"]), (1, 2), err)

    def test_permanent_answers_are_not_retried(self):
        for status in (404, 400):
            web = FakeWeb(page_status=status)
            c = go([closed_row()], web)
            self.assertEqual((c["failed"], c["retries"]), (1, 0), status)

    def test_time_budget_stops_starting_lookups_and_defers_the_rest(self):
        clock = FakeClock()
        rows = [own_row(i) for i in range(5)]
        c = runner.run(rows, "x", fetch=FakeWeb(), cap=40, delay=2.0, now=NOW, sleep=clock.sleep,
                       seconds=10.0, clock=clock)
        # each lookup: availability, CDX, one capture = 3 requests, 2 delays of 2 s after the first
        self.assertEqual(c["stopped"], "time_budget")
        self.assertGreaterEqual(c["looked_up"], 1)
        self.assertEqual(c["looked_up"] + c["deferred"], 5)
        self.assertTrue(all("archive_lookup" not in r for r in rows[c["looked_up"]:]))
        self.assertIn("seconds=", runner.summary_line("x", c))

    def test_no_retry_past_the_budget(self):
        clock = FakeClock()
        web = FakeWeb(err="URLError: <urlopen error timed out>")
        c = runner.run([closed_row()], "x", fetch=web, cap=40, delay=2.0, now=NOW, sleep=clock.sleep,
                       seconds=3.0, clock=clock)
        self.assertEqual((c["failed"], c["retries"]), (1, 0))

    def test_a_page_the_archive_excludes_is_blocked_for_that_row_only(self):
        rows = [own_row("a"), own_row("b")]

        def web(url):
            if url.startswith(ac.CDX_ENDPOINT) and "apply%2Fa" in url:
                return 403, url, "org.archive.wayback.exception.AdministrativeAccessException: Blocked Site Error", "http_403"
            return FakeWeb()(url)
        c = go(rows, web)
        self.assertEqual((c["blocked"], c["found"], c["stopped"]), (1, 1, None))
        rec = rows[0]["archive_lookup"]
        self.assertEqual((rec["outcome"], rec["reason"], rec["retry_after"]), (ac.BLOCKED, "cdx:excluded", "2027-01-06"))

    def test_availability_api_failure_falls_back_to_cdx(self):
        for answer in ((502, "", "http_502"), (None, "", "TimeoutError: timed out"),
                       (200, json.dumps({"archived_snapshots": {}, "error": {"code": "timeout"}}), None)):
            def web(url, answer=answer):
                if url.startswith(ac.AVAILABLE_ENDPOINT):
                    return answer[0], url, answer[1], answer[2]
                return FakeWeb()(url)
            c = go([closed_row()], web)
            self.assertEqual((c["found"], c["stopped"]), (1, None), answer)

    def test_a_failed_lookup_never_closes_or_changes_the_row(self):
        r = closed_row(lifecycle=L.UPCOMING, programme_status="upcoming", deadline_basis="next_cycle", deadline=None)
        before = {k: copy.deepcopy(v) for k, v in r.items()}
        go([r], FakeWeb(err="URLError: <urlopen error [Errno 111] Connection refused>"))
        self.assertEqual(r["archive_lookup"]["reason"], "cdx:refused")
        self.assertEqual({k: v for k, v in r.items() if k != "archive_lookup"}, before)

    def test_reason_kinds(self):
        cases = {"URLError: <urlopen error [Errno 111] Connection refused>": "refused",
                 "ConnectionResetError: [Errno 104] Connection reset by peer": "reset",
                 "RemoteDisconnected: Remote end closed connection without response": "closed",
                 "URLError: <urlopen error [Errno -2] Name or service not known>": "dns",
                 "URLError: <urlopen error [Errno 101] Network is unreachable>": "unreachable",
                 "TimeoutError: The read operation timed out": "timeout"}
        for err, kind in cases.items():
            self.assertEqual(ac.reason_kind(err), kind, err)
            self.assertTrue(ac.transient(kind))
        self.assertTrue(ac.transient("http_502", 502))
        self.assertFalse(ac.transient("http_503", 503))  # webfetch already honoured Retry-After
        self.assertFalse(ac.transient("http_404", 404))
        self.assertTrue(ac.excluded_page("<p>This URL has been excluded from the Wayback Machine.</p>"))
        self.assertFalse(ac.excluded_page("<p>Forbidden</p>"))

    def test_capture_with_a_default_port_is_the_same_page(self):
        body = cdx("20251001120000", original="http://www.example-scholarship.org:80/apply")
        self.assertEqual(len(ac.parse_cdx(body, URL, "2026-10-15")), 1)

    def test_closest_capture_outside_the_window_is_no_capture_without_cdx(self):
        far = {"archived_snapshots": {"closest": {"status": "200", "available": True, "timestamp": "20240515161951",
                                                  "url": "http://web.archive.org/web/20240515161951/" + URL}}}
        r, web = closed_row(), FakeWeb(avail=far)
        c = go([r], web)
        self.assertEqual((c["no_capture"], c["requests"]), (1, 1))
        self.assertFalse(any(u.startswith(ac.CDX_ENDPOINT) for u in web.asked))

    def test_availability_answers_that_prove_nothing_ask_cdx(self):
        near_302 = {"archived_snapshots": {"closest": {"status": "302", "timestamp": "20251001000000",
                                                       "url": "http://web.archive.org/web/20251001000000/" + URL}}}
        other_page = {"archived_snapshots": {"closest": {"status": "200", "timestamp": "20240101000000",
                                                         "url": "http://web.archive.org/web/20240101000000/https://x.org/"}}}
        timed_out = {"archived_snapshots": {}, "error": {"code": "timeout", "message": "client timeout at 5.0 seconds"}}
        for answer in (near_302, other_page, timed_out, {"archived_snapshots": {}}):
            self.assertFalse(ac.available_none_in_window(answer, URL, "2026-10-15"), answer)
            r, web = closed_row(), FakeWeb(avail=answer)
            self.assertEqual(go([r], web)["found"], 1, answer)
            self.assertTrue(any(u.startswith(ac.CDX_ENDPOINT) for u in web.asked))

    def test_availability_answers_neither_count_nor_reset_the_failure_streak(self):
        def web(url):
            if url.startswith(ac.AVAILABLE_ENDPOINT):
                if "n&timestamp" in url:  # these pages: closest capture far outside the window
                    page_url = url.split("url=")[1].split("&")[0].replace("%3A", ":").replace("%2F", "/")
                    return 200, url, json.dumps({"archived_snapshots": {"closest": {
                        "status": "200", "timestamp": "20200101000000",
                        "url": "http://web.archive.org/web/20200101000000/" + page_url}}}), None
                return 200, url, json.dumps({"archived_snapshots": {}}), None
            return None, url, "", "ConnectionResetError: [Errno 104] Connection reset by peer"
        rows = [own_row("%d%s" % (i, "f" if i % 2 else "n")) for i in range(10)]  # interleaved
        c = go(rows, web)
        self.assertEqual(c["stopped"], "archive_failing")
        self.assertEqual(c["failed"], 4)
        self.assertGreaterEqual(c["no_capture"], 3)

    def test_budget_env(self):
        old = os.environ.get("XLAKE_ARCHIVE_SECONDS")
        try:
            os.environ["XLAKE_ARCHIVE_SECONDS"] = "bad"
            self.assertEqual(runner.lookup_seconds(), runner.DEFAULT_SECONDS)
            os.environ["XLAKE_ARCHIVE_SECONDS"] = "120"
            self.assertEqual(runner.lookup_seconds(), 120.0)
        finally:
            if old is None:
                os.environ.pop("XLAKE_ARCHIVE_SECONDS", None)
            else:
                os.environ["XLAKE_ARCHIVE_SECONDS"] = old


NSP = "https://scholarships.gov.in/All-Scholarships"
NSP_FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "listings", "nsp_central.html")


def nsp_row(slug, recorded):
    """A closed NSP listing row (its dates are read from the shared listing page)."""
    return closed_row(programme_id="scholarship-nsp-" + slug, programme_name=slug.replace("-", " ").title(),
                      organizer="National Scholarship Portal (Government of India)", official_url=NSP,
                      listing_id="nsp-central-sector", listing_url=NSP, deadline=recorded,
                      cycles=[{"opens": None, "deadline": recorded, "first_seen": "2026-06-01"}],
                      official_evidence={"last_deadline": {"quote": "Student Application Closed on : x", "url": NSP}})


def archived_nsp():
    """The listing as archived a year earlier (every date one year back)."""
    with open(NSP_FIXTURE, encoding="utf-8") as fh:
        return fh.read().replace("2026", "2025").replace("2027", "2026")


class SharedPageTest(unittest.TestCase):
    """Rows on one page cost one CDX query and at most PER_ROW captures per run."""

    def test_rows_on_one_page_share_cdx_and_captures(self):
        rows = [closed_row(programme_id=str(i), deadline="2026-10-%02d" % (10 + i),
                           cycles=[{"opens": None, "deadline": "2026-10-%02d" % (10 + i), "first_seen": "x"}])
                for i in range(5)]
        rows.append(closed_row(programme_id="other", programme_name="Unrelated Award"))
        web = FakeWeb(pages={"id_/": page("The application deadline is 12 October 2025.")})
        c = go(rows, web, cap=1)
        self.assertEqual(sum(1 for u in web.asked if u.startswith(ac.CDX_ENDPOINT)), 1)
        self.assertLessEqual(sum(1 for u in web.asked if "id_/" in u), ac.PER_ROW)
        self.assertEqual((c["looked_up"], c["pages"], c["deferred"]), (6, 1, 0))
        # each row matched on its own: the name and its own 330-400 day gap
        self.assertEqual([r["archive_lookup"]["outcome"] for r in rows],
                         [ac.FOUND] * 5 + [ac.NO_MATCH])
        self.assertEqual(c["requests"], len(web.asked))

    def test_shared_query_spans_every_rows_window(self):
        q = ac.cdx_query(URL, "2026-03-01", "2026-10-15")
        self.assertIn("from=20241216", q)  # 2025-03-01 - 75 days
        self.assertIn("to=20251229", q)    # 2025-10-15 + 75 days
        ts = ["20250301000000", "20251001000000"]
        body = cdx(*ts)
        self.assertEqual([t for t, _ in ac.parse_cdx(body, URL, "2026-03-01")], ["20250301000000"])
        self.assertEqual([t for t, _ in ac.parse_cdx(body, URL, "2026-10-15")], ["20251001000000"])

    def test_cached_cdx_failure_counts_once_toward_the_stop_rule(self):
        rows = [closed_row(programme_id=str(i)) for i in range(5)]
        c = go(rows, FakeWeb(err="URLError: <urlopen error timed out>"))
        # one query, tried 3 times, shared by all five rows: one failed page, no stop
        self.assertEqual((c["failed"], c["pages"], c["requests"], c["stopped"]), (5, 1, 3, None))


class ListingRowTest(unittest.TestCase):
    """A listing row's past deadline comes only from its own block on the archived listing."""

    def web(self, html):
        return FakeWeb(cdx_body=cdx("20251001120000", original=NSP), pages={"id_/": html})

    def test_listing_rows_take_their_own_blocks_deadline(self):
        nmms = nsp_row("national-means-cum-merit-scholarship", "2026-11-15")
        beedi = nsp_row("financial-assistance-for-education-to-the-wards-of-beedi-cine-iomc-lsdm-pre-matr",
                        "2026-10-31")
        web = self.web(archived_nsp())
        c = go([nmms, beedi], web)
        self.assertEqual((c["found"], c["pages"], len(web.asked)), (2, 1, 2))
        arch = {r["programme_id"]: [x for x in r["cycles"] if cycles.is_archived(x)][0] for r in (nmms, beedi)}
        self.assertEqual(arch[nmms["programme_id"]]["deadline"], "2025-11-15")
        self.assertEqual(arch[nmms["programme_id"]]["evidence"]["quote"], "Student Application Closed on : 15-11-2025")
        self.assertEqual(arch[beedi["programme_id"]]["deadline"], "2025-10-31")
        self.assertEqual(arch[nmms["programme_id"]]["evidence"]["original_url"], NSP)

    def test_a_date_in_another_schemes_block_is_never_this_rows(self):
        # NEC's block states no deadline; NMMS's block on the same page says 15-11-2025.
        nec = nsp_row("financial-support-to-the-students-of-ner-for-higher-professional-courses-nec-mer",
                      "2026-11-15")
        c = go([nec], self.web(archived_nsp()))
        self.assertEqual(c["no_match"], 1)
        self.assertFalse(any(cycles.is_archived(x) for x in nec["cycles"]))

    def test_scheme_missing_from_archived_listing_is_no_match(self):
        row = nsp_row("a-scheme-that-did-not-exist-last-year", "2026-11-15")
        self.assertEqual(go([row], self.web(archived_nsp()))["no_match"], 1)

    def test_unknown_listing_is_no_match(self):
        row = nsp_row("national-means-cum-merit-scholarship", "2026-11-15")
        row["listing_id"] = "no-such-listing"
        self.assertEqual(go([row], self.web(archived_nsp()))["no_match"], 1)

    def test_listing_row_looks_up_its_listing_page(self):
        row = nsp_row("national-means-cum-merit-scholarship", "2026-11-15")
        row["official_url"] = "https://scholarships.gov.in/public/scheme/nmms"
        self.assertEqual(ac.lookup_url(row), NSP)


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
        rows = [own_row(i) for i in range(3)]
        sleeps = []
        c = go(rows, FakeWeb(), cap=2, sleeps=sleeps)
        self.assertEqual((c["looked_up"], c["found"], c["deferred"]), (2, 2, 1))
        self.assertTrue(sleeps and all(s >= 2.0 for s in sleeps))

    def test_delay_has_a_four_second_floor(self):
        old = os.environ.get("XLAKE_ARCHIVE_DELAY")
        try:
            os.environ["XLAKE_ARCHIVE_DELAY"] = "0.1"
            self.assertEqual(runner.lookup_delay(), 4.0)  # at most 15 requests a minute
            os.environ["XLAKE_ARCHIVE_LOOKUPS"] = "bad"
            self.assertEqual(runner.lookup_cap(), 40)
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
        # A sentence with both: only the month between the opening verb and the deadline cue.
        both = detect_opens_pattern("Applications open every September and close in November.", URL)
        self.assertEqual((both["month"], both["day"]), (9, None))
        self.assertIsNone(detect_opens_pattern("Applications close every November and open in September.", URL))
        # A programme start is not an application opening.
        self.assertIsNone(detect_opens_pattern(
            "There is one fellowship position available each year, which usually begins on July 1.", URL))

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


class DueUnderCurrentBackoffTests(unittest.TestCase):
    """A fetch_failed record written under an older, longer backoff is due by today's rule."""

    def _row(self, rec):
        return {"archive_lookup": rec}

    def test_old_long_retry_is_clamped(self):
        from core import archive_cycles as ac
        rec = {"outcome": ac.FETCH_FAILED, "checked_at": "2026-12-01T00:00:00Z", "fail_count": 6,
               "retry_after": "2026-12-31"}
        self.assertFalse(ac.due(self._row(rec), date(2026, 12, 7)))
        self.assertTrue(ac.due(self._row(rec), date(2026, 12, 8)))   # 2026-12-01 + 7 days

    def test_shorter_stored_retry_wins(self):
        from core import archive_cycles as ac
        rec = {"outcome": ac.FETCH_FAILED, "checked_at": "2026-12-01T00:00:00Z", "fail_count": 1,
               "retry_after": "2026-12-02"}
        self.assertTrue(ac.due(self._row(rec), date(2026, 12, 2)))

    def test_other_outcomes_keep_their_retry(self):
        from core import archive_cycles as ac
        rec = {"outcome": ac.NO_CAPTURE, "checked_at": "2026-12-01T00:00:00Z", "retry_after": "2027-05-30"}
        self.assertFalse(ac.due(self._row(rec), date(2026, 12, 20)))
