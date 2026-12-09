"""Past cycles from archived copies of official pages (the I/O half of ``core/archive_cycles``).

Runs in every ``shard_run finalize`` after the lifecycle reconcile and before ``core.cycles``
settles predictions. For each due row (``archive_cycles.needs_lookup``; soonest next cycle
first; closed rows before upcoming next-cycle rows) within the per-run cap: ask the Wayback
availability API for the capture of the row's own official URL closest to a year before its
recorded deadline (fast; the CDX index, slow and often failing, only when that gives no 200
capture in the window or fails, and for pages several rows share), read at most ``PER_ROW``
captures in their raw ``id_`` form, and keep a capture's cued applicant deadline as a past cycle when the
page names the programme and the deadline is 330-400 days before the recorded one.

The page looked up is ``archive_cycles.lookup_url``: the official page the recorded deadline
was quoted from, else ``official_url``. A capture answer redirected by the archive (to a nearby
timestamp) is read only while it stays a raw archived copy of the same page.

Politeness: every request goes through ``core.webfetch.fetch_page`` (robots.txt of
web.archive.org, per-host throttle) in ``exact`` mode (no www variant, no other user agent),
plus a delay of at least ``MIN_DELAY`` seconds between requests. The CDX index is often slow,
so its read timeout is ``CDX_TIMEOUT``. robots, 403 or 429 / 5xx from the archive, or
``CDX_FAIL_STOP`` CDX failures in a row, stop the lookups for the rest of the run (the row in
hand is recorded ``blocked`` or ``fetch_failed``; the rest are ``deferred``). Nothing is bypassed.

Within a run every URL is fetched at most once: rows that share a page (listing rows) share one
CDX query spanning their windows and the captures it read; each row still does its own name and
date match. A listing row (``listing_id``) is matched only by its own block on the archived
listing, read with the listing's rules (``official_listings.archived_row``); a date elsewhere on
the page is never its deadline.

Env: ``XLAKE_ARCHIVE_LOOKUPS`` (pages looked up per run per category, default 25; rows on a
page already looked up in the run cost nothing),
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
CDX_TIMEOUT = 45.0   # seconds; capture pages use webfetch.TIMEOUT
CDX_FAIL_STOP = 3    # CDX failures in a row before the run stops asking
TOP_REASONS = 3
COUNT_KEYS = ("looked_up", "pages", "found", "no_capture", "no_match", "failed", "blocked", "deferred", "skipped_until",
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
    timeout = CDX_TIMEOUT if url.startswith(ac.CDX_ENDPOINT) else None
    return webfetch.fetch_page(url, exact=True, timeout=timeout)


class _Stop(Exception):
    """The archive refused us or is failing: no more requests this run."""

    def __init__(self, outcome: str, reason: str):
        super().__init__(reason)
        self.outcome, self.reason = outcome, reason


class _Archive:
    def __init__(self, fetch: Callable[[str], FetchResult], delay: float, sleep: Callable[[float], None]):
        self.fetch, self.delay, self.sleep = fetch, delay, sleep
        self.requests = 0
        self.final = ""
        self.cache: Dict[str, Tuple[str, str, str, str]] = {}

    def cached(self, url: str) -> bool:
        return url in self.cache

    def get(self, url: str, allow_empty: bool = False) -> Tuple[str, str, str]:
        """(kind, body, reason): kind 'ok' | 'miss' (404/410) | 'failed'; ``reason`` is
        ``archive_cycles.reason_kind``. Raises ``_Stop`` on robots / 403 (blocked) and
        429 / 5xx (fetch_failed). ``self.final`` is the answer's URL after redirects.
        Each URL is fetched at most once per run (rows sharing a page share its answers)."""
        if url not in self.cache:
            self.cache[url] = self._get(url, allow_empty)
        kind, body, reason, self.final = self.cache[url]
        return kind, body, reason

    def _get(self, url: str, allow_empty: bool) -> Tuple[str, str, str, str]:
        if self.requests:
            self.sleep(self.delay)
        self.requests += 1
        self.final = url
        try:
            status, final, body, err = self.fetch(url)
        except Exception as exc:  # noqa: BLE001 - a fetch error is a failed read, never a crash
            return "failed", "", ac.reason_kind(exc) if "time" in str(exc).lower() else "exception", url
        final = final or url
        stage = "cdx:" if url.startswith(ac.CDX_ENDPOINT) else "avail:" if url.startswith(ac.AVAILABLE_ENDPOINT) else "web:"
        if err and str(err).startswith("robots"):
            raise _Stop(ac.BLOCKED, stage + "robots")
        if status == 403:
            raise _Stop(ac.BLOCKED, stage + "http_403")
        if status == 429 or (status is not None and status >= 500):
            raise _Stop(ac.FETCH_FAILED, stage + "http_%d" % status)
        if status in (404, 410):
            return "miss", "", "http_%d" % status, final
        if err or status is None or status >= 400:
            return "failed", "", ac.reason_kind(err, status), final
        if not ((body or "").strip() or allow_empty):
            return "failed", "", "empty", final
        return "ok", body, "", final


def _names_programme(html: str, row: Dict) -> bool:
    title = row.get("programme_name") or row.get("title")
    return bool(official_link.names_title(html, title, row.get("organizer") or row.get("organiser")))


def _listing_window(html: str, row: Dict, captured_on: date) -> Optional[Dict]:
    """A listing row's deadline from its OWN block on the archived listing (the listing's
    rules, the same programme_id); never a date from another scheme's block."""
    from categories import official_listings
    block = official_listings.archived_row(html, row, captured_on)
    if not block or not block.get("deadline"):
        return None
    return {"end": date.fromisoformat(block["deadline"]), "quote": block.get("deadline_quote") or ""}


def _read_capture(html: str, row: Dict, recorded: str, captured_on: date) -> Optional[Dict]:
    from categories import programme_core
    if row.get("listing_id"):
        window = _listing_window(html, row, captured_on)
        return ac.match_cycle([window], recorded) if window else None
    if not _names_programme(html, row):
        return None
    return ac.match_cycle(programme_core.past_deadline_windows(html, captured_on), recorded)


def _available(archive: _Archive, url: str, recorded: str) -> List[Tuple[str, str]]:
    """The closest 200 capture from the availability API, or [] (no answer, a failure or no
    capture in the window: the CDX index is asked then). Never stops the run by itself
    except as ``_Archive.get`` does (robots, 403, 429/5xx)."""
    kind, body, _why = archive.get(ac.available_query(url, recorded))
    return ac.parse_available(body, url, recorded) if kind == "ok" else []


def lookup_row(row: Dict, archive: _Archive, today: date, checked_at: str, cdx_url: Optional[str] = None,
               shared: bool = False) -> str:
    """Look one row up; returns its outcome (raises ``_Stop`` after recording it). ``cdx_url``
    is the page's shared CDX query (default: this row's own window). A row on its own page
    asks the availability API first (``shared`` pages use the one CDX query)."""
    recorded = ac.recorded_deadline(row, today)
    url = ac.lookup_url(row)
    try:
        captures = [] if shared else _available(archive, url, recorded)
        if not captures:
            kind, body, why = archive.get(cdx_url or ac.cdx_query(url, recorded), allow_empty=True)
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
            if kind == "ok" and not ac.same_capture(archive.final, original):
                kind, why = "failed", "redirect_off_capture"
            if kind != "ok":
                fail_reason = fail_reason or "web:" + why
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


def _fail_reason(row: Dict) -> str:
    rec = row.get("archive_lookup") or {}
    return str(rec.get("reason") or "unknown")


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
    reasons: Dict[str, int] = {}
    cdx_fails = 0
    todo = []
    for row in rows:
        if not ac.recorded_deadline(row, today):
            continue
        if ac.due(row, today):
            todo.append(row)
        else:
            counts["skipped_until"] += 1
    todo.sort(key=lambda r: ac.priority(r, today))
    # Rows on one page (a listing) share one CDX query spanning their windows.
    span: Dict[str, List[str]] = {}
    for row in todo:
        span.setdefault(ac.lookup_url(row), []).append(ac.recorded_deadline(row, today))
    query = {u: ac.cdx_query(u, min(d), max(d)) for u, d in span.items()}
    archive = _Archive(fetch, delay, sleep)
    for row in todo:
        cdx_url = query[ac.lookup_url(row)]
        fresh = not archive.cached(cdx_url)
        if counts["stopped"] or (fresh and counts["pages"] >= cap):
            counts["deferred"] += 1
            continue
        counts["looked_up"] += 1
        counts["pages"] += fresh
        try:
            outcome = lookup_row(row, archive, today, checked_at, cdx_url, shared=len(span[ac.lookup_url(row)]) > 1)
        except _Stop as stop:
            outcome, counts["stopped"] = stop.outcome, stop.reason
        counts["failed" if outcome == ac.FETCH_FAILED else outcome] += 1
        if outcome in (ac.FETCH_FAILED, ac.BLOCKED):
            why = _fail_reason(row)
            reasons[why] = reasons.get(why, 0) + 1
        if fresh:  # a shared page's cached CDX failure counts once
            cdx_fails = cdx_fails + 1 if outcome == ac.FETCH_FAILED and _fail_reason(row).startswith("cdx:") else 0
        if cdx_fails >= CDX_FAIL_STOP and not counts["stopped"]:
            counts["stopped"] = "cdx_failing"
    counts["requests"] = archive.requests
    counts["fail_reasons"] = sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_REASONS]
    return counts


def summary_line(category: str, counts: Dict[str, Any]) -> str:
    return ("archive_cycles: category=%s " % category
            + " ".join("%s=%d" % (k, counts.get(k, 0)) for k in COUNT_KEYS)
            + " stopped=%s" % (counts.get("stopped") or "-")
            + " fail_reasons=%s" % (",".join("%s:%d" % kv for kv in counts.get("fail_reasons") or ()) or "-"))
