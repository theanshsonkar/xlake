"""Official structured lists -> official-page seeds for the programme collectors.

Usage (from ``engine/``):
  python3 -m pipeline.list_leads [--source daad|emjm|campusbourses|all] [--max-requests 220] [--dry-run]
      [--state PATH] [--seeds-dir DIR]

Sources (rules in ``core/list_leads``, no per-site code in the collectors):
  daad  DAAD scholarship database (www2.daad.de data files + one database page per entry for the funder's Weblink)
  emjm  Erasmus Mundus Joint Master catalogue (EACEA; one page per 20 programmes, each linking its own site)
  campusbourses  Campus France's scholarship directory (its public JSON API: one list + one record per programme
        for the organisers' web links)

A list entry is a lead, never a fact: each becomes a seed whose link is the organiser's own page, and the category
collector reads that page and decides open / closed / unverified from its own words. Seeds another seed already
covers are left out (same host and path). A read that fails, returns 0 leads or loses more than half of the last
good read changes nothing for that source: its seeds stay as they are. Robots and the polite per-host delay are
kept by ``core.webfetch``; at most ``--max-requests`` requests per run.

Writes ``data/operations/list_leads.json`` (per-source counts and the per-entry caches: DAAD weblink and organiser
name, CampusBourses link labels and links; never contact data) and ``generated_seeds/list_<category>.json``
(read by ``programme_core.load_generated_seeds``).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

ENGINE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)

from core import list_leads as ll  # noqa: E402

STATE_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "list_leads.json")
SEEDS_DIR = os.path.join(ENGINE_ROOT, "data", "operations", "generated_seeds")
STEMS = ("scholarships", "fellowships")  # categories this pipeline writes seeds for
ORIGINS = {"daad": ll.SEED_ORIGIN_DAAD, "emjm": ll.SEED_ORIGIN_EMJM, "campusbourses": ll.SEED_ORIGIN_CAMPUSBOURSES}
PAGE_CACHES = ("daad_pages", "campusbourses_pages")  # per-entry detail caches in the state
DELAY = 2.0
DETAIL_MAX_AGE_DAYS = 90
EMJM_MAX_PAGES = 30
Fetch = Callable[[str], Tuple[Optional[int], str, str, Optional[str]]]


def load_state(path: str = STATE_PATH) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except (FileNotFoundError, ValueError):
        state = {}
    state.setdefault("sources", {})
    for cache in PAGE_CACHES:
        state.setdefault(cache, {})
    return state


def _write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1, ensure_ascii=False, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


class Requests:
    """A request budget with the run's own polite gap; robots and per-host pacing are ``fetch``'s."""

    def __init__(self, fetch: Fetch, limit: int, sleep: Callable[[float], None] = time.sleep):
        self.fetch, self.left, self.sleep, self.used = fetch, limit, sleep, 0

    def get(self, url: str) -> Optional[str]:
        if self.left <= 0:
            return None
        if self.used:
            self.sleep(DELAY)
        self.left -= 1
        self.used += 1
        status, _final, html, err = self.fetch(url)
        return html if not err and status is not None and status < 400 and html else None


# --------------------------------------------------------------------------- readers
# Every reader takes (req, state, today) and returns (leads, seeds_by_stem, skipped) or None for a failed read.
Read = Optional[Tuple[int, Dict[str, List[Dict]], Dict[str, int]]]


def read_details(req: Requests, pages: Dict[str, Any], wanted: List[Dict[str, Any]], url_for: Callable[[str], str],
                 parse: Callable[[str], Optional[Dict[str, Any]]], today: date, live: set) -> None:
    """Refresh the per-entry detail cache ``pages`` for the ``wanted`` entries, in id order, within the budget. A
    record is read again after ``DETAIL_MAX_AGE_DAYS`` or when the list says the entry changed (``updated``). A
    failed read keeps the cached record; entries no longer on the list are dropped from the cache."""
    for entry in sorted(wanted, key=lambda e: int(e["id"])):
        cached = pages.get(entry["id"])
        if (cached and cached.get("updated", "") == entry.get("updated", "")
                and (today - date.fromisoformat(cached["read_at"])).days < DETAIL_MAX_AGE_DAYS):
            continue
        body = req.get(url_for(entry["id"]))
        detail = parse(body) if body is not None else None
        if detail is None:
            if req.left <= 0:
                break
            continue
        record = dict(detail, read_at=today.isoformat())
        if entry.get("updated"):
            record["updated"] = entry["updated"]
        pages[entry["id"]] = record
    for gone in [pid for pid in pages if pid not in live]:
        del pages[gone]


def read_emjm(req: Requests, state: Optional[Dict[str, Any]] = None, today: Optional[date] = None) -> Read:
    first = req.get(ll.EMJM_CATALOGUE_URL)
    if not first:
        return None
    last = min(ll.emjm_last_page(first), EMJM_MAX_PAGES)
    leads = ll.parse_emjm_catalogue(first)
    for page in range(1, last + 1):
        html = req.get("{}?page={}".format(ll.EMJM_CATALOGUE_URL, page))
        if html is None:
            return None  # a missing page is a partial read, never a short list
        leads += ll.parse_emjm_catalogue(html)
    seen, seeds, skipped = set(), [], {}
    for lead in leads:
        problem = ll.link_problem(lead["url"], homepage_ok=True)
        if not problem and ll._host(lead["url"]).endswith("europa.eu"):
            problem = "list_host"
        key = ll.url_key(lead["url"])
        if problem or key in seen:
            why = problem or "same_page"
            skipped[why] = skipped.get(why, 0) + 1
            continue
        seen.add(key)
        seeds.append(ll.emjm_seed(lead))
    return len(leads), {"scholarships": seeds}, skipped


def read_daad(req: Requests, state: Dict[str, Any], today: date) -> Read:
    js = req.get(ll.DAAD_DATA_URL.format("scholarships"))
    entries = ll.daad_entries(js or "")
    if not entries:
        return None
    wanted = [e for e in entries if not e["daad"] and ll.daad_route(e)[0]]
    read_details(req, state["daad_pages"], wanted, ll.DAAD_DETAIL_URL.format, ll.parse_daad_detail, today,
                 {e["id"] for e in entries})
    seeds, skipped = ll.daad_seeds(entries, state["daad_pages"])
    return len(entries), seeds, skipped


def read_campusbourses(req: Requests, state: Dict[str, Any], today: date) -> Read:
    entries = ll.campusbourses_entries(req.get(ll.CAMPUSBOURSES_LIST_URL) or "")
    if not entries:
        return None
    wanted = [e for e in entries if ll.campusbourses_route(e)[0]]
    read_details(req, state["campusbourses_pages"], wanted, ll.CAMPUSBOURSES_DETAIL_URL.format,
                 ll.parse_campusbourses_detail, today, {e["id"] for e in entries})
    seeds, skipped = ll.campusbourses_seeds(entries, state["campusbourses_pages"])
    return len(entries), seeds, skipped


READERS: Dict[str, Callable[[Requests, Dict[str, Any], date], Read]] = {
    "daad": read_daad, "emjm": read_emjm, "campusbourses": read_campusbourses}


# --------------------------------------------------------------------------- coverage and writing
def known_urls(seeds_dir: str) -> List[str]:
    """Pages another seed already reads: the hand seeds of every programme category and the other generated files."""
    from pipeline import benchmark_seeds
    urls = []
    for category in ("scholarships", "fellowships", "research", "grants"):
        urls += [s.get("official_url") for s in benchmark_seeds.existing_seeds(category)]
    for path in glob.glob(os.path.join(seeds_dir, "*.json")):
        if os.path.basename(path).startswith("list_"):
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                urls += [s.get("official_url") for s in json.load(handle) if isinstance(s, dict)]
        except (OSError, ValueError):
            continue
    return [u for u in urls if u]


def previous_seeds(seeds_dir: str, stem: str) -> List[Dict[str, Any]]:
    try:
        with open(os.path.join(seeds_dir, "list_{}.json".format(stem)), encoding="utf-8") as handle:
            return [s for s in json.load(handle) if isinstance(s, dict)]
    except (OSError, ValueError):
        return []


def run(source: str = "all", state_path: str = STATE_PATH, seeds_dir: str = SEEDS_DIR, today: Optional[date] = None,
        fetch: Optional[Fetch] = None, max_requests: int = 220, dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep, known: Optional[List[str]] = None) -> Dict[str, Any]:
    today = today or date.today()
    if fetch is None:
        from core import webfetch
        fetch = webfetch.fetch_page
    state = load_state(state_path)
    req = Requests(fetch, max_requests, sleep)
    names = list(ORIGINS) if source == "all" else [source]
    fresh: Dict[str, Dict[str, List[Dict]]] = {}
    report: Dict[str, Any] = {}
    for name in names:
        read = READERS[name](req, state, today)
        before = state["sources"].get(name, {}).get("leads", 0)
        if read is None or ll.drop_is_sharp(before, read[0]):
            report[name] = {"outcome": "failed", "leads": read[0] if read else 0, "last_good": before}
            continue
        leads, seeds, skipped = read
        fresh[name] = seeds
        state["sources"][name] = {"leads": leads, "read_at": today.isoformat()}
        report[name] = {"outcome": "ok", "leads": leads, "skipped": skipped}
    known = known_urls(seeds_dir) if known is None else known
    out: Dict[str, List[Dict]] = {}
    for stem in STEMS:
        seeds = []
        for name, origin in ORIGINS.items():
            if name in fresh:
                seeds += fresh[name].get(stem, [])
            else:  # not read now (failed or not asked for): its seeds stay as they are
                seeds += [s for s in previous_seeds(seeds_dir, stem) if s.get("seed_origin") == origin]
        fresh_seeds, covered = ll.uncovered(seeds, known)
        out[stem] = sorted(fresh_seeds, key=lambda s: s["programme_id"])
        report["covered_" + stem] = covered
    if not dry_run:
        _write_json(state_path, state)
        for stem, seeds in out.items():
            path = os.path.join(seeds_dir, "list_{}.json".format(stem))
            if seeds:
                _write_json(path, seeds)
            elif os.path.isfile(path) and all(report[n]["outcome"] == "ok" for n in names):
                os.remove(path)
    for name in names:
        print("list_leads source={} outcome={} leads={} {}".format(
            name, report[name]["outcome"], report[name]["leads"],
            " ".join("{}={}".format(k, v) for k, v in sorted(report[name].get("skipped", {}).items()))))
    print("list_leads " + " ".join("{}_seeds={}".format(s, len(v)) for s, v in out.items()) + " " + " ".join(
        "covered_{}={}".format(s, report["covered_" + s]) for s in STEMS) + " requests={}".format(req.used))
    return {"report": report, "seeds": out, "requests": req.used}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", choices=("all",) + tuple(ORIGINS), default="all")
    ap.add_argument("--state", default=STATE_PATH)
    ap.add_argument("--seeds-dir", default=SEEDS_DIR)
    ap.add_argument("--max-requests", type=int, default=220)
    ap.add_argument("--dry-run", action="store_true", help="read and report, write nothing")
    a = ap.parse_args(argv)
    run(a.source, a.state, a.seeds_dir, max_requests=a.max_requests, dry_run=a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
