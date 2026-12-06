"""Recover official links for aggregator-listed rows (the I/O half of ``core/official_link``).

Runs on every shard at finalise (``pipeline/shard_run.py finalize``), so hackathons, programme
categories and the jobs/internships shards share one rule and one runner:

  1. Carry forward: a row without an ``official_link`` record takes the one the previous shard
     stored for the same aggregator listing URL (collectors rebuild rows; the record survives).
  2. One rule for links lifted from an aggregator listing (``official_site``, the candidate a
     collector found): served only once confirmed. A row whose ``official_url`` is an unconfirmed
     ``official_site`` is demoted back to its listing (it is then ``aggregator_only`` and withheld)
     until the candidate passes ``confirm``. This is a rule, applied to every row without fetching.
  3. A confirmed record is (re)applied without fetching: ``official_url`` = the confirmed page,
     ``source_kind`` = ``official``, the aggregator stays in ``listed_on``.
  4. Every other active row that has an aggregator listing and no official link, or an unconfirmed
     candidate, is checked within the run's fetch cap: stored candidate first, then candidates read
     from the listing page; at most ``PER_ROW`` candidate pages per row; robots respected.

Outcomes (``official_link.outcome``) and when the row is looked at again (``retry_after``):
``confirmed`` (kept; not refetched), ``not_confirmed`` / ``no_candidate`` / ``robots_blocked``
(30 days), ``fetch_failed`` (next run). A failed or blocked fetch never changes liveness (this
module never touches lifecycle fields) and never removes an official link.

Env: ``XLAKE_OFFICIAL_LINK_FETCHES`` (fetch cap per run per shard, default 60),
``XLAKE_OFFICIAL_LINK_DELAY`` (seconds between fetches, default 1.0).
"""
from __future__ import annotations

import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from core import aggregators, lifecycle
from core import official_link as ol

DEFAULT_CAP = 60
PER_ROW = 2
RETRY_DAYS = {"not_confirmed": 30, "no_candidate": 30, "robots_blocked": 30, "fetch_failed": 0}
OUTCOMES = ("confirmed", "not_confirmed", "no_candidate", "fetch_failed", "robots_blocked")
DEFINITE_MISS = (404, 410)

# (status, final_url, html, error) like core.webfetch.fetch_page
FetchResult = Tuple[Optional[int], str, str, Optional[str]]


def fetch_cap() -> int:
    try:
        return max(0, int(os.environ.get("XLAKE_OFFICIAL_LINK_FETCHES", DEFAULT_CAP)))
    except ValueError:
        return DEFAULT_CAP


def fetch_delay() -> float:
    try:
        return max(0.0, float(os.environ.get("XLAKE_OFFICIAL_LINK_DELAY", "1.0")))
    except ValueError:
        return 1.0


def default_fetch(url: str) -> FetchResult:
    """Rendered-page cache first, else a polite, robots-checked fetch."""
    from core import rendered, webfetch
    cached = rendered.lookup(url)
    if cached:
        return 200, url, cached[0], None
    return webfetch.fetch_page(url)


# --------------------------------------------------------------------------- row accessors
def listing_url(row: Dict) -> Optional[str]:
    """The aggregator page the row was discovered on (first aggregator link)."""
    return next((u for u in aggregators.row_links(row) if aggregators.is_aggregator_url(u)), None)


def _title_org(row: Dict) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    from pipeline import rowshape
    std = rowshape.to_standard(row)
    org = std.get("org")
    for key in ("organizer", "organiser", "company_display_name", "company_name"):
        if org:
            break
        value = row.get(key)
        org = value if value and not aggregators.is_aggregator_name(value) else None
    return std.get("title") or row.get("title"), org, row.get("organizer_domain") or row.get("company_domain")


def _record(row: Dict) -> Dict:
    rec = row.get("official_link")
    return rec if isinstance(rec, dict) else {}


def is_confirmed(row: Dict) -> bool:
    rec = _record(row)
    return rec.get("outcome") == "confirmed" and bool(ol.clean_url(rec.get("url")))


def _add_listed_on(row: Dict, listing: str) -> None:
    name = ol.registrable(listing).split(".")[0] or aggregators.host_of(listing)
    listed = row.get("listed_on")
    listed = list(listed) if isinstance(listed, list) else []
    names = {(e.get("name") if isinstance(e, dict) else str(e)).casefold() for e in listed if e}
    if name.casefold() in names:
        return
    if listed and all(isinstance(e, str) for e in listed):
        listed.append(name)
    else:
        listed.append({"name": name, "url": listing})
    row["listed_on"] = listed


# --------------------------------------------------------------------------- pure steps
def carry_forward(rows: Iterable[Dict], previous: Iterable[Dict]) -> int:
    """Copy each previous ``official_link`` record onto the current row with the same listing."""
    by_listing = {}
    for old in previous or ():
        rec = _record(old)
        key = (rec.get("listing") or "").rstrip("/")
        if rec.get("outcome") in OUTCOMES and key:
            by_listing[key] = rec
    carried = 0
    for row in rows:
        listing = listing_url(row)
        if not _record(row) and listing and listing.rstrip("/") in by_listing:
            row["official_link"] = dict(by_listing[listing.rstrip("/")])
            carried += 1
    return carried


def demote_unconfirmed(row: Dict) -> bool:
    """One rule: an ``official_url`` that is an unconfirmed aggregator-lifted ``official_site`` goes
    back to the listing (the site stays as the candidate). True when the row changed."""
    site, listing = row.get("official_site"), listing_url(row)
    if not site or not listing or not ol.same_url(row.get("official_url"), site):
        return False
    if is_confirmed(row) and ol.same_url(_record(row).get("url"), site):
        return False
    row["official_url"] = listing
    row["source_kind"] = "aggregator"
    return True


def apply_confirmed(row: Dict) -> bool:
    """Serve a confirmed record: official_url, source_kind official, aggregator kept in listed_on."""
    if not is_confirmed(row):
        return False
    rec = _record(row)
    listing = rec.get("listing") or listing_url(row)
    row["official_url"] = rec["url"]
    row["source_kind"] = "official"
    if listing:
        _add_listed_on(row, listing)
    return True


def needs_check(row: Dict) -> bool:
    """Active, discovered on an aggregator, and without a confirmed official link."""
    if not lifecycle.is_active(row) or is_confirmed(row) or not listing_url(row):
        return False
    return aggregators.aggregator_only(row) or bool(row.get("official_site"))


def due(row: Dict, today: date) -> bool:
    retry = str(_record(row).get("retry_after") or "")
    return not retry or retry <= today.isoformat()


def record_outcome(row: Dict, outcome: str, checked_at: str, today: date, listing: Optional[str],
                   evidence: Optional[Dict] = None, tried: Iterable[str] = ()) -> Dict:
    """Store the result. Only ``confirmed`` changes links; failures only set a retry date."""
    rec: Dict[str, Any] = {"outcome": outcome, "checked_at": checked_at, "listing": listing}
    tried = [u for u in tried if u][:PER_ROW + 1]
    if tried:
        rec["tried"] = tried
    if outcome == "confirmed" and evidence:
        rec.update({k: evidence[k] for k in ("url", "quote", "deadline", "organiser_basis", "title_tokens")
                    if k in evidence})
    else:
        rec["retry_after"] = (today + timedelta(days=RETRY_DAYS.get(outcome, 30))).isoformat()
    row["official_link"] = rec
    if outcome == "confirmed":
        apply_confirmed(row)
    return rec


# --------------------------------------------------------------------------- runner
def _fetch_kind(result: Any) -> Tuple[str, str]:
    """('ok', html) | ('robots', '') | ('miss', '') definite 404/410 | ('failed', '')."""
    try:
        status, _final, html, err = result
    except (TypeError, ValueError):
        return "failed", ""
    if err and str(err).startswith("robots_disallow"):
        return "robots", ""
    if status in DEFINITE_MISS:
        return "miss", ""
    if err or status is None or status >= 400 or not (html or "").strip():
        return "failed", ""
    return "ok", html


def recover(rows: List[Dict], category: str = "", fetch: Optional[Callable[[str], FetchResult]] = None,
            cap: Optional[int] = None, delay: Optional[float] = None, now: Optional[datetime] = None,
            previous: Iterable[Dict] = (), sleep: Callable[[float], None] = time.sleep) -> Dict[str, int]:
    """Find and confirm official links for ``rows`` in place; returns the run's counts."""
    fetch = fetch or default_fetch
    cap = fetch_cap() if cap is None else cap
    delay = fetch_delay() if delay is None else delay
    now = now or datetime.now(timezone.utc)
    today, checked_at = now.date(), now.isoformat(timespec="seconds")
    counts = {k: 0 for k in ("candidates", *OUTCOMES, "skipped_until", "deferred", "reapplied", "demoted",
                             "carried", "fetches")}
    counts["carried"] = carry_forward(rows, previous)
    todo = []
    for row in rows:
        if demote_unconfirmed(row):
            counts["demoted"] += 1
        if apply_confirmed(row):
            counts["reapplied"] += 1
        elif needs_check(row):
            if due(row, today):
                todo.append(row)
            else:
                counts["skipped_until"] += 1
    # Rows with a stored candidate first (one fetch each), then by nearest deadline.
    todo.sort(key=lambda r: (not r.get("official_site"), str(r.get("deadline") or r.get("registration_deadline")
                                                              or "9999")))
    state = {"fetches": 0}

    def get(url: str) -> Tuple[str, str]:
        if state["fetches"]:
            sleep(delay)
        state["fetches"] += 1
        try:
            return _fetch_kind(fetch(url))
        except Exception:  # noqa: BLE001 - a fetch error is a failed read, never a crash
            return "failed", ""

    for row in todo:
        if state["fetches"] >= cap:
            counts["deferred"] += 1
            continue
        outcome = _check_row(row, get, lambda: state["fetches"] < cap, today, checked_at, counts)
        if outcome:
            counts[outcome] += 1
        else:
            counts["deferred"] += 1
    counts["fetches"] = state["fetches"]
    return counts


def _check_row(row: Dict, get: Callable[[str], Tuple[str, str]], budget: Callable[[], bool], today: date,
               checked_at: str, counts: Dict[str, int]) -> Optional[str]:
    """Check one row; returns its outcome, or None when the cap ran out before any read."""
    title, org, org_domain = _title_org(row)
    listing = listing_url(row)
    queue: List[str] = []
    stored = ol.clean_url(row.get("official_site"))
    if stored and not ol.is_excluded_host(aggregators.host_of(stored)):
        queue.append(stored)
    listing_read = False
    tried: List[str] = []
    results: List[str] = []
    while True:
        if not queue and not listing_read:
            if not budget():
                break
            listing_read = True
            kind, html = get(listing)
            if kind != "ok":
                results.append("robots" if kind == "robots" else "listing_failed")
                break
            ranked = ol.rank_candidates(ol.extract_candidates(html), org, org_domain, title)
            queue.extend(c["url"] for c in ranked if not any(ol.same_url(c["url"], t) for t in tried + queue))
        if not queue or len(tried) >= PER_ROW or not budget():
            break
        url = queue.pop(0)
        tried.append(url)
        counts["candidates"] += 1
        kind, html = get(url)
        if kind == "ok":
            evidence = ol.confirm(html, title, org, url, org_domain, today)
            if evidence:
                record_outcome(row, "confirmed", checked_at, today, listing, evidence, tried)
                return "confirmed"
            results.append("not_confirmed")
        else:
            results.append({"robots": "robots", "miss": "not_confirmed"}.get(kind, "failed"))
    if not results and not tried:
        if listing_read:
            outcome = "no_candidate"
        else:
            return None
    elif "failed" in results or "listing_failed" in results:
        outcome = "fetch_failed"  # an incomplete read: look again next run
    elif "not_confirmed" in results:
        outcome = "not_confirmed"
    elif "robots" in results:
        outcome = "robots_blocked"
    else:
        outcome = "no_candidate"
    record_outcome(row, outcome, checked_at, today, listing, tried=tried)
    return outcome


def summary_line(category: str, counts: Dict[str, int]) -> str:
    keys = ("candidates", "confirmed", "not_confirmed", "no_candidate", "fetch_failed", "robots_blocked",
            "skipped_until", "deferred", "reapplied", "demoted", "carried", "fetches")
    return "official_link category=%s " % category + " ".join("%s=%d" % (k, counts.get(k, 0)) for k in keys)
