"""NSF REU Site leads -> official-page seeds for the research collector.

Usage (from ``engine/``):
  python3 -m pipeline.reu_leads [--max-requests 600] [--max-confirm 150] [--dry-run] [--no-api]
      [--state PATH] [--seeds-dir DIR]

1. Refresh leads from NSF's public Award Search API (no key; 25 per page, polite delay, small cap). A lead is
   ``{award_id, title, institution, state, exp_date}`` (+ public programme URLs the abstract names). No PI names,
   emails or phones are read into any stored file. A refresh with an error, 0 leads or a sharp drop changes
   nothing.
2. Find each lead's own page with the existing pieces, no per-site code: a URL the abstract names, else the
   institution's site (domain from hints, or guessed and verified on its homepage) sitemap ranked by title words.
   A page is accepted only by ``core.reu_leads.confirm_site`` (``core.official_link.confirm`` + it says REU).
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

from core import official_link as ol  # noqa: E402
from core import reu_leads as rl  # noqa: E402
from core import robots  # noqa: E402
from pipeline import find_programmes as fp  # noqa: E402

STATE_PATH = os.path.join(ENGINE_ROOT, "data", "operations", "reu_leads.json")
SEEDS_DIR = fp.SEEDS_DIR
SEEDS_FILE = "reu_research.json"
RPP, MAX_PAGES, API_DELAY, MAX_RETRY_WAIT = 25, 40, 1.0, 20.0
PAGES_PER_LEAD = 3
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
            return state
    except (OSError, ValueError):
        pass
    return {"version": 1, "source": "nsf_awards_api", "leads": [], "domains": {}}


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
    state["leads"] = [held[k] for k in sorted(held) if held[k].get("exp_date", "") >= today.isoformat()]
    return {"added": added, "active": len(state["leads"]), "refresh_used": int(fresh is not None)}


# --------------------------------------------------------------------------- finding official pages
class Finder:
    def __init__(self, fetch: Fetch, budget: "fp.Budget", state: Dict[str, Any], today: date,
                 get: Callable[[str], bytes] = fp.http_get):
        self.fetch, self.budget, self.state, self.today, self.get = fetch, budget, state, today, get
        self.sitemaps: Dict[str, List[str]] = {}
        self.refused: Dict[str, int] = {}
        self.stats: Dict[str, int] = {}

    def count(self, key: str) -> None:
        self.stats[key] = self.stats.get(key, 0) + 1

    # one polite page read; returns (kind, html, final_url): kind ok | robots | failed | skipped
    def read(self, url: str) -> Tuple[str, str, str]:
        host = fp.host_of(url)
        if self.refused.get(host, 0) >= 2:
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

    def domain(self, lead: Dict) -> Optional[Dict]:
        inst = lead["institution"]
        key = " ".join(rl.name_words(inst))
        rec = self.state["domains"].get(key)
        if rec and (rec.get("domain") or str(rec.get("retry_after") or "") > self.today.isoformat()):
            return rec
        for other in self.state["leads"]:
            if other["institution"] == inst:
                dom = rl.domain_from_hints(other.get("hints") or [], inst)
                if dom:
                    rec = {"domain": dom, "host": dom, "basis": "abstract_url"}
                    self.state["domains"][key] = rec
                    return rec
        for dom in rl.domain_guesses(inst):
            kind, html, final = self.read("https://www.%s/" % dom)
            if kind == "skipped":
                return None
            if kind == "ok" and rl.homepage_matches(inst, html):
                rec = {"domain": ol.registrable(final) or dom, "host": fp.host_of(final), "basis": "guess_verified"}
                self.state["domains"][key] = rec
                return rec
        retry, _ = rl.next_retry("not_found", self.today)
        rec = {"domain": "", "retry_after": retry}
        self.state["domains"][key] = rec
        return rec

    def sitemap(self, host: str) -> List[str]:
        if host not in self.sitemaps:
            urls, _blocked = fp.sitemap_urls(host, self.budget, self.get, lambda u: robots.allowed(u)[0])
            self.sitemaps[host] = urls
        return self.sitemaps[host]

    def candidates(self, lead: Dict) -> Tuple[List[str], Optional[str]]:
        urls = list(lead.get("hints") or [])
        rec = self.domain(lead)
        dom = (rec or {}).get("domain") or None
        if dom and not urls:
            host = rec.get("host") or dom
            urls = rl.rank_urls(self.sitemap(host), lead["title"], lead["institution"], PAGES_PER_LEAD)
        return urls[:max(PAGES_PER_LEAD, rl.MAX_HINTS)], dom

    def resolve(self, lead: Dict) -> Optional[Dict]:
        """The lead's new ``official`` record, or None to leave it unchanged (budget or host refusals)."""
        urls, dom = self.candidates(lead)
        if not urls:
            outcome, detail = "no_candidate", {}
        else:
            kinds: List[str] = []
            outcome, detail = "", {}
            for url in urls:
                kind, html, final = self.read(url)
                kinds.append(kind)
                if kind == "ok":
                    ev = rl.confirm_site(html, lead, final, dom, self.today)
                    if ev:
                        return {"outcome": "confirmed", "url": ev["url"], "quote": ev["quote"],
                                "basis": ev["organiser_basis"], "checked_at": self.today.isoformat(),
                                **({"deadline": ev["deadline"]} if ev.get("deadline") else {})}
            if set(kinds) == {"skipped"}:
                return None
            if "ok" in kinds:
                outcome = "not_confirmed"
            elif "robots" in kinds and "failed" not in kinds:
                outcome = "robots_blocked"
            else:
                outcome = "fetch_failed"
        prev = lead.get("official")
        retry, fails = rl.next_retry(outcome, self.today, prev)
        rec = {"outcome": outcome, "checked_at": self.today.isoformat(), "retry_after": retry}
        if fails:
            rec["fail_count"] = fails
        return rec


def resolve_due(state: Dict[str, Any], finder: Finder, max_confirm: int) -> Dict[str, int]:
    order = sorted((l for l in state["leads"] if rl.due(l.get("official"), finder.today)),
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
        sleep: Callable[[float], None] = time.sleep, get: Callable[[str], bytes] = fp.http_get) -> Dict[str, Any]:
    today = today or date.today()
    if fetch is None:
        from core import webfetch
        fetch = webfetch.fetch_page
    state = load_state(state_path)
    fresh, api = (fetch_leads(today, get_json, sleep) if refresh else (None, {"pages": 0, "total": 0, "error": "skipped"}))
    merged = merge_leads(state, fresh, today)
    budget = fp.Budget(max_requests, sleep=sleep)
    finder = Finder(fetch, budget, state, today, get)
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
    ap.add_argument("--max-requests", type=int, default=600)
    ap.add_argument("--max-confirm", type=int, default=150)
    ap.add_argument("--no-api", action="store_true", help="skip the NSF refresh; work on stored leads")
    ap.add_argument("--dry-run", action="store_true", help="read and report, write nothing")
    a = ap.parse_args(argv)
    run(a.state, a.seeds_dir, refresh=not a.no_api, max_requests=a.max_requests, max_confirm=a.max_confirm,
        dry_run=a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
