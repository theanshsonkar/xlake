"""NSF REU Site leads -> official-page seeds for the research collector.

Usage (from ``engine/``):
  python3 -m pipeline.reu_leads [--max-requests 1500] [--max-confirm 300] [--dry-run] [--no-api]
      [--state PATH] [--seeds-dir DIR]

1. Refresh leads from NSF's public Award Search API (no key; 25 per page, polite delay, small cap). A lead is
   ``{award_id, title, institution, state, exp_date}`` (+ public programme URLs the abstract names). No PI names,
   emails or phones are read into any stored file. A refresh with an error, 0 leads or a sharp drop changes
   nothing.
2. Find each lead's own page with the existing pieces, no per-site code: a URL the abstract names, else the
   institution's site (domain from hints, from the award's ``org_host`` or guessed, verified on its homepage).
   On the department host (``org_host``), the hosts its NSF division suggests and the main host: REU-named
   sitemap URLs ranked by title words; then guesses that must land on themselves: ``<acronym>.<domain>`` and each
   host's ``/reu``. An REU page that is not this site (a department's REU list) adds its links ranked by title
   words, once. At most ``READS_PER_LEAD`` page reads per lead; a read cut short by the budget records nothing.
   A page is accepted only by ``core.reu_leads.confirm_site`` (``core.official_link.confirm`` + it says REU, or
   it cites this award's number on the institution's domain under an REU title).
   The NSF award page, and NSF's own REU directory (robots-disallowed, bot-challenged), are never used.
   A page a person reviewed (``data/operations/reu_pages.json``, kept by hand) is read before any search and is
   confirmed when it still carries the stored quote and speaks of an REU (``core.reu_leads.confirm_reviewed``).
3. Write ``data/operations/reu_leads.json`` (state, with the per-lead outcome) and
   ``generated_seeds/reu_research.json`` (finder-style seeds, ``seed_origin: nsf_reu_lead``). The research
   collector reads the page and decides open / closed / unverified from its own text; no date is invented here.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

ENGINE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ENGINE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_ROOT)

from core import deep_links as dl  # noqa: E402
from core import official_link as ol  # noqa: E402
from core import reu_leads as rl  # noqa: E402
from core import robots  # noqa: E402
from core import cc_discovery as cc  # noqa: E402
from pipeline import cc_discovery as pcc  # noqa: E402
from pipeline import find_programmes as fp  # noqa: E402
from pipeline.polite_reader import PoliteReader  # noqa: E402

STATE_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "reu_leads.json")
SEEDS_DIR = fp.SEEDS_DIR
SEEDS_FILE = "reu_research.json"
OTHER_SEEDS_FILES = ("research.json", "finder_research.json", "benchmark_research.json")   # loaded before ours
REVIEWED_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "reu_pages.json")   # kept by hand
RPP, MAX_PAGES, API_DELAY, MAX_RETRY_WAIT = 25, 40, 1.0, 20.0
PAGES_PER_LEAD = 3
READS_PER_LEAD = 8
SITEMAP_FILES = 25          # a university sitemap index often has 10-30 batches
SITEMAP_KEEP_DAYS = 30      # the REU-named URLs of a host's sitemap are kept this long in the state
MAX_KEPT_URLS = 200
REU_PATH = "/reu"
CC_ROOTS_PER_LEAD = 4
CC_KEEP_DAYS = 45           # an institution's site roots from the Common Crawl index are kept this long
CC_MAX_BLOCKS = 80          # an institution bigger than this (~240k pages) is not scanned
CC_MAX_READS = 200          # byte-range reads of the index per run
MAX_KEPT_ROOTS = 300
Fetch = Callable[[str], Tuple[Optional[int], str, str, Optional[str]]]
GetJson = Callable[[str], Tuple[Optional[int], str]]


# --------------------------------------------------------------------------- NSF API
def api_page_url(offset: int) -> str:
    q = {"keyword": '"REU Site"', "ActiveAwards": "true", "rpp": RPP, "offset": offset}
    return rl.API_URL + "?" + urllib.parse.urlencode(q)


def http_get_json(url: str) -> Tuple[Optional[int], str]:
    req = urllib.request.Request(url, headers={"User-Agent": robots.UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.status, r.read(8_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:  # noqa: BLE001
        return None, "%s" % type(e).__name__


def fetch_leads(today: date, get: GetJson = http_get_json, sleep: Callable[[float], None] = time.sleep,
                max_pages: int = MAX_PAGES) -> Tuple[Optional[List[Dict]], Dict[str, Any]]:
    """(leads or None on failure, stats). Backs off once on 429/503 (Retry-After is not exposed; fixed wait),
    stops at the first hard error: a partial list is never returned as complete."""
    leads: List[Dict] = []
    stats: Dict[str, Any] = {"pages": 0, "total": 0, "error": ""}
    offset = 0
    while stats["pages"] < max_pages:
        status, body = get(api_page_url(offset))
        if status in (429, 503):
            sleep(MAX_RETRY_WAIT)
            status, body = get(api_page_url(offset))
        if status != 200:
            stats["error"] = "http_%s" % status
            return None, stats
        try:
            page_leads, total = rl.parse_awards(json.loads(body), today)
        except (ValueError, TypeError) as exc:
            stats["error"] = "bad_response: %s" % str(exc)[:80]
            return None, stats
        stats["pages"] += 1
        stats["total"] = total
        leads.extend(page_leads)
        offset += RPP
        if offset >= total:
            break
        sleep(API_DELAY)
    else:
        stats["error"] = "page_cap"  # more pages than the cap: incomplete, never treated as complete
        return None, stats
    unique = {l["award_id"]: l for l in leads}
    return [unique[k] for k in sorted(unique)], stats


# --------------------------------------------------------------------------- state
def load_state(path: str = STATE_PATH) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as h:
            state = json.load(h)
        if isinstance(state, dict) and isinstance(state.get("leads"), list):
            state.setdefault("domains", {})
            state.setdefault("sitemaps", {})
            return state
    except (OSError, ValueError):
        pass
    return {"version": 1, "source": "nsf_awards_api", "leads": [], "domains": {}, "sitemaps": {}}


def load_reviewed(path: str = REVIEWED_PATH) -> Dict[str, Dict[str, Any]]:
    """The reviewed pages by award id (``{url, quote, found_on}``, optionally ``organiser``); {} without a file."""
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as h:
        return json.load(h)


def load_seeds(path: str) -> List[Dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as h:
        return json.load(h)


def domain_owners(state: Dict[str, Any]) -> Dict[str, set]:
    """domain -> the institutions whose own it is (the verified domains the finder kept)."""
    names = {" ".join(rl.name_words(l["institution"])): l["institution"] for l in state["leads"]}
    owners: Dict[str, set] = {}
    for key, rec in state["domains"].items():
        if rec.get("domain") and key in names:
            owners.setdefault(rec["domain"], set()).add(names[key])
    return owners


def _write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as h:
        json.dump(data, h, indent=1, sort_keys=True)
        h.write("\n")
    os.replace(tmp, path)


def merge_leads(state: Dict[str, Any], fresh: Optional[List[Dict]], today: date) -> Dict[str, int]:
    """Update ``state['leads']`` in place. Fresh fields win, the stored ``official`` record stays. Leads missing
    from a good refresh are kept (not-returned is not ended); only an end date in the past drops a lead.
    ``fresh`` None (failed refresh) only drops ended awards."""
    held = {l["award_id"]: l for l in state["leads"]}
    prev_active = sum(1 for l in held.values() if l.get("exp_date", "") >= today.isoformat())
    added = 0
    if fresh is not None and rl.drop_is_sharp(prev_active, len(fresh)):
        fresh = None
    for lead in fresh or []:
        old = held.get(lead["award_id"])
        if old is None:
            held[lead["award_id"]] = dict(lead)
            added += 1
        else:
            old.update({k: lead[k] for k in ("title", "institution", "state", "exp_date", "hints")})
            old.update({k: lead[k] for k in ("org_host", "division") if lead.get(k)})
    state["leads"] = [held[k] for k in sorted(held) if held[k].get("exp_date", "") >= today.isoformat()]
    return {"added": added, "active": len(state["leads"]), "refresh_used": int(fresh is not None)}


# --------------------------------------------------------------------------- Common Crawl URL index
class CCIndex:
    """The pages Common Crawl's latest crawl holds for one institution domain and all its subdomains
    (``*.clemson.edu``): an index of URLs, read with byte ranges of its files (``core.cc_discovery``), never a
    source of facts. It finds the department and centre hosts (``cecas.clemson.edu/hcore/``) a sitemap of the main
    host does not list. The block list (``cluster.idx``, ~100 MB) is loaded on first use; at most ``max_reads``
    range reads per run, at least ``pcc.INDEX_DELAY`` apart. ``urls`` returns None when the index cannot be read."""

    def __init__(self, get_range: Optional[Callable[[str, int, int], bytes]] = None, max_reads: int = CC_MAX_READS,
                 sleep: Callable[[float], None] = time.sleep, crawl: Optional[str] = None):
        self.get_range = get_range or (lambda url, offset, length: pcc.http_range(url, offset, length, sleep=sleep))
        self.max_reads, self.sleep, self.crawl = max_reads, sleep, crawl
        self.reads, self.failed, self.exhausted = 0, False, False
        self.blocks: Optional[List[Tuple[str, str, int, int]]] = None

    def _ready(self) -> bool:
        if self.blocks is None and not self.failed:
            try:
                self.crawl = self.crawl or pcc.latest_crawl({})
                self.blocks = pcc.load_cluster(self.crawl, self.get_range) if self.crawl else None
            except Exception:  # noqa: BLE001
                self.blocks = None
            self.failed = not self.blocks
        return bool(self.blocks)

    def urls(self, domain: str) -> Optional[List[str]]:
        if not domain or not self._ready():
            return None
        blocks = self.blocks or []
        start, end = cc.surt_range(domain)
        lo, hi = cc.blocks_for([b[0] for b in blocks], start, end)
        if hi - lo > CC_MAX_BLOCKS:
            return []  # too big to scan: the index is not used for it (other sources still are)
        reads = cc.range_requests(blocks, lo, hi)
        if self.reads + len(reads) > self.max_reads:
            self.exhausted = True
            return None
        out: List[str] = []
        for name, offset, length, _a, _b in reads:
            if self.reads:
                self.sleep(pcc.INDEX_DELAY)
            self.reads += 1
            try:
                data = self.get_range(cc.INDEX_DIR.format(crawl=self.crawl) + name, offset, length)
            except Exception:  # noqa: BLE001
                return None  # a partial index read is no read
            out += cc.parse_cdx_lines(cc.gunzip_members(data), start, end)
        return out


# --------------------------------------------------------------------------- finding official pages
class Finder(PoliteReader):
    def __init__(self, fetch: Fetch, budget: "fp.Budget", state: Dict[str, Any], today: date,
                 get: Callable[[str], bytes] = fp.http_get, allowed: Optional[Callable[[str], bool]] = None,
                 cc_index: Optional[CCIndex] = None, reviewed: Optional[Dict[str, Dict[str, Any]]] = None):
        def recorded(url: str) -> Tuple[Optional[int], str, str, Optional[str]]:
            result = fetch(url)
            self.last_status = result[0]
            return result
        super().__init__(recorded, budget, get, allowed, sitemap_files=SITEMAP_FILES, sitemap_keep=rl.is_reu_path)
        self.state, self.today, self.cc_index = state, today, cc_index
        self.reviewed = reviewed or {}
        self.last_status: Optional[int] = None
        self.unread = ""  # why the institution's site or index could not be read for the current lead
        self.state.setdefault("sitemaps", {})
        self.state.setdefault("cc", {})
        self.stats: Dict[str, int] = {}
        self.probes: set = set()  # guessed REU paths: a missing one is no candidate, not a failed read

    def count(self, key: str) -> None:
        self.stats[key] = self.stats.get(key, 0) + 1

    def domain(self, lead: Dict) -> Optional[Dict]:
        inst = lead["institution"]
        key = " ".join(rl.name_words(inst))
        rec = self.state["domains"].get(key)
        hosted = [d for d in (ol.registrable(o["org_host"]) for o in self.state["leads"]
                              if o["institution"] == inst and o.get("org_host")) if d]
        hosted = sorted(set(hosted), key=lambda d: (-hosted.count(d), d))  # the most common first
        current = int((rec or {}).get("v") or 1) >= rl.FINDER_VERSION
        if rec and rec.get("domain") and (current or rec.get("basis") != "guess_verified" or not hosted
                                          or rec["domain"] in hosted):
            return rec  # (an older guess that the award's own hosts contradict is resolved again)
        if rec and not rec.get("domain") and current and str(rec.get("retry_after") or "") > self.today.isoformat():
            return rec
        for other in self.state["leads"]:
            if other["institution"] == inst:
                dom = rl.domain_from_hints(other.get("hints") or [], inst)
                if dom:
                    rec = {"domain": dom, "host": dom, "basis": "abstract_url"}
                    self.state["domains"][key] = rec
                    return rec
        # The award's own institution host (from the PI address host), verified on the domain's homepage;
        # then guesses, whose homepage must carry the name in its own title.
        unread: List[str] = []
        for dom in list(dict.fromkeys(hosted + rl.domain_guesses(inst))):
            kind, html, final = self.read("https://www.%s/" % dom)
            if kind == "skipped":
                return None
            if kind == "ok" and rl.homepage_matches(inst, html, head_only=dom not in hosted):
                rec = {"domain": ol.registrable(final) or dom, "host": fp.host_of(final),
                       "basis": "org_host_verified" if dom in hosted else "guess_verified", "v": rl.FINDER_VERSION}
                self.state["domains"][key] = rec
                return rec
            if kind != "ok" and dom in hosted:
                unread.append(kind)
        if unread:
            # The award's own institution host could not be read (blocked or down): its domain is unknown, never
            # "not found". It is used for this run only (the site's own pages must still confirm) and verified later.
            return {"domain": hosted[0], "host": "www." + hosted[0], "basis": "org_host_unread",
                    "unread": "robots" if set(unread) == {"robots"} else "failed"}
        retry, _ = rl.next_retry("not_found", self.today)
        rec = {"domain": "", "retry_after": retry, "v": rl.FINDER_VERSION}
        self.state["domains"][key] = rec
        return rec

    def reu_urls(self, host: str) -> List[str]:
        """The REU-named page URLs of a host's sitemap (``core.reu_leads.is_reu_path``). Kept in the state for
        ``SITEMAP_KEEP_DAYS`` so later runs share one sitemap read; an empty result (a failed read, or no REU-named
        URL) is not kept (within a run ``PoliteReader.sitemap`` reads a host once)."""
        held = self.state["sitemaps"].get(host)
        if held and (date.fromisoformat(held["checked"]) - self.today).days > -SITEMAP_KEEP_DAYS:
            return list(held["urls"])
        listed = self.sitemap(host)
        urls = sorted({u for u in listed if rl.is_reu_path(u)})[:MAX_KEPT_URLS]
        if listed:
            self.state["sitemaps"][host] = {"checked": self.today.isoformat(), "urls": urls}
        return urls

    def cc_roots(self, lead: Dict, dom: str) -> Optional[List[str]]:
        """The REU site roots (``core.reu_leads.site_root``) of the institution's pages in the Common Crawl index,
        for the markers of every lead of the institution. Kept in the state for ``CC_KEEP_DAYS`` (one index read
        serves all of an institution's leads); None when the index could not be read (unknown, not empty)."""
        markers = sorted({m for o in self.state["leads"] if o["institution"] == lead["institution"]
                          for m in rl.site_markers(o["title"])})
        held = self.state["cc"].get(dom)
        if held and (date.fromisoformat(held["checked"]) - self.today).days > -CC_KEEP_DAYS \
                and set(markers) <= set(held.get("markers") or []):
            return list(held["roots"])
        if self.cc_index is None:
            return []  # the index is not used in this run
        urls = self.cc_index.urls(dom)
        if urls is None:
            return None
        roots = sorted({r for r in (rl.site_root(u, markers) for u in urls) if r})[:MAX_KEPT_ROOTS]
        self.state["cc"][dom] = {"checked": self.today.isoformat(), "crawl": self.cc_index.crawl or "",
                                 "markers": markers, "roots": roots}
        return roots

    def candidates(self, lead: Dict) -> Tuple[List[str], Optional[str]]:
        """(URLs to read, best first, the institution's domain): hints, the institution's REU site roots from the
        Common Crawl index ranked for this lead (``core.reu_leads.rank_roots``), the ranked sitemap URLs of each
        site host (``core.reu_leads.site_hosts``), then the guesses (``self.probes``)."""
        urls = list(lead.get("hints") or [])[:rl.MAX_HINTS]
        rec = self.domain(lead)
        dom = (rec or {}).get("domain") or None
        self.unread = (rec or {}).get("unread", "")
        probes: List[str] = []
        if dom:
            roots = self.cc_roots(lead, dom)
            if roots is None:
                self.unread = self.unread or ("cc_budget" if self.cc_index and self.cc_index.exhausted else "cc")
            urls += rl.rank_roots(roots or [], lead, dom, CC_ROOTS_PER_LEAD)
            # a host named for the site's acronym, then each site host's /reu path
            probes += ["https://%s.%s/" % (acronym, dom) for acronym in rl.title_acronyms(lead["title"])]
            for host in rl.site_hosts(lead, dom, rec.get("host")):
                urls += rl.rank_urls(self.reu_urls(host), lead["title"], lead["institution"], PAGES_PER_LEAD)
                probes.append("https://%s%s" % (host, REU_PATH))
        self.probes.update(probes)
        return list(dict.fromkeys(urls + probes)), dom

    def recheck(self, lead: Dict) -> Optional[bool]:
        """Judge a confirmed lead's own page under the current rules: True (still confirmed; the record is marked
        with the current version), False (read and refused), None (not read: failed, blocked or out of budget)."""
        official = lead["official"]
        kind, html, final = self.read(official["url"])
        if kind != "ok":
            return None
        if official.get("basis") == rl.REVIEWED_BASIS:
            entry = self.reviewed.get(lead["award_id"]) or official
            ok = rl.confirm_reviewed(html, entry, final, self.today)
        else:
            dom = (self.domain(lead) or {}).get("domain") or ol.registrable(final)
            ok = rl.confirm_site(html, lead, final, dom, self.today)
        if not ok:
            return False
        official.update({"checked_at": self.today.isoformat(), "v": rl.FINDER_VERSION,
                         "fit": rl.title_fit(html, lead)})
        return True

    def _confirmed(self, ev: Dict[str, Any], lead: Dict, html: str) -> Dict[str, Any]:
        return {"outcome": "confirmed", "url": ev["url"], "quote": ev["quote"], "basis": ev["organiser_basis"],
                "fit": rl.title_fit(html, lead), "checked_at": self.today.isoformat(), "v": rl.FINDER_VERSION,
                **({"deadline": ev["deadline"]} if ev.get("deadline") else {})}

    def read_reviewed(self, lead: Dict, entry: Dict) -> Tuple[str, Optional[Dict]]:
        """(kind of the read, the confirmed record or None when the page no longer carries the quote)."""
        kind, html, final = self.read(entry["url"])
        ev = rl.confirm_reviewed(html, entry, final, self.today) if kind == "ok" else None
        return kind, self._confirmed(ev, lead, html) if ev else None

    def _unknown_or(self, outcome: str) -> str:
        """``outcome`` ("no page") only when the institution's site and index were read; a blocked or failed read
        of either is unknown: robots_blocked or fetch_failed (retried with backoff), never no_candidate."""
        return {"robots": "robots_blocked", "failed": "fetch_failed", "cc": "fetch_failed"}.get(self.unread, outcome)

    def resolve(self, lead: Dict) -> Optional[Dict]:
        """The lead's new ``official`` record, or None to leave it unchanged (budget or host refusals). A reviewed
        page is taken before any search; a failed read of it keeps the last record, a missing quote falls back to
        the search."""
        entry = self.reviewed.get(lead["award_id"])
        missed = ""
        if entry:
            kind, rec = self.read_reviewed(lead, entry)
            if rec:
                return rec
            if kind == "ok":
                missed = entry["url"]
            elif lead.get("official") or kind == "skipped":
                return None
        record = self.search(lead)
        if record and missed and record["outcome"] != "confirmed":
            record["reviewed_miss"] = missed
        return record

    def search(self, lead: Dict) -> Optional[Dict]:
        """``resolve`` without a reviewed page: find the site's own page and judge it."""
        urls, dom = self.candidates(lead)
        if not urls:
            if self.budget.left <= 0 or self.unread == "cc_budget":
                return None  # a budget ran out while finding the domain, index or sitemap: nothing was judged
            outcome = self._unknown_or("no_candidate")
        else:
            kinds: List[str] = []
            outcome = ""
            queue, read, expanded = list(urls), set(), False
            while queue and len(kinds) < READS_PER_LEAD:
                url = queue.pop(0)
                if fp.url_key(url) in read:
                    continue
                read.add(fp.url_key(url))
                kind, html, final = self.read(url)
                read.add(fp.url_key(final))
                refused = kind == "failed" and self.last_status is not None and self.last_status not in (404, 410)
                if url in self.probes and not refused and (kind == "failed" or not rl.probe_landed(url, final)):
                    kinds.append("missing")  # a guessed path that does not exist, or redirects elsewhere
                    continue
                kinds.append(kind)
                if kind != "ok":
                    continue
                ev = rl.confirm_site(html, lead, final, dom, self.today)
                page_of = {ev["url"]: html} if ev else {}
                deeper = rl.named_link(dl.extract_anchors(html, final), lead, dom, final) if ev else None
                if deeper and fp.url_key(deeper) not in read and len(kinds) < READS_PER_LEAD:
                    # the page names the site and links to a page named for it (a list of programmes): prefer it
                    read.add(fp.url_key(deeper))
                    k2, h2, f2 = self.read(deeper)
                    kinds.append(k2)
                    better = rl.confirm_site(h2, lead, f2, dom, self.today) if k2 == "ok" else None
                    if better:
                        ev, page_of[better["url"]] = better, h2
                if ev:
                    return self._confirmed(ev, lead, page_of.get(ev["url"], html))
                if not expanded and rl.is_reu_page(html):
                    # An REU page that is not this site's (a department's REU list): follow its links once.
                    links = rl.rank_links(dl.extract_anchors(html, final), lead, dom, PAGES_PER_LEAD)
                    queue = [u for u in links if fp.url_key(u) not in read] + queue
                    expanded = expanded or bool(links)
            if "skipped" in kinds and self.budget.left <= 0:
                return None  # the run's budget cut the read short: a partial read judges nothing
            if set(kinds) == {"skipped"}:
                return None
            if set(kinds) <= {"missing"}:
                if self.unread == "cc_budget":
                    return None
                outcome = self._unknown_or("no_candidate")  # only guessed paths, and none exists
            elif "ok" in kinds:
                outcome = "not_confirmed"
            elif "robots" in kinds and "failed" not in kinds:
                outcome = "robots_blocked"
            else:
                outcome = "fetch_failed"
        prev = lead.get("official")
        retry, fails = rl.next_retry(outcome, self.today, prev)
        rec = {"outcome": outcome, "checked_at": self.today.isoformat(), "retry_after": retry,
               "v": rl.FINDER_VERSION}
        if fails:
            rec["fail_count"] = fails
        return rec


def resolve_due(state: Dict[str, Any], finder: Finder, max_confirm: int) -> Dict[str, int]:
    v = rl.FINDER_VERSION
    order = sorted((l for l in state["leads"] if rl.due(l.get("official"), finder.today, v)
                    or rl.needs_recheck(l.get("official"), v)
                    or rl.review_pending(l.get("official"), finder.reviewed.get(l["award_id"]))),
                   key=lambda l: (not rl.review_pending(l.get("official"), finder.reviewed.get(l["award_id"])),
                                  bool(l.get("official")), (l.get("official") or {}).get("checked_at", ""),
                                  not l.get("hints"), l["award_id"]))
    confirmed = 0
    out = {"due": len(order), "confirmed": 0, "not_confirmed": 0, "no_candidate": 0, "fetch_failed": 0,
           "robots_blocked": 0, "deferred": 0, "rechecked_kept": 0, "rechecked_refused": 0}
    for lead in order:
        if confirmed >= max_confirm or finder.budget.left <= 0:
            out["deferred"] += 1
            continue
        if rl.needs_recheck(lead.get("official"), v):
            kept = finder.recheck(lead)
            if kept is not False:
                out["rechecked_kept" if kept else "deferred"] += 1
                continue  # still confirmed, or its page could not be read (a failed read changes nothing)
            out["rechecked_refused"] += 1  # read and refused by the current rules: look for the site's page again
        rec = finder.resolve(lead)
        if rec is None:
            out["deferred"] += 1
            continue
        lead["official"] = rec
        out[rec["outcome"]] += 1
        confirmed += rec["outcome"] == "confirmed"
    return out


# --------------------------------------------------------------------------- run
def run(state_path: str = STATE_PATH, seeds_dir: str = SEEDS_DIR, today: Optional[date] = None,
        get_json: GetJson = http_get_json, fetch: Optional[Fetch] = None, refresh: bool = True,
        max_requests: int = 600, max_confirm: int = 150, dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep, get: Callable[[str], bytes] = fp.http_get,
        allowed: Optional[Callable[[str], bool]] = None, cc_index: Optional[CCIndex] = None,
        reviewed_path: str = REVIEWED_PATH) -> Dict[str, Any]:
    today = today or date.today()
    if fetch is None:
        from core import webfetch
        fetch = webfetch.fetch_page
    state = load_state(state_path)
    fresh, api = (fetch_leads(today, get_json, sleep) if refresh else (None, {"pages": 0, "total": 0, "error": "skipped"}))
    merged = merge_leads(state, fresh, today)
    budget = fp.Budget(max_requests, sleep=sleep)
    reviewed = load_reviewed(reviewed_path)
    finder = Finder(fetch, budget, state, today, get, allowed, cc_index, reviewed)
    resolved = resolve_due(state, finder, max_confirm)
    taken = [s.get("official_url") for name in OTHER_SEEDS_FILES
             for s in load_seeds(os.path.join(seeds_dir, name))]
    seeds = rl.build_seeds(state["leads"], today, load_seeds(os.path.join(seeds_dir, SEEDS_FILE)),
                           domain_owners(state), reviewed, taken)
    if not dry_run:
        _write_json(state_path, state)
        _write_json(os.path.join(seeds_dir, SEEDS_FILE), seeds)
    summary = {"api": api, "merge": merged, "resolve": resolved, "seeds": len(seeds),
               "requests_used": max_requests - budget.left,
               "cc_reads": cc_index.reads if cc_index else 0, "cc_failed": bool(cc_index and cc_index.failed)}
    print("reu_leads api_pages=%s api_total=%s api_error=%s active_leads=%s added=%s refresh_used=%s" % (
        api["pages"], api["total"], api["error"] or "none", merged["active"], merged["added"], merged["refresh_used"]))
    print("reu_leads " + " ".join("%s=%s" % kv for kv in resolved.items()) +
          " seeds=%d requests=%d cc_reads=%d cc_failed=%d" % (len(seeds), summary["requests_used"],
                                                              summary["cc_reads"], summary["cc_failed"]))
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state", default=STATE_PATH)
    ap.add_argument("--seeds-dir", default=SEEDS_DIR)
    ap.add_argument("--max-requests", type=int, default=1500)
    ap.add_argument("--max-confirm", type=int, default=300)
    ap.add_argument("--no-api", action="store_true", help="skip the NSF refresh; work on stored leads")
    ap.add_argument("--cc-reads", type=int, default=CC_MAX_READS,
                    help="Common Crawl index range reads per run (0: do not use the index)")
    ap.add_argument("--dry-run", action="store_true", help="read and report, write nothing")
    a = ap.parse_args(argv)
    run(a.state, a.seeds_dir, refresh=not a.no_api, max_requests=a.max_requests, max_confirm=a.max_confirm,
        dry_run=a.dry_run, cc_index=CCIndex(max_reads=a.cc_reads) if a.cc_reads > 0 else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
