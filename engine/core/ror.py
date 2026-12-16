"""Universities and research institutes from ROR (Research Organization Registry, CC0, no key). Pure logic.

``parse_org`` turns one ROR v2 record into ``{ror, name, cc, host, score, kind}`` (the organisation's own website
host; Wikipedia and other non-website links are never used). ``merge_country`` replaces one country's institutions
only after a complete read of that country (a partial or failed read keeps the stored list). ``pick_hosts`` chooses
the hosts a run scans: never-scanned hosts first by score, then the hosts whose rescan is due, spread over the
countries in turn. ``scan_record`` is the per-host state transition after one scan.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

API_URL = "https://api.ror.org/v2/organizations"
PAGE_SIZE = 20  # ROR v2 pages are fixed at 20 records
MAX_PAGE = 500  # ROR serves at most 10,000 results per query
DEFAULT_TYPES = ("education", "facility")
# A research facility (lab, hospital, field station ...) is kept only when it is a named institute with a Wikidata
# entry; universities and colleges (type education) are all kept.
FACILITY_NAME = re.compile(r"\b(?:institute|institut|instituto|istituto|centre|center|laborator|observatory|"
                           r"research)\w*", re.I)
UNIVERSITY_NAME = re.compile(r"universit|institute of (?:technology|science)|\bIIT\b|\bIISER\b|\bNIT\b|"
                             r"polytechnic|hochschule|école|ecole|graduate school", re.I)
# Research-intensive names (IITs, IISc, IISERs, institutes of technology/science, research universities).
RESEARCH_NAME = re.compile(r"institute of (?:technology|science)|science education and research|research|"
                           r"technolog(?:y|ical) university|\bIIT\b|\bIISER\b", re.I)
GENERIC_HOSTS = ("wikipedia.org", "facebook.com", "linkedin.com", "twitter.com", "x.com", "google.com",
                 "youtube.com", "instagram.com", "blogspot.com", "wordpress.com", "sites.google.com")
# Scan outcomes -> days until the host is due again. A blocked or failed scan finds nothing and closes nothing.
RESCAN_DAYS = {"ok": 120, "empty": 180, "blocked": 30, "failed": 7}
MAX_FAILED_DAYS = 60
# A complete country read must cover nearly all of the results ROR reported (records can move between pages).
COMPLETE_RATIO = 0.95


def site_host(url: Any) -> str:
    try:
        host = (urllib.parse.urlsplit(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _generic(host: str) -> bool:
    return any(host == g or host.endswith("." + g) for g in GENERIC_HOSTS)


def parse_org(item: Any, types: Iterable[str] = DEFAULT_TYPES) -> Optional[Dict[str, Any]]:
    """One ROR v2 record -> institution, or None (inactive, other type, no own website host)."""
    if not isinstance(item, dict) or item.get("status") != "active":
        return None
    kinds = [t for t in (item.get("types") or []) if t in set(types)]
    if not kinds:
        return None
    kind = "education" if "education" in kinds else kinds[0]
    names = item.get("names") or []
    name = next((n.get("value") for n in names if "ror_display" in (n.get("types") or [])), None) or (
        names[0].get("value") if names else None)
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name:
        return None
    ext = {e.get("type") for e in (item.get("external_ids") or []) if isinstance(e, dict)}
    if kind != "education" and not ("wikidata" in ext and FACILITY_NAME.search(name)):
        return None
    host, url = "", ""
    for link in item.get("links") or []:
        if isinstance(link, dict) and link.get("type") == "website":
            host = site_host(link.get("value"))
            if host:
                p = urllib.parse.urlsplit(str(link.get("value")).strip())
                url = "https://{}/".format((p.hostname or host).lower())  # the website's own host (www kept)
                break
    if not host:
        doms = [d for d in (item.get("domains") or []) if isinstance(d, str) and d]
        host = site_host("https://" + doms[0]) if doms else ""
        url = "https://{}/".format(host) if host else ""
    if not host or "." not in host or _generic(host):
        return None
    locs = item.get("locations") or []
    cc = ""
    if locs and isinstance(locs[0], dict):
        cc = str((locs[0].get("geonames_details") or {}).get("country_code") or "").upper()
    rels = [r for r in (item.get("relationships") or []) if isinstance(r, dict)]
    children = sum(1 for r in rels if r.get("type") == "child")
    has_parent = any(r.get("type") == "parent" for r in rels)
    # Registry footprint (Wikidata, ISNI, a Crossref Funder id) marks established, research-active institutions.
    score = min(children, 5) + 2 * ("wikidata" in ext) + 2 * ("isni" in ext) + 2 * ("fundref" in ext)
    score += 3 * bool(UNIVERSITY_NAME.search(name)) + bool(RESEARCH_NAME.search(name))
    score += 1 if kind == "education" else 0
    score -= 2 if has_parent else 0
    rid = str(item.get("id") or "").rsplit("/", 1)[-1]
    return {"ror": rid, "name": name[:160], "cc": cc, "host": host, "url": url, "score": score, "kind": kind}


def parse_page(payload: Any, types: Iterable[str] = DEFAULT_TYPES) -> Tuple[List[Dict[str, Any]], int, int]:
    """(institutions, records on the page, number_of_results) of one API page."""
    if not isinstance(payload, dict):
        return [], 0, 0
    items = payload.get("items") or []
    orgs = [o for o in (parse_org(i, types) for i in items) if o]
    return orgs, len(items), int(payload.get("number_of_results") or 0)


def page_url(cc: str, page: int, kind: str) -> str:
    """One API page of one country and one type (the caller reads each type separately)."""
    return API_URL + "?" + urllib.parse.urlencode(
        {"filter": "types:{},country.country_code:{},status:active".format(kind, cc.upper()), "page": page})


def is_complete(read: int, reported: int) -> bool:
    return reported > 0 and read >= COMPLETE_RATIO * min(reported, PAGE_SIZE * MAX_PAGE)


def merge_country(registry: Dict[str, Any], cc: str, orgs: List[Dict[str, Any]], today: date) -> Dict[str, Any]:
    """Replace country ``cc``'s institutions with a complete fresh read; one entry per host (best score)."""
    best: Dict[str, Dict[str, Any]] = {}
    for o in orgs:
        if o.get("cc") != cc.upper():  # a record located elsewhere is that country's, read with it
            continue
        cur = best.get(o["host"])
        if cur is None or (o["score"], -len(o["name"])) > (cur["score"], -len(cur["name"])):
            best[o["host"]] = o
    kept = [o for o in registry.get("orgs", []) if o.get("cc") != cc.upper()]
    taken = {o["host"] for o in kept}
    kept.extend(o for o in best.values() if o["host"] not in taken)
    kept.sort(key=lambda o: (o["cc"], -o["score"], o["host"]))
    fetched = dict(registry.get("fetched") or {})
    fetched[cc.upper()] = today.isoformat()
    return {"fetched": fetched, "orgs": kept}


def countries_due(registry: Dict[str, Any], countries: Iterable[str], today: date, days: int = 30) -> List[str]:
    """Countries never read or read more than ``days`` ago, stalest first."""
    fetched = registry.get("fetched") or {}
    due = [(fetched.get(c, ""), c) for c in countries
           if not fetched.get(c) or date.fromisoformat(fetched[c]) + timedelta(days=days) <= today]
    return [c for _, c in sorted(due)]


def due(record: Optional[Dict[str, Any]], today: date) -> bool:
    if not record:
        return True
    try:
        return date.fromisoformat(record.get("next", "")) <= today
    except ValueError:
        return True


def scan_record(outcome: str, found: int, today: date, previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Per-host state after a scan. ok (found >= 1) / empty / blocked / failed; failed doubles up to 60 days."""
    if outcome == "ok" and not found:
        outcome = "empty"
    days = RESCAN_DAYS.get(outcome, RESCAN_DAYS["failed"])
    if outcome == "failed" and previous and previous.get("outcome") == "failed":
        days = min(MAX_FAILED_DAYS, max(days, int(previous.get("days") or days) * 2))
    total = int((previous or {}).get("total") or 0) + found
    return {"last": today.isoformat(), "outcome": outcome, "found": found, "total": total, "days": days,
            "next": (today + timedelta(days=days)).isoformat()}


def pick_hosts(registry: Dict[str, Any], state: Dict[str, Any], today: date, countries: List[str],
               max_hosts: int) -> List[Dict[str, Any]]:
    """Hosts to scan this run: per country never-scanned (by score) then due (stalest), round-robin over countries."""
    queues: Dict[str, List[Dict[str, Any]]] = {c: [] for c in countries}
    for o in registry.get("orgs", []):
        if o.get("cc") in queues and due(state.get(o["host"]), today):
            queues[o["cc"]].append(o)
    for c, q in queues.items():
        q.sort(key=lambda o: (o["host"] in state, (state.get(o["host"]) or {}).get("last", ""), -o["score"], o["host"]))
    picked: List[Dict[str, Any]] = []
    while len(picked) < max_hosts and any(queues.values()):
        for c in countries:
            if queues[c] and len(picked) < max_hosts:
                picked.append(queues[c].pop(0))
    return picked
