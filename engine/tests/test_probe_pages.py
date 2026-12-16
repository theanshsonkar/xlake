import json
import os
import tempfile
import unittest
import urllib.error

from core import robots
from pipeline import probe_pages


class FakeResp:
    def __init__(self, body, code=200):
        self._body, self._code, self.headers = body.encode(), code, {}

    def read(self, n=-1):
        return self._body

    def getcode(self):
        return self._code

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener_for(pages):
    def opener(req, timeout):
        url = req.full_url
        if url not in pages:
            raise urllib.error.URLError("unreachable")
        code, body = pages[url]
        if code >= 400:
            raise urllib.error.HTTPError(url, code, "err", {}, None)
        return FakeResp(body, code)
    return opener


PAGES = {
    "https://a.example.gov.in/summer": (200, "<html><title>Summer Research Fellowship 2027 | Institute</title>"
                                               "<h1>Summer Research Fellowship</h1></html>"),
    "https://b.example.gov.in/other": (200, "<html><title>Home</title><h1>Welcome</h1></html>"),
    "https://c.example.gov.in/gone": (404, "not found"),
}


class ProbeTests(unittest.TestCase):
    def fetch(self, url):
        from core import webfetch
        return webfetch.fetch_page(url, opener=opener_for(PAGES), sleep=lambda s: None)

    def cand(self, url, name="Summer Research Fellowship"):
        return {"url": url, "name": name, "category": "research"}

    def test_named_page(self):
        r = probe_pages.probe_one(self.cand("https://a.example.gov.in/summer"), self.fetch)
        self.assertEqual((r["status"], r["outcome"], r["host"]), (200, "ok", "a.example.gov.in"))
        self.assertTrue(r["names_programme"])
        self.assertIn("Summer Research Fellowship", r["h1"])
        self.assertIsNone(r["seed_filter"])

    def test_page_not_naming_programme(self):
        r = probe_pages.probe_one(self.cand("https://b.example.gov.in/other"), self.fetch)
        self.assertEqual(r["outcome"], "ok")
        self.assertFalse(r["names_programme"])

    def test_http_error_and_unreachable(self):
        gone = probe_pages.probe_one(self.cand("https://c.example.gov.in/gone"), self.fetch)
        self.assertEqual((gone["outcome"], gone["error"]), ("http_404", "http_404"))
        down = probe_pages.probe_one(self.cand("https://d.example.gov.in/x"), self.fetch)
        self.assertEqual(down["outcome"], "error")
        self.assertIsNone(down["status"])
        self.assertFalse(down["names_programme"])

    def test_invalid_url_is_an_error_not_a_crash(self):
        r = probe_pages.probe_one(self.cand("ftp://x"), self.fetch)
        self.assertEqual(r["outcome"], "error")

    def test_summary_counts_by_host(self):
        results = probe_pages.probe([self.cand("https://a.example.gov.in/summer"),
                                     self.cand("https://c.example.gov.in/gone")], self.fetch)
        text = probe_pages.summarize(results)
        self.assertIn("2 candidates, 2 hosts", text)
        self.assertIn("a.example.gov.in: ok=1", text)
        self.assertIn("c.example.gov.in: http_404=1", text)

    def test_load_candidates_limits(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            json.dump([{"url": "https://x.example/a"}] * (probe_pages.MAX_CANDIDATES + 1), open(p, "w"))
            with self.assertRaises(ValueError):
                probe_pages.load_candidates(p)
            json.dump([{"name": "no url"}], open(p, "w"))
            with self.assertRaises(ValueError):
                probe_pages.load_candidates(p)
            json.dump([{"url": " https://x.example/a ", "name": "N"}], open(p, "w"))
            self.assertEqual(probe_pages.load_candidates(p)[0]["url"], "https://x.example/a")

    def test_main_writes_only_reports(self):
        with tempfile.TemporaryDirectory() as d:
            c = os.path.join(d, "c.json")
            json.dump([self.cand("https://a.example.gov.in/summer")], open(c, "w"))
            orig, delay = probe_pages.probe, robots.DEFAULT_DELAY
            probe_pages.probe = lambda cands: orig(cands, self.fetch)
            try:
                rc = probe_pages.main([c, "--report", os.path.join(d, "r.json"), "--summary", os.path.join(d, "s.txt")])
            finally:
                probe_pages.probe, robots.DEFAULT_DELAY = orig, delay
            self.assertEqual(rc, 0)
            self.assertEqual(sorted(os.listdir(d)), ["c.json", "r.json", "s.txt"])
            self.assertEqual(json.load(open(os.path.join(d, "r.json")))[0]["outcome"], "ok")


if __name__ == "__main__":
    unittest.main()
