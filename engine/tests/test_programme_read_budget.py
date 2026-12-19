"""The programme seed-read pipe: host-interleaved order, the per-run read budget (deferred seeds are
never read, never observed, never retired) and a hop link without a host."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as core  # noqa: E402

PAGE = "<html><body>Fellowship applications are accepted on a rolling basis. <a href='/apply'>Apply</a></body></html>"


def seed(i, host):
    return {"source_id": "s%d" % i, "programme_id": "s%d" % i, "programme_name": "Prog %d Fellowship" % i,
            "organizer": "O", "official_url": "https://%s/p%d" % (host, i),
            "allowed_path_hints": [], "check_cadence": "daily"}


class HostInterleavedTests(unittest.TestCase):
    def test_round_robin_over_hosts_keeps_each_hosts_order(self):
        seeds = [seed(0, "big.edu"), seed(1, "big.edu"), seed(2, "big.edu"), seed(3, "a.org"), seed(4, "b.org"),
                 seed(5, "a.org")]
        self.assertEqual(core.host_interleaved(seeds), [0, 3, 4, 1, 5, 2])

    def test_every_seed_once_and_empty(self):
        seeds = [seed(i, "h%d.org" % (i % 3)) for i in range(10)]
        self.assertEqual(sorted(core.host_interleaved(seeds)), list(range(10)))
        self.assertEqual(core.host_interleaved([]), [])

    def test_bad_url_is_its_own_host(self):
        seeds = [dict(seed(0, "a.org"), official_url="not a url"), seed(1, "a.org")]
        self.assertEqual(sorted(core.host_interleaved(seeds)), [0, 1])


class ReadBudgetTests(unittest.TestCase):
    def _collect(self, seeds, env, lake_rows=()):
        cfg = core.ProgrammeConfig("fellowship", "fellowship", tuple(seeds), "", "")
        calls = []

        def fetch(url):
            calls.append(url)
            return PAGE, url
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(core, "load_verifications", return_value=[]), \
                mock.patch.object(core, "recheck_official_urls", return_value=core.NO_RECHECK), \
                mock.patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            lake = os.path.join(d, "l.json")
            with open(lake, "w") as handle:
                json.dump(list(lake_rows), handle)
            result = core.collect(cfg, fetch=fetch, lake_path=lake, observations_path=os.path.join(d, "o.json"),
                                  checked_at=datetime(2026, 12, 19, tzinfo=timezone.utc))
            with open(lake) as handle:
                rows = json.load(handle)
        return result, calls, rows

    def test_spent_budget_defers_every_seed_without_observation(self):
        seeds = [seed(i, "h%d.org" % i) for i in range(4)]
        result, calls, _ = self._collect(seeds, {core.SEED_SECONDS_ENV: "0.000001", core.WORKERS_ENV: "1"})
        self.assertEqual(calls, [])
        self.assertEqual(result["observations"], [])
        self.assertEqual(result["records"], [])

    def test_deferred_seed_never_retires_its_row(self):
        row = {"record_type": "programme", "category": "fellowship", "programme_id": "s0",
               "programme_name": "Prog 0 Fellowship", "official_url": "https://h0.org/p0", "is_live": True,
               "last_checked_at": "2026-12-01T00:00:00+00:00"}
        _, calls, rows = self._collect([seed(0, "h0.org")], {core.SEED_SECONDS_ENV: "0.000001",
                                                             core.WORKERS_ENV: "1", "XLAKE_RECHECK_ALL": "1"},
                                       lake_rows=[row])
        self.assertEqual(calls, [])
        kept = [r for r in rows if r.get("programme_id") == "s0"][0]
        self.assertNotEqual(kept.get("hidden_reason"), "source_removed")
        self.assertEqual(kept.get("last_checked_at"), "2026-12-01T00:00:00+00:00")

    def test_no_budget_reads_all_in_seed_order(self):
        seeds = [seed(0, "big.edu"), seed(1, "big.edu"), seed(2, "a.org")]
        result, calls, _ = self._collect(seeds, {core.SEED_SECONDS_ENV: "0", core.WORKERS_ENV: "1"})
        seed_calls = [url for url in calls if "/p" in url]  # hops (/apply) follow their own seed
        self.assertEqual(seed_calls, ["https://big.edu/p0", "https://a.org/p2", "https://big.edu/p1"])
        self.assertEqual([o["programme_id"] for o in result["observations"]], ["s0", "s1", "s2"])


class HopLinkHostTests(unittest.TestCase):
    def test_link_without_host_is_skipped_not_a_crash(self):
        html = "<a href='http://'>Application news</a><a href='https://'>Apply</a><a href='/dates'>Dates</a>"
        self.assertEqual(core._hop_links(html, "https://example.test/programme"), ["https://example.test/dates"])


if __name__ == "__main__":
    unittest.main()
