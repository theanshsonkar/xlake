"""Official structured lists -> official-page seeds for the programme collectors.

Usage (from ``engine/``):
  python3 -m pipeline.list_leads [--source daad|emjm|campusbourses|award_db|hubs|eu_cascade|all] [--max-requests 220] [--dry-run]
      [--state PATH] [--seeds-dir DIR]

Sources (rules in ``core/list_leads``, no per-site code in the collectors):
  daad  DAAD scholarship database (www2.daad.de data files + one database page per entry for the funder's Weblink)
  emjm  Erasmus Mundus Joint Master catalogue (EACEA; one page per 20 programmes, each linking its own site)
  campusbourses  Campus France's scholarship directory (its public JSON API: one list + one record per programme
        for the organisers' web links)
  award_db  university award databases listed in ``data/operations/award_databases.json`` (``core/award_db``):
        each listing, then each award's own page (awards in every field open to incoming students, never faculty awards; verdicts
        cached per page, pages read round-robin across databases within the request budget)
  hubs  official programme hubs of organisers listed in ``data/operations/programme_hubs.json``
        (``core/programme_hubs``): each hub page or sitemap, then each programme's own page (programmes one applies
        to, every field, not faculty schemes or grants for organisations: ``core.audience``) -> seeds of the hub's category or, for a hub routed by name, of the kind each programme's
        name names (every programme category but hackathons); read like the award databases
  eu_cascade  open calls for third parties (cascade funding) of EU projects, from the Funding & Tenders portal's
        public search service (``core/eu_cascade``): calls open now with a deadline ahead, for startups, SMEs,
        companies, developers or individuals, every field; the seed link is the organiser's or consortium's own call
        page named in the call (a call with only a platform link is left out) -> startup/founder and grant seeds

A list entry is a lead, never a fact: each becomes a seed whose link is the organiser's own page, and the category
collector reads that page and decides open / closed / unverified from its own words. Seeds another seed already
covers are left out (same host and path). A read that fails, returns 0 leads or loses more than half of the last
good read changes nothing for that source: its seeds stay as they are. Robots and the polite per-host delay are
kept by ``core.webfetch``; at most ``--max-requests`` requests per run.

Writes ``data/operations/list_leads.json`` (per-source counts and the per-entry caches: DAAD weblink and organiser
name, CampusBourses link labels and links, award-page verdicts with one short official sentence, hub-page verdicts; never
contact data) and ``generated_seeds/list_<category>.json``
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
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

ENGINE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)

from core import award_db as ad  # noqa: E402
from core import eu_cascade as ec  # noqa: E402
from core import list_leads as ll  # noqa: E402
from core import programme_hubs as ph  # noqa: E402

STATE_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "list_leads.json")
AWARD_REGISTRY_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "award_databases.json")
HUB_REGISTRY_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "programme_hubs.json")
SEEDS_DIR = os.path.join(ENGINE_ROOT, "data", "operations", "generated_seeds")
# categories this pipeline writes seeds for: the list readers' scholarships and fellowships, and every programme hub
# category (``core.programme_hubs.CATEGORIES``); the commit step of .github/workflows/list-leads.yml reads this list.
STEMS = tuple(dict.fromkeys(("scholarships", "fellowships") + ph.CATEGORIES))
# eu_cascade first: it needs two requests, and the page readers spend whatever budget is left.
ORIGINS = {"eu_cascade": ec.SEED_ORIGIN, "daad": ll.SEED_ORIGIN_DAAD, "emjm": ll.SEED_ORIGIN_EMJM, "campusbourses": ll.SEED_ORIGIN_CAMPUSBOURSES,
           "award_db": ad.SEED_ORIGIN, "hubs": ph.SEED_ORIGIN}
# Origins whose seed names come from the organiser's page: a hand seed naming the same programme on another page
# covers them (the name check in ``run``).
NAMED_ORIGINS = (ad.SEED_ORIGIN, ph.SEED_ORIGIN, ec.SEED_ORIGIN)
PAGE_CACHES = ("daad_pages", "campusbourses_pages", "award_pages", "hub_pages")  # per-entry detail caches
DELAY = 2.0
DETAIL_MAX_AGE_DAYS = 90
EMJM_MAX_PAGES = 30
LISTING_MAX_BYTES = 3_990_000  # just under core.webfetch.MAX_BYTES: a listing this large may have been cut short
Fetch = Callable[[str], Tuple[Optional[int], str, str, Optional[str]]]
Post = Callable[[str, Dict[str, Any]], Tuple[Optional[int], str, str, Optional[str]]]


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

    def __init__(self, fetch: Fetch, limit: int, sleep: Callable[[float], None] = time.sleep,
                 post: Optional[Post] = None):
        self.fetch, self.left, self.sleep, self.used, self._post = fetch, limit, sleep, 0, post

    def _answer(self, call: Callable[[], Tuple[Optional[int], str, str, Optional[str]]]) -> Optional[str]:
        if self.left <= 0:
            return None
        if self.used:
            self.sleep(DELAY)
        self.left -= 1
        self.used += 1
        status, _final, body, err = call()
        return body if not err and status is not None and status < 400 and body else None

    def get(self, url: str) -> Optional[str]:
        return self._answer(lambda: self.fetch(url))

    def post(self, url: str, payload: Dict[str, Any]) -> Optional[str]:
        if self._post is None:
            from core import webfetch
            self._post = webfetch.post_json
        return self._answer(lambda: self._post(url, payload))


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


def load_award_registry(path: str = AWARD_REGISTRY_PATH) -> List[Dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        return [e for e in ad.validate_registry(json.load(handle)) if e.get("enabled", True)]


def load_hub_registry(path: str = HUB_REGISTRY_PATH) -> List[Dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        return [e for e in ph.validate_registry(json.load(handle)) if e.get("enabled", True)]


class PageSource(NamedTuple):
    """A registry-configured source whose listings link one official page per programme, each page judged by the
    source's own rules: the university award databases (``core.award_db``) and the official programme hubs
    (``core.programme_hubs``). Both modules give the same functions, so one reader loop serves both."""
    cache: str  # the per-page verdict cache in the run state
    rules: int  # the module's RULES_VERSION: verdicts of an older version are read again
    listing_pages: Callable[..., List[List[str]]]
    parse_listing: Callable[[str, Dict[str, Any], str], List[Dict[str, str]]]
    judge: Callable[[str, Dict[str, Any], str], Dict[str, Any]]
    stored: Callable[[Dict[str, Any]], Dict[str, Any]]
    seeds_for: Callable[[List[Dict[str, Any]], Dict[str, Dict[str, Any]]], Tuple[Dict[str, List[Dict]], Dict[str, int]]]
    # an older-version verdict the current rules cannot change (it is not read again before its age runs out)
    still_fresh: Callable[[Dict[str, Any]], bool] = lambda record: False


AWARD_SOURCE = PageSource("award_pages", ad.RULES_VERSION, ad.listing_pages, ad.parse_listing, ad.judge,
                          ad.stored_verdict, ad.seeds_for, ad.still_fresh)
HUB_SOURCE = PageSource("hub_pages", ph.RULES_VERSION, ph.listing_pages, ph.parse_listing, ph.judge,
                        ph.stored_verdict, ph.seeds_for)


def read_award_listing(req: Requests, entry: Dict[str, Any], source: PageSource = AWARD_SOURCE
                       ) -> Optional[List[Dict[str, str]]]:
    """Every programme link of one registry entry's listing, or None for a failed read. Paged listings stop at the
    first page that adds no new link; a page that cannot be read after the first is a partial read (None), never a
    short list."""
    leads: List[Dict[str, str]] = []
    seen = set()
    urls = None
    if entry["listing"].get("index"):  # index pages name the listing pages (``core.award_db.index_links``)
        urls = []
        for index in entry["listing"]["urls"]:
            html = req.get(index)
            found = ad.index_links(html or "", entry, index)
            if not found:
                return None  # an unread index (or one naming no listing) is a failed listing, never a short one
            urls += [u for u in found if u not in urls]
    for pages in source.listing_pages(entry, urls):
        for url in pages:
            html = req.get(url)
            if html is None or len(html.encode("utf-8", "ignore")) >= LISTING_MAX_BYTES:
                return None  # unread, or cut at the fetch size cap: a partial listing never retires an award
            fresh = [lead for lead in source.parse_listing(html, entry, url) if ll.url_key(lead["url"]) not in seen]
            if not fresh:
                break
            seen.update(ll.url_key(lead["url"]) for lead in fresh)
            leads += fresh
    return leads


def _verdict_fresh(record: Optional[Dict[str, Any]], today: date, rules: int = ad.RULES_VERSION,
                   still_fresh: Callable[[Dict[str, Any]], bool] = lambda record: False) -> bool:
    return bool(record and (record.get("rules") == rules or still_fresh(record)) and record.get("read_at")
                and (today - date.fromisoformat(record["read_at"])).days < DETAIL_MAX_AGE_DAYS)


def read_page_registry(req: Requests, state: Dict[str, Any], today: date, name: str,
                       registry: List[Dict[str, Any]], source: PageSource) -> Read:
    """One registry-configured source (``PageSource``). Per entry the listing is read first; an entry whose listing
    fails, returns 0 links or loses more than half of its last good read keeps its cached pages. Programme pages
    are then read round-robin across entries within the request budget (cached verdicts are re-read after
    ``DETAIL_MAX_AGE_DAYS`` or when the rules change, unless the source says the change cannot touch them
    (``PageSource.still_fresh``); a failed page read keeps the cached verdict; a page never read
    yet is ``page_unread`` and waits for a later run)."""
    cache = state.setdefault(source.cache, {})
    counts = state["sources"].setdefault(name, {}).setdefault("dbs", {})
    entries = {e["id"]: e for e in registry}
    per_db: Dict[str, List[Dict[str, Any]]] = {}
    claimed = set()  # pages an earlier entry lists: one page, one entry (its verdict is cached under the page)
    for entry in registry:
        listing = read_award_listing(req, entry, source)
        before = counts.get(entry["id"], 0)
        if listing is None or ll.drop_is_sharp(before, len(listing)):
            print("list_leads {} db={} listing=failed leads={} last_good={}".format(
                name, entry["id"], len(listing or []), before))
            per_db[entry["id"]] = [dict(r, key=k, url=r.get("url") or "https://" + k)
                                   for k, r in sorted(cache.items()) if r.get("db") == entry["id"]]
            continue
        counts[entry["id"]] = len(listing)
        live = {ll.url_key(lead["url"]) for lead in listing}
        for gone in [k for k, r in cache.items() if r.get("db") == entry["id"] and k not in live]:
            del cache[gone]
        per_db[entry["id"]] = [{"key": ll.url_key(lead["url"]), "url": lead["url"], "listing_name": lead["name"]}
                               for lead in listing]
    for entry in registry:  # registry order: an earlier entry keeps a page, so its seeds never change when one is added
        per_db[entry["id"]] = [lead for lead in per_db[entry["id"]] if lead["key"] not in claimed]
        claimed.update(lead["key"] for lead in per_db[entry["id"]])
    # Round robin: one unread page per entry in turn, so no entry waits behind another's backlog.
    queues = {db: [lead for lead in leads
                   if not _verdict_fresh(cache.get(lead["key"]), today, source.rules, source.still_fresh)]
              for db, leads in per_db.items()}
    while req.left > 0 and any(queues.values()):
        for db, queue in queues.items():
            if not queue or req.left <= 0:
                continue
            lead = queue.pop(0)
            html = req.get(lead["url"])
            if html is None:
                continue
            verdict = source.judge(html, entries[db], lead.get("listing_name", ""))
            record = dict(source.stored(verdict), db=db, read_at=today.isoformat())
            if record.get("name"):  # a kept page keeps its link, so a failed listing still yields its seed
                record["url"] = lead["url"]
            cache[lead["key"]] = record
    leads = []
    for db, items in per_db.items():
        for lead in items:
            record = cache.get(lead["key"])
            leads.append({"id": str(len(leads)), "db": db, "url": lead["url"],
                          "verdict": record if record and record.get("db") == db else None})
    seeds, skipped = source.seeds_for(leads, entries)
    return len(leads), seeds, skipped


def read_award_db(req: Requests, state: Dict[str, Any], today: date,
                  registry: Optional[List[Dict[str, Any]]] = None) -> Read:
    """University award databases (``core/award_db``, configured by ``award_databases.json``)."""
    registry = load_award_registry() if registry is None else registry
    return read_page_registry(req, state, today, "award_db", registry, AWARD_SOURCE)


def read_hubs(req: Requests, state: Dict[str, Any], today: date,
              registry: Optional[List[Dict[str, Any]]] = None) -> Read:
    """Official programme hubs of organisers (``core/programme_hubs``, configured by ``programme_hubs.json``):
    seeds of every programme category (``core.programme_hubs.CATEGORIES``)."""
    registry = load_hub_registry() if registry is None else registry
    return read_page_registry(req, state, today, "hubs", registry, HUB_SOURCE)


def read_eu_cascade(req: Requests, state: Dict[str, Any], today: date) -> Read:
    """Open cascade-funding calls of EU projects (``core/eu_cascade``) from the Funding & Tenders portal's public
    search service: every page of the list is read (a missing page or a total that does not add up is a failed
    read, never a short list), each call judged from its own record (open, for companies, any field, with a page of
    its own) -> startup/founder and grant seeds. The portal page is only the list entry; the seed link is the
    organiser's call page named in the call."""
    calls: List[Dict[str, Any]] = []
    total = 0
    for page in range(1, ec.MAX_PAGES + 1):
        parsed = ec.parse_search(req.post(ec.SEARCH_URL.format(size=ec.PAGE_SIZE, page=page), ec.search_payload()) or "")
        if parsed is None:
            return None
        total, found = parsed
        calls += found
        if len(calls) >= total or not found:
            break
    if not total or len(calls) != total:
        return None  # an unread or partial list never retires a call
    verdicts = [ec.judge(call, today) for call in calls]
    seeds, skipped = ec.seeds_for(verdicts)
    return len(calls), seeds, skipped


READERS: Dict[str, Callable[[Requests, Dict[str, Any], date], Read]] = {
    "daad": read_daad, "emjm": read_emjm, "campusbourses": read_campusbourses, "award_db": read_award_db,
    "hubs": read_hubs, "eu_cascade": read_eu_cascade}


# --------------------------------------------------------------------------- coverage and writing
def known_seeds(seeds_dir: str) -> List[Dict[str, Any]]:
    """Seeds that already read a page: the hand seeds of every programme category and the other generated files."""
    from pipeline import benchmark_seeds
    seeds: List[Dict[str, Any]] = []
    for category in ("scholarships", "fellowships", "research", "grants", "startup", "internships", "open_source",
                     "community"):
        seeds += list(benchmark_seeds.existing_seeds(category))
    for path in glob.glob(os.path.join(seeds_dir, "*.json")):
        if os.path.basename(path).startswith("list_"):
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                seeds += [s for s in json.load(handle) if isinstance(s, dict)]
        except (OSError, ValueError):
            continue
    return seeds


def previous_seeds(seeds_dir: str, stem: str) -> List[Dict[str, Any]]:
    try:
        with open(os.path.join(seeds_dir, "list_{}.json".format(stem)), encoding="utf-8") as handle:
            return [s for s in json.load(handle) if isinstance(s, dict)]
    except (OSError, ValueError):
        return []


def run(source: str = "all", state_path: str = STATE_PATH, seeds_dir: str = SEEDS_DIR, today: Optional[date] = None,
        fetch: Optional[Fetch] = None, max_requests: int = 220, dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep, post: Optional[Post] = None, known: Optional[List[str]] = None,
        known_names: Optional[List[str]] = None,
        readers: Optional[Dict[str, Callable[[Requests, Dict[str, Any], date], Read]]] = None) -> Dict[str, Any]:
    """Read the asked sources (``readers`` overrides ``READERS``, e.g. an award registry in tests), keep every
    failed source's stored seeds, leave out seeds another seed already covers (same page; for award-database
    and hub seeds also the same programme name, since a hand seed may name it on another page) and write the seed
    files."""
    today = today or date.today()
    readers = dict(READERS, **(readers or {}))
    if fetch is None:
        from core import webfetch
        fetch = webfetch.fetch_page
    state = load_state(state_path)
    req = Requests(fetch, max_requests, sleep, post)
    names = list(ORIGINS) if source == "all" else [source]
    fresh: Dict[str, Dict[str, List[Dict]]] = {}
    report: Dict[str, Any] = {}
    for name in names:
        read = readers[name](req, state, today)
        before = state["sources"].get(name, {}).get("leads", 0)
        if read is None or ll.drop_is_sharp(before, read[0]):
            report[name] = {"outcome": "failed", "leads": read[0] if read else 0, "last_good": before}
            continue
        leads, seeds, skipped = read
        fresh[name] = seeds
        state["sources"].setdefault(name, {}).update(leads=leads, read_at=today.isoformat())
        report[name] = {"outcome": "ok", "leads": leads, "skipped": skipped}
    if known is None or known_names is None:
        existing = known_seeds(seeds_dir)
        known = [s.get("official_url") for s in existing if s.get("official_url")] if known is None else known
        known_names = [s.get("programme_name") for s in existing] if known_names is None else known_names
    taken_names = {ad.name_key(n) for n in known_names if n}
    out: Dict[str, List[Dict]] = {}
    for stem in STEMS:
        seeds = []
        for name, origin in ORIGINS.items():
            if name in fresh:
                seeds += fresh[name].get(stem, [])
            else:  # not read now (failed or not asked for): its seeds stay as they are
                seeds += [s for s in previous_seeds(seeds_dir, stem) if s.get("seed_origin") == origin]
        fresh_seeds, covered = ll.uncovered(seeds, known)
        named = [s for s in fresh_seeds if s.get("seed_origin") in NAMED_ORIGINS
                 and ad.name_key(s["programme_name"]) in taken_names]
        fresh_seeds = [s for s in fresh_seeds if s not in named]
        covered += len(named)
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
