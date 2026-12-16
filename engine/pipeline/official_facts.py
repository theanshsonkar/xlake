"""Quote a hackathon row's stated facts from its official page (the I/O half of ``core/page_facts``).

Runs on every shard at finalise (``pipeline/shard_run.py finalize``), right after
``pipeline/official_links`` has set each row's confirmed official page. Applies to hackathon rows
whose ``official_url`` is an official page (not an aggregator or a platform): the event's own site
from MLH, or the organiser page ``official_links`` confirmed for a Devpost / Unstop / Devfolio
listing. Programme rows read their official page in their collector (``categories/programme_core``).

Each row keeps one record, ``official_facts``::

  url          the official page that was read (the record counts only while it is the row's
               ``official_url``)
  state        read | fetch_failed | robots_blocked (the last attempt)
  checked_at   the last attempt; ``read_at`` the last successful read
  facts        {key: {quote, url}} from the last successful read (``core.page_facts``)
  retry_after  when a failed or blocked attempt is tried again; ``fail_count`` for the backoff

Transitions (``due``): no record, or a record for another URL -> read; ``read`` -> read again
after ``RECHECK_DAYS`` while the row is active (a closed event's page is read once);
``fetch_failed`` -> after the backoff of ``official_links`` (1, 2, 4 ... 30 days);
``robots_blocked`` -> after 30 days. A failed or blocked read keeps the earlier facts and never
touches lifecycle fields.

``apply`` (every run, no fetch) copies the facts into ``official_evidence`` (collectors rebuild it
from the listing every run), and the official eligibility statement becomes the row's
``eligibility`` (official first: it replaces a listing's text). The row's ``levels`` are the
levels the ``level`` quote names (else the eligibility quote; ``core.levels.named``), kept as
``official_evidence.level``; none when no official quote names one.

Env: ``XLAKE_OFFICIAL_FACTS_FETCHES`` (page reads per run per shard, default 40),
``XLAKE_OFFICIAL_FACTS_SECONDS`` (wall-clock budget for starting reads, default 240); the delay is
``XLAKE_OFFICIAL_LINK_DELAY``. Fetches share ``official_links.Fetcher`` (robots, polite delay,
per-domain refusal blocking).
"""
from __future__ import annotations

import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from core import aggregators, levels, lifecycle, page_facts
from core import official_link as ol
from pipeline import official_links

DEFAULT_CAP = 40
DEFAULT_SECONDS = 240
RECHECK_DAYS = 14
BLOCKED_RETRY_DAYS = 30
STATES = ("read", "fetch_failed", "robots_blocked")
KEY = "official_facts"


def fetch_cap() -> int:
    try:
        return max(0, int(os.environ.get("XLAKE_OFFICIAL_FACTS_FETCHES", DEFAULT_CAP)))
    except ValueError:
        return DEFAULT_CAP


def time_budget() -> float:
    try:
        return max(0.0, float(os.environ.get("XLAKE_OFFICIAL_FACTS_SECONDS", DEFAULT_SECONDS)))
    except ValueError:
        return float(DEFAULT_SECONDS)


def applies(row: Any) -> bool:
    """A hackathon row served from an official page."""
    url = row.get("official_url") if isinstance(row, dict) else None
    return (row.get("record_type") == "hackathon" and isinstance(url, str) and url.startswith(("http://", "https://"))
            and aggregators.is_official_url(url)) if isinstance(row, dict) else False


def _record(row: Dict) -> Dict:
    rec = row.get(KEY)
    return rec if isinstance(rec, dict) else {}


def _current(row: Dict) -> Dict:
    """The record when it is for the row's current official page, else {}."""
    rec = _record(row)
    return rec if rec.get("state") in STATES and ol.same_url(rec.get("url"), row.get("official_url")) else {}


def _day(value: Any) -> Optional[date]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return None


def due(row: Dict, today: date) -> bool:
    if not applies(row):
        return False
    rec = _current(row)
    if not rec:
        return True
    if rec["state"] == "read":
        checked = _day(rec.get("checked_at"))
        return lifecycle.is_active(row) and (checked is None or (today - checked).days >= RECHECK_DAYS)
    return str(rec.get("retry_after") or "") <= today.isoformat()


def _priority(row: Dict):
    """Never-read rows first, active before closed, then the most recently checked row first
    (a page that is fresh is the one a reference page can index)."""
    return (bool(_current(row)), not lifecycle.is_active(row))


def record(row: Dict, state: str, checked_at: str, today: date, facts: Optional[Dict] = None) -> Dict:
    """Store one attempt. Only a ``read`` replaces the facts; a failure keeps them."""
    prev = _current(row)
    rec: Dict[str, Any] = {"url": row.get("official_url"), "state": state, "checked_at": checked_at}
    if state == "read":
        rec.update({"read_at": checked_at, "facts": dict(facts or {})})
    else:
        if prev.get("facts"):
            rec.update({"read_at": prev.get("read_at"), "facts": prev["facts"]})
        if state == "fetch_failed":
            fails = int(prev.get("fail_count") or 0) + 1 if prev.get("state") == "fetch_failed" else 1
            rec["fail_count"] = fails
            rec["retry_after"] = (today + timedelta(days=official_links.backoff_days(fails))).isoformat()
        else:
            rec["retry_after"] = (today + timedelta(days=BLOCKED_RETRY_DAYS)).isoformat()
    row[KEY] = rec
    return rec


def apply(row: Dict) -> bool:
    """Copy the current record's facts into ``official_evidence`` (and the official eligibility
    statement into ``eligibility``). True when the row has quoted facts."""
    facts = _current(row).get("facts") if applies(row) else None
    if not isinstance(facts, dict) or not facts:
        return False
    evidence = row.get("official_evidence")
    if not isinstance(evidence, dict):
        evidence = {}
        row["official_evidence"] = evidence
    for key, item in facts.items():
        if isinstance(item, dict) and item.get("quote") and item.get("url"):
            evidence[key] = dict(item)
    elig = facts.get("eligibility")
    if isinstance(elig, dict) and elig.get("quote"):
        row["eligibility"] = elig["quote"]
    # Participants' levels only as an official quote names them: the level sentence, else the
    # eligibility statement (records read before the level quote existed).
    row.pop("levels", None)
    for key in ("level", "eligibility"):
        item = facts.get(key)
        named = levels.named(item.get("quote")) if isinstance(item, dict) else []
        if named:
            row["levels"] = named
            evidence["level"] = dict(item)
            break
    return True


def run(rows: List[Dict], category: str = "", fetch: Optional[Callable] = None, cap: Optional[int] = None,
        delay: Optional[float] = None, now: Optional[datetime] = None,
        sleep: Callable[[float], None] = time.sleep, seconds: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Read due official pages (within the cap) and apply every row's facts in place; returns counts."""
    fetch = fetch or official_links.default_fetch
    cap = fetch_cap() if cap is None else cap
    delay = official_links.fetch_delay() if delay is None else delay
    now = now or datetime.now(timezone.utc)
    today, checked_at = now.date(), now.isoformat(timespec="seconds")
    counts: Dict[str, Any] = {k: 0 for k in ("rows", "due", "read", "fetch_failed", "robots_blocked",
                                             "host_blocked", "deferred", "with_facts", "fetches")}
    todo = sorted((r for r in rows if due(r, today)), key=lambda r: str(r.get("last_checked_at") or ""), reverse=True)
    todo.sort(key=_priority)  # stable: most recently checked first within each priority
    counts["rows"] = sum(1 for r in rows if applies(r))
    counts["due"] = len(todo)
    fetcher = official_links.Fetcher(fetch, cap, delay, sleep)
    stop_at = clock() + (time_budget() if seconds is None else seconds)
    for row in todo:
        if not fetcher.budget() or clock() >= stop_at:
            counts["deferred"] += 1
            continue
        kind, html, _why = fetcher.get(row["official_url"])
        if kind == "host_blocked":
            counts["host_blocked"] += 1  # not read this run: record kept, tried next run
            continue
        if kind == "ok":
            record(row, "read", checked_at, today, page_facts.quote_facts(html, row, row["official_url"], today))
            counts["read"] += 1
        elif kind == "robots":
            record(row, "robots_blocked", checked_at, today)
            counts["robots_blocked"] += 1
        else:
            record(row, "fetch_failed", checked_at, today)
            counts["fetch_failed"] += 1
    for row in rows:
        if apply(row):
            counts["with_facts"] += 1
    counts["fetches"] = fetcher.fetches
    return counts


SUMMARY_KEYS = ("rows", "due", "read", "fetch_failed", "robots_blocked", "host_blocked", "deferred",
                "with_facts", "fetches")


def summary_line(category: str, counts: Dict[str, Any]) -> str:
    return "official_facts category=%s " % category + " ".join("%s=%d" % (k, counts.get(k, 0)) for k in SUMMARY_KEYS)
