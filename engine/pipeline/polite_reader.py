"""One polite page read and one sitemap read per host, shared by the pipelines that look for a programme's own page.

``PoliteReader.read`` takes one request from the run budget (global and per-host delay), honours robots through the
injected fetch, and counts 403/429 answers per host: a host that refused twice is skipped for the rest of the run.
``sitemap`` returns the robots-allowed sitemap URLs of a host (index and gz handled by ``find_programmes``), once per run.
Used by ``pipeline.reu_leads`` and ``pipeline.deep_links``; no per-site code.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from core import robots
from pipeline import find_programmes as fp

Fetch = Callable[[str], Tuple[Optional[int], str, str, Optional[str]]]
REFUSAL_LIMIT = 2


class PoliteReader:
    def __init__(self, fetch: Fetch, budget: "fp.Budget", get: Callable[[str], bytes] = fp.http_get,
                 allowed: Optional[Callable[[str], bool]] = None, sitemap_files: int = fp.MAX_SITEMAP_FILES,
                 sitemap_keep: Optional[Callable[[str], bool]] = None):
        self.fetch, self.budget, self.get = fetch, budget, get
        self.allowed = allowed or (lambda u: robots.allowed(u)[0])
        self.sitemaps: Dict[str, List[str]] = {}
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

    def sitemap(self, host: str) -> List[str]:
        if host not in self.sitemaps:
            urls, _blocked = fp.sitemap_urls(host, self.budget, self.get, self.allowed, self.sitemap_files,
                                             self.sitemap_keep)
            self.sitemaps[host] = urls
        return self.sitemaps[host]
