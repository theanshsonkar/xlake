"""Duplicate marking for job rows. Never changes ids and never deletes rows.

Two postings are the same opportunity when they share a canonical URL; or the
same employer and the same requisition (on a platform whose job id is the
employer's requisition number, shared by all of its career sites, and the posting
URL carries it); or the same employer, normalised title and normalised location.
Distinct requisitions with different titles or locations are never merged.

The employer is the company_domain, else the board-derived key of the employer's
tenant: a Workday token ``host|tenant|site`` and an Oracle token ``host|site``
name one career site of one employer, so the site part is dropped
(``EMPLOYER_TOKEN_PARTS``) and Salesforce's two Workday sites are one employer.

The winner keeps serving: a company board before an aggregator listing, then the
freshest. The others get ``is_duplicate=True`` and ``duplicate_of=<winner url>``
and are not published. Marking is recomputed from scratch every run, so a
duplicate whose twin disappears is un-marked automatically.
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List

from core import aggregators, jobmeta, lifecycle, quality, roles

# Leading ``|`` parts of a board token that name the employer's tenant; the parts
# after them name one of its career sites (adapters.boards token shapes).
EMPLOYER_TOKEN_PARTS = {"workday": 2, "oracle": 1}
# Platforms whose job id is the employer's requisition number, the same on every
# career site of the tenant (Workday "JR366655", Oracle requisition Id).
REQUISITION_PLATFORMS = frozenset(EMPLOYER_TOKEN_PARTS)


def _loc_key(r: Dict) -> str:
    # A Workday "2 Locations" posting is keyed by the primary location its own URL names
    # too, so two multi-location postings in different cities stay two rows.
    loc = str(r.get("location") or "")
    primary = roles.listed_location(loc, r.get("url"))
    if primary != loc:
        loc = loc + " " + primary
    return re.sub(r"[^a-z0-9]+", " ", loc.lower()).strip()


def _company_key(r: Dict) -> str:
    dom = (r.get("company_domain") or "").lower()
    if dom:
        return "d:" + dom
    platform, token = str(r.get("platform") or ""), str(r.get("token") or "")
    parts = EMPLOYER_TOKEN_PARTS.get(platform)
    if parts and token.count("|") >= parts:
        return "t:{}:{}".format(platform, "|".join(token.lower().split("|")[:parts]))
    return "c:" + str(r.get("company") or quality.company_key(platform, token))


def _requisition(r: Dict) -> str:
    """The employer's requisition number, on platforms where the job id is one, and only
    when the posting's own URL carries it (a Workday job id read from a label such as
    "Spotlight Job" is not a requisition)."""
    if r.get("platform") not in REQUISITION_PLATFORMS:
        return ""
    req = str(r.get("job_id") or "").strip().lower()
    url = str(r.get("url") or "").lower()
    return req if req and re.search(r"(?<![a-z0-9])" + re.escape(req) + r"(?![a-z0-9])", url) else ""


def _freshness(r: Dict):
    # A company board beats an aggregator listing; a live row beats a pending (listed /
    # recheck_due) twin (not confirmed in time); then the freshest.
    return (not aggregators.is_aggregator_url(r.get("url") or ""), lifecycle.is_live_state(r), r.get("last_seen") or "", r.get("posted_at") or r.get("posted_on") or "",
            r.get("first_seen") or "")


def _eligible(r: Dict) -> bool:
    """Served candidates: live, listed or recheck_due (all are served, so all are deduped)."""
    return not r.get("record_type") and lifecycle.is_active(r)


def mark_duplicates(rows: Iterable[Dict]) -> Dict[str, int]:
    rows = [r for r in rows if not r.get("record_type")]
    for r in rows:
        r["is_duplicate"] = False
        r["duplicate_of"] = None
    live = [r for r in rows if _eligible(r)]

    def collapse(keyfn) -> int:
        groups: Dict[object, List[Dict]] = {}
        for r in live:
            if r["is_duplicate"]:
                continue
            k = keyfn(r)
            if k is not None:
                groups.setdefault(k, []).append(r)
        n = 0
        for g in groups.values():
            if len(g) < 2:
                continue
            g.sort(key=_freshness, reverse=True)
            win = g[0]
            for loser in g[1:]:
                loser["is_duplicate"] = True
                loser["duplicate_of"] = win.get("url") or win.get("job_id")
                n += 1
        return n

    by_url = collapse(lambda r: jobmeta.canonical_url(r.get("url")) or None)
    by_req = collapse(lambda r: (_company_key(r), r.get("platform"), _requisition(r)) if _requisition(r) else None)
    by_text = collapse(lambda r: (
        _company_key(r),
        r.get("title_norm") or quality.normalise_title(r.get("title", "")),
        _loc_key(r)) if (r.get("title") or "").strip() else None)
    return {"by_url": by_url, "by_requisition": by_req, "by_company_title_location": by_text,
            "total": by_url + by_req + by_text}
