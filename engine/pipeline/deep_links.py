"""Deep links: a benchmark item's OWN programme page, found on the organiser's own site.

Usage (from ``engine/``):
  python3 -m pipeline.deep_links [--max-requests 400] [--max-items 80] [--dry-run] [--state PATH] [--seeds-dir DIR]

``pipeline.benchmark_seeds`` lists items it cannot seed (``needs_deep_link``: the only URL is an organisation front
page, an academic root or a shared portal). For each such item that is due, this run:
  1. takes candidates from the item's own domains only: the robots-allowed sitemap(s) ranked by programme-name
     tokens, then, when no strong candidate exists, front-page links and the best "programmes" links one level
     below (``core.deep_links.rank``); at most ``PAGES_PER_ITEM`` candidate pages are fetched;
  2. confirms a page only through ``core.deep_links.confirm_page`` (heading names the programme, organiser found,
     programme page not news/event/tender/PDF, quote <= 300 characters); the host's homepage is read once so a
     heading every page carries (the site's name) never confirms a page; if it cannot be read, nothing is confirmed
     and the item is retried (fetch_failed / blocked);
  3. stores one outcome per item in ``data/operations/deep_links.json``: confirmed / not_found / blocked /
     fetch_failed, with a retry date (not_found and blocked 30 days, fetch_failed 1 day doubling to 30);
  4. regenerates ``generated_seeds/benchmark_*.json``: ``benchmark_seeds.generate`` takes the confirmed URLs as an
     override map, so there is one seed format and one generator. Idempotent: a second run changes nothing.
Polite: robots through ``webfetch``, per-host delay, a host that answers 403/429 twice is skipped for the run and
its items are recorded ``blocked``. Request and item caps bound every run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.parse
from datetime import date
from typing import Any, Callable, Dict, List, Optional

ENGINE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)

from core import deep_links as dl  # noqa: E402
from pipeline import benchmark_seeds as bs  # noqa: E402
from pipeline import coverage  # noqa: E402
from pipeline import find_programmes as fp  # noqa: E402
from pipeline.polite_reader import Fetch, PoliteReader  # noqa: E402

STATE_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "deep_links.json")
PAGES_PER_ITEM = 3
STRONG = 1.0   # a sitemap candidate carrying every name token makes the front-page walk unnecessary


def load_state(path: str = STATE_PATH) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as h:
            state = json.load(h)
        if isinstance(state, dict) and isinstance(state.get("items"), dict):
            return state
    except (OSError, ValueError):
        pass
    return {"version": 1, "items": {}}


def save_state(state: Dict[str, Any], path: str = STATE_PATH) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as h:
        json.dump(state, h, indent=1, sort_keys=True, ensure_ascii=False)
        h.write("\n")
    os.replace(tmp, path)


class DeepLinkFinder(PoliteReader):
    def __init__(self, fetch: Fetch, budget: "fp.Budget", today: date, get: Callable[[str], bytes] = fp.http_get,
                 allowed: Optional[Callable[[str], bool]] = None):
        super().__init__(fetch, budget, get, allowed)
        self.today = today
        self.pages: Dict[str, tuple] = {}

    def read_cached(self, url: str) -> tuple:
        key = fp.url_key(url)
        if key not in self.pages:
            result = self.read(url)
            if result[0] == "skipped":
                return result
            self.pages[key] = result
        return self.pages[key]

    def candidates(self, item: Dict[str, Any], kinds: List[str]) -> List[str]:
        """Up to PAGES_PER_ITEM urls, best first. ``kinds`` collects the read kinds of the pages used to find them."""
        hosts = dl.item_hosts(item)[:3]
        scored: Dict[str, tuple] = {}
        for host in hosts:
            for url, score in dl.rank(((u, "") for u in self.sitemap(fp.host_of("https://" + host))), item, PAGES_PER_ITEM):
                scored[url] = max(scored.get(url, (0.0, 0, 0)), score)
        if not any(s[0] >= STRONG for s in scored.values()):
            front = self.read_cached(item["official_url"])
            kinds.append(front[0])
            pairs = dl.extract_anchors(front[1], front[2]) if front[0] == "ok" else []
            hubs = [h for h in dl.hub_links(pairs, item) if not fp.url_key(h) == fp.url_key(item["official_url"])]
            for hub in hubs:
                kind, html, final = self.read_cached(hub)
                kinds.append(kind)
                if kind == "ok":
                    pairs += dl.extract_anchors(html, final)
            for url, score in dl.rank(pairs, item, PAGES_PER_ITEM):
                scored[url] = max(scored.get(url, (0.0, 0, 0)), score)
        order = sorted(scored.items(), key=lambda kv: (tuple(-x for x in kv[1]), len(kv[0]), kv[0]))
        return [u for u, _ in order[:PAGES_PER_ITEM]]

    def site(self, url: str) -> tuple:
        """(read kind, ``core.deep_links.site_names``) of the homepage of ``url``'s host, read once per run."""
        home = urllib.parse.urlsplit(url)
        kind, html, _final = self.read_cached("%s://%s/" % (home.scheme or "https", home.netloc))
        return kind, dl.site_names(html) if kind == "ok" else frozenset()

    def resolve(self, item: Dict[str, Any], previous: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """The item's new record, or None to leave it unchanged (budget exhausted or every host skipped)."""
        kinds: List[str] = []
        unverified = False  # a candidate was read but its site's homepage was not: it can be neither kept nor ruled out
        urls = self.candidates(item, kinds)
        for url in urls:
            kind, html, final = self.read(url)
            kinds.append(kind)
            if kind == "ok":
                page_url = final if dl.is_candidate_url(final, item) else url
                site_kind, site = self.site(page_url)
                if site_kind != "ok":
                    kinds.append(site_kind)
                    unverified = True
                    continue
                evidence = dl.confirm_page(html, item, page_url, self.today, site)
                if evidence:
                    return dl.make_record(item, "confirmed", self.today, evidence)
        if kinds and set(kinds) == {"skipped"}:
            return None
        refused = any(self.refused.get(fp.host_of(h if "//" in h else "https://" + h), 0) for h in dl.item_hosts(item))
        if unverified:
            outcome = "blocked" if refused or "robots" in kinds else "fetch_failed"
        elif "ok" in kinds:
            outcome = "not_found"
        elif refused or "robots" in kinds:
            outcome = "blocked"
        elif "failed" in kinds:
            outcome = "fetch_failed"
        else:
            outcome = "not_found"
        return dl.make_record(item, outcome, self.today, None, previous)


def _order(items: List[Dict[str, Any]], state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Never-read first, then oldest read; a stable hash spreads categories and hosts."""
    def key(item):
        rec = state["items"].get(dl.item_key(item)) or {}
        return (bool(rec), rec.get("checked_at", ""), hashlib.sha1(dl.item_key(item).encode()).hexdigest())
    return sorted(items, key=key)


def run(state_path: str = STATE_PATH, seeds_dir: str = bs.SEEDS_DIR, today: Optional[date] = None,
        fetch: Optional[Fetch] = None, max_requests: int = 400, max_items: int = 80, dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep, get: Callable[[str], bytes] = fp.http_get,
        benchmarks: Optional[List[Dict[str, Any]]] = None,
        allowed: Optional[Callable[[str], bool]] = None) -> Dict[str, Any]:
    today = today or date.today()
    if fetch is None:
        from core import webfetch
        fetch = webfetch.fetch_page
    state = load_state(state_path)
    items = benchmarks if benchmarks is not None else coverage.load_benchmarks()
    _seeds, _report, waiting = bs.generate(items, deep_links=dl.overrides(state, items))
    due = _order([i for i in waiting if dl.due(state["items"].get(dl.item_key(i)), i, today)], state)
    finder = DeepLinkFinder(fetch, fp.Budget(max_requests, sleep=sleep), today, get, allowed)
    out = {"waiting": len(waiting), "due": len(due), "confirmed": 0, "not_found": 0, "blocked": 0,
           "fetch_failed": 0, "deferred": 0}
    examples: List[Dict[str, Any]] = []
    for n, item in enumerate(due):
        if n >= max_items or finder.budget.left <= 0:
            out["deferred"] += 1
            continue
        rec = finder.resolve(item, state["items"].get(dl.item_key(item)))
        if rec is None:
            out["deferred"] += 1
            continue
        state["items"][dl.item_key(item)] = rec
        print("deep_links item %s | %s -> %s%s" % (item["category"], item["name"][:50], rec["outcome"],
                                                    " " + rec["url"] if rec.get("url") else ""), flush=True)
        out[rec["outcome"]] += 1
        if rec["outcome"] == "confirmed":
            examples.append(rec)
    seeds, report, still_waiting = bs.generate(items, deep_links=dl.overrides(state, items))
    changed = []
    if not dry_run:
        save_state(state, state_path)
        changed = bs.write(seeds, seeds_dir)
    out.update(requests=max_requests - finder.budget.left, seeds=sum(len(v) for v in seeds.values()),
               still_needs_deep_link=len(still_waiting), seed_files_changed=len(changed))
    print("deep_links " + " ".join("%s=%s" % kv for kv in out.items()))
    for rec in examples:
        print("deep_links confirmed %s | %s | %s | %s" % (rec["category"], rec["name"], rec["url"], rec["quote"]))
    out["examples"] = examples
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state", default=STATE_PATH)
    ap.add_argument("--seeds-dir", default=bs.SEEDS_DIR)
    ap.add_argument("--max-requests", type=int, default=400)
    ap.add_argument("--max-items", type=int, default=80)
    ap.add_argument("--dry-run", action="store_true", help="read and report, write nothing")
    a = ap.parse_args(argv)
    run(a.state, a.seeds_dir, max_requests=a.max_requests, max_items=a.max_items, dry_run=a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
