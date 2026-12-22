"""YC companies' own boards: proof only, never a name guess. Offline."""

import os
import tempfile
import unittest
from datetime import date
from types import SimpleNamespace

from core import board_proof as proof
from pipeline import yc_boards

ACME = ("acme", "Acme", "acme.com")


def board(*descriptions, error=None):
    postings = [SimpleNamespace(description=d, url="https://jobs.ashbyhq.com/acme/1") for d in descriptions]
    return lambda _p, _t: SimpleNamespace(error=error, postings=postings)


def page(body):
    return lambda _url, want_json=False: (200, body, None)


def ashby_page(website):
    return page('"organization":{"publicWebsite":"%s"}' % website)


class ProofTest(unittest.TestCase):
    def test_stated_website(self):
        self.assertEqual(proof.stated_website("ashby", '"publicWebsite":"https://www.acme.com/"'), "acme.com")
        self.assertEqual(proof.stated_website(
            "lever", '<div class="main-footer-text"><p><a href="https://acme.com">Home</a>'), "acme.com")
        self.assertEqual(proof.stated_website("greenhouse", '"logo":{"href":"https://careers.acme.com/"'),
                         "acme.com")
        self.assertIsNone(proof.stated_website("greenhouse", '"logo":{"href":"https://boards.greenhouse.io/x"'))
        self.assertIsNone(proof.stated_website("workable", "anything"))

    def test_token_resembles(self):
        self.assertTrue(proof.token_resembles("ashby", "acme-ai", "acme", "Acme", "acme.com"))
        self.assertTrue(proof.token_resembles("workday", "h|acme|Site", "acme", "Acme", "acme.com"))
        self.assertFalse(proof.token_resembles("ashby", "Pear-VC", "spur", "Spur", "spurtest.com"))
        self.assertFalse(proof.token_resembles("ashby", "cal", "calico", "Calico", "calico.com"))

    def test_guess_tokens(self):
        self.assertEqual(proof.guess_tokens("acme-2", "getacme.com"), ["getacme", "acme2"])
        self.assertEqual(proof.guess_tokens("acme", "acme.com"), ["acme"])


class CheckTest(unittest.TestCase):
    def check(self, read, fetch, linked=False, token="acme"):
        found, outcome = yc_boards.check_board(ACME, "ashby", token, linked, "https://acme.com/careers",
                                               read=read, fetch=fetch)
        return found and found["why"], outcome

    def test_a_guess_needs_the_board_or_a_posting_to_name_the_website(self):
        self.assertEqual(self.check(board("x"), ashby_page("https://acme.com"))[0], "board_page")
        self.assertEqual(self.check(board("see acme.com"), page(""))[0], "posting")
        self.assertIsNone(self.check(board("We are Acme"), page(""))[0])

    def test_another_companys_website_on_the_board_refuses(self):
        self.assertIsNone(self.check(board("see acme.com"), ashby_page("https://acme.org"))[0])

    def test_an_own_link_needs_the_company_name_on_the_board_key(self):
        self.assertEqual(self.check(board("x"), page(""), linked=True)[0], "own_link")
        self.assertIsNone(self.check(board("x"), ashby_page("https://pear.vc"), linked=True,
                                     token="Pear-VC")[0])

    def test_failed_or_empty_reads_prove_nothing(self):
        self.assertEqual(self.check(board(error="http_429"), page("")), (None, "http_429"))
        self.assertEqual(self.check(board(), page("")), (None, "empty"))


class RunTest(unittest.TestCase):
    def test_targets_skip_covered_and_inactive(self):
        doc = {"companies": [["acme", "Acme", "acme.com", "Active"], ["beta", "Beta", "beta.com", "Active"],
                             ["old", "Old", "old.com", "Acquired"], ["nosite", "Nosite", None, "Active"]]}
        registry = [{"platform": "ashby", "token": "beta", "company": "Beta", "company_domain": "beta.com"}]
        self.assertEqual(yc_boards.targets(doc, registry), [ACME])

    def test_state_is_resumed_and_asked_again_later(self):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        state = yc_boards.State(path, date(2026, 1, 1))
        state.fresh("acme")
        state.record("acme", "site")
        state.save()
        self.assertEqual(yc_boards.State(path, date(2026, 1, 2)).fresh("acme")["done"], ["site"])
        self.assertEqual(yc_boards.State(path, date(2026, 6, 1)).fresh("acme")["done"], [])


if __name__ == "__main__":
    unittest.main()
