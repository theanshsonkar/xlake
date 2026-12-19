"""Universities and research institutes (ROR) -> programme pages open to external applicants -> generated seeds.

Usage (from ``engine/``):
  python3 -m pipeline.university_programmes [--countries US,IN,GB,...] [--max-hosts 40] [--per-host 6]
      [--pages-per-host 12] [--max-requests 1200] [--refresh-pages 120 | 0] [--commoncrawl]
      [--dry-run] [--samples N] [--hosts host1,host2]

1. Institutions: ROR (Research Organization Registry, CC0, public API, no key) lists universities (type education)
   and named research institutes (type facility with a Wikidata entry) per country with their own website host
   (``core.ror``). The list is a local cache (``data/raw/ror_institutions.json``, not committed); a country is
   re-read every 30 days, at most ``--refresh-pages`` API pages per run, and only a complete read replaces it.
2. Hosts: ``core.ror.pick_hosts`` (never-scanned first by score, then due rescans, round-robin over countries).
   Per host, with robots respected and the finder's polite budget (>= 2 s per host): the front page, up to four
   funding/admissions/research hub pages (two link levels), the host's sitemap and up to two hub subdomains'
   sitemaps, and optionally one Common Crawl domain query.
3. Gates (``core.university_programmes``): URL negatives, then a page read: programme name, main-content external
   audience cue, no internal cue. Only passing pages become seeds in ``generated_seeds/uni_<category>.json``
   (append-only, ``seed_origin: ror_university``, ``discovered_from: ror:<id>``). The category collectors read each
   page and decide status and deadline from its own words; nothing here invents a date.
4. State: ``data/operations/university_scan.json`` (one record per host, ``core.ror.scan_record``). A blocked or
   failed scan writes no seed and is retried sooner; it never retires anything.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

ENGINE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)

from core import audience as programme_audience  # noqa: E402
from core import robots  # noqa: E402
from core import ror  # noqa: E402
from core import university_programmes as up  # noqa: E402
from core.seed_filters import _merge_seed_filter_reason  # noqa: E402
from pipeline import find_programmes as fp  # noqa: E402
from pipeline.polite_reader import PoliteReader  # noqa: E402

REGISTRY_PATH = os.path.join(ENGINE_ROOT, "data", "raw", "ror_institutions.json")
STATE_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "university_scan.json")
SEEDS_DIR = fp.SEEDS_DIR
SEED_PREFIX = "uni_"
SEED_ORIGIN = "ror_university"
COUNTRIES = "US,IN,GB,CA,AU,DE,NL,SG,JP,KR,FR,CH,IE,NZ,HK"
CATEGORIES = ("scholarships", "fellowships", "research")
REGION_HINT = {"IN": "India", "US": "US"}
API_DELAY = 1.0
HUB_READS = 4
SUB_SITEMAPS = 2  # sitemaps of hub subdomains (financialaid.x.edu, gradschool.x.edu ...)
CC_LIMIT = 400
CC_FILTER = r".*(scholarship|bursar|studentship|fellowship|summer-?research|research-?intern|surf|visiting-?student).*"
GetJson = Callable[[str], Tuple[Optional[int], Any]]


# --------------------------------------------------------------------------- ROR registry
def http_get_json(url: str) -> Tuple[Optional[int], Any]:
    req = urllib.request.Request(url, headers={"User-Agent": robots.UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.status, json.loads(r.read(8_000_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:  # noqa: BLE001
        return None, None


def read_country(cc: str, types: List[str], get: GetJson, sleep: Callable[[float], None],
                 pages_left: int) -> Tuple[Optional[List[Dict[str, Any]]], int]:
    """(institutions of one country, or None when the read was incomplete; API pages used)."""
    orgs: List[Dict[str, Any]] = []
    used = 0
    for kind in types:
        page, read, reported = 1, 0, None
        while True:
            if used >= pages_left:
                return None, used
            status, payload = get(ror.page_url(cc, page, kind))
            used += 1
            sleep(API_DELAY)
            if status != 200:
                return None, used
            got, n, total = ror.parse_page(payload, [kind])
            reported = total if reported is None else reported
            orgs.extend(got)
            read += n
            if n < ror.PAGE_SIZE or page >= ror.MAX_PAGE or read >= reported:
                break
            page += 1
        if reported and not ror.is_complete(read, reported):
            return None, used
    return orgs, used


def refresh_registry(registry: Dict[str, Any], countries: List[str], types: List[str], today: date,
                     max_pages: int, get: GetJson = http_get_json, sleep: Callable[[float], None] = time.sleep,
                     out=print) -> Dict[str, Any]:
    pages = 0
    for cc in ror.countries_due(registry, countries, today):
        if pages >= max_pages:
            break
        orgs, used = read_country(cc, types, get, sleep, max_pages - pages)
        pages += used
        if orgs is None or not orgs:  # partial, failed or empty read: keep what is stored
            out("ror {}: incomplete read ({} pages), kept stored list".format(cc, used))
            continue
        registry = ror.merge_country(registry, cc, orgs, today)
        out("ror {}: {} institutions ({} pages)".format(cc, sum(1 for o in registry["orgs"] if o["cc"] == cc), used))
    return registry


# --------------------------------------------------------------------------- seeds
def _read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as h:
            return json.load(h)
    except (OSError, ValueError):
        return default


def known_url_keys(seeds_dir: str) -> Set[str]:
    """Every official URL already seeded by any generator or static registry."""
    keys: Set[str] = set()
    names = [n for n in os.listdir(seeds_dir) if n.endswith(".json")] if os.path.isdir(seeds_dir) else []
    paths = [os.path.join(seeds_dir, n) for n in names]
    cats_dir = os.path.join(ENGINE_ROOT, "categories")
    for root, _dirs, files in os.walk(cats_dir):
        paths.extend(os.path.join(root, f) for f in files if f.endswith(("_hubs.json", "_seeds.json")))
    for path in paths:
        data = _read_json(path, [])
        for s in data if isinstance(data, list) else []:
            if isinstance(s, dict) and s.get("official_url"):
                keys.add(fp.url_key(str(s["official_url"])))
    return keys


def seed_for(org: Dict[str, Any], url: str, name: str, category: str, now: str,
             scope: str = programme_audience.SCOPE_OPEN) -> Optional[Dict[str, Any]]:
    if _merge_seed_filter_reason(category, name, url):
        return None
    p = urllib.parse.urlsplit(url)
    slug = re.sub(r"[^a-z0-9]+", "-", (p.hostname or "").lower()).strip("-")[:40]
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:6]
    return {
        "source_id": "uni-{}-{}-{}".format(category, slug, digest),
        "programme_id": "{}-uni-{}-{}".format(category, slug, digest),
        "programme_name": name[:120],
        "organizer": org["name"],
        "official_url": url,
        "allowed_path_hints": [(p.path or "/").strip("/")],
        "check_cadence": "monthly",
        "region_hint": REGION_HINT.get(org.get("cc", ""), "Global"),
        "seed_origin": SEED_ORIGIN,
        "source_kind": "official",
        "discovered_from": "ror:{}".format(org.get("ror", "")),
        "first_seen": now,
        "scope": programme_audience.normalise_scope(scope),
    }


# --------------------------------------------------------------------------- one host
def scan_host(org: Dict[str, Any], reader: PoliteReader, known: Set[str], per_host: int, pages_per_host: int,
              now: str, rejects: Counter, cc_urls: Optional[Callable[[str], List[str]]] = None
              ) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, str]]]:
    """(outcome ok|blocked|failed, seeds, audit rows of every page checked)."""
    host = org["host"]
    links: Dict[str, str] = {}
    front = org.get("url") or "https://{}/".format(host)
    kind, html, final = reader.read(front)
    if kind == "failed" and not host.startswith("www."):
        had_www = (urllib.parse.urlsplit(front).hostname or "").startswith("www.")
        front = "https://{}{}/".format("" if had_www else "www.", host)
        kind, html, final = reader.read(front)
    if kind == "robots":
        return "blocked", [], []
    reads_ok = kind == "ok"
    if reads_ok:
        links.update(up.link_candidates(up.parse_page(html)["links"], final or front, host))
        read_hubs: Set[str] = set()
        for _level in range(2):  # front page -> hubs -> hubs they link to (HUB_READS in all)
            for hub in up.hub_links(links, host, HUB_READS + len(read_hubs)):
                if hub in read_hubs or len(read_hubs) >= HUB_READS:
                    continue
                read_hubs.add(hub)
                k, h2, f2 = reader.read(hub)
                if k == "ok":
                    for u, t in up.link_candidates(up.parse_page(h2)["links"], f2 or hub, host).items():
                        links.setdefault(u, t)
    sm = list(reader.sitemap(host))
    subs = []
    for hub in up.hub_links(links, host, 6):
        sub = fp.host_of(hub)
        if sub != fp.host_of("https://" + host) and sub not in subs:
            subs.append(sub)
    for sub in subs[:SUB_SITEMAPS]:
        sm.extend(reader.sitemap(sub))
    reads_ok = reads_ok or bool(sm)
    for u in sm:
        links.setdefault(u, "")
    if cc_urls:
        for u in cc_urls(host):
            links.setdefault(u, "")
    if not reads_ok:
        return ("blocked" if reader.refused.get(host, 0) >= 2 else "failed"), [], []
    cands: Dict[str, Tuple[str, str]] = {}
    for u, text in links.items():
        why = up.url_reason(u, host, text)
        if why:
            rejects["url_" + why] += 1
            continue
        key = fp.url_key(u)
        if key in known or key in cands:
            continue
        norm = "https://{}{}".format(urllib.parse.urlsplit(u).netloc.lower(), urllib.parse.urlsplit(u).path)
        cands[key] = (norm, text)
    seeds: List[Dict[str, Any]] = []
    audit: List[Dict[str, str]] = []
    names: Set[str] = set()  # one seed per programme name per host (the same page under two URLs, an apply sub-page)
    for url, text in sorted(cands.values(), key=lambda c: up.rank(c[0], c[1]))[:pages_per_host]:
        if len(seeds) >= per_host:
            break
        k, html, final = reader.read(url)
        if k != "ok":
            rejects["read_" + k] += 1
            continue
        verdict = up.page_verdict(html, url, final, host, org["name"])
        audit.append({"url": url, "reason": verdict.get("reason", ""), "name": verdict.get("name", ""),
                      "quote": verdict.get("audience_quote") or verdict.get("quote", "")})
        if verdict["reason"]:
            rejects[verdict["reason"]] += 1
            continue
        name_key = re.sub(r"[^a-z0-9]+", " ", verdict["name"].lower()).strip()
        if name_key in names:
            rejects["same_name"] += 1
            continue
        seed = seed_for(org, url, verdict["name"], verdict["category"], now, verdict.get("scope", ""))
        if not seed:
            rejects["seed_filter"] += 1
            continue
        known.add(fp.url_key(url))
        names.add(name_key)
        seeds.append(seed)
    return "ok", seeds, audit


def append_seeds(seeds_dir: str, seeds: List[Dict[str, Any]]) -> Dict[str, int]:
    by_cat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for s in seeds:
        by_cat[s["programme_id"].split("-uni-", 1)[0]].append(s)
    return {c: fp.append_seeds(os.path.join(seeds_dir, "{}{}.json".format(SEED_PREFIX, c)), ss)
            for c, ss in by_cat.items()}


# --------------------------------------------------------------------------- run
def run(countries: List[str], max_hosts: int = 40, per_host: int = 6, pages_per_host: int = 12,
        max_requests: int = 1200, refresh_pages: int = 120, types: Optional[List[str]] = None,
        dry_run: bool = False, registry_path: str = REGISTRY_PATH, state_path: str = STATE_PATH,
        seeds_dir: str = SEEDS_DIR, today: Optional[date] = None, fetch=None, get=fp.http_get,
        allowed=None, get_json: GetJson = http_get_json, sleep: Callable[[float], None] = time.sleep,
        use_cc: bool = False, only_hosts: Optional[List[str]] = None, out=print) -> Dict[str, Any]:
    today = today or date.today()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    types = types or list(ror.DEFAULT_TYPES)
    registry = _read_json(registry_path, {"fetched": {}, "orgs": []})
    if refresh_pages > 0:
        registry = refresh_registry(registry, countries, types, today, refresh_pages, get_json, sleep, out)
        if registry.get("orgs"):  # a local cache of public CC0 data, not lake data: a dry run fills it too
            os.makedirs(os.path.dirname(registry_path), exist_ok=True)
            with open(registry_path, "w", encoding="utf-8") as h:
                json.dump(registry, h, separators=(",", ":"))
    state = _read_json(state_path, {})
    if only_hosts:
        by_host = {o["host"]: o for o in registry.get("orgs", [])}
        picked = [by_host.get(h) or {"host": h, "name": h, "cc": "", "ror": "", "score": 0} for h in only_hosts]
    else:
        picked = ror.pick_hosts(registry, state, today, countries, max_hosts)
    if fetch is None:
        from core import webfetch
        fetch = webfetch.fetch_page
    budget = fp.Budget(max_requests, sleep=sleep)
    reader = PoliteReader(fetch, budget, get, allowed)
    known = known_url_keys(seeds_dir)
    cc_urls = None
    if use_cc:
        from pipeline import enumerate_boards
        from core import discovery

        def cc_urls(host: str) -> List[str]:
            if budget.cc_down or not budget.take("index.commoncrawl.org", fp.CC_DELAY):
                return []
            try:
                crawl = enumerate_boards._latest_crawl()
                return [u for u in discovery.cc_host_urls("*." + up.site_domain(host), crawl,
                                                          lambda q: enumerate_boards._cc_get(q, 120), CC_LIMIT,
                                                          CC_FILTER) if reader.allowed(u)]
            except Exception:  # noqa: BLE001
                budget.cc_down = True
                return []
    rejects: Counter = Counter()
    per_country: Dict[str, Counter] = defaultdict(Counter)
    all_seeds: List[Dict[str, Any]] = []
    audit: List[Dict[str, str]] = []
    new_state = dict(state)
    for org in picked:
        if budget.left <= 0:
            break
        outcome, seeds, rows = scan_host(org, reader, known, per_host, pages_per_host, now, rejects, cc_urls)
        out("  {} {}: {} pages_checked={} seeds={}".format(org.get("cc") or "?", org["host"], outcome, len(rows),
                                                          len(seeds)))
        c = per_country[org.get("cc") or "?"]
        c["hosts"] += 1
        c[outcome] += 1
        c["checked"] += len(rows)
        c["seeds"] += len(seeds)
        for s in seeds:
            c[s["programme_id"].split("-uni-", 1)[0]] += 1
        all_seeds.extend(seeds)
        audit.extend(dict(r, host=org["host"], cc=org.get("cc", "")) for r in rows)
        if budget.left > 0:  # a host cut off by the budget is not recorded: it stays due
            new_state[org["host"]] = ror.scan_record(outcome, len(seeds), today, state.get(org["host"]))
    for cc in sorted(per_country):
        c = per_country[cc]
        out("university {}: hosts={} ok={} blocked={} failed={} pages_checked={} seeds={} (scholarships={} "
            "fellowships={} research={})".format(cc, c["hosts"], c["ok"], c["blocked"], c["failed"], c["checked"],
                                                 c["seeds"], c["scholarships"], c["fellowships"], c["research"]))
    out("university total: hosts={} seeds={} requests_left={} rejects={}".format(
        len(picked), len(all_seeds), budget.left, dict(rejects.most_common(20))))
    added: Dict[str, int] = {}
    if not dry_run:
        added = append_seeds(seeds_dir, all_seeds)
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        with open(state_path, "w", encoding="utf-8") as h:
            json.dump(dict(sorted(new_state.items())), h, indent=0, separators=(",", ":"))
            h.write("\n")
        out("university written: {}".format(added))
    return {"seeds": all_seeds, "audit": audit, "per_country": per_country, "rejects": rejects, "added": added}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--countries", default=COUNTRIES)
    ap.add_argument("--types", default=",".join(ror.DEFAULT_TYPES))
    ap.add_argument("--max-hosts", type=int, default=40)
    ap.add_argument("--per-host", type=int, default=6)
    ap.add_argument("--pages-per-host", type=int, default=12)
    ap.add_argument("--max-requests", type=int, default=1200)
    ap.add_argument("--refresh-pages", type=int, default=120, help="ROR API pages per run (0 = no refresh)")
    ap.add_argument("--commoncrawl", action="store_true", help="also one Common Crawl domain query per host")
    ap.add_argument("--hosts", default="", help="scan only these hosts (comma list)")
    ap.add_argument("--registry", default=REGISTRY_PATH)
    ap.add_argument("--state", default=STATE_PATH)
    ap.add_argument("--seeds-dir", default=SEEDS_DIR)
    ap.add_argument("--audit", default="", help="write every checked page and its verdict to this JSON file")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--samples", type=int, default=0)
    a = ap.parse_args(argv)
    countries = [c.strip().upper() for c in a.countries.split(",") if c.strip()]
    res = run(countries, a.max_hosts, a.per_host, a.pages_per_host, a.max_requests, a.refresh_pages,
              [t.strip() for t in a.types.split(",") if t.strip()], a.dry_run, a.registry, a.state, a.seeds_dir,
              use_cc=a.commoncrawl, only_hosts=[h.strip() for h in a.hosts.split(",") if h.strip()] or None)
    for s in res["seeds"][:a.samples]:
        print("  [{}] {} | {} | {}".format(s["programme_id"].split("-uni-")[0], s["official_url"], s["programme_name"],
                                           s["organizer"]))
    if a.audit:
        with open(a.audit, "w", encoding="utf-8") as h:
            json.dump(res["audit"], h, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
