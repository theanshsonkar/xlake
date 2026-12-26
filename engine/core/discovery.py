"""Generic discovery helpers shared by pipelines and the crawler: sitemaps, robots, Common Crawl."""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, List, Optional, Tuple

from core import robots

UA = robots.UA
CC_INDEX = "https://index.commoncrawl.org"


def decode_body(data: bytes, max_bytes: int = 30_000_000) -> str:
    if data[:2] == b"\x1f\x8b":
        data = gzip.GzipFile(fileobj=io.BytesIO(data)).read(max_bytes)
    return data.decode("utf-8", "replace")


def parse_sitemap(text: str) -> Tuple[bool, List[str]]:
    """(is_index, <loc> urls)."""
    locs = [m.strip() for m in re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", text, flags=re.I)]
    return "<sitemapindex" in text[:2000].lower(), locs


def sitemap_entries(text: str) -> List[Tuple[str, Optional[str]]]:
    """(loc, lastmod YYYY-MM-DD or None) per <url>/<sitemap> block."""
    out: List[Tuple[str, Optional[str]]] = []
    for block in re.findall(r"<(url|sitemap)\b[^>]*>(.*?)</\1\s*>", text, flags=re.I | re.S):
        loc = re.search(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", block[1], flags=re.I)
        if not loc:
            continue
        mod = re.search(r"<lastmod>\s*(\d{4}-\d{2}-\d{2})", block[1], flags=re.I)
        out.append((loc.group(1).strip(), mod.group(1) if mod else None))
    return out


def robots_sitemaps(robots_text: str) -> List[str]:
    return [l.split(":", 1)[1].strip() for l in robots_text.splitlines()
            if l.lower().startswith("sitemap:") and l.split(":", 1)[1].strip()]


class CCStop(Exception):
    """No more Common Crawl requests in this run. `reason` is "budget" or "throttled"."""

    def __init__(self, reason: str):
        super().__init__("common crawl: {}".format(
            "time budget used up" if reason == "budget" else "index is throttling"))
        self.reason = reason


class CCNoCaptures(RuntimeError):
    """The index answered 404: it holds nothing for this query. An answer, not a failure."""


class CCBudget:
    """What one run may spend on the index: wall-clock seconds, and how many failed attempts
    in a row it takes before the index counts as throttling. Once stopped, it stays stopped."""

    def __init__(self, max_seconds: Optional[float] = None, max_failures: int = 4,
                 clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.deadline = None if max_seconds is None else clock() + max_seconds
        self.max_failures = max_failures
        self.failures = 0

    def remaining(self) -> float:
        return float("inf") if self.deadline is None else self.deadline - self.clock()

    def check(self, needed: float = 0) -> None:
        """Raise CCStop unless more than `needed` seconds are left and the index is answering."""
        if self.failures >= self.max_failures:
            raise CCStop("throttled")
        if self.remaining() <= needed:
            raise CCStop("budget")

    def failed(self) -> None:
        self.failures += 1

    def answered(self) -> None:
        self.failures = 0


def cc_get(url: str, timeout: int = 120, attempts: int = 6, sleep: Callable = time.sleep,
           opener: Optional[Callable] = None, budget: Optional[CCBudget] = None) -> str:
    """GET the Common Crawl index with backoff (a free public service: be gentle).
    With a `budget`, no attempt or wait goes past it and the socket timeout is capped
    by the time left; CCStop is raised when the run must stop asking."""
    opener = opener or urllib.request.urlopen
    budget = budget or CCBudget(max_failures=attempts + 1)
    last = ""
    for i in range(attempts):
        budget.check()
        if i:
            wait = min(30, 3 * (2 ** (i - 1)))
            budget.check(wait)
            sleep(wait)
            budget.check()
        try:
            with opener(urllib.request.Request(url, headers={"User-Agent": UA}),
                        timeout=min(timeout, budget.remaining())) as r:
                body = r.read().decode("utf-8", "replace")
            budget.answered()
            return body
        except urllib.error.HTTPError as e:
            if e.code == 404:
                budget.answered()
                raise CCNoCaptures("common_crawl_no_captures") from e
            last = "HTTPError: {}".format(e.code)
            budget.failed()
        except Exception as e:  # noqa: BLE001
            last = "{}: {}".format(type(e).__name__, str(e)[:120])
            budget.failed()
    budget.check()
    raise RuntimeError("common_crawl_unreachable ({})".format(last))


def refresh_crawl_ids(cache_dir: str, n: int, get: Optional[Callable] = None) -> None:
    """Re-read the crawl list and rewrite both caches read by latest_crawl/recent_crawls.
    Raises without touching them when the list cannot be read."""
    get = get or cc_get
    ids = [c["id"] for c in json.loads(get(CC_INDEX + "/collinfo.json", 60)) if c.get("id")][:n]
    if not ids:
        raise RuntimeError("common_crawl_no_crawl_ids")
    os.makedirs(cache_dir, exist_ok=True)
    with open(os.path.join(cache_dir, "crawl_id.txt"), "w") as fh:
        fh.write(ids[0])
    with open(os.path.join(cache_dir, "crawl_ids.json"), "w") as fh:
        json.dump(ids, fh)


def latest_crawl(cache_dir: str, get: Optional[Callable] = None) -> str:
    pinned = os.environ.get("CC_CRAWL_ID")
    if pinned:
        return pinned
    cache = os.path.join(cache_dir, "crawl_id.txt")
    if os.path.exists(cache):
        with open(cache) as fh:
            return fh.read().strip()
    get = get or cc_get
    cid = json.loads(get(CC_INDEX + "/collinfo.json", 60))[0]["id"]
    os.makedirs(cache_dir, exist_ok=True)
    with open(cache, "w") as fh:
        fh.write(cid)
    return cid


def recent_crawls(cache_dir: str, n: int, get: Optional[Callable] = None) -> List[str]:
    """The n most recent crawl ids (newest first), cached next to crawl_id.txt.
    CC_CRAWL_IDS (comma-separated) pins them, like CC_CRAWL_ID pins one."""
    pinned = os.environ.get("CC_CRAWL_IDS")
    if pinned:
        return [c.strip() for c in pinned.split(",") if c.strip()][:n]
    cache = os.path.join(cache_dir, "crawl_ids.json")
    if os.path.exists(cache):
        with open(cache) as fh:
            ids = json.load(fh)
        if len(ids) >= n:
            return ids[:n]
    get = get or cc_get
    ids = [c["id"] for c in json.loads(get(CC_INDEX + "/collinfo.json", 60)) if c.get("id")][:n]
    os.makedirs(cache_dir, exist_ok=True)
    with open(cache, "w") as fh:
        json.dump(ids, fh)
    return ids


def cc_host_urls(host: str, crawl: str, get: Callable[[str], str], limit: int = 5000,
                 url_filter: Optional[str] = None) -> List[str]:
    """One CDX page of status-200 URLs under host/*. Raises on network error."""
    q = "url={}&output=json&fl=url,status&filter=status:200&collapse=urlkey&limit={}&page=0".format(
        urllib.parse.quote(host + "/*"), limit)
    if url_filter:
        q += "&filter=" + urllib.parse.quote("~url:" + url_filter)
    body = get("{}/{}-index?{}".format(CC_INDEX, crawl, q))
    out = []
    for line in body.splitlines():
        try:
            out.append(json.loads(line)["url"])
        except Exception:  # noqa: BLE001
            continue
    return out
