"""Past cycles from archived copies of official pages (the I/O half of ``core/archive_cycles``).

Runs in every ``shard_run finalize`` after the lifecycle reconcile and before ``core.cycles``
settles predictions. For each due row (``archive_cycles.needs_lookup``; soonest next cycle
first; closed rows before upcoming next-cycle rows) within the per-run cap: ask the Wayback
availability API for the capture of the row's own official URL closest to a year before its
recorded deadline (fast; its closest capture outside the window means none is in it; the CDX
index, slow and often failing, only when that gives no usable answer, and for pages several
rows share), read at most ``PER_ROW``
captures in their raw ``id_`` form, and keep a capture's cued applicant deadline as a past cycle when the
page names the programme and the deadline is 330-400 days before the recorded one.

The page looked up is ``archive_cycles.lookup_url``: the official page the recorded deadline
was quoted from, else ``official_url``. A capture answer redirected by the archive (to a nearby
timestamp) is read only while it stays a raw archived copy of the same page.

Politeness: every request goes through ``core.webfetch.fetch_page`` (robots.txt of
web.archive.org, per-host throttle, its own Retry-After waits on 429/503) in ``exact`` mode (no
www variant, no other user agent), plus a delay of at least ``MIN_DELAY`` seconds between
requests. Timeouts: ``CDX_TIMEOUT`` for the CDX index, ``PAGE_TIMEOUT`` for captures.

Resilience: a request that fails transiently (timeout, dropped or refused connection, a 5xx
other than 503) is tried again after ``RETRY_WAITS`` (at most ``len(RETRY_WAITS)`` more tries, and
only while the run's time budget lasts). What stops the run (the rest are ``deferred``, never
recorded): robots.txt of the archive, a 403 that is not a per-page exclusion (the archive
refusing us), a 429 that persists after webfetch's Retry-After waits (the archive asking us to
slow down), ``FAIL_STOP`` requests to web.archive.org in a row that fail after their retries
(``archive_failing``; a cached answer is not counted again, and the availability API, another
host, neither counts nor resets it),
and the time budget (``time_budget``). A 403 for a page the archive excludes is ``blocked`` for
that row only. Nothing is bypassed; a failed lookup never closes or retires anything.

Within a run every URL is fetched at most once: rows that share a page (listing rows) share one
CDX query spanning their windows and the captures it read; each row still does its own name and
date match. A listing row (``listing_id``) is matched only by its own block on the archived
listing, read with the listing's rules (``official_listings.archived_row``); a date elsewhere on
the page is never its deadline.

Env: ``XLAKE_ARCHIVE_LOOKUPS`` (pages looked up per run per category, default 40; rows on a
page already looked up in the run cost nothing), ``XLAKE_ARCHIVE_SECONDS`` (wall-clock budget
for starting lookups, default 600; a lookup in hand may finish after it),
``XLAKE_ARCHIVE_DELAY`` (seconds between requests, default and minimum 4).
"""
from __future__ import annotations

import os
import time
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import archive_cycles as ac
from core import official_link

DEFAULT_CAP = 40
DEFAULT_SECONDS = 600.0  # wall-clock budget for starting lookups (finalize must stay fast)
MIN_DELAY = 4.0  # at most 15 requests a minute: the archive answered 429 at about 17 a minute
CDX_TIMEOUT = 45.0   # seconds
PAGE_TIMEOUT = 30.0  # seconds for a raw capture (webfetch's 15 s timed out on a slow archive)
RETRY_WAITS = (5.0, 15.0)  # seconds before each further try of a transiently failing request
FAIL_STOP = 4        # web.archive.org requests in a row failing (after retries) before the run stops
TOP_REASONS = 3
COUNT_KEYS = ("looked_up", "pages", "found", "no_capture", "no_match", "failed", "blocked", "deferred", "skipped_until",
              "requests", "retries")

FetchResult = Tuple[Optional[int], str, str, Optional[str]]  # like core.webfetch.fetch_page


def lookup_cap() -> int:
    try:
        return max(0, int(os.environ.get("XLAKE_ARCHIVE_LOOKUPS", DEFAULT_CAP)))
    except ValueError:
        return DEFAULT_CAP


def lookup_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("XLAKE_ARCHIVE_SECONDS", DEFAULT_SECONDS)))
    except ValueError:
        return DEFAULT_SECONDS


def lookup_delay() -> float:
    try:
        return max(MIN_DELAY, float(os.environ.get("XLAKE_ARCHIVE_DELAY", MIN_DELAY)))
    except ValueError:
        return MIN_DELAY


def default_fetch(url: str) -> FetchResult:
    from core import webfetch
    timeout = CDX_TIMEOUT if url.startswith(ac.CDX_ENDPOINT) else PAGE_TIMEOUT if "id_/" in url else None
    return webfetch.fetch_page(url, exact=True, timeout=timeout)


class _Stop(Exception):
    """The archive refused us or is failing: no more requests this run."""

    def __init__(self, outcome: str, reason: str):
        super().__init__(reason)
        self.outcome, self.reason = outcome, reason


class _Archive:
    def __init__(self, fetch: Callable[[str], FetchResult], delay: float, sleep: Callable[[float], None],
                 clock: Callable[[], float] = time.monotonic, deadline: Optional[float] = None):
        self.fetch, self.delay, self.sleep, self.clock, self.deadline = fetch, delay, sleep, clock, deadline
        self.requests = 0
        self.retries = 0
        self.fail_streak = 0  # web.archive.org requests in a row that failed after their retries
        self.final = ""
        self.cache: Dict[str, Tuple[str, str, str, str]] = {}

    def cached(self, url: str) -> bool:
        return url in self.cache

    def time_left(self) -> bool:
        return self.deadline is None or self.clock() < self.deadline

    def get(self, url: str, allow_empty: bool = False) -> Tuple[str, str, str]:
        """(kind, body, reason): kind 'ok' | 'miss' (404/410) | 'excluded' (the archive
        excludes this page) | 'failed'; ``reason`` is ``archive_cycles.reason_kind``. Raises
        ``_Stop`` on robots / a 403 that is not an exclusion (blocked) and a persisting 429
        (fetch_failed). ``self.final`` is the answer's URL after redirects. Each URL is fetched
        at most once per run (rows sharing a page share its answers); a transient failure is
        tried again after ``RETRY_WAITS`` while the time budget lasts."""
        if url not in self.cache:
            attempt = 0
            while True:
                answer, retry = self._get(url, allow_empty)
                if not retry or attempt >= len(RETRY_WAITS):
                    break
                wait = RETRY_WAITS[attempt]
                if self.deadline is not None and self.clock() + wait >= self.deadline:
                    break
                attempt += 1
                self.retries += 1
                self.sleep(wait)
            self.cache[url] = answer
            if not url.startswith(ac.AVAILABLE_ENDPOINT):  # the availability API is another host
                self.fail_streak = self.fail_streak + 1 if answer[0] == "failed" else 0
        kind, body, reason, self.final = self.cache[url]
        return kind, body, reason

    def _get(self, url: str, allow_empty: bool) -> Tuple[Tuple[str, str, str, str], bool]:
        """One request: (answer, worth_a_retry)."""
        if self.requests:
            self.sleep(self.delay)
        self.requests += 1
        self.final = url
        try:
            status, final, body, err = self.fetch(url)
        except Exception as exc:  # noqa: BLE001 - a fetch error is a failed read, never a crash
            why = ac.reason_kind(exc)
            why = why if why in ac.TRANSIENT or why == "tls" else "exception"
            return ("failed", "", why, url), True
        final = final or url
        stage = "cdx:" if url.startswith(ac.CDX_ENDPOINT) else "avail:" if url.startswith(ac.AVAILABLE_ENDPOINT) else "web:"
        if err and str(err).startswith("robots"):
            raise _Stop(ac.BLOCKED, stage + "robots")
        if status == 403:
            if ac.excluded_page(body):
                return ("excluded", "", "excluded", final), False
            raise _Stop(ac.BLOCKED, stage + "http_403")
        if status == 429:  # webfetch already waited (Retry-After): the archive asks us to stop
            raise _Stop(ac.FETCH_FAILED, stage + "http_429")
        if status in (404, 410):
            return ("miss", "", "http_%d" % status, final), False
        if err or status is None or status >= 400:
            why = ac.reason_kind(err, status)
            return ("failed", "", why, final), ac.transient(why, status)
        if not ((body or "").strip() or allow_empty):
            return ("failed", "", "empty", final), True
        return ("ok", body, "", final), False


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


def _available(archive: _Archive, url: str, recorded: str) -> Tuple[List[Tuple[str, str]], bool]:
    """(captures, none_in_window) from the availability API: the closest 200 capture in the
    window, or proof that no capture lies in it. ([], False): no answer, a failure or nothing
    usable; the CDX index is asked then. Never stops the run by itself except as
    ``_Archive.get`` does (robots, a non-exclusion 403, a persisting 429)."""
    kind, body, _why = archive.get(ac.available_query(url, recorded))
    if kind != "ok":
        return [], False
    return ac.parse_available(body, url, recorded), ac.available_none_in_window(body, url, recorded)


def lookup_row(row: Dict, archive: _Archive, today: date, checked_at: str, cdx_url: Optional[str] = None,
               shared: bool = False) -> str:
    """Look one row up; returns its outcome (raises ``_Stop`` after recording it). ``cdx_url``
    is the page's shared CDX query (default: this row's own window). A row on its own page
    asks the availability API first (``shared`` pages use the one CDX query)."""
    recorded = ac.recorded_deadline(row, today)
    url = ac.lookup_url(row)
    try:
        captures, none_in_window = ([], False) if shared else _available(archive, url, recorded)
        if none_in_window:
            ac.record_outcome(row, ac.NO_CAPTURE, checked_at, today)
            return ac.NO_CAPTURE
        if not captures:
            kind, body, why = archive.get(cdx_url or ac.cdx_query(url, recorded), allow_empty=True)
            if kind == "excluded":
                ac.record_outcome(row, ac.BLOCKED, checked_at, today, reason="cdx:excluded")
                return ac.BLOCKED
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
            if kind == "excluded":
                ac.record_outcome(row, ac.BLOCKED, checked_at, today, reason="web:excluded")
                return ac.BLOCKED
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
        sleep: Callable[[float], None] = time.sleep, seconds: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Add archived past cycles to due rows in place; returns the run's counts plus ``stopped``
    and ``seconds`` (wall clock spent)."""
    fetch = fetch or default_fetch
    cap = lookup_cap() if cap is None else cap
    delay = lookup_delay() if delay is None else max(0.0, delay)
    seconds = lookup_seconds() if seconds is None else max(0.0, seconds)
    now = now or datetime.now(timezone.utc)
    today, checked_at = now.date(), now.isoformat(timespec="seconds")
    counts: Dict[str, Any] = {k: 0 for k in COUNT_KEYS}
    counts["stopped"] = None
    reasons: Dict[str, int] = {}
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
    started = clock()
    archive = _Archive(fetch, delay, sleep, clock, started + seconds)
    for row in todo:
        cdx_url = query[ac.lookup_url(row)]
        fresh = not archive.cached(cdx_url)
        if fresh and not counts["stopped"] and not archive.time_left():
            counts["stopped"] = "time_budget"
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
        if archive.fail_streak >= FAIL_STOP and not counts["stopped"]:
            counts["stopped"] = "archive_failing"
    counts["requests"] = archive.requests
    counts["retries"] = archive.retries
    counts["seconds"] = round(clock() - started)
    counts["fail_reasons"] = sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_REASONS]
    return counts


def summary_line(category: str, counts: Dict[str, Any]) -> str:
    return ("archive_cycles: category=%s " % category
            + " ".join("%s=%d" % (k, counts.get(k, 0)) for k in COUNT_KEYS)
            + " seconds=%d" % counts.get("seconds", 0)
            + " stopped=%s" % (counts.get("stopped") or "-")
            + " fail_reasons=%s" % (",".join("%s:%d" % kv for kv in counts.get("fail_reasons") or ()) or "-"))
