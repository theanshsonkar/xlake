"""Source read state: one class per failure kind, latest-wins transitions, no state for non-reads."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import read_state as rs  # noqa: E402


def obs(reason=None, at="2026-12-08T00:00:00+00:00", source="s1", **kw):
    if reason is None:
        base = {"result": "non_actionable", "state": "needs_confirmation"}
    elif kw.get("dead"):
        base = {"result": "non_actionable", "state": "dead", "reason": reason}
    else:
        base = {"result": "failed", "state": "failed", "reason": reason}
    base.update({"source_id": source, "checked_at": at, "official_url": "https://x.org/"})
    return base


class ClassTests(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(rs.classify_observation(obs()), rs.OK)
        self.assertEqual(rs.classify_observation({"result": "actionable", "state": "actionable"}), rs.OK)

    def test_blocked(self):
        for reason in ("http_403", "http_429", "robots_blocked", "RuntimeError: http_403", "cf-mitigated: challenge"):
            self.assertEqual(rs.classify_observation(obs(reason)), rs.BLOCKED, reason)

    def test_not_found(self):
        self.assertEqual(rs.classify_observation(obs("http_404", dead=True)), rs.NOT_FOUND)
        self.assertEqual(rs.classify_observation(obs("RuntimeError: http_404")), rs.NOT_FOUND)
        self.assertEqual(rs.classify_observation(obs("http_410")), rs.NOT_FOUND)

    def test_unreachable(self):
        for reason in ("tls", "timeout", "http_5xx", "http_3xx", "http_4xx", "RuntimeError: http_503",
                       "RuntimeError: URLError: <urlopen error [Errno 111] Connection refused>",
                       "RuntimeError: ConnectionResetError: [Errno 104] Connection reset by peer",
                       "RuntimeError: URLError: <urlopen error [Errno -2] Name or service not known>",
                       "RuntimeError: too_many_redirects"):
            self.assertEqual(rs.classify_observation(obs(reason)), rs.UNREACHABLE, reason)
        self.assertEqual(rs.classify_observation(obs("dns", dead=True)), rs.UNREACHABLE)

    def test_unreadable(self):
        self.assertEqual(rs.classify_observation(obs("empty or unparsable official response")), rs.UNREADABLE)

    def test_not_a_read_has_no_state(self):
        for reason in ("generated seed rejected: malformed_title", "invalid_seed", "capped",
                       "missing_programme_noun_page", "", None):
            self.assertIsNone(rs.classify_reason(reason), reason)


class TransitionTests(unittest.TestCase):
    def test_latest_wins(self):
        record = rs.latest([obs("http_403", "2026-12-01T00:00:00+00:00"), obs(None, "2026-12-05T00:00:00+00:00")])
        self.assertEqual(record["state"], rs.OK)  # blocked -> ok clears the block

    def test_ok_then_blocked(self):
        record = rs.latest([obs(None, "2026-12-01T00:00:00+00:00"), obs("http_403", "2026-12-05T00:00:00+00:00")])
        self.assertEqual((record["state"], record["reason"]), (rs.BLOCKED, "http_403"))

    def test_blocked_then_timeout_then_empty(self):
        seq = [obs("http_403", "2026-12-01T00:00:00+00:00"), obs("timeout", "2026-12-02T00:00:00+00:00"),
               obs("empty or unparsable official response", "2026-12-03T00:00:00+00:00")]
        self.assertEqual([rs.latest(seq[:n])["state"] for n in (1, 2, 3)],
                         [rs.BLOCKED, rs.UNREACHABLE, rs.UNREADABLE])

    def test_non_read_does_not_replace_a_read(self):
        record = rs.latest([obs("http_403", "2026-12-01T00:00:00+00:00"),
                            obs("generated seed rejected: stale_year", "2026-12-09T00:00:00+00:00")])
        self.assertEqual(record["state"], rs.BLOCKED)

    def test_by_source_and_none(self):
        out = rs.latest_by_source([obs("http_403", source="a"), obs(None, source="b"),
                                   obs("capped", source="c"), {"checked_at": "x"}])
        self.assertEqual({k: v["state"] for k, v in out.items()}, {"a": rs.BLOCKED, "b": rs.OK})
        self.assertIsNone(rs.latest([]))

    def test_obstructed_excludes_ok_and_not_found(self):
        self.assertEqual(set(rs.OBSTRUCTED), {rs.BLOCKED, rs.UNREACHABLE, rs.UNREADABLE})


if __name__ == "__main__":
    unittest.main()
