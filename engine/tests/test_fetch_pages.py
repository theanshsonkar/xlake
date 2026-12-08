import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import fetch_pages  # noqa: E402


class FetchPagesTest(unittest.TestCase):
    def test_page_text_matches_recheck_normalisation_with_case_kept(self):
        self.assertEqual(fetch_pages.page_text("<p>Last  date:</p>\n<b>15 Jan 2027 &amp; More</b>"),
                         "Last date: 15 Jan 2027 & More")
        self.assertIn("& more", fetch_pages.page_text("<b>x &amp; more</b>"))
        self.assertNotIn("<", fetch_pages.page_text("<div><p>A</p></div>"))

    def test_writes_text_and_reports_failures(self):
        def fetch(url):
            if "bad" in url:
                raise RuntimeError("HTTP Error 403")
            return 200, url, "<h1>Programme</h1><p>Last date 15 January 2027</p>", None
        with tempfile.TemporaryDirectory() as d:
            lines = fetch_pages.fetch_all(["https://a.org/x", "https://bad.org/y"], d, fetch)
            with open(os.path.join(d, "01.txt")) as handle:
                text = handle.read()
            with open(os.path.join(d, "02.txt")) as handle:
                failed = handle.read()
        self.assertIn("Programme Last date 15 January 2027", text)
        self.assertIn("status: 200", text)
        self.assertIn("HTTP Error 403", failed)
        self.assertEqual(len(lines), 2)
        self.assertIn("status=None", lines[1])

    def test_caps_urls(self):
        with tempfile.TemporaryDirectory() as d:
            lines = fetch_pages.fetch_all(["https://a.org/{}".format(i) for i in range(60)], d,
                                          lambda u: (200, u, "x", None))
        self.assertEqual(len(lines), fetch_pages.MAX_URLS)


if __name__ == "__main__":
    unittest.main()
