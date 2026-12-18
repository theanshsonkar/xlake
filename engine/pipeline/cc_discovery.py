"""Common Crawl URL index -> tech programme pages -> generated seeds (``generated_seeds/cc_<category>.json``).

Usage (from ``engine/``):
  python3 -m pipeline.cc_discovery [--category all|research|scholarships|...] [--max-fetches 600]
      [--max-index-requests 160] [--targets edu,ac.uk,...] [--per-host 4] [--max-minutes 0] [--dry-run]
      [--samples 15]

1. Index (``core.cc_discovery``): the latest crawl's ``cluster.idx`` (one download per crawl, kept in
   ``data/raw/cc_cluster/``, not committed) gives the blocks of each target's SURT range; the blocks are read
   with byte-range requests from data.commoncrawl.org (at least 1.5 s apart, at most ``--max-index-requests``
   per run). Targets (``targets_for``): India's academic and government suffixes whole, the tech organisations'
   domains, the other academic suffixes (``*.edu``, ``*.ac.uk``, ...) whole, then every other organisation domain
   our seeds and benchmarks use (a domain over ``MAX_DOMAIN_BLOCKS`` blocks is replaced by its seed hosts). A
   target's progress is kept per crawl, so a run that hits the budget resumes where it stopped.
2. Pre-filter (no fetch): ``core.cc_discovery.prefilter`` (programme word -> category, tech word, no past year,
   not news/blog/event/file/login/people/campus-only). Pages any seed already reads are dropped (host + path),
   at most ``--per-host`` per host, and the rest join the cache's queue.
3. Verify: queued pages (``core.cc_discovery.queue_order``: spread over hosts, tech first, then India, the US,
   the world) are read with ``core.webfetch.fetch_page`` (XlakeBot UA, robots,
   >= 2 s per host, ``PoliteReader``) and must pass ``hub_seeds.admit_candidate`` (the shared admission gate),
   ``core.cc_discovery.tech_reason`` and, on an academic host, the university crawler's audience gate
   (``university_programmes.audience``): no internal cue, and for scholarships and fellowships an external one.
4. Write: admitted pages are appended to ``generated_seeds/cc_<category>.json`` (``seed_origin: common_crawl``);
   every verdict goes to ``data/operations/cc_discovery_cache.json`` so later runs judge only new URLs. A page that
   could not be read stays queued (at most ``core.cc_discovery.MAX_TRIES`` runs); a failed read decides nothing.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
import urllib.request
from collections import Counter
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

ENGINE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)

from core import cc_discovery as cc  # noqa: E402
from core import discovery, robots  # noqa: E402
from core import university_programmes as up  # noqa: E402
from pipeline import find_programmes as fp  # noqa: E402
from pipeline.polite_reader import PoliteReader  # noqa: E402

CACHE_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "cc_discovery_cache.json")
SEEDS_DIR = os.path.join(ENGINE_ROOT, "data", "operations", "generated_seeds")
CLUSTER_DIR = os.path.join(ENGINE_ROOT, "data", "raw", "cc_cluster")
INDEX_DELAY = 1.5
MAX_DOMAIN_BLOCKS = 40  # a seed domain bigger than this (~120k pages) is not scanned whole
ACADEMIC_HOST = ("edu", "ac", "edu.au", "ac.uk", "ac.in", "ac.nz", "res.in")
GetRange = Callable[[str, int, int], bytes]


# --------------------------------------------------------------------------- I/O helpers
RETRY_WAITS = (10.0, 30.0, 90.0)  # backoff after a 503 / network error (Common Crawl's S3 sheds load with 503)


def http_range(url: str, offset: int, length: int, timeout: int = 120,
               sleep: Callable[[float], None] = time.sleep) -> bytes:
    """One byte-range read (``length`` 0: the whole file), retried with backoff; raises after the last try."""
    headers = {"User-Agent": robots.UA}
    if length:
        headers["Range"] = "bytes={}-{}".format(offset, offset + length - 1)
    for attempt, wait in enumerate((0.0,) + RETRY_WAITS):
        if wait:
            sleep(wait)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
                data = resp.read()
            if length and len(data) != length:
                raise IOError("short read {} of {}".format(len(data), length))
            return data
        except Exception:  # noqa: BLE001
            if attempt == len(RETRY_WAITS):
                raise
    raise IOError("unreachable")


def latest_crawl(cache: Dict[str, Any]) -> Optional[str]:
    """The newest crawl id (``CC_CRAWL_ID`` pins one); the cache's crawl when collinfo cannot be read."""
    pinned = os.environ.get("CC_CRAWL_ID")
    if pinned:
        return pinned
    try:
        return json.loads(discovery.cc_get(discovery.CC_INDEX + "/collinfo.json", 60, attempts=4))[0]["id"]
    except Exception:  # noqa: BLE001
        return cache.get("crawl") or None


def load_cluster(crawl: str, get: GetRange, cluster_dir: str = CLUSTER_DIR) -> List[Tuple[str, str, int, int]]:
    path = os.path.join(cluster_dir, crawl + ".idx")
    if not os.path.isfile(path):
        os.makedirs(cluster_dir, exist_ok=True)
        for old in glob.glob(os.path.join(cluster_dir, "*.idx")):
            os.remove(old)  # an older crawl's block list (~100 MB) is never read again
        data = get(cc.INDEX_DIR.format(crawl=crawl) + "cluster.idx", 0, 0)
        with open(path + ".tmp", "wb") as handle:
            handle.write(data)
        os.replace(path + ".tmp", path)
    with open(path, encoding="utf-8", errors="replace") as handle:
        return cc.parse_cluster(handle.read())


def _read_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1, ensure_ascii=False, sort_keys=True)
        handle.write("\n")
    os.replace(path + ".tmp", path)


def seed_files(seeds_dir: str) -> List[str]:
    paths = glob.glob(os.path.join(seeds_dir, "*.json"))
    for root, _dirs, files in os.walk(os.path.join(ENGINE_ROOT, "categories")):
        paths.extend(os.path.join(root, f) for f in files if f.endswith(("_hubs.json", "_seeds.json")))
    return paths


def known_seeds(seeds_dir: str) -> List[Tuple[str, str]]:
    """(official URL, programme name) of every seed: the generated files, the category seed/hub files and the
    collectors' static registries."""
    seeds: List[Tuple[str, str]] = []
    for path in seed_files(seeds_dir):
        data = _read_json(path, [])
        seeds += [(str(s["official_url"]), str(s.get("programme_name") or "")) for s in data
                  if isinstance(s, dict) and s.get("official_url")]
    try:
        from pipeline import benchmark_seeds
        for category in benchmark_seeds.CATEGORY_STEM:
            seeds += [(str(s.get("official_url")), str(s.get("programme_name") or ""))
                      for s in benchmark_seeds.existing_seeds(category) if s.get("official_url")]
    except Exception:  # noqa: BLE001 - a registry that cannot load only weakens the dedupe, the loader dedupes too
        pass
    return seeds


def benchmark_urls() -> List[str]:
    """Official URLs of the coverage benchmarks (``data/benchmarks/<region>.json``): organisers we must cover,
    used only as scan targets (a benchmark item is not a seed, so it never dedupes a candidate)."""
    urls: List[str] = []
    for path in sorted(glob.glob(os.path.join(ENGINE_ROOT, "data", "benchmarks", "*.json"))):
        data = _read_json(path, {})
        items = data.get("items", []) if isinstance(data, dict) else []
        urls += [str(i["official_url"]) for i in items if isinstance(i, dict) and i.get("official_url")]
    return urls


def targets_for(known_urls: List[str], only: Optional[List[str]] = None) -> List[str]:
    """Scan order: India's suffixes; the tech organisations' domains and hosts (``cc.is_tech_target``); the other
    suffixes scanned whole (``cc.SCAN_SUFFIXES``); the registrable domains of the other seed and benchmark hosts
    that no suffix covers (``cc.target_order``: India, the US, the rest); then those hosts themselves. A host is
    scanned only when its domain was too big to scan whole (``scan``)."""
    if only:
        return only
    domains, hosts = set(), set()
    for url in known_urls:
        host = cc.host_of(url)
        if host and not any(host == s or host.endswith("." + s) for s in cc.SCAN_SUFFIXES):
            domain = up.site_domain(host)
            domains.add(domain)
            if host != domain:
                hosts.add(host)
    domains = {d for d in domains if "." in d}
    tech = (cc.target_order(d for d in domains if cc.is_tech_target(d))
            + cc.target_order(h for h in hosts if cc.is_tech_target(h)))  # a domain before its own hosts
    india = [s for s in cc.SCAN_SUFFIXES if s.endswith(".in")]
    return (india + tech + [s for s in cc.SCAN_SUFFIXES if s not in india]
            + cc.target_order(domains - set(tech)) + cc.target_order(hosts - set(tech)))


# --------------------------------------------------------------------------- index scan
def scan(cache: Dict[str, Any], crawl: str, blocks: List[Tuple[str, str, int, int]], targets: List[str],
         get: GetRange, max_requests: int, per_host: int, known_keys: set, today: date,
         sleep: Callable[[float], None] = time.sleep, out: Callable[[str], None] = print,
         max_domain_blocks: Optional[int] = MAX_DOMAIN_BLOCKS) -> Dict[str, Any]:
    """Read target ranges within the request budget, pre-filter, queue new candidates. Returns counts.
    ``max_domain_blocks``: a domain target (not an academic suffix) spanning more blocks is skipped (None: no cap)."""
    keys = [b[0] for b in blocks]
    progress = cache["progress"].setdefault(crawl, {})
    stats: Dict[str, Any] = {"requests": 0, "urls": 0, "passed": 0, "queued": 0, "reasons": Counter(),
                             "per_target": {}}
    for target in targets:
        start, end = cc.surt_range(target)
        first, last = cc.blocks_for(keys, start, end)
        if progress.get(target) in ("done", "too_big"):
            continue
        domain = up.site_domain(target)
        if domain != target and progress.get(domain) == "done":
            progress[target] = "done"  # read with its whole domain
            continue
        if max_domain_blocks is not None and target not in cc.SCAN_SUFFIXES and last - first > max_domain_blocks:
            progress[target] = "too_big"  # its seed hosts are scanned one by one instead
            stats["per_target"][target] = {"skipped": "too_big", "blocks": last - first}
            continue
        resume = progress.get(target) if isinstance(progress.get(target), int) else first
        reads = cc.range_requests(blocks, resume, last)
        if not reads:
            progress[target] = "done"
            continue
        t = {"blocks": last - first, "urls": 0, "passed": 0, "queued": 0, "by_category": Counter()}
        for name, offset, length, _b_from, b_to in reads:
            if stats["requests"] >= max_requests:
                break
            if stats["requests"]:
                sleep(INDEX_DELAY)
            stats["requests"] += 1
            try:
                data = get(cc.INDEX_DIR.format(crawl=crawl) + name, offset, length)
            except Exception as exc:  # noqa: BLE001 - a failed read decides nothing; resume here next run
                out("cc_discovery index_read_failed target={} file={} err={}".format(target, name, str(exc)[:80]))
                stats["failed"] = True  # stop reading the index this run (polite); resume here next run
                break
            urls = cc.parse_cdx_lines(cc.gunzip_members(data), start, end)
            t["urls"] += len(urls)
            passed = []
            for url in urls:
                category, why = cc.prefilter(url)
                if category:
                    passed.append((url, category))
                else:
                    stats["reasons"][why] += 1
            passed = [p for p in passed if cc.url_key(p[0]) not in known_keys]
            passed = cc.best_per_host(passed, per_host)
            t["passed"] += len(passed)
            t["by_category"].update(c for _u, c in passed)
            t["queued"] += cc.add_pending(cache, passed, known_keys, today, per_host)
            progress[target] = b_to
        else:
            progress[target] = "done"
        stats["urls"] += t["urls"]
        stats["passed"] += t["passed"]
        stats["queued"] += t["queued"]
        t["by_category"] = dict(t["by_category"])
        stats["per_target"][target] = t
        out("cc_discovery target={} blocks={} urls={} prefilter_pass={} queued={} {}".format(
            target, t["blocks"], t["urls"], t["passed"], t["queued"],
            "done" if progress.get(target) == "done" else "partial"))
        if stats["requests"] >= max_requests or stats.get("failed"):
            break
    return stats


# --------------------------------------------------------------------------- page verdict
def judge(html: str, url: str, final_url: str, category: str,
          today: Optional[date] = None) -> Tuple[bool, str, str, str]:
    """(admitted, reason, name, organiser) for one fetched page. Every gate is a shared one: the hub admission gate
    (``hub_seeds.admit_candidate``), the university crawler's redirect, name, content and audience rules
    (``core.university_programmes``) and the tech-subject check (``core.cc_discovery.tech_reason``)."""
    from categories import hub_seeds
    ok, reason, admit_name = hub_seeds.admit_candidate(html, url, category, effective_url=final_url)
    if not ok:
        return False, reason, "", ""
    host = cc.host_of(url)
    if final_url and cc.url_key(final_url) != cc.url_key(url):
        why = up.url_reason(final_url, host, "x scholarship")
        if why and why != "no_programme_word":
            return False, "redirect_" + why, "", ""
    fields = hub_seeds._admission_page_fields(html)
    page = up.parse_page(html)
    organiser = cc.organiser_name(fields.title, fields.og_site_name, final_url or url, page["main"])
    name, why = cc.page_name(page["title"], page["h1"], organiser, admit_name, category)
    if why:
        return False, why, "", ""
    why = cc.organiser_reason(organiser)
    if why:
        return False, why, "", ""
    content = up.content_verdict(page["main"], today)
    if content["reason"]:
        return False, content["reason"], "", ""
    why = cc.tech_reason(name, fields.title, url, page["main"], organiser, category)
    if why:
        return False, why, "", ""
    if up.is_academic(url):
        # On a university site an internal cue (current students only, nomination, the site's own students named
        # with no external cue) always vetoes; scholarships and fellowships there must also name an external
        # audience (most are awards for the university's own students).
        kind, _quote = up.audience(page["main"], organiser, url)
        if up.audience_vetoes(kind, category):
            return False, "audience_" + kind, "", ""
    return True, "admitted", name, organiser


def region_for(url: str) -> str:
    from categories.programme_enrich import region_from_host
    return region_from_host(url) or "Global"


def verify(cache: Dict[str, Any], crawl: str, reader: PoliteReader, max_fetches: int, today: date,
           category: str = "all", known_names: Optional[set] = None,
           stop: Callable[[], bool] = lambda: False
           ) -> Tuple[List[Dict[str, Any]], Counter, List[Dict[str, str]]]:
    """Judge up to ``max_fetches`` queued pages, until ``stop()`` (the run's time budget): pages not read then stay
    queued as they were. Returns (new seeds, reason counts, audit rows)."""
    queue = [p for p in cache["pending"] if category == "all" or p["c"] == category]
    picked = cc.take_pending({"pending": queue}, max_fetches, region_for)
    picked_keys = {cc.url_key(p["url"]) for p in picked}
    seeds: List[Dict[str, Any]] = []
    reasons: Counter = Counter()
    audit: List[Dict[str, str]] = []
    kept: List[Dict[str, Any]] = []
    for n, item in enumerate(picked):
        if stop():
            kept.extend(picked[n:])
            reasons["time_budget_left_queued"] += len(picked) - n
            break
        url, cat = item["url"], item["c"]
        kind, html, final = reader.read(url)
        if kind in ("failed", "skipped"):
            reasons["fetch_" + kind] += 1
            item["tries"] = int(item.get("tries", 0)) + (1 if kind == "failed" else 0)
            if item["tries"] < cc.MAX_TRIES:
                kept.append(item)  # a failed read decides nothing: try again next run
            else:
                cc.record(cache, url, "reject", "unreadable", cat, today)
            continue
        if kind == "robots":
            reasons["robots"] += 1
            cc.record(cache, url, "reject", "robots", cat, today)
            continue
        ok, why, name, organiser = judge(html, url, final, cat, today)
        if ok and cc.known_programme(name, known_names or ()):
            ok, why = False, "known_programme"
        seed = cc.seed_for(url, name, cat, organiser, region_for(url), crawl, today.isoformat()) if ok else None
        if ok and seed is None:
            ok, why = False, "seed_filter"
        reasons[why] += 1
        cc.record(cache, url, "admit" if ok else "reject", why, cat, today)
        audit.append({"url": url, "category": cat, "verdict": why, "name": name})
        if seed:
            seeds.append(seed)
    cache["pending"] = [p for p in cache["pending"] if cc.url_key(p["url"]) not in picked_keys] + kept
    return seeds, reasons, audit


def append_seeds(seeds_dir: str, seeds: List[Dict[str, Any]]) -> Dict[str, int]:
    """Append new seeds per category file (append-only; a page already in the file is kept as it is)."""
    added: Dict[str, int] = {}
    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    for seed in seeds:
        by_cat.setdefault(seed["programme_id"].split("-cc-", 1)[0], []).append(seed)
    for category, new in by_cat.items():
        path = os.path.join(seeds_dir, "{}{}.json".format(cc.SEED_PREFIX, category))
        old = [s for s in _read_json(path, []) if isinstance(s, dict)]
        have = {cc.url_key(s.get("official_url", "")) for s in old}
        fresh = [s for s in new if cc.url_key(s["official_url"]) not in have]
        if fresh:
            _write_json(path, sorted(old + fresh, key=lambda s: s["programme_id"]))
        added[category] = len(fresh)
    return added


# --------------------------------------------------------------------------- run
def run(category: str = "all", max_fetches: int = 600, max_index_requests: int = 160, per_host: int = 4,
        targets: Optional[List[str]] = None, dry_run: bool = False, samples: int = 15,
        cache_path: str = CACHE_PATH, seeds_dir: str = SEEDS_DIR, today: Optional[date] = None,
        get: GetRange = http_range, fetch: Optional[Callable] = None, sleep: Callable[[float], None] = time.sleep,
        out: Callable[[str], None] = print, max_minutes: float = 0,
        clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """One run. ``max_minutes`` (0: none) bounds the page reads, so a scheduled run always ends in time to save
    its verdicts and queue."""
    today = today or date.today()
    deadline = clock() + max_minutes * 60 if max_minutes > 0 else None
    cache = cc.normalise_cache(_read_json(cache_path, None))
    crawl = latest_crawl(cache)
    if not crawl:
        out("cc_discovery outcome=failed reason=no_crawl_id")
        return {"outcome": "failed"}
    if cc.upgrade(cache):
        out("cc_discovery rules={} scan restarts, pending={}".format(cc.RULES_VERSION, len(cache["pending"])))
    if cache["crawl"] != crawl:
        cache["progress"] = {crawl: cache["progress"].get(crawl, {})}  # a new crawl: scan every target again
        cache["crawl"] = crawl
    seeds_known = known_seeds(seeds_dir)
    known = [u for u, _n in seeds_known]
    known_keys = {cc.url_key(u) for u in known}
    known_names = {cc.name_words(n) for _u, n in seeds_known if len(cc.name_words(n)) >= 2}
    stats: Dict[str, Any] = {"requests": 0, "urls": 0, "passed": 0, "queued": 0, "reasons": Counter(),
                             "per_target": {}}
    if max_index_requests > 0:
        try:
            blocks = load_cluster(crawl, get)
        except Exception as exc:  # noqa: BLE001
            out("cc_discovery index_unreadable crawl={} err={}".format(crawl, str(exc)[:80]))
            blocks = []
        if blocks:
            stats = scan(cache, crawl, blocks, targets_for(known + benchmark_urls(), targets), get,
                         max_index_requests, per_host,
                         known_keys, today, sleep, out,
                         None if targets else MAX_DOMAIN_BLOCKS)
    if fetch is None:
        from core import webfetch
        fetch = webfetch.fetch_page
    reader = PoliteReader(fetch, fp.Budget(max_fetches, sleep=sleep))
    seeds, reasons, audit = verify(cache, crawl, reader, max_fetches, today, category, known_names,
                                   (lambda: clock() >= deadline) if deadline is not None else (lambda: False))
    judged = sum(n for r, n in reasons.items() if not r.startswith(("fetch_", "time_budget")))
    admitted = reasons.get("admitted", 0)
    out("cc_discovery crawl={} index_requests={} urls={} prefilter_pass={} queued={} pending={}".format(
        crawl, stats["requests"], stats["urls"], stats["passed"], stats["queued"], len(cache["pending"])))
    out("cc_discovery prefilter_rejects " + " ".join("{}={}".format(k, v) for k, v in stats["reasons"].most_common()))
    out("cc_discovery judged={} admitted={} admit_rate={:.1%} verdicts {}".format(
        judged, admitted, admitted / judged if judged else 0.0,
        " ".join("{}={}".format(k, v) for k, v in reasons.most_common())))
    out("cc_discovery seeds " + " ".join("{}={}".format(k, v) for k, v in sorted(
        Counter(s["programme_id"].split("-cc-", 1)[0] for s in seeds).items())))
    for seed in seeds[:samples]:
        out("  + [{}] {} | {}".format(seed["programme_id"].split("-cc-", 1)[0], seed["programme_name"],
                                      seed["official_url"]))
    added: Dict[str, int] = {}
    if not dry_run:
        added = append_seeds(seeds_dir, seeds)
        _write_json(cache_path, cache)
    return {"outcome": "ok", "crawl": crawl, "scan": stats, "reasons": reasons, "seeds": seeds, "added": added,
            "audit": audit}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--category", choices=("all",) + cc.CATEGORIES, default="all")
    ap.add_argument("--max-fetches", type=int, default=600)
    ap.add_argument("--max-index-requests", type=int, default=160)
    ap.add_argument("--per-host", type=int, default=4)
    ap.add_argument("--targets", default="", help="comma-separated domains or suffixes (default: all)")
    ap.add_argument("--samples", type=int, default=15)
    ap.add_argument("--audit", default="", help="write every verdict to this JSON file")
    ap.add_argument("--max-minutes", type=float, default=0, help="stop reading pages after this long (0: no limit)")
    ap.add_argument("--dry-run", action="store_true", help="read and report, write nothing")
    a = ap.parse_args(argv)
    result = run(a.category, a.max_fetches, a.max_index_requests, a.per_host,
                 [t.strip() for t in a.targets.split(",") if t.strip()] or None, a.dry_run, a.samples,
                 max_minutes=a.max_minutes)
    if a.audit and result.get("audit") is not None:
        _write_json(a.audit, result["audit"])
    return 0 if result.get("outcome") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
