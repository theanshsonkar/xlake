"""Fetch official pages politely and save their text, for hand verification (read-only).

Usage: python3 -m pipeline.fetch_pages --out DIR URL [URL ...]

Each URL is read once with the collectors' polite fetch (robots, throttle; a PDF is read as
its text). For each URL the tool writes ``<n>.txt``: a header (url, final url, HTTP status,
error) and the page text as the engine's re-check compares quotes (tags dropped, entities
decoded, whitespace collapsed), plus ``<n>.html`` with the raw page, and prints one summary
line per URL. A refused or failed read is reported, never retried another way.
"""
import argparse
import html as _html
import os
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import pdftext  # noqa: E402

MAX_URLS = 40


def page_text(page: str) -> str:
    """Text of a page as ``recheck_official_urls`` compares quotes (tags dropped, entities
    decoded, whitespace collapsed), case kept so quotes can be copied from it."""
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", page or "")).split())


def fetch_all(urls, out_dir, fetch):
    os.makedirs(out_dir, exist_ok=True)
    lines = []
    for n, url in enumerate(urls[:MAX_URLS], 1):
        try:
            status, final, page, err = fetch(url)
        except Exception as exc:  # a failed read is a result
            status, final, page, err = None, url, "", "{}: {}".format(type(exc).__name__, exc)
        with open(os.path.join(out_dir, "{:02d}.txt".format(n)), "w", encoding="utf-8") as handle:
            handle.write("url: {}\nfinal: {}\nstatus: {}\nerror: {}\n\n{}\n".format(
                url, final, status, err or "", page_text(page)))
        with open(os.path.join(out_dir, "{:02d}.html".format(n)), "w", encoding="utf-8") as handle:
            handle.write(page or "")
        lines.append("{:02d} status={} chars={} err={} url={}".format(n, status, len(page or ""), err or "-", url))
    return lines


def main(argv=None, fetch=None):
    ap = argparse.ArgumentParser(prog="python3 -m pipeline.fetch_pages")
    ap.add_argument("--out", required=True)
    ap.add_argument("urls", nargs="+")
    args = ap.parse_args(argv)
    urls = [u.strip() for raw in args.urls for u in raw.replace(",", " ").split() if u.strip()]
    if fetch is None:
        from core import webfetch

        def fetch(url):
            return webfetch.fetch_page(url, read_pdf=pdftext.available())
    for line in fetch_all(urls, args.out, fetch):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
