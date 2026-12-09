"""Bot-challenge pages answered with HTTP 200 are refused reads, never good reads.

Fixtures (tests/fixtures/challenge): an Akamai "bm-verify" interstitial (captured from an
official programme page), a Cloudflare "Just a moment..." managed challenge, an Anubis
proof-of-work page, and two real pages that must stay good reads (one mentions captcha and
loads reCAPTCHA and Cloudflare's page script, one is tiny and asks "Are you a robot?").
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as core  # noqa: E402
from core import bot_challenge, lifecycle, page_subject, read_state  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "challenge")
NOW = datetime(2026, 12, 9, tzinfo=timezone.utc)


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


AKAMAI, CLOUDFLARE, ANUBIS = fixture("akamai_bm_verify.html"), fixture("cloudflare_just_a_moment.html"), fixture("anubis.html")


class DetectTests(unittest.TestCase):
    def test_known_challenges(self):
        self.assertEqual(bot_challenge.detect(AKAMAI), "akamai")
        self.assertEqual(bot_challenge.detect(CLOUDFLARE), "cloudflare")
        self.assertEqual(bot_challenge.detect(ANUBIS), "anubis")

    def test_meta_refresh_to_a_verify_url(self):
        html = ('<html><head><meta http-equiv="refresh" content="0; url=/verify?challenge=abc"></head>'
                '<body><p>Please wait while we check your browser.</p></body></html>')
        self.assertEqual(bot_challenge.detect(html), "verify_redirect")

    def test_real_pages_are_not_challenges(self):
        for name in ("real_page_mentions_captcha.html", "tiny_real_page.html"):
            with self.subTest(name=name):
                self.assertIsNone(bot_challenge.detect(fixture(name)))
        self.assertIsNone(bot_challenge.detect(""))
        self.assertIsNone(bot_challenge.detect(None))

    def test_marker_on_a_full_page_is_not_a_challenge(self):
        # A real programme page that happens to carry a challenge marker (an injected script,
        # a cached link) is a page with content: structure, not one word, decides.
        body = "<p>{}</p>".format("The fellowship supports doctoral research in all fields. " * 60)
        html = AKAMAI.replace("</body>", body + "</body>")
        self.assertIsNone(bot_challenge.detect(html))

    def test_guard_raises_a_blocked_reason(self):
        guarded = bot_challenge.guard(lambda url: (CLOUDFLARE, url))
        with self.assertRaises(bot_challenge.BotChallenge) as caught:
            guarded("https://x.org/")
        self.assertEqual(core._fetch_failure_bucket("{}: {}".format(type(caught.exception).__name__,
                                                                    caught.exception)), "bot_challenge")
        page = fixture("tiny_real_page.html")
        self.assertEqual(bot_challenge.guard(lambda url: page)("https://x.org/"), page)

    def test_status_guard_empties_the_page(self):
        guarded = bot_challenge.guard_status(lambda url: (200, url, AKAMAI, None))
        self.assertEqual(guarded("https://x.org/"), (200, "https://x.org/", "", "bot_challenge:akamai"))


class ReadStateTests(unittest.TestCase):
    def test_challenge_is_blocked(self):
        self.assertIn("bot_challenge", read_state.BLOCKED_REASONS)
        self.assertEqual(read_state.classify_reason("bot_challenge"), read_state.BLOCKED)
        self.assertEqual(read_state.classify_observation(
            {"result": "failed", "state": "failed", "reason": "bot_challenge"}), read_state.BLOCKED)


SEED = {"programme_id": "ford", "official_url": "https://www.example.org/ford", "source_id": "ford",
        "programme_name": "Ford Foundation Fellowship", "organizer": "Example Academies"}
GOOD = ("<html><head><title>Ford Foundation Fellowship</title></head><body><h1>Ford Foundation Fellowship</h1>"
        "<p>This fellowship program is fully funded.</p>"
        "<p>Applications open November 19, 2026. Application deadline: January 8, 2027.</p></body></html>")


class CollectTests(unittest.TestCase):
    def _collect(self, fetch, rows=(), seed=SEED):
        cfg = core.ProgrammeConfig("fellowship", "fellowship", [seed], "", "")
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(core, "load_verifications", return_value=[]), \
                mock.patch.object(core, "recheck_official_urls", return_value=core.NO_RECHECK), \
                mock.patch("categories.programme_core.robots.allowed", return_value=(True, "ok")):
            lake, obs = os.path.join(d, "l.json"), os.path.join(d, "f_observations.json")
            with open(lake, "w") as f:
                json.dump(list(rows), f)
            result = core.collect(cfg, fetch=fetch, lake_path=lake, observations_path=obs, checked_at=NOW)
            with open(lake) as f:
                merged = {r["programme_id"]: r for r in json.load(f)}
            followups_file = core.followups_path(obs)
            followups = {}
            if os.path.exists(followups_file):
                with open(followups_file) as f:
                    followups = json.load(f)
            return merged, result, followups

    def _good_row(self):
        merged, _result, _ = self._collect(lambda url: (GOOD, url))
        row = merged["ford"]
        self.assertEqual(row["deadline"], "2027-01-08")
        self.assertTrue(row[page_subject.FIELD])
        return row

    def test_challenge_on_the_official_page_is_a_blocked_read(self):
        old = dict(self._good_row(), last_checked_at="2026-10-01T00:00:00+00:00")  # due again
        merged, result, _ = self._collect(lambda url: (AKAMAI, url), [old])
        observation = result["observations"][0]
        self.assertEqual((observation["state"], observation["reason"]), ("failed", "bot_challenge"))
        self.assertEqual(read_state.classify_observation(observation), read_state.BLOCKED)
        self.assertEqual(result["records"], [])
        row = merged["ford"]
        # A blocked read changes nothing: dates, status, liveness and page subject stay.
        for key in ("deadline", "opening_date", "programme_status", page_subject.FIELD, "official_evidence"):
            self.assertEqual(row.get(key), old.get(key), key)
        self.assertEqual(lifecycle.state(row), lifecycle.state(old))
        self.assertEqual(row["read_blocked"], "bot_challenge")

    def test_challenge_on_a_new_source_writes_no_row(self):
        merged, result, _ = self._collect(lambda url: (CLOUDFLARE, url))
        self.assertNotIn("ford", merged)
        self.assertEqual(result["observations"][0]["reason"], "bot_challenge")

    def test_challenge_on_the_deadline_follow_up_page_is_blocked(self):
        page = ("<html><head><title>Ford Foundation Fellowship</title></head><body>"
                "<h1>Ford Foundation Fellowship</h1><p>This fellowship program supports doctoral study.</p>"
                "<p><a href='/ford/important-dates'>Important dates and deadlines</a></p></body></html>")
        fetched = []

        def fetch(url):
            fetched.append(url)
            return (ANUBIS, url) if "important-dates" in url else (page, url)
        merged, result, followups = self._collect(fetch)
        self.assertIn("https://www.example.org/ford/important-dates", fetched)
        self.assertEqual(followups["ford"]["outcome"], "blocked")
        row = merged.get("ford") or {}
        self.assertIsNone(row.get("deadline"))
        self.assertNotIn("important-dates", json.dumps(row.get("official_evidence") or {}))


class RecheckTests(unittest.TestCase):
    def test_challenge_never_flags_a_changed_page(self):
        rec = {"programme_id": "p", "official_url": "https://x.org/p", "recheck_after": "2026-01-01",
               "recheck_quote": True, "official_evidence": {"deadline": {"quote": "Deadline: 1 March 2027.",
                                                                          "url": "https://x.org/p"}}}
        result = core.recheck_official_urls([rec], fetch=lambda url: (200, url, CLOUDFLARE, None), checked_at=NOW)
        self.assertEqual((result.flags, result.reconfirmed), ({}, {}))


if __name__ == "__main__":
    unittest.main()
