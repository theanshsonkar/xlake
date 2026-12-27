"""Employers' own job lists (platform ``employerfeed``) and the guards on large boards: fields,
cut-off, mismatched, empty and malformed reads, sharp drops, registration (offline)."""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from adapters import boards, employer_feed
from core import jobmeta, retire, robots
from pipeline import sweep
from tests.liveness import live

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "employer_feed")


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return fh.read()


def read(token, text, error=None):
    with mock.patch.object(boards, "_request", return_value=(200, text, error)):
        return boards.list_board("employerfeed", token)


def edited(name, change):
    data = json.loads(fixture(name))
    change(data)
    return json.dumps(data)


class XmlFeed(unittest.TestCase):
    def test_fields(self):
        r = read("google.com", fixture("feed.xml"))
        self.assertIsNone(r.error)
        self.assertEqual(r.coverage(), boards.read_scope.WHOLE_BOARD)
        intern, data = r.postings
        self.assertEqual((intern.job_id, intern.url),
                         ("101", "https://careers.example.com/jobs/101-software-engineer-intern/"))
        self.assertEqual(intern.location, "Bengaluru, Karnataka, India; Mountain View, CA, USA")
        self.assertEqual(intern.company, "")  # the registry names the employer
        self.assertEqual(intern.meta["employment_type"], "internship")
        self.assertEqual(intern.meta["workplace"], "onsite")
        self.assertEqual(intern.meta["team"], "Software Engineering")
        self.assertEqual(intern.meta["posted_at"][:10], "2026-12-04")
        self.assertIn("Computer Science", intern.description)
        self.assertNotIn("<", intern.description)
        self.assertEqual((data.location, data.meta["workplace"]), ("Remote, USA", "remote"))

    def test_long_description_is_cut_like_other_boards(self):
        text = fixture("feed.xml").replace("Build data pipelines.", "word " * 3000)
        self.assertEqual(len(read("google.com", text).postings[1].description), boards.DESC_LAKE_MAX)

    def test_cut_off_malformed_or_doctype_is_an_error(self):
        whole = fixture("feed.xml")
        for text in (whole[:len(whole) // 2], "<html>blocked", whole.replace("?>", "?><!DOCTYPE jobs>", 1)):
            r = read("google.com", text)
            self.assertEqual((r.error, r.count), ("non_xml_response", 0))
            self.assertEqual(r.coverage(), boards.read_scope.NOTHING)

    def test_empty_feed_closes_nothing(self):
        r = read("google.com", "<jobs><updated>x</updated></jobs>")
        self.assertEqual((r.error, r.count, r.coverage()), (None, 0, boards.read_scope.NOTHING))

    def test_row_without_a_title_truncates(self):
        r = read("google.com", fixture("feed.xml").replace("<title>Data Engineer</title>", ""))
        self.assertEqual((r.count, r.truncated, r.coverage()), (1, True, boards.read_scope.NOTHING))


class JsonFeeds(unittest.TestCase):
    def test_fields_posted_date_and_link(self):
        r = read("swiggy.com", fixture("json_list.json"))
        self.assertEqual((r.error, r.truncated), (None, False))
        p = r.postings[0]
        self.assertEqual((p.job_id, p.url), ("6000000001-sde-i", "https://jobs.example.com/ACME/6000000001-sde-i"))
        self.assertEqual((p.location, p.meta["team"], p.meta["employment_type"]),
                         ("Bengaluru, India", "Engineering", "full-time"))
        self.assertEqual(p.meta["posted_at"][:10], "2026-12-26")
        self.assertIsNone(p.description)

    def test_published_rows_only_and_no_edit_date(self):
        r = read("phonepe.com", fixture("json_published.json"))
        self.assertEqual([p.title for p in r.postings], ["Backend Engineer", "Data Intern"])
        self.assertEqual((r.truncated, r.coverage()), (False, boards.read_scope.WHOLE_BOARD))
        for p in r.postings:
            self.assertEqual(p.posted_on, "")
            self.assertNotIn("posted_at", p.meta)
            self.assertIsNone(jobmeta.posted_date({"platform": "employerfeed", "posted_on": p.posted_on}))
        self.assertEqual(r.postings[1].meta["employment_type"], "internship")

    def test_total_that_differs_from_the_rows_truncates(self):
        for total in (5, 1, None):
            r = read("swiggy.com", edited("json_list.json", lambda d: d.update(total=total)))
            self.assertEqual((r.count, r.truncated, r.coverage()), (2, True, boards.read_scope.NOTHING), total)

    def test_missing_fields_and_repeated_rows_truncate(self):
        for change in (lambda d: d["jobs"][0].pop("u"), lambda d: d["jobs"][0].update(u="http://x.example/1"),
                       lambda d: d["jobs"].__setitem__(1, d["jobs"][0]), lambda d: d["jobs"].__setitem__(1, "x")):
            r = read("swiggy.com", edited("json_list.json", change))
            self.assertEqual((r.count, r.truncated), (1, True))

    def test_empty_malformed_and_wrong_shape(self):
        empty = read("swiggy.com", json.dumps({"total": 0, "jobs": []}))
        self.assertEqual((empty.error, empty.coverage()), (None, boards.read_scope.NOTHING))
        self.assertEqual(read("swiggy.com", "<!doctype html>").error, "non_json_response")
        self.assertEqual(read("swiggy.com", "[1]").error, "unexpected_shape")
        self.assertEqual(read("swiggy.com", None, "http_403").error, "http_403")
        self.assertEqual(boards.list_board("employerfeed", "nobody.example").error, "invalid_token")


class Response(io.BytesIO):
    def getcode(self):
        return 200


class SizeBound(unittest.TestCase):
    def test_a_larger_response_is_an_error_not_a_cut_off_body(self):
        with mock.patch.object(boards.robots, "allowed", return_value=(True, "ok")), \
                mock.patch.object(boards.robots, "crawl_delay", return_value=0), \
                mock.patch.object(boards.cache, "get", return_value=None), \
                mock.patch.object(boards.cache, "put"), mock.patch.object(boards.cache, "OFFLINE", False), \
                mock.patch.object(boards.urllib.request, "urlopen", side_effect=lambda *a, **k: Response(b"12345")):
            url = "https://size.example/jobs.json"
            self.assertEqual(boards._request(url, want_json=False, max_bytes=4), (200, None, "response_too_large"))
            self.assertEqual(boards._request(url, want_json=False, max_bytes=5), (200, "12345", None))


def eightfold(pages, count):
    def answer(url, **_kw):
        start = int(url.split("start=")[1].split("&")[0]) // boards.EIGHTFOLD_PAGE
        ids = pages[start] if start < len(pages) else []
        return 200, {"data": {"count": count, "positions": [{"id": i, "name": "Engineer"} for i in ids]}}, None
    with mock.patch.object(boards, "_request", side_effect=answer):
        return boards.list_board("eightfold", "careers.example.com|example.com")


class Eightfold(unittest.TestCase):
    def test_a_repeated_posting_is_one_row_and_the_read_is_truncated(self):
        r = eightfold([list(range(10)), [9, 10, 11]], count=13)
        self.assertEqual((r.count, r.truncated, r.coverage()), (12, True, boards.read_scope.NOTHING))

    def test_short_page_before_the_count_is_truncated(self):
        self.assertTrue(eightfold([list(range(10)), [10]], count=30).truncated)

    def test_a_rate_limit_keeps_what_was_read_and_asks_no_more(self):
        first = (200, {"data": {"count": 30, "positions": [{"id": i} for i in range(10)]}}, None)
        for answers, kept in (([first, (429, None, "rate_limited_429")], 10),
                              ([(429, None, "rate_limited_429")], 0)):
            with mock.patch.object(boards, "_request", side_effect=answers) as request:
                r = boards.list_board("eightfold", "careers.example.com|example.com")
            self.assertEqual((request.call_count, r.count), (len(answers), kept))
            self.assertIn("rate_limited", r.error)
            self.assertEqual(r.coverage(), boards.read_scope.NOTHING)

    def test_empty_answer_closes_nothing(self):
        r = eightfold([[]], count=0)
        self.assertEqual((r.error, r.coverage()), (None, boards.read_scope.NOTHING))


class SharpDrop(unittest.TestCase):
    TOKEN = "swiggy.com"

    def test_threshold(self):
        self.assertTrue(retire.sharp_drop(100, 49))
        self.assertTrue(retire.sharp_drop(10, 0))
        self.assertFalse(retire.sharp_drop(100, 50))
        self.assertFalse(retire.sharp_drop(9, 0))

    def run_sweep(self, listed):
        board = ("employerfeed", self.TOKEN)
        stored = [dict(platform=board[0], token=board[1], job_id=str(i), title="Software Engineer",
                       location="Pune, India", url="https://jobs.example.com/{}".format(i), is_live=True,
                       stage="early-career", stage_resolved="early-career", hidden_reason=None)
                  for i in range(20)]
        result = boards.BoardResult(*board, postings=[
            boards.Posting(board[0], board[1], str(i), "Software Engineer", "Pune, India",
                           "https://jobs.example.com/{}".format(i)) for i in range(listed)])
        entries = [{"platform": board[0], "token": board[1], "company": "Swiggy"}]
        with tempfile.TemporaryDirectory() as td:
            jobs = os.path.join(td, "jobs.json")
            with open(jobs, "w") as fh:
                json.dump(stored, fh)
            with mock.patch.object(sweep, "DATA", td), mock.patch.object(sweep, "OUT_JOBS", jobs), \
                    mock.patch.object(sweep, "OUT_HIDDEN", os.path.join(td, "hidden.json")), \
                    mock.patch.object(sweep, "OUT_RUNS", os.path.join(td, "runs.jsonl")), \
                    mock.patch.object(sweep, "list_board", return_value=result), \
                    mock.patch.object(sweep, "load_registry", return_value=entries), \
                    mock.patch.object(sweep.tiering, "load_tier_state", return_value={}), \
                    mock.patch.object(sweep.tiering, "save_tier_state"):
                sweep.sweep(entries, workers=1, budget_seconds=0)
            with open(jobs) as fh:
                return sum(live(r) for r in json.load(fh))

    def test_a_read_under_half_the_live_rows_closes_nothing(self):
        self.assertEqual(self.run_sweep(5), 20)

    def test_a_small_drop_closes_the_absent_rows(self):
        self.assertEqual(self.run_sweep(15), 15)


class Registration(unittest.TestCase):
    def test_every_registry_board_has_a_field_map_and_a_paced_https_url(self):
        feeds = employer_feed.load()
        with open(sweep.REGISTRY_PATH) as fh:
            tokens = {e["token"] for e in json.load(fh) if e["platform"] == "employerfeed"}
        self.assertEqual(tokens, set(feeds))
        for feed in feeds.values():
            self.assertTrue(feed["url"].startswith("https://"))
            host = feed["url"].split("/")[2]
            self.assertGreaterEqual(robots.HOST_DELAY_OVERRIDES[host], 2.0)
        self.assertIn("employerfeed", boards.PLATFORMS)
        self.assertIn("employerfeed", jobmeta.PAY_PLATFORMS)


if __name__ == "__main__":
    unittest.main()
