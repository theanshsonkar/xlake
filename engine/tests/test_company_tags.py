"""Company labels: official evidence only, never a fuzzy match; a failed read changes nothing."""

import json
import os
import tempfile
import unittest
from datetime import date
from types import SimpleNamespace

from core import company_tags as tags
from pipeline import company_tags as job
from pipeline import export_d1 as ex

COMPANIES = [
    ["deepgram", "Deepgram", "deepgram.com", "Active"],
    ["coinbase", "Coinbase", "coinbase.com", "Public"],
    ["parallel", "Parallel", "beparallel.com", "Active"],
    ["replit", "Replit", "replit.com", "Active"],
    ["oldco", "Oldcompany", "oldcompany.com", "Acquired"],
    ["twin-a", "Twinsister", "twin-a.com", "Active"],
    ["twin-b", "Twinsister", "twin-b.com", "Active"],
]


class MatchTest(unittest.TestCase):
    d = tags.Directory(COMPANIES, {"ashby|replit": ["replit", "https://jobs.ashbyhq.com/replit/1"]})

    def test_statuses(self):
        self.assertEqual(self.d.tags("lever", "x", "Deepgram", "deepgram.com"), ["startup", "yc"])
        self.assertEqual(self.d.tags("lever", "x", "Coinbase", "careers.coinbase.com"), ["yc"])
        self.assertEqual(self.d.tags("lever", "x", "Oldcompany", "oldcompany.com"), [])

    def test_domain_given_decides(self):
        self.assertEqual(self.d.tags("ashby", "x", "Deepgram", "other.com"), [])

    def test_name_only_when_long_unique_and_the_website_name(self):
        self.assertEqual(self.d.tags("ashby", "deepgram", "Deepgram", None), ["startup", "yc"])
        for company in ("Parallel", "Replit", "Twinsister", "Deepgramme", "Deep"):
            self.assertEqual(self.d.tags("ashby", "x", company, None), [], company)
        self.assertEqual(self.d.tags("workday", "x", "Deepgram", None), [])

    def test_a_board_of_many_companies_is_never_labelled(self):
        self.assertEqual(self.d.tags("ashby", "Pear-VC", "Deepgram", "deepgram.com"), [])

    def test_confirmed_board(self):
        self.assertEqual(self.d.tags("ashby", "replit", "Replit", None), ["startup", "yc"])

    def test_own_domain(self):
        self.assertEqual(tags.own_domain("https://www.acme.ai/"), "acme.ai")
        for website in ("https://acme.vercel.app", "https://notion.so/acme", "https://jobs.lever.co/acme", ""):
            self.assertIsNone(tags.own_domain(website), website)

    def test_names_website(self):
        for text in ("see https://replit.com/careers", "write to jobs@replit.com", "at www.replit.com."):
            self.assertTrue(tags.names_website(text, "replit.com"), text)
        for text in ("myreplit.com", "replit.community", "replit.com.evil.org", "Replit"):
            self.assertFalse(tags.names_website(text, "replit.com"), text)


class BoardsTest(unittest.TestCase):
    def test_confirmed_by_the_boards_own_text_and_kept_on_a_failed_read(self):
        registry = [{"platform": "ashby", "token": "replit", "company": "Replit"},
                    {"platform": "ashby", "token": "parallel", "company": "Parallel"},
                    {"platform": "lever", "token": "coinbase", "company": "Coinbase"}]
        texts = {"replit": "Apply at replit.com", "parallel": "We are Parallel (parallel.ai)", "coinbase": None}

        def read(platform, token):
            postings = [SimpleNamespace(description=texts[token], url="u/" + token)] if texts[token] else []
            return SimpleNamespace(postings=postings)

        found = job.confirm_boards(registry, COMPANIES, {"lever|coinbase": ["coinbase", "u/old"]}, read)
        self.assertEqual(found, {"ashby|replit": ["replit", "u/replit"], "lever|coinbase": ["coinbase", "u/old"]})

    def test_a_board_confirmed_elsewhere_is_kept_while_registered(self):
        registry = [{"platform": "ashby", "token": "dg", "company": "DG", "company_domain": "deepgram.com"}]
        stored = {"ashby|dg": ["deepgram", "u/board"], "ashby|gone": ["replit", "u/old"]}
        self.assertEqual(job.confirm_boards(registry, COMPANIES, stored, None),
                         {"ashby|dg": ["deepgram", "u/board"]})


class RefreshTest(unittest.TestCase):
    def test_failed_or_small_read_changes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "c.json")
            with open(path, "w") as handle:
                handle.write("{}")
            for fetch in (lambda url: (None, "http_500"), lambda url: ("<html></html>", None)):
                self.assertEqual(job.main([], fetch, path), 0)
                with open(path) as handle:
                    self.assertEqual(handle.read(), "{}")

    def test_dumps_round_trips(self):
        doc = {"checked": date(2026, 12, 22).isoformat(), "boards": {"a|b": ["c", "u"]}, "companies": COMPANIES}
        self.assertEqual(json.loads(job.dumps(doc)), doc)


class ColumnTest(unittest.TestCase):
    def test_only_postings_carry_it(self):
        row = {"record_type": "programme", "company_domain": "deepgram.com"}
        self.assertIsNone(ex.company_tags_of(row, {"org": "Deepgram"}))
        self.assertIn("company_tags", ex.ADDED_COLUMNS)


if __name__ == "__main__":
    unittest.main()
