import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402


class SharedClusterThrottleTest(unittest.TestCase):
    """Workday tenants on one cluster are paced as one host (core.robots.politeness_key)."""

    def setUp(self):
        for key in ("wd5.myworkdayjobs.com", "wd1.myworkdayjobs.com"):
            boards._host_last.pop(key, None)

    def throttle(self, url):
        lock = boards._throttle(url)
        boards._release(url, lock)
        return lock

    @mock.patch("adapters.boards.robots.crawl_delay", return_value=1.0)
    def test_tenants_of_one_cluster_share_one_lock_and_pace(self, _delay):
        a = "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/X/jobs"
        b = "https://adobe.wd5.myworkdayjobs.com/wday/cxs/adobe/Y/jobs"
        c = "https://intel.wd1.myworkdayjobs.com/wday/cxs/intel/Z/jobs"
        with mock.patch("adapters.boards.time.sleep") as sleep:
            first = self.throttle(a)
            sleep.reset_mock()
            self.assertIs(self.throttle(b), first)
            self.assertTrue(sleep.called)  # the second tenant waits for the first's gap
            sleep.reset_mock()
            self.assertIsNot(self.throttle(c), first)  # another cluster is paced on its own
            self.assertFalse(sleep.called)


if __name__ == "__main__":
    unittest.main()
