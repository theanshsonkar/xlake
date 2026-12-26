"""One discovery run: budget, throttle stop, no overwrite on failure, stale lists. Offline."""

import datetime
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from functools import partial
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import discovery  # noqa: E402
from pipeline import enumerate_boards as eb  # noqa: E402

NOW = datetime.datetime(2026, 12, 26, tzinfo=datetime.timezone.utc)


class Resp(io.BytesIO):
    pass


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class TestCCGetBudget(unittest.TestCase):
    def test_timeout_capped_and_retries_stop_at_the_deadline(self):
        clock, timeouts = Clock(), []

        def opener(req, timeout):
            timeouts.append(timeout)
            clock.t += timeout
            raise OSError("slow")
        with self.assertRaises(discovery.CCStop) as cm:
            discovery.cc_get("https://x", 120, sleep=clock.sleep, opener=opener,
                             budget=discovery.CCBudget(150, clock=clock))
        self.assertEqual((cm.exception.reason, timeouts, clock.t), ("budget", [120, 27], 150))

    def test_404_is_an_answer_and_is_not_retried(self):
        calls = []

        def opener(req, timeout):
            calls.append(1)
            raise urllib.error.HTTPError("u", 404, "No Captures", {}, None)
        with self.assertRaises(discovery.CCNoCaptures):
            discovery.cc_get("https://x", opener=opener)
        self.assertEqual(len(calls), 1)


class RunCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.read = []
        self.pages = {}   # host -> urls, or an exception to raise
        for patch in (mock.patch.object(eb, "CACHE_DIR", self.dir),
                      mock.patch.object(eb, "DOMAIN_MODE_CRAWLS", 1),
                      mock.patch.dict(os.environ, {"CC_CRAWL_ID": "CC-TEST"}),
                      mock.patch.object(eb, "_index_pages", return_value=1),
                      mock.patch.object(eb, "_index_page", side_effect=self._page)):
            patch.start()
            self.addCleanup(patch.stop)

    def _page(self, crawl, query, mode, page):
        self.read.append(query)
        got = self.pages.get(query, ["https://{}acme".format(query[:-1])])
        if isinstance(got, Exception):
            raise got
        return got

    def seed(self, platform, tokens, read=None):
        eb._save_json(eb._list_path(platform), tokens)
        if read:
            path = os.path.join(self.dir, eb.INDEX_NAME)
            index = eb._load_json(path, {"lists": {}})
            index["lists"][platform] = {"read": read}
            eb._save_json(path, index)

    def states(self, results):
        return {r.platform: r.state for r in results}


class TestRun(RunCase):
    def test_previous_cache_is_used_without_requests(self):
        self.seed("ashby", ["a", "b"], "2026-12-01")
        out = eb.run(["ashby"], now=NOW)
        self.assertEqual((out[0].state, out[0].boards, self.read), (eb.CACHED, 2, []))

    def test_spent_budget_defers_missing_and_keeps_cached(self):
        self.seed("ashby", ["a"], "2026-12-20")
        out = eb.run(["kula", "ashby", "gem"], max_seconds=0, now=NOW)
        self.assertEqual(self.states(out), {"kula": eb.DEFERRED, "ashby": eb.CACHED, "gem": eb.DEFERRED})
        self.assertFalse(os.path.exists(eb._list_path("kula")))

    def test_cut_short_platform_is_not_saved(self):
        self.pages["boards.greenhouse.io/*"] = discovery.CCStop("budget")
        out = eb.run(["greenhouse", "kula"], now=NOW)
        self.assertEqual(self.states(out), {"greenhouse": eb.DEFERRED, "kula": eb.DEFERRED})
        self.assertFalse(os.path.exists(eb._list_path("greenhouse")))

    def test_failure_never_overwrites_a_good_list(self):
        self.seed("ashby", ["a", "b", "c", "d"], "2026-01-01")
        self.seed("kula", ["k"], "2026-01-02")
        self.pages["jobs.ashbyhq.com/*"] = ["https://jobs.ashbyhq.com/only"]   # sharp drop
        self.pages["careers.kula.ai/*"] = RuntimeError("common_crawl_unreachable")
        out = eb.run(["ashby", "kula"], now=NOW)
        self.assertEqual(self.states(out), {"ashby": eb.FAILED, "kula": eb.FAILED})
        self.assertEqual(eb.enumerate_platform("ashby"), ["a", "b", "c", "d"])
        self.assertEqual(eb.enumerate_platform("kula"), ["k"])

    def test_missing_first_then_oldest_stale_within_the_limit(self):
        self.seed("ashby", ["a"], "2026-11-01")
        self.seed("kula", ["k"], "2026-10-01")
        self.seed("gem", ["g"], "2026-11-10")
        out = eb.run(["ashby", "kula", "gem", "workable"], now=NOW)
        self.assertEqual(self.read, ["apply.workable.com/*", "careers.kula.ai/*", "jobs.ashbyhq.com/*"])
        self.assertEqual(self.states(out)["gem"], eb.CACHED)
        self.read.clear()
        eb.run(["ashby", "kula", "gem", "workable"], now=NOW)
        self.assertEqual(self.read, ["jobs.gem.com/*"])   # dates were recorded

    def test_undated_list_is_stale_and_a_failing_one_goes_to_the_back(self):
        self.seed("ashby", ["a"])
        self.seed("kula", ["k"])
        self.pages["jobs.ashbyhq.com/*"] = RuntimeError("boom")
        eb.run(["ashby", "kula"], max_refresh=1, now=NOW)
        eb.run(["ashby", "kula"], max_refresh=1, now=NOW + datetime.timedelta(days=1))
        self.assertEqual(self.read, ["jobs.ashbyhq.com/*", "careers.kula.ai/*"])


class TestThrottleStop(unittest.TestCase):
    def test_consecutive_failures_stop_the_run_and_exit_zero(self):
        calls = []

        def opener(req, timeout):
            calls.append(1)
            raise OSError("503")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(eb, "CACHE_DIR", d), \
                mock.patch.dict(os.environ, {"CC_CRAWL_ID": "CC-TEST"}), \
                mock.patch.object(discovery, "cc_get",
                                  partial(discovery.cc_get, opener=opener, sleep=lambda s: None)):
            eb._save_json(eb._list_path("gem"), ["g"])
            out = io.StringIO()
            with redirect_stdout(out):
                code = eb.main(["kula", "gem", "workable", "--max-refresh", "0"])
            self.assertEqual(sorted(os.listdir(d)), ["boards_gem.json", eb.INDEX_NAME])
        self.assertEqual((code, len(calls)), (0, 4))
        self.assertIn("cached=1  enumerated=0  deferred=2  failed=0", out.getvalue())


class TestCrawlList(unittest.TestCase):
    def test_refresh_rewrites_both_caches_and_keeps_them_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            discovery.refresh_crawl_ids(d, 2, get=lambda u, t: json.dumps([{"id": "B"}, {"id": "A"}]))
            with self.assertRaises(ZeroDivisionError):
                discovery.refresh_crawl_ids(d, 2, get=lambda u, t: 1 / 0)
            env = {k: v for k, v in os.environ.items() if not k.startswith("CC_CRAWL")}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual((discovery.latest_crawl(d), discovery.recent_crawls(d, 2)), ("B", ["B", "A"]))


if __name__ == "__main__":
    unittest.main()
