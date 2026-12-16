"""Probe candidate programme pages from a network that can reach them (a GitHub Actions runner).

Usage (from ``engine/``):
  python3 -m pipeline.probe_pages CANDIDATES.json [--report probe_report.json] [--summary probe_summary.txt]

Input: a JSON list of at most 400 ``{"url", "name", "category"}``. For each candidate the page is read with
``core.webfetch.fetch_page`` (robots.txt, per-host throttle of at least 2 s, XlakeBot user agent) and the
report records: status, final_url, error, the page's title and first h1 (``core.page_subject.headings``),
the title/h1 tokens that name the programme (``core.official_link.names_title``) and the durable seed
filter verdict (``core.seed_filters._merge_seed_filter_reason``).

Read-only: it writes only the two report files. It never writes seeds, S3 or D1, and a failed read
decides nothing; the report is for a person (or an agent) to turn into seeds.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from collections import Counter, defaultdict
from typing import Callable, Dict, List, Optional

from core import official_link, robots, seed_filters, webfetch
from core.page_subject import headings

MAX_CANDIDATES = 400
MIN_HOST_DELAY = 2.0  # seconds between requests to one host


def load_candidates(path: str) -> List[Dict]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError("candidates file must be a JSON list")
    if len(data) > MAX_CANDIDATES:
        raise ValueError("too many candidates: {} (max {})".format(len(data), MAX_CANDIDATES))
    out = []
    for i, row in enumerate(data):
        if not isinstance(row, dict) or not str(row.get("url") or "").strip():
            raise ValueError("candidate {} has no url".format(i))
        out.append({"url": str(row["url"]).strip(), "name": str(row.get("name") or ""),
                    "category": str(row.get("category") or "")})
    return out


def host_of(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def outcome_of(status: Optional[int], error: Optional[str]) -> str:
    """One word for the summary: ok, http_<code>, robots, tls, pdf, or error."""
    if error and error.startswith("robots"):
        return "robots"
    if error and error.startswith("tls"):
        return "tls"
    if status is not None and status < 400 and not error:
        return "ok"
    if status is not None:
        return "http_{}".format(status)
    return "error"


def probe_one(candidate: Dict, fetch: Callable = webfetch.fetch_page) -> Dict:
    url, name, category = candidate["url"], candidate["name"], candidate["category"]
    status, final_url, html, error = fetch(url)
    title, h1 = headings(html) if html else ("", "")
    matched = official_link.names_title(" ".join((title, h1)), name) if name and (title or h1) else []
    return {
        "url": url, "name": name, "category": category, "host": host_of(url),
        "status": status, "final_url": final_url, "error": error,
        "outcome": outcome_of(status, error),
        "title": title, "h1": h1,
        "names_programme": bool(matched), "matched_tokens": matched,
        "seed_filter": seed_filters._merge_seed_filter_reason(category, name, final_url or url),
    }


def probe(candidates: List[Dict], fetch: Callable = webfetch.fetch_page) -> List[Dict]:
    return [probe_one(c, fetch) for c in candidates]


def summarize(results: List[Dict]) -> str:
    by_host: Dict[str, Counter] = defaultdict(Counter)
    for r in results:
        by_host[r["host"]][r["outcome"]] += 1
    total = Counter(r["outcome"] for r in results)
    named = sum(1 for r in results if r["outcome"] == "ok" and r["names_programme"])
    lines = ["probe_pages: {} candidates, {} hosts".format(len(results), len(by_host)),
             "outcomes: " + ", ".join("{}={}".format(k, v) for k, v in sorted(total.items())),
             "ok and title/h1 names the programme: {}".format(named), "", "by host:"]
    for host in sorted(by_host, key=lambda h: (-sum(by_host[h].values()), h)):
        counts = ", ".join("{}={}".format(k, v) for k, v in sorted(by_host[host].items()))
        lines.append("  {}: {}".format(host, counts))
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("candidates")
    ap.add_argument("--report", default="probe_report.json")
    ap.add_argument("--summary", default="probe_summary.txt")
    args = ap.parse_args(argv)
    robots.DEFAULT_DELAY = max(robots.DEFAULT_DELAY, MIN_HOST_DELAY)
    candidates = load_candidates(args.candidates)
    results = probe(candidates)
    with open(args.report, "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=1)
    text = summarize(results)
    with open(args.summary, "w", encoding="utf-8") as fh:
        fh.write(text)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
