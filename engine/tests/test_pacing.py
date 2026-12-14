"""core.pacing: the per-cluster state machine (one test per transition), the gate, and lanes."""
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import pacing  # noqa: E402
from core.pacing import (CHALLENGED, COOLDOWN_OVER, COOLING, DEADLINE, EXHAUSTED, OK,  # noqa: E402
                         RATE_LIMITED, SUCCEEDED, ClusterPace, PacePolicy, transition)

P = PacePolicy(interval=2.0, base_cooldown=60.0, max_cooldown=900.0, max_strikes=4,
               max_slowdown=8.0)
WD5 = "wd5.myworkdayjobs.com"


def cluster(state=OK, **kw):
    c = ClusterPace(P)
    c.state = state
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class TransitionTest(unittest.TestCase):
    # ---- from ok ---------------------------------------------------------
    def test_ok_succeeded_resets_strikes(self):
        c = transition(cluster(strikes=2), SUCCEEDED, 0)
        self.assertEqual((c.state, c.strikes), (OK, 0))

    def test_ok_rate_limited_without_retry_after_cools_for_base(self):
        c = transition(cluster(), RATE_LIMITED, 100.0)
        self.assertEqual(c.state, COOLING)
        self.assertEqual(c.until, 160.0)
        self.assertEqual(c.slowdown, 2.0)  # read slower afterwards

    def test_ok_rate_limited_honours_a_longer_retry_after(self):
        c = transition(cluster(), RATE_LIMITED, 100.0, retry_after=300.0)
        self.assertEqual((c.state, c.until), (COOLING, 400.0))
        self.assertEqual(c.retry_after, [300.0])

    def test_short_retry_after_never_shortens_our_own_backoff(self):
        c = transition(cluster(), RATE_LIMITED, 0.0, retry_after=5.0)
        self.assertEqual(c.until, 60.0)

    def test_ok_rate_limited_with_retry_after_beyond_max_exhausts(self):
        c = transition(cluster(), RATE_LIMITED, 0.0, retry_after=3600.0)
        self.assertEqual((c.state, c.reason), (EXHAUSTED, pacing.R_RETRY_AFTER))

    def test_ok_rate_limited_past_deadline_exhausts_for_budget(self):
        c = transition(cluster(), RATE_LIMITED, 100.0, deadline=150.0)
        self.assertEqual((c.state, c.reason), (EXHAUSTED, pacing.R_BUDGET))

    def test_ok_rate_limited_when_waiting_is_off_exhausts(self):
        c = transition(cluster(), RATE_LIMITED, 0.0, wait_enabled=False)
        self.assertEqual((c.state, c.reason), (EXHAUSTED, pacing.R_NO_WAIT))

    def test_ok_challenged_exhausts_at_once(self):
        c = transition(cluster(), CHALLENGED, 0.0)
        self.assertEqual((c.state, c.reason, c.challenged), (EXHAUSTED, pacing.R_CHALLENGE, 1))

    def test_ok_cooldown_over_and_deadline_are_no_ops(self):
        self.assertEqual(transition(cluster(), COOLDOWN_OVER, 0.0).state, OK)
        self.assertEqual(transition(cluster(), DEADLINE, 0.0).state, OK)

    # ---- from cooling ----------------------------------------------------
    def test_cooling_cooldown_over_returns_to_ok_only_when_elapsed(self):
        c = cluster(COOLING, until=100.0, strikes=1)
        self.assertEqual(transition(c, COOLDOWN_OVER, 99.0).state, COOLING)
        self.assertEqual(transition(c, COOLDOWN_OVER, 100.0).state, OK)
        self.assertEqual(c.strikes, 1)  # strikes reset only on a success

    def test_cooling_rate_limited_again_backs_off_exponentially(self):
        c = transition(cluster(), RATE_LIMITED, 0.0)          # 60
        transition(c, COOLDOWN_OVER, 60.0)
        transition(c, RATE_LIMITED, 60.0)                       # 120
        self.assertEqual((c.state, c.until), (COOLING, 180.0))
        transition(c, RATE_LIMITED, 180.0)                      # 240
        self.assertEqual(c.until, 420.0)
        self.assertEqual(c.slowdown, 8.0)

    def test_strike_limit_exhausts(self):
        c = cluster(COOLING, strikes=3, until=0.0)
        transition(c, RATE_LIMITED, 0.0)
        self.assertEqual((c.state, c.reason), (EXHAUSTED, pacing.R_STRIKES))

    def test_cooling_succeeded_keeps_cooling(self):
        c = transition(cluster(COOLING, until=50.0, strikes=1), SUCCEEDED, 10.0)
        self.assertEqual((c.state, c.strikes), (COOLING, 1))

    def test_cooling_challenged_exhausts(self):
        c = transition(cluster(COOLING, until=50.0), CHALLENGED, 10.0)
        self.assertEqual((c.state, c.reason), (EXHAUSTED, pacing.R_CHALLENGE))

    def test_cooling_deadline_exhausts_for_budget(self):
        c = transition(cluster(COOLING, until=50.0), DEADLINE, 10.0)
        self.assertEqual((c.state, c.reason), (EXHAUSTED, pacing.R_BUDGET))

    # ---- from exhausted --------------------------------------------------
    def test_exhausted_is_terminal(self):
        for event in pacing.EVENTS:
            c = transition(cluster(EXHAUSTED, reason="challenge"), event, 1e9)
            self.assertEqual((c.state, c.reason), (EXHAUSTED, "challenge"), event)

    def test_unknown_event_raises(self):
        with self.assertRaises(ValueError):
            transition(cluster(), "nope", 0.0)


class RetryAfterTest(unittest.TestCase):
    def test_seconds_and_http_date(self):
        self.assertEqual(pacing.parse_retry_after("120"), 120.0)
        self.assertIsNone(pacing.parse_retry_after(None))
        self.assertIsNone(pacing.parse_retry_after("soon"))
        # Wed, 21 Oct 2015 07:28:00 GMT = 1445412480
        self.assertEqual(pacing.parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT",
                                                  now_epoch=1445412480 - 90), 90.0)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class PacerTest(unittest.TestCase):
    def test_unpaced_hosts_always_go(self):
        p = pacing.Pacer(clock=Clock(), wait_enabled=True)
        self.assertEqual(p.gate("boards-api.greenhouse.io", wait=True), (pacing.GO, None))
        self.assertEqual(p.interval("boards-api.greenhouse.io"), 0.0)
        self.assertEqual(p.on_429("boards-api.greenhouse.io"), OK)

    def test_listing_waits_detail_is_refused_while_cooling(self):
        clock = Clock()
        p = pacing.Pacer(clock=clock, deadline=clock.t + 3600, wait_enabled=True)
        self.assertEqual(p.on_429(WD5, "30"), COOLING)
        self.assertEqual(p.gate(WD5, wait=True), (pacing.WAIT, 60.0))
        verdict, err = p.gate(WD5, wait=False)
        self.assertEqual(verdict, pacing.REFUSE)
        self.assertTrue(pacing.is_deferred_error(err))
        clock.t += 60
        self.assertEqual(p.gate(WD5, wait=False), (pacing.GO, None))
        self.assertEqual(p.state(WD5), OK)
        self.assertEqual(p.interval(WD5), 4.0)

    def test_without_wait_enabled_a_429_ends_the_cluster(self):
        p = pacing.Pacer(clock=Clock())
        self.assertEqual(p.on_429(WD5), EXHAUSTED)
        self.assertEqual(p.gate(WD5, wait=True)[0], pacing.REFUSE)

    def test_may_start(self):
        clock = Clock()
        p = pacing.Pacer(clock=clock, deadline=clock.t + 10, wait_enabled=True)
        self.assertIsNone(p.may_start(WD5))
        self.assertIsNone(p.may_start(None))
        p.on_429("https://x", challenge=True)  # unpaced key: ignored
        p.on_429(WD5, challenge=True)
        self.assertEqual(p.may_start(WD5), "cluster_exhausted_challenge")
        self.assertIsNone(p.may_start("wd1.myworkdayjobs.com"))
        clock.t += 10
        self.assertEqual(p.may_start("wd1.myworkdayjobs.com"), "budget")
        self.assertEqual(p.may_start(None), "budget")

    def test_cooling_past_deadline_is_refused_not_waited(self):
        clock = Clock()
        p = pacing.Pacer(clock=clock, wait_enabled=True)
        p.on_429(WD5)  # cools until +60
        p.deadline = clock.t + 10  # a deadline that falls inside the cooldown
        clock.t += 20
        verdict, err = p.gate(WD5, wait=True)
        self.assertEqual(verdict, pacing.REFUSE)
        self.assertEqual(p.report()[WD5]["reason"], pacing.R_BUDGET)

    def test_listing_in_flight_continues_after_deadline_detail_stops(self):
        clock = Clock()
        p = pacing.Pacer(clock=clock, deadline=clock.t + 10, wait_enabled=True)
        clock.t += 20
        self.assertEqual(p.gate(WD5, wait=True), (pacing.GO, None))
        self.assertEqual(p.gate(WD5, wait=False)[0], pacing.REFUSE)
        clock.t += pacing.GRACE_SECONDS
        self.assertEqual(p.gate(WD5, wait=True)[0], pacing.REFUSE)  # grace over: stop

    def test_report(self):
        p = pacing.Pacer(clock=Clock(), wait_enabled=True)
        p.gate(WD5, wait=True)
        p.on_429(WD5, "90")
        r = p.report()[WD5]
        self.assertEqual((r["state"], r["requests"], r["rate_limited"], r["retry_after_s"]),
                         (COOLING, 1, 1, [90.0]))

    def test_configure_sets_deadline_and_reset(self):
        clock = Clock()
        p = pacing.configure(60, clock=clock)
        self.assertEqual(p.deadline, clock.t + 60)
        self.assertTrue(p.wait_enabled)
        self.assertIsNone(pacing.configure(0, clock=clock).deadline)
        pacing.reset_for_tests()
        self.assertFalse(pacing.PACER.wait_enabled)


class RunLanesTest(unittest.TestCase):
    def test_every_item_once_and_one_at_a_time_per_lane(self):
        active, peak, guard = {}, {}, threading.Lock()

        def fetch(item):
            lane = item[0]
            with guard:
                active[lane] = active.get(lane, 0) + 1
                peak[lane] = max(peak.get(lane, 0), active[lane])
            with guard:
                active[lane] -= 1
            return item.upper()

        lanes = [("a", ["a1", "a2", "a3"]), ("b", ["b1", "b2"]), (None, ["c1"])]
        got = list(pacing.run_lanes(lanes, fetch, 4, lambda k: None))
        self.assertEqual(sorted(i for i, _r, _w in got), ["a1", "a2", "a3", "b1", "b2", "c1"])
        self.assertTrue(all(r == i.upper() and w is None for i, r, w in got))
        self.assertEqual(max(peak.values()), 1)

    def test_order_inside_a_lane_is_kept(self):
        seen = []
        list(pacing.run_lanes([("a", [1, 2, 3])], lambda i: seen.append(i), 2, lambda k: None))
        self.assertEqual(seen, [1, 2, 3])

    def test_refused_lane_defers_the_rest(self):
        calls = []

        def may_start(key):
            return "cluster_exhausted_challenge" if key == "a" and calls else None

        got = list(pacing.run_lanes([("a", [1, 2, 3])], lambda i: calls.append(i) or i, 1,
                                    may_start))
        self.assertEqual(calls, [1])
        self.assertEqual([(i, w) for i, _r, w in got],
                         [(1, None), (2, "cluster_exhausted_challenge"),
                          (3, "cluster_exhausted_challenge")])

    def test_exception_is_reraised(self):
        def boom(_i):
            raise RuntimeError("x")

        with self.assertRaises(RuntimeError):
            list(pacing.run_lanes([("a", [1, 2])], boom, 1, lambda k: None))

    def test_empty(self):
        self.assertEqual(list(pacing.run_lanes([], lambda i: i, 2, lambda k: None)), [])


if __name__ == "__main__":
    unittest.main()
