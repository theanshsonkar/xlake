"""Read scope (core.read_scope): a board read that covered only some countries (a
Phenom career site read per country) closes only rows inside the countries it read
completely; a failed, partial or refused country never closes anything."""
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from core import read_scope, retire  # noqa: E402
from pipeline import sweep  # noqa: E402
from tests.liveness import lake, live  # noqa: E402

NOW = "2026-12-18T00:00:00+00:00"
BOARD = ("phenom", "careers.acme.com|global/en")
ORIGIN = "https://careers.acme.com"


def row(job_id, loc, scopes=None, **kw):
    r = {"platform": BOARD[0], "token": BOARD[1], "job_id": job_id, "title": "Software Engineer",
         "location": loc, "url": "{}/global/en/job/{}".format(ORIGIN, job_id), "is_live": True,
         "last_seen": "2026-12-17T00:00:00+00:00", "first_seen": "2026-12-01T00:00:00+00:00"}
    if scopes is not None:
        r["read_scopes"] = scopes
    r.update(kw)
    return lake(r)


class ScopeStateTest(unittest.TestCase):
    def test_states(self):
        self.assertEqual(read_scope.scope_state(None, False, 5), read_scope.COMPLETE)
        self.assertEqual(read_scope.scope_state(None, True, 5), read_scope.PARTIAL)
        self.assertEqual(read_scope.scope_state("http_500", False, 5), read_scope.PARTIAL)
        self.assertEqual(read_scope.scope_state("http_403", False, 0), read_scope.FAILED)
        self.assertEqual(read_scope.scope_state(None, False, 0, confirmed_empty=True),
                         read_scope.COMPLETE)
        self.assertEqual(read_scope.scope_state(None, False, 0, confirmed_empty=False),
                         read_scope.PARTIAL)

    def test_coverage(self):
        self.assertEqual(read_scope.coverage(None, True), read_scope.WHOLE_BOARD)
        self.assertEqual(read_scope.coverage(None, False), read_scope.NOTHING)
        self.assertEqual(read_scope.coverage({"US": "complete", "IN": "partial"}, True),
                         frozenset({"US"}))
        self.assertEqual(read_scope.coverage({"US": "failed"}, True), read_scope.NOTHING)

    def test_normalise_accepts_a_plain_set_of_whole_board_reads(self):
        self.assertEqual(read_scope.normalise({BOARD}), {BOARD: read_scope.WHOLE_BOARD})
        self.assertEqual(read_scope.normalise({BOARD: frozenset({"US"})}), {BOARD: frozenset({"US"})})
        self.assertEqual(read_scope.normalise(None), {})

    def test_merge_is_a_sorted_upper_case_union(self):
        self.assertEqual(read_scope.merge(["in"], ["US", "IN"]), ["IN", "US"])
        self.assertEqual(read_scope.merge(None, "us"), ["US"])
        self.assertEqual(read_scope.merge(None, None), [])

    def test_judged(self):
        us = frozenset({"US"})
        self.assertTrue(read_scope.judged(row("1", "Austin, TX", ["US"]), us))
        self.assertFalse(read_scope.judged(row("2", "Pune, India", ["IN"]), us))
        # Listed under both countries: judged only once both were read completely.
        self.assertFalse(read_scope.judged(row("3", "Austin, TX", ["IN", "US"]), us))
        self.assertTrue(read_scope.judged(row("3", "Austin, TX", ["IN", "US"]), frozenset({"US", "IN"})))
        # Rows from before scoped reads: the country they are served in.
        self.assertTrue(read_scope.judged(row("4", "Bengaluru, Karnataka, India"), frozenset({"IN"})))
        self.assertFalse(read_scope.judged(row("4", "Bengaluru, Karnataka, India"), us))
        # No known scope: never judged by a scoped read; always by a whole-board read.
        self.assertFalse(read_scope.judged(row("5", ""), us))
        self.assertTrue(read_scope.judged(row("5", ""), read_scope.WHOLE_BOARD))
        self.assertFalse(read_scope.judged(row("1", "Austin, TX", ["US"]), read_scope.NOTHING))


class RetireByScopeTest(unittest.TestCase):
    def test_only_rows_inside_the_covered_countries_close(self):
        us_row, in_row, both = row("1", "Austin, TX", ["US"]), row("2", "Pune, India", ["IN"]), \
            row("3", "Austin, TX", ["IN", "US"])
        st = retire.apply([us_row, in_row, both], set(), {BOARD: frozenset({"US"})}, {BOARD}, None, NOW)
        self.assertFalse(live(us_row))
        self.assertTrue(live(in_row))
        self.assertTrue(live(both))
        self.assertEqual((st["absent_from_board"], st["outside_read_scope"]), (1, 2))

    def test_a_failed_country_labels_its_rows_and_closes_nothing(self):
        us_row, in_row = row("1", "Austin, TX", ["US"]), row("2", "Pune, India", ["IN"])
        st = retire.apply([us_row, in_row], set(), {BOARD: frozenset({"US"})}, {BOARD}, None, NOW,
                          failures={BOARD: "phenom_search_http_403"})
        self.assertFalse(live(us_row))
        self.assertTrue(live(in_row))
        self.assertEqual(in_row.get("read_blocked"), "http_403")
        self.assertEqual(st["read_blocked"], 1)

    def test_nothing_covered_closes_nothing(self):
        r = row("1", "Austin, TX", ["US"])
        retire.apply([r], set(), {}, {BOARD}, None, NOW, failures={BOARD: "bot_challenge"})
        self.assertTrue(live(r))


def page(jobs, total, facet=None):
    ers = {"totalHits": total, "data": {"jobs": jobs, "aggregations": (
        [{"field": "country", "value": facet}] if facet is not None else [])}}
    return "<html><script>phApp.ddo = {};</script></html>".format(json.dumps(
        {"eagerLoadRefineSearch": ers}))


def job(seq, country, loc):
    return {"jobId": "R-" + seq, "reqId": "R-" + seq, "jobSeqNo": "ACME" + seq, "title": "Software Engineer",
            "location": loc, "country": country, "postedDate": "2026-12-01T00:00:00.000+0000"}


class CountrySite:
    """A Phenom site answering per qcountry label: label -> (status, body, error)."""

    def __init__(self, answers):
        self.answers = answers
        self.asked = []

    def __call__(self, url, **kw):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.asked.append(q.get("qcountry"))
        return self.answers.get(q.get("qcountry"), (404, None, "http_404"))


def read(site, countries=("US", "IN")):
    with mock.patch.object(boards, "_request", site), \
            mock.patch.object(boards, "_phenom_sitemaps", lambda host: []), \
            mock.patch.object(boards, "PHENOM_COUNTRIES", countries):
        return boards.list_board("phenom", BOARD[1])


US = "United States of America"
FACET = {US: 2, "India": 2, "Germany": 4}


class PhenomCountriesTest(unittest.TestCase):
    def test_each_country_is_read_in_order_and_is_its_own_scope(self):
        shared = job("3", "India", "Pune, India")
        site = CountrySite({US: (200, page([job("1", US, "Austin, TX"), shared], 2, FACET), None),
                            "India": (200, page([job("2", "India", "Pune, India"), shared], 2, FACET), None)})
        r = read(site)
        self.assertEqual(site.asked, [US, "India"])
        self.assertIsNone(r.error)
        self.assertEqual(r.scopes, {"US": "complete", "IN": "complete"})
        self.assertEqual(r.coverage(), frozenset({"US", "IN"}))
        scopes = {p.job_id: p.meta["read_scopes"] for p in r.postings}
        self.assertEqual(scopes, {"R-1": ["US"], "R-3": ["IN", "US"], "R-2": ["IN"]})
        self.assertEqual(r.postings[0].meta["requisition"], "R-1")

    def test_a_label_the_site_does_not_know_is_swapped_for_its_own(self):
        facet = {"United States": 1, "India": 0, US: 0}  # the asked label stays, with 0
        site = CountrySite({US: (200, page([], 0, facet), None),
                            "United States": (200, page([job("1", "United States", "Austin, TX")], 1, facet), None)})
        r = read(site, ("US",))
        self.assertEqual(site.asked, [US, "United States"])
        self.assertEqual(r.scopes, {"US": "complete"})
        self.assertEqual(r.count, 1)

    def test_empty_answer_is_complete_only_when_the_facet_confirms_it(self):
        confirmed = read(CountrySite({US: (200, page([], 0, {"Germany": 4}), None)}), ("US",))
        self.assertEqual(confirmed.scopes, {"US": "complete"})
        unconfirmed = read(CountrySite({US: (200, page([], 0, None), None)}), ("US",))
        self.assertEqual(unconfirmed.scopes, {"US": "partial"})
        self.assertEqual(unconfirmed.coverage(), read_scope.NOTHING)

    def test_a_refusal_ends_the_board_and_no_other_country_is_asked(self):
        site = CountrySite({US: (403, None, "http_403")})
        r = read(site)
        self.assertEqual(site.asked, [US])
        self.assertEqual(r.scopes, {"US": "failed", "IN": "failed"})
        self.assertEqual(r.error, "phenom_search_http_403")
        self.assertEqual(r.coverage(), read_scope.NOTHING)

    def test_a_challenge_is_a_refusal(self):
        challenge = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "fixtures", "phenom", "challenge.html"), encoding="utf-8").read()
        site = CountrySite({US: (200, challenge, None)})
        r = read(site)
        self.assertEqual(site.asked, [US])
        self.assertTrue(r.error.startswith("phenom_search_bot_challenge"))

    def test_a_server_error_on_one_country_keeps_the_other(self):
        site = CountrySite({US: (503, None, "http_503"),
                            "India": (200, page([job("2", "India", "Pune, India")], 1, FACET), None)})
        r = read(site)
        self.assertEqual(site.asked, [US, "India"])
        self.assertEqual(r.scopes, {"US": "failed", "IN": "complete"})
        self.assertEqual(r.coverage(), frozenset({"IN"}))
        self.assertEqual(r.error, "phenom_search_http_503")

    def test_a_partial_country_covers_nothing_of_it(self):
        site = CountrySite({US: (200, page([job("1", US, "Austin, TX")], 5, FACET), None),
                            "India": (200, page([job("2", "India", "Pune, India")], 1, FACET), None)})
        with mock.patch.object(boards, "PHENOM_MAX_PAGES", 1), mock.patch.object(boards, "PHENOM_HARD_MAX_PAGES", 1):
            r = read(site)
        self.assertEqual(r.scopes, {"US": "partial", "IN": "complete"})
        self.assertTrue(r.truncated)
        self.assertEqual(r.coverage(), frozenset({"IN"}))


class SweepScopeTest(unittest.TestCase):
    """End to end: a sweep that read only the US closes a missing US job and keeps the
    Indian one; scopes of a row are unioned over runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.paths = {"OUT_JOBS": os.path.join(d, "opps.json"), "OUT_HIDDEN": os.path.join(d, "hidden.json"),
                      "OUT_RUNS": os.path.join(d, "runs.jsonl"), "DATA": d,
                      "REGISTRY": os.path.join(d, "registry.json")}
        for k, v in self.paths.items():
            mock.patch.object(sweep, k, v).start()
        json.dump([{"platform": BOARD[0], "token": BOARD[1], "company": "Acme"}],
                  open(self.paths["REGISTRY"], "w"))
        mock.patch.object(sweep.tiering, "save_tier_state").start()
        mock.patch.object(sweep, "posting_detail", return_value={}).start()

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    @staticmethod
    def result(postings, scopes, error=None):
        r = boards.BoardResult(BOARD[0], BOARD[1], error=error)
        r.postings, r.scopes = postings, scopes
        return r

    @staticmethod
    def posting(jid, loc, scopes):
        return boards.Posting(BOARD[0], BOARD[1], jid, "Software Engineer Intern", loc,
                              "{}/global/en/job/{}".format(ORIGIN, jid), "2026-12-01",
                              description="x" * 200, meta={"read_scopes": scopes})

    def sweep_once(self, result):
        with mock.patch.object(sweep, "list_board", return_value=result):
            sweep.sweep(sweep.load_registry(), workers=1)
        return {r["job_id"]: r for r in json.load(open(self.paths["OUT_JOBS"]))}

    def test_a_us_only_read_closes_only_us_rows(self):
        self.sweep_once(self.result([self.posting("U1", "Austin, TX, United States", ["US"]),
                                     self.posting("I1", "Pune, India", ["IN"])],
                                    {"US": "complete", "IN": "complete"}))
        rows = self.sweep_once(self.result([], {"US": "complete", "IN": "failed"},
                                           error="phenom_search_http_503"))
        self.assertFalse(live(rows["U1"]))
        self.assertTrue(live(rows["I1"]))

    def test_scopes_are_unioned_over_runs(self):
        self.sweep_once(self.result([self.posting("B1", "Austin, TX, United States", ["US"])],
                                    {"US": "complete", "IN": "complete"}))
        rows = self.sweep_once(self.result([self.posting("B1", "Austin, TX, United States", ["IN"])],
                                           {"US": "partial", "IN": "complete"}))
        self.assertEqual(rows["B1"]["read_scopes"], ["IN", "US"])
        rows = self.sweep_once(self.result([], {"US": "failed", "IN": "complete"}, error="x_http_503"))
        self.assertTrue(live(rows["B1"]))  # its US listing was not read completely


if __name__ == "__main__":
    unittest.main()
