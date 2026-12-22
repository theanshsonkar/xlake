"""Board discovery from Common Crawl. No company names typed, ever.

Common Crawl publishes a URL index of everything it has crawled, queryable by
prefix or domain with no API key. Every ATS board that has ever been linked
publicly is in there, so the board universe can be enumerated instead of
curated. The company list becomes an output.

Caveats measured on 2026-07-31:
  - Lever is absent. Common Crawl honours robots.txt and Lever disallows it, so
    the index holds only their robots.txt. Lever boards must come from the
    resolver instead.
  - Ashby is crawled very thinly (~27 boards).
  - Keka, Zoho Recruit and Darwinbox are subdomain-per-company, so they need
    matchType=domain rather than a path prefix.

Workday added 2026-08-01, NOT YET LIVE-VERIFIED against Common Crawl in this
session — the sandbox this was written in has no outbound network route to
index.commoncrawl.org (connection timed out on collinfo.json), so the query
below is built from the SAME matchType=domain pattern already proven to work
for keka.com/zohorecruit.com/darwinbox.in, plus the token shape resolve.py
already extracts from a live Workday URL (WORKDAY_RE, resolve.py). It has not
been run end-to-end. Before relying on it: run
`python3 enumerate_boards.py workday` somewhere with real network access and
confirm token count > 0 before trusting the cache.

Workday is subdomain-per-tenant like Keka (matchType=domain on
myworkdayjobs.com), but the useful token is host+site, not just the tenant
subdomain — resolve.py's fetch adapter needs 'host|tenant|site', and site is a
PATH segment (e.g. accenture.wd103.myworkdayjobs.com/AccentureCareers), not
part of the domain. So Workday cannot reuse the plain domain-mode token
extraction the other three domain-mode platforms use; it needs the full URL,
which is why _index_page's raw url list is walked directly by
_workday_token_from_url() below instead of the generic path/domain switch.

Update 2026-12-13: subdomain-per-company platforms (Keka, Zoho Recruit,
Darwinbox, Recruitee) are crawled thinly, so domain-mode queries take the union
over the most recent CC_DOMAIN_CRAWLS crawls (default 4), and zohorecruit.in
(Zoho's India data centre) is queried as well as zohorecruit.com.

Results are cached to disk. Re-enumerating on every run would be rude and slow.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from typing import Dict, List, Set

from core import discovery, robots
from core.paths import DISCOVERY_CACHE_DIR

CACHE_DIR = DISCOVERY_CACHE_DIR
UA = robots.UA

# platform -> (query, mode). mode 'path' takes the first path segment as token,
# mode 'domain' takes the subdomain as token.
SOURCES: Dict[str, List[tuple]] = {
    "greenhouse": [("job-boards.greenhouse.io/*", "path", "job-boards.greenhouse.io"),
                   ("boards.greenhouse.io/*", "path", "boards.greenhouse.io")],
    "workable": [("apply.workable.com/*", "path", "apply.workable.com")],
    "smartrecruiters": [("jobs.smartrecruiters.com/*", "path", "jobs.smartrecruiters.com")],
    "ashby": [("jobs.ashbyhq.com/*", "path", "jobs.ashbyhq.com")],
    # Lever (many US tech companies): the board is the first path segment
    # (jobs.lever.co/<company>/<posting id>), read through api.lever.co.
    "lever": [("jobs.lever.co/*", "path", "jobs.lever.co")],
    "recruitee": [("recruitee.com", "domain", "recruitee.com")],
    "keka": [("keka.com", "domain", "keka.com")],
    # zohorecruit.in is Zoho's India data centre; its token keeps the full host
    # (see adapters.boards.zoho_host), so it is listed in KEEP_HOST below.
    "zohorecruit": [("zohorecruit.com", "domain", "zohorecruit.com"),
                    ("zohorecruit.in", "domain", "zohorecruit.in")],
    "darwinbox": [("darwinbox.in", "domain", "darwinbox.in")],
    # Workday is subdomain-per-tenant (matchType=domain) but the token also
    # needs a path segment (the "site"), so it is handled by its own code path
    # in enumerate_platform() rather than the generic path/domain extractor.
    "workday": [("myworkdayjobs.com", "domain", "myworkdayjobs.com"),
                ("myworkdaysite.com", "domain", "myworkdaysite.com")],
    # Oracle Recruiting Cloud: one pod host per employer; the token is in the
    # candidate-site path, so only those URLs are asked for (URL_FILTERS).
    "oracle": [("oraclecloud.com", "domain", "oraclecloud.com")],
    # Eightfold (large employers, many India centres): the board token is
    # "tenant|domain" and the domain is only in the career site's ?domain=
    # parameter, so only URLs carrying it yield a token (never a guessed domain).
    "eightfold": [("eightfold.ai", "domain", "eightfold.ai")],
    # Kula (Indian ATS, many India tech employers): one shared host, the board is
    # the first path segment (careers.kula.ai/cashfree).
    "kula": [("careers.kula.ai/*", "path", "careers.kula.ai")],
    "gem": [("jobs.gem.com/*", "path", "jobs.gem.com")],
    "breezy": [("breezy.hr", "domain", "breezy.hr")],
    # A Teamtailor token is the whole careers host (acme.na.teamtailor.com too).
    "teamtailor": [("teamtailor.com", "domain", "teamtailor.com")],
}

# CDX url filter (regex) per query, for domains too large to list whole.
URL_FILTERS = {"oraclecloud.com": ".*CandidateExperience.*"}

# Domain-mode hosts whose token is the full board host, not the subdomain.
KEEP_HOST = {"zohorecruit.in"}

# Platforms whose board token is case-sensitive in their API (api.lever.co/v0/postings/Flex
# answers, .../flex is 404): the token keeps the case the URL gives it.
CASE_SENSITIVE = {"lever"}

# Subdomain-per-company platforms are crawled thinly (one link to a careers
# subdomain is enough to know the board exists), so one crawl misses most of
# them. Domain-mode queries take the union over the most recent N crawls.
# Path-mode platforms already yield thousands from one crawl and stay at one.
DOMAIN_MODE_CRAWLS = int(os.environ.get("CC_DOMAIN_CRAWLS", "4"))

# https://{tenant}.{wdN}.myworkdayjobs.com/{locale?}/{site}
WORKDAY_URL_RE = re.compile(
    r"https?://([a-z0-9][a-z0-9-]*)\.(wd\d+)\.myworkdayjobs\.com/"
    r"(?:([a-z]{2}-[A-Z]{2})/)?([a-zA-Z0-9_-]+)",
    re.I,
)

NOT_TOKENS = {
    "www", "api", "jobs", "careers", "career", "app", "help", "docs", "embed",
    "static", "assets", "images", "cdn", "blog", "support", "mail", "en",
    "job_board", "boards", "search", "job", "v1", "v0", "share", "robots.txt",
}


def _cc_get(url: str, timeout: int = 120, attempts: int = 6) -> str:
    """GET the Common Crawl index with backoff (see core.discovery.cc_get)."""
    return discovery.cc_get(url, timeout, attempts)


def _latest_crawl() -> str:
    # Allow pinning so a long run is reproducible and needs no extra request.
    return discovery.latest_crawl(CACHE_DIR, get=lambda u, t=120: _cc_get(u, t))


def _recent_crawls(n: int) -> List[str]:
    return discovery.recent_crawls(CACHE_DIR, n, get=lambda u, t=120: _cc_get(u, t))


def domain_token(url: str, host: str) -> str:
    """Board token of a domain-mode URL: the subdomain, or the full board host
    for KEEP_HOST hosts. '' when the URL is not on that host."""
    m = re.match(r"https?://([a-z0-9][a-z0-9-]*)\." + re.escape(host) + r"(?:[:/?#]|$)", url, re.I)
    if not m:
        return ""
    sub = m.group(1).lower()
    if sub in NOT_TOKENS:
        return ""
    return "{}.{}".format(sub, host) if host in KEEP_HOST else sub


def _url_filter(query: str) -> str:
    pattern = URL_FILTERS.get(query)
    return "&filter=" + urllib.parse.quote("~url:" + pattern) if pattern else ""


def _index_pages(crawl: str, query: str, mode: str) -> int:
    q = "url={}&output=json&showNumPages=true".format(urllib.parse.quote(query))
    if mode == "domain":
        q += "&matchType=domain"
    q += _url_filter(query)
    url = "https://index.commoncrawl.org/{}-index?{}".format(crawl, q)
    try:
        return int(json.loads(_cc_get(url, 90)).get("pages") or 0)
    except Exception:
        return 0


def _index_page(crawl: str, query: str, mode: str, page: int) -> List[str]:
    q = "url={}&output=json&page={}".format(urllib.parse.quote(query), page)
    if mode == "domain":
        q += "&matchType=domain"
    q += _url_filter(query)
    url = "https://index.commoncrawl.org/{}-index?{}".format(crawl, q)
    out = []
    try:
        body = _cc_get(url, 180)
    except Exception:
        return out
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line).get("url", ""))
        except Exception:
            continue
    return out


def _workday_token_from_url(u: str) -> str:
    """Extract 'host|tenant|site' the way fetch._workday()/resolve.py expect.

    host is the full subdomain (tenant.wdN.myworkdayjobs.com), tenant is its
    first label, site is the path segment after the optional locale. Mirrors
    resolve.WORKDAY_RE's shape but keeps the wdN cluster instead of discarding
    it, since fetch._workday() needs the real host to hit /wday/cxs/.
    """
    from pipeline.resolve import WORKDAY_SITE_RE
    shared = WORKDAY_SITE_RE.match(u)
    if shared:
        return "{}|{}|{}".format(shared.group(1).lower(), shared.group(2), shared.group(3))
    m = WORKDAY_URL_RE.match(u)
    if not m:
        return ""
    tenant, wd, _locale, site = m.groups()
    host = "{}.{}.myworkdayjobs.com".format(tenant, wd)
    return "{}|{}|{}".format(host, tenant, site)


def _eightfold_token_from_url(u: str) -> str:
    """'tenant|domain' from https://{tenant}.eightfold.ai/...?domain={domain}, else ''."""
    parts = urllib.parse.urlsplit(u)
    host = (parts.hostname or "").lower()
    if not host.endswith(".eightfold.ai"):
        return ""
    tenant = host[: -len(".eightfold.ai")]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", tenant) or tenant in NOT_TOKENS:
        return ""
    domain = (urllib.parse.parse_qs(parts.query).get("domain") or [""])[0].strip().lower()
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", domain):
        return ""
    return "{}|{}".format(tenant, domain)


def _teamtailor_token_from_url(u: str) -> str:
    """The careers host of a *.teamtailor.com URL, else ''."""
    host = (urllib.parse.urlsplit(u).hostname or "").lower()
    if not host.endswith(".teamtailor.com"):
        return ""
    return "" if host.split(".")[0] in NOT_TOKENS - {"careers", "career", "jobs"} else host


def _collect(crawl: str, query: str, mode: str, host: str, platform: str,
             max_pages: int, tokens: Set[str]) -> None:
    """Add the board tokens of one query in one crawl to `tokens`."""
    pages = _index_pages(crawl, query, mode) or 1
    for p in range(min(pages, max_pages)):
        for u in _index_page(crawl, query, mode, p):
            if u.endswith("robots.txt"):
                continue
            if platform in _URL_TOKEN:
                tok = _URL_TOKEN[platform](u)
                if tok:
                    tokens.add(tok)
                continue
            tok = ""
            if mode == "path":
                if host in u:
                    tok = u.split(host, 1)[1].lstrip("/").split("/")[0].split("?")[0]
            else:
                tok = domain_token(u, host)
            tok = tok.strip()
            if platform not in CASE_SENSITIVE:
                tok = tok.lower()
            if not tok or tok.lower() in NOT_TOKENS:
                continue
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,60}", tok, re.I):
                continue
            # Pure numbers are almost always ids, not company slugs.
            if tok.isdigit() and len(tok) > 4:
                continue
            tokens.add(tok)


def _oracle_token_from_url(u: str) -> str:
    """'host|siteNumber' from a candidate-site URL, else ''."""
    from pipeline.resolve import ORACLE_RE
    m = ORACLE_RE.match(u)
    return "{}|{}".format(m.group(1).lower(), m.group(2)) if m else ""


# Platforms whose token needs the whole URL rather than one path or host label.
_URL_TOKEN = {
    "workday": _workday_token_from_url,
    "eightfold": _eightfold_token_from_url,
    "teamtailor": _teamtailor_token_from_url,
    "oracle": _oracle_token_from_url,
}


# A query is read page by page up to this many (job-boards.greenhouse.io had 22 pages).
MAX_PAGES = 60


def enumerate_platform(platform: str, max_pages: int = MAX_PAGES,
                       refresh: bool = False) -> List[str]:
    """Return distinct board tokens for one platform, cached to disk."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache = os.path.join(CACHE_DIR, "boards_{}.json".format(platform))
    if os.path.exists(cache) and not refresh:
        return json.load(open(cache))

    tokens: Set[str] = set()
    latest = _latest_crawl()
    for query, mode, host in SOURCES.get(platform, []):
        crawls = [latest]
        if mode == "domain" and DOMAIN_MODE_CRAWLS > 1:
            crawls = _recent_crawls(DOMAIN_MODE_CRAWLS) or [latest]
        for crawl in crawls:
            _collect(crawl, query, mode, host, platform, max_pages, tokens)

    result = sorted(tokens)
    # Never cache an empty result. Common Crawl throttles aggressive querying and
    # returns nothing; caching that would permanently poison the registry with
    # "this platform has no boards", which is the silent-failure mode this whole
    # project is built to avoid.
    if result:
        with open(cache, "w") as fh:
            json.dump(result, fh, indent=0)
    else:
        raise RuntimeError(
            "enumeration returned 0 boards for {} — refusing to cache. "
            "Common Crawl is likely throttling; retry later.".format(platform)
        )
    return result


if __name__ == "__main__":
    import sys

    plats = sys.argv[1:] or list(SOURCES)
    grand = 0
    for p in plats:
        toks = enumerate_platform(p)
        grand += len(toks)
        print("{:<18} {:>6} boards   e.g. {}".format(
            p, len(toks), ", ".join(toks[:5])))
    print("\ntotal boards discoverable: {}".format(grand))
