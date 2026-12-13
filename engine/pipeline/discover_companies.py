"""Company-list discovery: public company lists -> official careers boards -> candidates.

    python3 -m pipeline.discover_companies --region india --out out/company-boards.jsonl
    python3 -m pipeline.discover_companies --region india --limit 30   # small live sample
    python3 -m pipeline.discover_companies --region large_employers --out out/employer-boards.jsonl
    python3 -m pipeline.discover_companies --region yc --resolve-limit 120   # every YC company worldwide

Steps (no company names typed; sources are data in data/operations/company_sources.json):
  1. Enumerate companies from public, robots-allowed lists (YC directory location
     pages, Wikipedia tables and categories) -> {name, domain}. Parsers: core.company_sources.
  2. For each company domain, find its board on its OWN careers page with the
     resolver (pipeline.resolve.resolve). Never a guessed token.
  3. Write {platform, token, company, company_domain, source} rows for readable
     platforms. pipeline.admit_boards --extra-candidates then verifies each board
     live and applies the same admission rules (early-career role required,
     agency/outlier screens). Nothing here writes the registry.

Every fetch goes through adapters.boards._request (robots.txt, per-host delay,
429 back-off). Results are cached in the discovery cache (monthly in CI):
companies_<region>.json and resolved_<region>.json. A source that yields 0
companies is a failed read: it is reported and an all-empty run is never cached.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional, Tuple

from core import company_sources as cs
from core.paths import DISCOVERY_CACHE_DIR, OPERATIONS_DIR, REGISTRY_PATH

CONFIG_PATH = os.path.join(OPERATIONS_DIR, "company_sources.json")
YC_URLS = {
    "location": "https://www.ycombinator.com/companies/location/{slug}",
    "industry": "https://www.ycombinator.com/companies/industry/{slug}",
    # The whole directory, through YC's own fallback for an unknown location slug.
    "all": "https://www.ycombinator.com/companies/location/all",
}
YC_LOCATION_URL = YC_URLS["location"]
WIKI_URL = cs.WIKI_BASE + "/wiki/{title}"
MAX_YC_PAGES = 100  # YC serves at most 100 pages of a listing

Fetch = Callable[[str], Tuple[Optional[str], Optional[str]]]


def fetch_html(url: str) -> Tuple[Optional[str], Optional[str]]:
    """(html, error). robots.txt, per-host delay and 429 back-off via boards._request."""
    from adapters.boards import _request
    status, body, error = _request(url, want_json=False)
    if error or not isinstance(body, str):
        return None, error or "http_{}".format(status)
    return body, None


# --------------------------------------------------------------------------- #
# 1. Companies
# --------------------------------------------------------------------------- #
def collect_yc(slugs: List[str], fetch: Fetch, kind: str = "location",
               statuses: Optional[List[str]] = None) -> Tuple[List[dict], List[str]]:
    """Companies of YC listings. kind "all" ignores slugs and reads the whole directory.
    `statuses` (e.g. Active, Public) keeps only companies with that YC status."""
    out: List[dict] = []
    errors: List[str] = []
    keep = {x.lower() for x in statuses or ()}
    for slug in (["all"] if kind == "all" else slugs):
        base = YC_URLS[kind].format(slug=slug)
        page, total = 1, 1
        while page <= min(total, MAX_YC_PAGES):
            url = base + ("?page={}".format(page) if page > 1 else "")
            body, err = fetch(url)
            if err:
                errors.append("{}: {}".format(url, err))
                break
            perr, companies, total, current = cs.yc_listing_page(body, kind)
            if perr:
                errors.append("{}: {}".format(url, perr))
                break
            if current != page:  # YC clamped a page past its last one: stop, no repeats
                break
            for c in companies:
                if keep and c["status"].lower() not in keep:
                    continue
                row = {"name": c["name"], "website": c["website"], "source": "yc",
                       "ref": c["ref"], "evidence": url}
                board = direct_board(c["website"])
                if board:
                    row["direct_board"] = board
                out.append(row)
            page += 1
    return out, errors


# Platforms whose board URL alone names the board (no tenant/domain to guess).
DIRECT_BOARD_PLATFORMS = ("greenhouse", "lever", "ashby", "workable", "recruitee", "workday")


def direct_board(website: str) -> Optional[dict]:
    """{platform, token} when a listed website is itself a board URL on a platform we
    read (the company's own page on Ashby, Greenhouse, Lever, Workable...). The company
    gave it as its website, so no careers page needs reading."""
    from pipeline import resolve
    if not website or resolve.normalize_company_domain(website) is not None:
        return None  # the company's own domain: the resolver reads its careers page
    platform, token, _ev = resolve._scan(website, website)
    if platform in DIRECT_BOARD_PLATFORMS and token:
        return {"platform": platform, "token": token}
    return None


def _category_articles(roots: List[str], depth: int, max_pages: int,
                       fetch: Fetch, errors: List[str]) -> List[str]:
    seen_cats, articles = set(), []
    queue = [(r, 0) for r in roots]
    pages = 0
    while queue and pages < max_pages:
        cat, d = queue.pop(0)
        if cat in seen_cats:
            continue
        seen_cats.add(cat)
        url: Optional[str] = WIKI_URL.format(title=cat)
        while url and pages < max_pages:
            body, err = fetch(url)
            pages += 1
            if err:
                errors.append("{}: {}".format(url, err))
                break
            parsed = cs.wiki_category(body)
            for a in parsed["articles"]:
                if a not in articles:
                    articles.append(a)
            if d < depth:
                queue.extend((s, d + 1) for s in parsed["subcategories"])
            url = parsed["next"]
    return articles


def collect_wikipedia(cfg: dict, fetch: Fetch, limit: Optional[int] = None
                      ) -> Tuple[List[dict], List[str]]:
    errors: List[str] = []
    titles: List[str] = []
    for t in cfg.get("wikipedia_tables") or []:
        url = WIKI_URL.format(title=t["page"])
        body, err = fetch(url)
        if err:
            errors.append("{}: {}".format(url, err))
            continue
        titles += [x for x in cs.wiki_table_articles(
            body, t.get("country", ""), t.get("name_header", "")) if x not in titles]
    for a in _category_articles(cfg.get("wikipedia_categories") or [],
                                int(cfg.get("category_depth", 1)),
                                int(cfg.get("max_category_pages", 60)), fetch, errors):
        if a not in titles:
            titles.append(a)
    if limit is not None:
        titles = titles[:limit]
    out = []
    for title in titles:
        url = WIKI_URL.format(title=title)
        body, err = fetch(url)
        if err:
            errors.append("{}: {}".format(url, err))
            continue
        site = cs.wiki_infobox_website(body)
        if site:
            out.append({"name": cs.wiki_display_name(body, title), "website": site,
                        "source": "wikipedia", "ref": "wikipedia:" + title, "evidence": url})
    return out, errors


def dedupe_companies(rows: List[dict]) -> List[dict]:
    """One row per company host; the first source wins (YC before Wikipedia).
    A listed website that is itself a board is keyed by that board instead."""
    from pipeline import resolve
    by_host: Dict[str, dict] = {}
    for r in rows:
        board = r.get("direct_board")
        if board:
            host = "board:{platform}:{token}".format(**board).lower()
        else:
            host = cs.company_host(r.get("website", ""))
            if host and resolve.normalize_company_domain(host) is None:
                host = None  # a board host that is not a board we read: not a company site
        if not host or host in by_host:
            continue
        by_host[host] = dict(r, domain=host)
    return list(by_host.values())


def collect_yc_region(cfg: dict, fetch: Fetch) -> Tuple[List[dict], List[str]]:
    """Every YC list the region names: industries first (tech lists), then locations,
    then the whole directory (`yc_all`), so the first-wins dedupe keeps tech-first order."""
    statuses = cfg.get("yc_statuses")
    out: List[dict] = []
    errors: List[str] = []
    for kind, slugs in (("industry", cfg.get("yc_industries") or []),
                        ("location", cfg.get("yc_locations") or []),
                        ("all", ["all"] if cfg.get("yc_all") else [])):
        if slugs:
            rows, errs = collect_yc(slugs, fetch, kind, statuses)
            out += rows
            errors += errs
    return out, errors


def _wants_yc(cfg: dict) -> bool:
    return bool(cfg.get("yc_locations") or cfg.get("yc_industries") or cfg.get("yc_all"))


def collect(cfg: dict, fetch: Fetch = fetch_html, wiki_limit: Optional[int] = None
            ) -> Dict[str, object]:
    yc, yc_err = collect_yc_region(cfg, fetch)
    wiki, wiki_err = collect_wikipedia(cfg, fetch, wiki_limit)
    counts = {"yc": len(yc), "wikipedia": len(wiki)}
    failed = [s for s, n in counts.items()
              if n == 0 and (s != "yc" or _wants_yc(cfg))
              and (s != "wikipedia" or cfg.get("wikipedia_tables") or cfg.get("wikipedia_categories"))]
    return {"companies": dedupe_companies(yc + wiki), "counts": counts,
            "failed_sources": failed, "errors": yc_err + wiki_err}


# --------------------------------------------------------------------------- #
# 2. Boards from each company's own careers page
# --------------------------------------------------------------------------- #
def resolution_record(res) -> dict:
    return {"platform": res.platform, "token": res.token, "readable": bool(res.readable),
            "careers_url": res.careers_url, "evidence": res.evidence, "error": res.error,
            "at": time.strftime("%Y-%m-%d", time.gmtime())}


def direct_resolution(c: dict) -> dict:
    b = c["direct_board"]
    return {"platform": b["platform"], "token": b["token"], "readable": True,
            "careers_url": c["website"],
            "evidence": "listed website is the company's own board: " + c["website"][:140],
            "error": None, "at": time.strftime("%Y-%m-%d", time.gmtime())}


_SKIPPED = object()


def resolve_all(companies: List[dict], cached: Dict[str, dict], resolve_fn: Callable,
                workers: int = 8, max_seconds: Optional[float] = None,
                clock: Callable[[], float] = time.monotonic) -> Dict[str, dict]:
    """domain -> resolution record; cached domains are not fetched again. Past
    `max_seconds` no new company is started: those stay unresolved (not cached), so
    the next run reads them."""
    out = dict(cached)
    for c in companies:  # the listed website is itself a board: nothing to fetch
        if c.get("direct_board") and c["domain"] not in out:
            out[c["domain"]] = direct_resolution(c)
    todo = [c for c in companies if c["domain"] not in out]
    if not todo:
        return out
    started = clock()

    def one(c):
        if max_seconds is not None and clock() - started >= max_seconds:
            return _SKIPPED
        return resolve_fn(c["name"], c["domain"])

    skipped = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for c, res in zip(todo, pool.map(one, todo)):
            if res is _SKIPPED:
                skipped += 1
                continue
            out[c["domain"]] = resolution_record(res)
    if skipped:
        print("careers pages not reached (time budget, next run): {}".format(skipped))
    return out
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for c, res in zip(todo, pool.map(lambda c: resolve_fn(c["name"], c["domain"]), todo)):
            out[c["domain"]] = resolution_record(res)
    return out


def candidate_rows(companies: List[dict], resolved: Dict[str, dict],
                   registry: List[dict]) -> List[dict]:
    """Readable boards found on companies' own careers pages, not yet in the registry."""
    have = {(e.get("platform"), e.get("token")) for e in registry}
    rows, seen = [], set()
    for c in companies:
        r = resolved.get(c["domain"]) or {}
        key = (r.get("platform"), r.get("token"))
        if not (r.get("readable") and key[0] and key[1]) or key in have or key in seen:
            continue
        seen.add(key)
        row = {"platform": key[0], "token": key[1], "source": "company-list:" + c["source"],
               "careers_url": r.get("careers_url", "")}
        # The listed name and domain describe the board only when the board was
        # found on that company's own site. A careers path that redirected
        # elsewhere (an acquirer, a parent group) keeps the board, not the name.
        if c.get("direct_board"):
            row.update(company=c["name"])  # the listed website is the board itself
        elif _on_site(row["careers_url"], c["domain"]):
            row.update(company=c["name"], company_domain=c["domain"])
        rows.append(row)
    return rows


def _on_site(url: str, domain: str) -> bool:
    host = cs.company_host(url or "") or ""
    return bool(host) and (host == domain or host.endswith("." + domain))


def tally(companies: List[dict], resolved: Dict[str, dict]) -> collections.Counter:
    t: collections.Counter = collections.Counter()
    for c in companies:
        r = resolved.get(c["domain"]) or {}
        t[r.get("platform") or r.get("error") or "unresolved"] += 1
    return t


def _load(path: str, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return default


def _dump(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.write("\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--region", default="india")
    ap.add_argument("--out", help="write candidate rows (jsonl) for admit_boards --extra-candidates")
    ap.add_argument("--refresh", action="store_true", help="re-read the company lists")
    ap.add_argument("--re-resolve", action="store_true", help="re-read every careers page")
    ap.add_argument("--limit", type=int, default=None,
                    help="sample: at most N companies resolved (and N Wikipedia articles read)")
    ap.add_argument("--resolve-limit", type=int, default=None,
                    help="resolve at most N companies not yet in the resolution cache (the lists are "
                         "still read and cached in full; later runs continue where this one stopped)")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-seconds", type=float, default=None,
                    help="wall-clock budget for reading careers pages; the rest wait for the next run")
    args = ap.parse_args(argv)

    cfg = (_load(CONFIG_PATH, {}) or {}).get(args.region)
    if not cfg:
        print("no company sources for region {!r} in {}".format(args.region, CONFIG_PATH))
        return 2
    companies_path = os.path.join(DISCOVERY_CACHE_DIR, "companies_{}.json".format(args.region))
    resolved_path = os.path.join(DISCOVERY_CACHE_DIR, "resolved_{}.json".format(args.region))

    companies = None if args.refresh else _load(companies_path, None)
    if companies is None:
        got = collect(cfg, wiki_limit=args.limit)
        companies = got["companies"]
        print("company lists: {} companies {} failed_sources={} errors={}".format(
            len(companies), got["counts"], got["failed_sources"], len(got["errors"])))
        for e in got["errors"][:20]:
            print("  read error: " + e)
        for s in got["failed_sources"]:
            print("::warning::company source {} returned 0 companies (treated as failed)".format(s))
        if not companies:
            print("::error::all company sources returned 0 companies; nothing cached")
            return 1
        if args.limit is None:
            _dump(companies_path, companies)
    else:
        print("company lists (cached): {} companies".format(len(companies)))

    sample = companies[:args.limit] if args.limit else companies
    from pipeline import resolve
    cached = {} if args.re_resolve else _load(resolved_path, {})
    if args.resolve_limit is not None:
        # Direct boards need no fetch, so they never use the budget.
        fresh = [c for c in sample if c["domain"] not in cached and not c.get("direct_board")
                 ][:max(0, args.resolve_limit)]
        sample = [c for c in sample if c["domain"] in cached or c.get("direct_board")] + fresh
    resolved = resolve_all(sample, cached, resolve.resolve, args.workers, args.max_seconds)
    _dump(resolved_path, resolved)

    registry = _load(REGISTRY_PATH, [])
    rows = candidate_rows(sample, resolved, registry)
    t = tally(sample, resolved)
    print("careers-page resolution over {} companies: {}".format(len(sample), dict(t.most_common())))
    print("readable boards not yet in registry: {} {}".format(
        len(rows), dict(collections.Counter(r["platform"] for r in rows))))
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        print("wrote {} candidates to {}".format(len(rows), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
