"""Workday reads through core.pacing with a fake HTTP layer: 429 with and without Retry-After,
cooldown then success, bot challenges never retried, detail reads never wait, budget refusals."""
import email.message
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from core import pacing  # noqa: E402

TOKEN = "acme.wd5.myworkdayjobs.com|acme|Ext"
LIST_URL = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Ext/jobs"


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def __call__(self):
        return self.t

    def waited(self, seconds):
        return any(abs(s - seconds) < 0.01 for s in self.slept)

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


class Resp:
    def __init__(self, payload):
        self.raw = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def getcode(self):
        return 200

    def read(self):
        return self.raw


def http_429(headers=None, body=b"{}"):
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(LIST_URL, 429, "Too Many Requests", msg, io.BytesIO(body))


def page(n, total):
    return {"total": total, "jobPostings": [
        {"title": "Software Engineer {}".format(i), "externalPath": "/job/X/SE_{}".format(i),
         "locationsText": "Bengaluru, India", "postedOn": "Posted Today"} for i in range(n)]}


class WorkdayPacingTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.calls = []
        for key in list(boards._host_last):
            boards._host_last.pop(key, None)
        patches = [
            mock.patch.object(boards.robots, "allowed", return_value=(True, "")),
            mock.patch.object(boards.robots, "crawl_delay", return_value=0.0),
            mock.patch.object(boards.cache, "get", return_value=None),
            mock.patch.object(boards.cache, "put"),
            mock.patch.object(boards.time, "sleep", side_effect=self.clock.sleep),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(pacing.reset_for_tests)

    def script(self, *responses):
        responses = list(responses)

        def urlopen(req, timeout=None):
            self.calls.append(req.full_url)
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return Resp(r)

        p = mock.patch.object(boards.urllib.request, "urlopen", side_effect=urlopen)
        p.start()
        self.addCleanup(p.stop)

    def configure(self, budget=3600):
        return pacing.configure(budget, wait_enabled=True, clock=self.clock)

    def test_429_with_retry_after_is_waited_out_then_read(self):
        pacer = self.configure()
        self.script(http_429({"Retry-After": "120"}), page(2, 2))
        r = boards.list_board("workday", TOKEN)
        self.assertIsNone(r.error)
        self.assertEqual(r.count, 2)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(self.clock.waited(120.0))  # Retry-After honoured (longer than our 60 s)
        rep = pacer.report()["wd5.myworkdayjobs.com"]
        self.assertEqual((rep["state"], rep["rate_limited"], rep["retry_after_s"]), ("ok", 1, [120.0]))
        self.assertEqual(pacer.interval("wd5.myworkdayjobs.com"), 4.0)  # slower afterwards

    def test_429_without_retry_after_waits_our_backoff(self):
        self.configure()
        self.script(page(20, 25), http_429(), page(5, 25))
        r = boards.list_board("workday", TOKEN)
        self.assertIsNone(r.error)
        self.assertEqual(r.count, 25)
        self.assertTrue(self.clock.waited(60.0))

    def test_bot_challenge_is_never_retried(self):
        pacer = self.configure()
        self.script(http_429({"cf-mitigated": "challenge"}, b"<html>Just a moment</html>"))
        r = boards.list_board("workday", TOKEN)
        self.assertEqual(r.error, "workday_bot_challenge_429")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(pacer.may_start("wd5.myworkdayjobs.com"), "cluster_exhausted_challenge")
        # The next board on the cluster is refused before any request: deferred, not failed.
        r2 = boards.list_board("workday", "other.wd5.myworkdayjobs.com|other|Ext")
        self.assertTrue(boards.is_deferred(r2))
        self.assertEqual(len(self.calls), 1)

    def test_challenge_page_body_without_header_is_a_challenge(self):
        self.configure()
        body = (b"<html><head><title>Just a moment...</title></head><body>"
                b"<script>window._cf_chl_opt={cType:'managed'};</script></body></html>")
        self.script(http_429({}, body))
        r = boards.list_board("workday", TOKEN)
        self.assertEqual(r.error, "workday_bot_challenge_429")

    def test_partial_read_on_exhaustion_is_an_error_not_a_short_board(self):
        self.configure()
        self.script(page(20, 60), http_429(), http_429(), http_429(), http_429())
        r = boards.list_board("workday", TOKEN)
        self.assertEqual(r.error, "workday_rate_limited_429_partial_at_20")
        self.assertFalse(boards.is_deferred(r))  # it was read in part: a failed read
        self.assertEqual(len(self.calls), 5)    # 4 strikes, then left alone

    def test_cooldown_past_budget_is_not_waited(self):
        pacer = self.configure(budget=30)  # shorter than the 60 s cooldown
        self.script(http_429())
        r = boards.list_board("workday", TOKEN)
        self.assertEqual(r.error, "workday_rate_limited_429")
        self.assertFalse(self.clock.waited(60.0))
        self.assertEqual(pacer.report()["wd5.myworkdayjobs.com"]["reason"], pacing.R_BUDGET)
        self.assertEqual(pacer.may_start("wd5.myworkdayjobs.com"), "cluster_exhausted_budget")

    def test_detail_read_never_waits_for_a_cooldown(self):
        self.configure()
        self.script(http_429())
        boards._request(LIST_URL, body=b"{}", wait_for_cooldown=False)
        self.assertEqual(pacing.PACER.state("wd5.myworkdayjobs.com"), pacing.COOLING)
        out = boards.workday_detail(TOKEN, "/job/X/SE_1")
        self.assertEqual(out, {})
        self.assertEqual(len(self.calls), 1)  # refused without a request
        self.assertFalse(self.clock.waited(60.0))

    def test_outside_the_sweep_a_429_is_a_hard_stop(self):
        pacing.reset_for_tests()  # no configure(): admission and other callers
        self.script(http_429({"Retry-After": "5"}))
        r = boards.list_board("workday", TOKEN)
        self.assertEqual(r.error, "workday_rate_limited_429")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(pacing.PACER.state("wd5.myworkdayjobs.com"), pacing.EXHAUSTED)

    def test_other_clusters_are_untouched(self):
        self.configure()
        self.script(http_429({"cf-mitigated": "challenge"}), page(1, 1))
        boards.list_board("workday", TOKEN)
        r = boards.list_board("workday", "intel.wd1.myworkdayjobs.com|intel|External")
        self.assertIsNone(r.error)
        self.assertEqual(r.count, 1)

    def test_board_lane(self):
        self.assertEqual(boards.board_lane("workday", TOKEN), "wd5.myworkdayjobs.com")
        self.assertIsNone(boards.board_lane("greenhouse", "acme"))


if __name__ == "__main__":
    unittest.main()
