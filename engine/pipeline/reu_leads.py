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
from pipeline import find_programmes as fp  # noqa: E402
from pipeline.polite_reader import PoliteReader  # noqa: E402

STATE_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "reu_leads.json")
SEEDS_DIR = fp.SEEDS_DIR
SEEDS_FILE = "reu_research.json"
RPP, MAX_PAGES, API_DELAY, MAX_RETRY_WAIT = 25, 40, 1.0, 20.0
PAGES_PER_LEAD = 3
READS_PER_LEAD = 8
SITEMAP_FILES = 25          # a university sitemap index often has 10-30 batches
SITEMAP_KEEP_DAYS = 30      # the REU-named URLs of a host's sitemap are kept this long in the state
MAX_KEPT_URLS = 200
REU_PATH = "/reu"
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


# --------------------------------------------------------------------------- finding official pages
class Finder(PoliteReader):
    def __init__(self, fetch: Fetch, budget: "fp.Budget", state: Dict[str, Any], today: date,
                 get: Callable[[str], bytes] = fp.http_get, allowed: Optional[Callable[[str], bool]] = None):
        super().__init__(fetch, budget, get, allowed, sitemap_files=SITEMAP_FILES, sitemap_keep=rl.is_reu_path)
        self.state, self.today = state, today
        self.state.setdefault("sitemaps", {})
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
        for dom in list(dict.fromkeys(hosted + rl.domain_guesses(inst))):
            kind, html, final = self.read("https://www.%s/" % dom)
            if kind == "skipped":
                return None
            if kind == "ok" and rl.homepage_matches(inst, html, head_only=dom not in hosted):
                rec = {"domain": ol.registrable(final) or dom, "host": fp.host_of(final),
                       "basis": "org_host_verified" if dom in hosted else "guess_verified", "v": rl.FINDER_VERSION}
                self.state["domains"][key] = rec
                return rec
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

    def candidates(self, lead: Dict) -> Tuple[List[str], Optional[str]]:
        """(URLs to read, best first, the institution's domain): hints, the ranked sitemap URLs of each site host
        (``core.reu_leads.site_hosts``), then the guesses (``self.probes``)."""
        urls = list(lead.get("hints") or [])[:rl.MAX_HINTS]
        rec = self.domain(lead)
        dom = (rec or {}).get("domain") or None
        probes: List[str] = []
        if dom:
            # a host named for the site's acronym, then each site host's /reu path
            probes += ["https://%s.%s/" % (acronym, dom) for acronym in rl.title_acronyms(lead["title"])]
            for host in rl.site_hosts(lead, dom, rec.get("host")):
                urls += rl.rank_urls(self.reu_urls(host), lead["title"], lead["institution"], PAGES_PER_LEAD)
                probes.append("https://%s%s" % (host, REU_PATH))
        self.probes.update(probes)
        return list(dict.fromkeys(urls + probes)), dom

    def resolve(self, lead: Dict) -> Optional[Dict]:
        """The lead's new ``official`` record, or None to leave it unchanged (budget or host refusals)."""
        urls, dom = self.candidates(lead)
        if not urls:
            if self.budget.left <= 0:
                return None  # the budget ran out while finding the domain or sitemap: nothing was judged
            outcome, detail = "no_candidate", {}
        else:
            kinds: List[str] = []
            outcome, detail = "", {}
            queue, read, expanded = list(urls), set(), False
            while queue and len(kinds) < READS_PER_LEAD:
                url = queue.pop(0)
                if fp.url_key(url) in read:
                    continue
                read.add(fp.url_key(url))
                kind, html, final = self.read(url)
                read.add(fp.url_key(final))
                if url in self.probes and (kind == "failed" or not rl.probe_landed(url, final)):
                    kinds.append("missing")  # a guessed path that does not exist, or redirects elsewhere
                    continue
                kinds.append(kind)
                if kind != "ok":
                    continue
                ev = rl.confirm_site(html, lead, final, dom, self.today)
                deeper = rl.named_link(dl.extract_anchors(html, final), lead, dom, final) if ev else None
                if deeper and fp.url_key(deeper) not in read and len(kinds) < READS_PER_LEAD:
                    # the page names the site and links to a page named for it (a list of programmes): prefer it
                    read.add(fp.url_key(deeper))
                    k2, h2, f2 = self.read(deeper)
                    kinds.append(k2)
                    ev = (rl.confirm_site(h2, lead, f2, dom, self.today) if k2 == "ok" else None) or ev
                if ev:
                    return {"outcome": "confirmed", "url": ev["url"], "quote": ev["quote"],
                            "basis": ev["organiser_basis"], "checked_at": self.today.isoformat(),
                            "v": rl.FINDER_VERSION, **({"deadline": ev["deadline"]} if ev.get("deadline") else {})}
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
                outcome = "no_candidate"  # only guessed paths, and none exists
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
    order = sorted((l for l in state["leads"] if rl.due(l.get("official"), finder.today, rl.FINDER_VERSION)),
                   key=lambda l: (bool(l.get("official")), (l.get("official") or {}).get("checked_at", ""),
                                  not l.get("hints"), l["award_id"]))
    confirmed = 0
    out = {"due": len(order), "confirmed": 0, "not_confirmed": 0, "no_candidate": 0, "fetch_failed": 0,
           "robots_blocked": 0, "deferred": 0}
    for lead in order:
        if confirmed >= max_confirm or finder.budget.left <= 0:
            out["deferred"] += 1
            continue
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
        allowed: Optional[Callable[[str], bool]] = None) -> Dict[str, Any]:
    today = today or date.today()
    if fetch is None:
        from core import webfetch
        fetch = webfetch.fetch_page
    state = load_state(state_path)
    fresh, api = (fetch_leads(today, get_json, sleep) if refresh else (None, {"pages": 0, "total": 0, "error": "skipped"}))
    merged = merge_leads(state, fresh, today)
    budget = fp.Budget(max_requests, sleep=sleep)
    finder = Finder(fetch, budget, state, today, get, allowed)
    resolved = resolve_due(state, finder, max_confirm)
    seeds = rl.build_seeds(state["leads"], today)
    if not dry_run:
        _write_json(state_path, state)
        _write_json(os.path.join(seeds_dir, SEEDS_FILE), seeds)
    summary = {"api": api, "merge": merged, "resolve": resolved, "seeds": len(seeds),
               "requests_used": max_requests - budget.left}
    print("reu_leads api_pages=%s api_total=%s api_error=%s active_leads=%s added=%s refresh_used=%s" % (
        api["pages"], api["total"], api["error"] or "none", merged["active"], merged["added"], merged["refresh_used"]))
    print("reu_leads " + " ".join("%s=%s" % kv for kv in resolved.items()) +
          " seeds=%d requests=%d" % (len(seeds), summary["requests_used"]))
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state", default=STATE_PATH)
    ap.add_argument("--seeds-dir", default=SEEDS_DIR)
    ap.add_argument("--max-requests", type=int, default=1500)
    ap.add_argument("--max-confirm", type=int, default=300)
    ap.add_argument("--no-api", action="store_true", help="skip the NSF refresh; work on stored leads")
    ap.add_argument("--dry-run", action="store_true", help="read and report, write nothing")
    a = ap.parse_args(argv)
    run(a.state, a.seeds_dir, refresh=not a.no_api, max_requests=a.max_requests, max_confirm=a.max_confirm,
        dry_run=a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
