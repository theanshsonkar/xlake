"""One polite page read and one sitemap read per host, shared by the pipelines that look for a programme's own page.

``PoliteReader.read`` takes one request from the run budget (global and per-host delay), honours robots through the
injected fetch, and counts 403/429 answers per host: a host that refused twice is skipped for the rest of the run.
``sitemap`` returns the robots-allowed sitemap URLs of a host (index and gz handled by ``find_programmes``), once per run.
``read_cached`` reads a page at most once per run; ``homepage`` is the cached read of a host's front page.
``image`` reads one small binary resource (a logo candidate) through the injected ``fetch_image`` under the same
budget, delays and refusal counting.
Used by ``pipeline.reu_leads``, ``pipeline.deep_links`` and ``pipeline.org_names``; no per-site code.
"""

from __future__ import annotations

import urllib.parse
from typing import Callable, Dict, List, Optional, Tuple

from core import robots
from pipeline import find_programmes as fp

Fetch = Callable[[str], Tuple[Optional[int], str, str, Optional[str]]]
# (status, final_url, body, content_type, error), as core.webfetch.fetch_bytes
FetchImage = Callable[[str], Tuple[Optional[int], str, bytes, str, Optional[str]]]
REFUSAL_LIMIT = 2


class PoliteReader:
    def __init__(self, fetch: Fetch, budget: "fp.Budget", get: Callable[[str], bytes] = fp.http_get,
                 allowed: Optional[Callable[[str], bool]] = None, sitemap_files: int = fp.MAX_SITEMAP_FILES,
                 sitemap_keep: Optional[Callable[[str], bool]] = None, fetch_image: Optional[FetchImage] = None):
        self.fetch, self.budget, self.get, self.fetch_image = fetch, budget, get, fetch_image
        self.allowed = allowed or (lambda u: robots.allowed(u)[0])
        self.sitemaps: Dict[str, List[str]] = {}
        self.pages: Dict[str, Tuple[str, str, str]] = {}
        self.refused: Dict[str, int] = {}
        self.sitemap_files, self.sitemap_keep = sitemap_files, sitemap_keep

    # returns (kind, html, final_url): kind ok | robots | failed | skipped
    def read(self, url: str) -> Tuple[str, str, str]:
        host = fp.host_of(url)
        if self.refused.get(host, 0) >= REFUSAL_LIMIT:
            return "skipped", "", url
        if not self.budget.take(host):
            return "skipped", "", url
        status, final, html, err = self.fetch(url)
        if status is None and err and err.startswith("robots"):
            return "robots", "", final
        if status in (403, 429):
            self.refused[host] = self.refused.get(host, 0) + (2 if status == 429 else 1)
        if err or status is None or status >= 400 or not html:
            return "failed", "", final
        return "ok", html, final

    # returns (kind, status, content_type, body, error): kind ok | robots | failed | skipped (status None unless fetched)
    def image(self, url: str) -> Tuple[str, Optional[int], str, bytes, Optional[str]]:
        host = fp.host_of(url)
        if self.fetch_image is None or self.refused.get(host, 0) >= REFUSAL_LIMIT or not self.budget.take(host):
            return "skipped", None, "", b"", None
        status, _final, body, ctype, err = self.fetch_image(url)
        if status is None and err and err.startswith("robots"):
            return "robots", None, "", b"", err
        if status in (403, 429):
            self.refused[host] = self.refused.get(host, 0) + (2 if status == 429 else 1)
        return ("ok" if status is not None and status < 400 and not err else "failed"), status, ctype, body, err

    def read_cached(self, url: str) -> Tuple[str, str, str]:
        """``read``, at most once per URL per run (a ``skipped`` read is not kept: it may be read later)."""
        key = fp.url_key(url)
        if key not in self.pages:
            result = self.read(url)
            if result[0] == "skipped":
                return result
            self.pages[key] = result
        return self.pages[key]

    def homepage(self, url: str) -> Tuple[str, str, str]:
        """(kind, html, final_url) of the front page of ``url``'s host (a bare host is read over https), once per run."""
        parts = urllib.parse.urlsplit(url if "//" in url else "https://" + url)
        return self.read_cached("%s://%s/" % (parts.scheme or "https", parts.netloc))

    def sitemap(self, host: str) -> List[str]:
        if host not in self.sitemaps:
            urls, _blocked = fp.sitemap_urls(host, self.budget, self.get, self.allowed, self.sitemap_files,
                                             self.sitemap_keep)
            self.sitemaps[host] = urls
        return self.sitemaps[host]
