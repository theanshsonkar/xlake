"""Runs last (sorted last): fails if any test touched the network, even if the code swallowed the error."""
import unittest

import test_00_network_guard as guard


class NoNetworkUsedTests(unittest.TestCase):
    def test_no_network_attempts_were_made(self):
        self.assertEqual(guard.VIOLATIONS, [], "tests attempted real network access")


if __name__ == "__main__":
    unittest.main()
