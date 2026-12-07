"""Past cycles from archived copies of official pages (the I/O half of ``core/archive_cycles``).

Runs in every ``shard_run finalize`` after the lifecycle reconcile and before ``core.cycles``
settles predictions. For each due row (``archive_cycles.needs_lookup``; soonest next cycle
first) within the per-run cap: ask the Wayback CDX index for 200 captures of the row's own
official URL about a year before its recorded deadline, read at most ``PER_ROW`` captures in
their raw ``id_`` form, and keep a capture's cued applicant deadline as a past cycle when the
page names the programme and the deadline is 330-400 days before the recorded one.

Politeness: every request goes through ``core.webfetch.fetch_page`` (robots.txt of
web.archive.org, per-host throttle) with no user-agent fallback on 403, plus a delay of at
least ``MIN_DELAY`` seconds between requests. robots, 403 or 429 / 5xx from the archive stops
the lookups for the rest of the run (the row in hand is recorded ``blocked`` or
``fetch_failed``; the rest are ``deferred``). Nothing is bypassed.

Env: ``XLAKE_ARCHIVE_LOOKUPS`` (rows looked up per run per category, default 25),
``XLAKE_ARCHIVE_DELAY`` (seconds between requests, default and minimum 2).
"""
from __future__ import annotations

import os
import time
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import archive_cycles as ac
from core import official_link

DEFAULT_CAP = 25
MIN_DELAY = 2.0
COUNT_KEYS = ("looked_up", "found", "no_capture", "no_match", "failed", "blocked", "deferred", "skipped_until",
              "requests")

FetchResult = Tuple[Optional[int], str, str, Optional[str]]  # like core.webfetch.fetch_page


def lookup_cap() -> int:
    try:
        return max(0, int(os.environ.get("XLAKE_ARCHIVE_LOOKUPS", DEFAULT_CAP)))
    except ValueError:
        return DEFAULT_CAP


def lookup_delay() -> float:
    try:
        return max(MIN_DELAY, float(os.environ.get("XLAKE_ARCHIVE_DELAY", MIN_DELAY)))
    except ValueError:
        return MIN_DELAY


def default_fetch(url: str) -> FetchResult:
    from core import webfetch
    return webfetch.fetch_page(url, ua_fallback=False)


class _Stop(Exception):
    """The archive refused us or is failing: no more requests this run."""

    def __init__(self, outcome: str, reason: str):
        super().__init__(reason)
        self.outcome, self.reason = outcome, reason


class _Archive:
    def __init__(self, fetch: Callable[[str], FetchResult], delay: float, sleep: Callable[[float], None]):
        self.fetch, self.delay, self.sleep = fetch, delay, sleep
        self.requests = 0

    def get(self, url: str, allow_empty: bool = False) -> Tuple[str, str, str]:
        """(kind, body, reason): kind 'ok' | 'miss' (404/410) | 'failed'. Raises ``_Stop`` on
        robots / 403 (blocked) and 429 / 5xx (fetch_failed)."""
        if self.requests:
            self.sleep(self.delay)
        self.requests += 1
        try:
            status, _final, body, err = self.fetch(url)
        except Exception:  # noqa: BLE001 - a fetch error is a failed read, never a crash
            return "failed", "", "exception"
        if err and str(err).startswith("robots"):
            raise _Stop(ac.BLOCKED, "robots")
        if status == 403:
            raise _Stop(ac.BLOCKED, "http_403")
        if status == 429 or (status is not None and status >= 500):
            raise _Stop(ac.FETCH_FAILED, "http_%d" % status)
        if status in (404, 410):
            return "miss", "", "http_%d" % status
        if err or status is None or status >= 400 or not ((body or "").strip() or allow_empty):
            return "failed", "", str(err or ("http_%s" % status if status else "empty"))[:80]
        return "ok", body, ""


def _names_programme(html: str, row: Dict) -> bool:
    title = row.get("programme_name") or row.get("title")
    return bool(official_link.names_title(html, title, row.get("organizer") or row.get("organiser")))


def _read_capture(html: str, row: Dict, recorded: str, captured_on: date) -> Optional[Dict]:
    from categories import programme_core
    if not _names_programme(html, row):
        return None
    return ac.match_cycle(programme_core.past_deadline_windows(html, captured_on), recorded)


def lookup_row(row: Dict, archive: _Archive, today: date, checked_at: str) -> str:
    """Look one row up; returns its outcome (raises ``_Stop`` after recording it)."""
    recorded = ac.recorded_deadline(row, today)
    url = ac.official_url(row)
    try:
        kind, body, why = archive.get(ac.cdx_query(url, recorded), allow_empty=True)
        if kind == "miss":
            ac.record_outcome(row, ac.NO_CAPTURE, checked_at, today)
            return ac.NO_CAPTURE
        if kind != "ok":
            ac.record_outcome(row, ac.FETCH_FAILED, checked_at, today, reason="cdx:" + why)
            return ac.FETCH_FAILED
        captures = ac.parse_cdx(body or "[]", url, recorded)[:ac.PER_ROW]
        if not captures:
            ac.record_outcome(row, ac.NO_CAPTURE, checked_at, today)
            return ac.NO_CAPTURE
        read_any, fail_reason = False, None
        for ts, original in captures:
            cap_url = ac.capture_url(ts, original)
            kind, html, why = archive.get(cap_url)
            if kind != "ok":
                fail_reason = fail_reason or why
                continue
            read_any = True
            window = _read_capture(html, row, recorded, datetime.strptime(ts[:8], "%Y%m%d").date())
            if window and ac.accept(row, window, recorded, cap_url, original, today):
                ac.record_outcome(row, ac.FOUND, checked_at, today, capture=cap_url)
                return ac.FOUND
        if read_any:
            ac.record_outcome(row, ac.NO_MATCH, checked_at, today)
            return ac.NO_MATCH
        ac.record_outcome(row, ac.FETCH_FAILED, checked_at, today, reason=fail_reason)
        return ac.FETCH_FAILED
    except _Stop as stop:
        ac.record_outcome(row, stop.outcome, checked_at, today, reason=stop.reason)
        raise


def run(rows: List[Dict], category: str = "", fetch: Optional[Callable[[str], FetchResult]] = None,
        cap: Optional[int] = None, delay: Optional[float] = None, now: Optional[datetime] = None,
        sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """Add archived past cycles to due rows in place; returns the run's counts plus ``stopped``."""
    fetch = fetch or default_fetch
    cap = lookup_cap() if cap is None else cap
    delay = lookup_delay() if delay is None else max(0.0, delay)
    now = now or datetime.now(timezone.utc)
    today, checked_at = now.date(), now.isoformat(timespec="seconds")
    counts: Dict[str, Any] = {k: 0 for k in COUNT_KEYS}
    counts["stopped"] = None
    todo = []
    for row in rows:
        if not ac.recorded_deadline(row, today):
            continue
        if ac.due(row, today):
            todo.append(row)
        else:
            counts["skipped_until"] += 1
    todo.sort(key=lambda r: (ac.recorded_deadline(r, today), str(r.get("programme_id") or "")))
    archive = _Archive(fetch, delay, sleep)
    for row in todo:
        if counts["stopped"] or counts["looked_up"] >= cap:
            counts["deferred"] += 1
            continue
        counts["looked_up"] += 1
        try:
            outcome = lookup_row(row, archive, today, checked_at)
        except _Stop as stop:
            outcome, counts["stopped"] = stop.outcome, stop.reason
        counts["failed" if outcome == ac.FETCH_FAILED else outcome] += 1
    counts["requests"] = archive.requests
    return counts


def summary_line(category: str, counts: Dict[str, Any]) -> str:
    return ("archive_cycles: category=%s " % category
            + " ".join("%s=%d" % (k, counts.get(k, 0)) for k in COUNT_KEYS)
            + " stopped=%s" % (counts.get("stopped") or "-"))
