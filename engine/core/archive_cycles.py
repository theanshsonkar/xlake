"""Past cycles from archived copies of a programme's OFFICIAL page (pure, no I/O).

A closed recurring programme with exactly one recorded cycle cannot be served as a
predicted next cycle (``core.cycles.judge``: ``one_cycle``). The Internet Archive
often holds a copy of the same official page from the previous cycle. This module
decides which rows to look up, which captures to read, whether a capture shows the
previous cycle, and stores the outcome; ``pipeline/archive_cycles`` does the I/O.

Rules:
  * Only the row's own ``official_url`` is looked up, never an aggregator.
  * Only rows that a second cycle helps, with exactly one past deadline recent enough
    that the next cycle still lies ahead (``RECENT_DAYS``), on an official page
    (``cycles.eligible``): a closed programme (a predictable closed reason, not
    predicted, no official recurring statement), which ``core.cycles`` can then predict;
    then an upcoming next-cycle row (the crawler's verdict on one past deadline), whose
    expected opening needs recurring evidence (``cycles.expected_opening``). Closed rows
    are looked up first.
  * Captures are found with the Wayback availability API (one fast answer: the capture
    closest to the target day); when that closest capture lies outside the window there is
    none in it (``no_capture``, no CDX query); the CDX index (slow, often failing) is asked
    only when the answer is empty, failed, or its closest capture in the window is not a 200.
  * Captures from about a year before the recorded deadline (+-``WINDOW_DAYS``).
  * A capture gives a past cycle only when it names the programme (the
    ``core.official_link`` title rule) and shows a cued applicant deadline
    ``MIN_GAP``-``MAX_GAP`` days before the recorded one.
  * The cycle is history only (``cycles.add_archived_cycle``): an archived page
    never sets the row's status, deadline or lifecycle. When the matched window states
    its applicant opening (an opening paired with that deadline), the cycle keeps it
    with the same quote and capture URL.

``row["archive_lookup"]`` = {outcome, checked_at, retry_after, [capture, fail_count,
reason]}. Outcomes (explicit enum, ``OUTCOMES``) and when the row is looked up again:
``found`` never; ``no_capture`` / ``no_match`` after ``RETRY_DAYS`` (180);
``blocked`` (robots, the archive refusing us, or the page excluded from the archive) after 30
days; ``fetch_failed`` 1, 2, 4, then every 7 days (``MAX_BACKOFF_DAYS``): a failure is the
archive being slow or unreachable, not a fact about the page, so a row is never parked for weeks.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode

from core import aggregators, cycles, lifecycle, no_read

FOUND, NO_CAPTURE, NO_MATCH, FETCH_FAILED, BLOCKED = "found", "no_capture", "no_match", "fetch_failed", "blocked"
OUTCOMES = (FOUND, NO_CAPTURE, NO_MATCH, FETCH_FAILED, BLOCKED)
RETRY_DAYS = {NO_CAPTURE: 180, NO_MATCH: 180, BLOCKED: 30}
MAX_BACKOFF_DAYS = 7

YEAR_DAYS = 365
WINDOW_DAYS = 75          # captures from (recorded deadline - 1 year) +- this
MIN_GAP, MAX_GAP = 330, 400  # an archived deadline this many days before the recorded one
# The next cycle (recorded deadline + 1 year, opening ~30 days before) must still be ahead.
RECENT_DAYS = YEAR_DAYS - 30
CDX_LIMIT = 20            # rows asked from the CDX index per lookup window
CDX_MAX_LIMIT = 100
PER_ROW = 2               # captures read per lookup
CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"
AVAILABLE_ENDPOINT = "https://archive.org/wayback/available"
CAPTURE_PREFIX = "https://web.archive.org/web/"


def _today(today) -> date:
    return today if isinstance(today, date) else date.fromisoformat(str(today)[:10])


def _record(row: Dict) -> Dict:
    rec = row.get("archive_lookup")
    return rec if isinstance(rec, dict) else {}


def official_url(row: Dict) -> Optional[str]:
    """The row's own official page, or None when it is missing or an aggregator."""
    url = row.get("official_url")
    if isinstance(url, str) and url.startswith("http") and not no_read.stopped(url) and not aggregators.is_aggregator_url(url):
        return url
    return None


def lookup_url(row: Dict) -> Optional[str]:
    """The page to look up: the official page the recorded deadline was quoted from (when it is
    on the official site's own domain), else ``official_url``. Never an aggregator."""
    from core import official_link
    base = official_url(row)
    if not base:
        return None
    listing = row.get("listing_url")
    if row.get("listing_id") and official_url({"official_url": listing}):
        return listing  # a listing row's dates are read from its listing page
    ev = row.get("official_evidence") if isinstance(row.get("official_evidence"), dict) else {}
    for key in ("last_deadline", "deadline", "programme_status"):
        item = ev.get(key)
        url = item.get("url") if isinstance(item, dict) and item.get("quote") else None
        if (isinstance(url, str) and url.startswith("http") and not no_read.stopped(url) and not aggregators.is_aggregator_url(url)
                and official_link.registrable(url) == official_link.registrable(base)):
            return url
    return base


def due(row: Dict, today) -> bool:
    rec = _record(row)
    if rec.get("outcome") == FOUND:
        return False
    retry = str(rec.get("retry_after") or "")
    if rec.get("outcome") == FETCH_FAILED:
        # The current backoff rule, not the one in force when the record was written: a failure
        # recorded under an older, longer backoff is not parked past today's limit.
        checked = str(rec.get("checked_at") or "")[:10]
        try:
            limit = (date.fromisoformat(checked)
                     + timedelta(days=backoff_days(int(rec.get("fail_count") or 1)))).isoformat()
        except ValueError:
            limit = ""
        if limit and (not retry or limit < retry):
            retry = limit
    return not retry or retry <= _today(today).isoformat()


def recorded_deadline(row: Dict, today) -> Optional[str]:
    """The one past deadline of a row that may gain an archived past cycle, else None
    (ignores ``archive_lookup``; see ``needs_lookup``)."""
    td = _today(today)
    if row.get("record_type") != "programme" or not official_url(row) or not cycles.eligible(row):
        return None
    if not target_kind(row):
        return None
    past = cycles.past_deadlines(row, td)
    if len(past) != 1:
        return None
    if (td - date.fromisoformat(past[0])).days > RECENT_DAYS:
        return None
    return past[0]


CLOSED_TARGET, NEXT_CYCLE_TARGET = "closed", "next_cycle"


def target_kind(row: Dict) -> Optional[str]:
    """Why a second cycle helps this row: ``closed`` (it can then be predicted), ``next_cycle``
    (an upcoming next-cycle row: recurring evidence for its expected opening), else None."""
    if lifecycle.is_predicted(row) or row.get("opens_pattern") or row.get("deadline_pattern"):
        return None  # predicted already, or an official statement already supports it
    state = lifecycle.state(row)
    if state == lifecycle.CLOSED and lifecycle.reason(row) in cycles.PREDICTABLE_REASONS:
        return CLOSED_TARGET
    if state == lifecycle.UPCOMING and row.get("deadline_basis") == "next_cycle" and not row.get("deadline"):
        return NEXT_CYCLE_TARGET
    return None


def priority(row: Dict, today) -> tuple:
    """Lookup order: closed rows first, then soonest next cycle (oldest recorded deadline)."""
    return (target_kind(row) != CLOSED_TARGET, recorded_deadline(row, today) or "", str(row.get("programme_id") or ""))


def needs_lookup(row: Dict, today) -> bool:
    return bool(recorded_deadline(row, today)) and due(row, today)


def target_date(recorded: str) -> date:
    return date.fromisoformat(recorded) - timedelta(days=YEAR_DAYS)


def cdx_query(url: str, recorded: str, last_recorded: Optional[str] = None) -> str:
    """CDX index query: 200 captures of exactly ``url``, one per day, within the window of
    ``recorded`` (or, for rows sharing one page, from ``recorded`` to ``last_recorded``: one
    query serves them all and each row keeps the captures in its own window)."""
    lo = target_date(recorded) - timedelta(days=WINDOW_DAYS)
    hi = target_date(max(recorded, last_recorded or recorded)) + timedelta(days=WINDOW_DAYS)
    limit = min(CDX_MAX_LIMIT, CDX_LIMIT * max(1, round((hi - lo).days / (2 * WINDOW_DAYS))))
    return CDX_ENDPOINT + "?" + urlencode({
        "url": url, "from": lo.strftime("%Y%m%d"), "to": hi.strftime("%Y%m%d"), "output": "json",
        "filter": "statuscode:200", "fl": "timestamp,original,mimetype,statuscode",
        "collapse": "timestamp:8", "limit": limit})


def available_query(url: str, recorded: str) -> str:
    """Wayback availability API: the capture of exactly ``url`` closest to a year before ``recorded``."""
    return AVAILABLE_ENDPOINT + "?" + urlencode({"url": url, "timestamp": target_date(recorded).strftime("%Y%m%d")})


def parse_available(payload: Any, url: str, recorded: str) -> List[Tuple[str, str]]:
    """[(timestamp, original)] of the closest capture when it is a 200 copy of exactly ``url``
    within the window, else [] (the caller then asks the CDX index)."""
    import json
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except ValueError:
        return []
    closest = ((data or {}).get("archived_snapshots") or {}).get("closest") if isinstance(data, dict) else None
    if not isinstance(closest, dict) or str(closest.get("status")) != "200" or closest.get("available") is False:
        return []
    ts = str(closest.get("timestamp") or "")
    link = str(closest.get("url") or "")
    marker = "/web/%s/" % ts
    original = link.split(marker, 1)[1] if ts and marker in link else ""
    d = _ts_date(ts)
    if not d or not original or _norm(original) != _norm(url) or aggregators.is_aggregator_url(original):
        return []
    if abs((d - target_date(recorded)).days) > WINDOW_DAYS:
        return []
    return [(ts, original)]


def available_none_in_window(payload: Any, url: str, recorded: str) -> bool:
    """True when the availability API's answer proves there is no capture of ``url`` in the
    window: the capture closest to the target day (any status) is of this page and lies outside
    the window, so none is closer. Empty or failed answers (its own "client timeout" error, no
    snapshot) prove nothing: the CDX index is asked then."""
    import json
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except ValueError:
        return False
    if not isinstance(data, dict) or data.get("error"):
        return False
    closest = (data.get("archived_snapshots") or {}).get("closest")
    if not isinstance(closest, dict):
        return False
    ts = str(closest.get("timestamp") or "")
    link = str(closest.get("url") or "")
    marker = "/web/%s/" % ts
    original = link.split(marker, 1)[1] if ts and marker in link else ""
    d = _ts_date(ts)
    if not d or not original or _norm(original) != _norm(url):
        return False
    return abs((d - target_date(recorded)).days) > WINDOW_DAYS


def capture_url(timestamp: str, original: str) -> str:
    """The raw (``id_``) form of a capture: the page as archived, without the archive's banner."""
    return "%s%sid_/%s" % (CAPTURE_PREFIX, timestamp, original)


def same_capture(final_url: Optional[str], original: str) -> bool:
    """A (redirected) capture answer is still a raw archived copy of ``original``: on the
    archive's host, in the ``id_`` form, of the same page (any timestamp)."""
    f = str(final_url or "")
    if not f.startswith(CAPTURE_PREFIX):
        return False
    stamp, sep, orig = f[len(CAPTURE_PREFIX):].partition("/")
    return bool(sep) and stamp.endswith("id_") and _norm(orig) == _norm(original)


# Connection-level failures, by the words urllib / socket put in the error text.
_CONN_REASONS = (("refused", "refused"), ("reset", "reset"), ("remotedisconnected", "closed"),
                 ("closed connection", "closed"), ("unreachable", "unreachable"),
                 ("name or service not known", "dns"), ("nodename", "dns"), ("getaddrinfo", "dns"),
                 ("temporary failure in name resolution", "dns"))
# Failures of the archive itself (slow, overloaded, dropping connections): worth a retry
# after a wait, and never a fact about the page.
TRANSIENT = frozenset({"timeout", "tls", "refused", "reset", "closed", "unreachable", "dns", "empty", "incompleteread",
                       "exception"})


def reason_kind(err: Any, status: Optional[int] = None) -> str:
    """A short, stable failure reason for logs: timeout, tls, refused, reset, closed, dns,
    http_<n>, robots, empty, ..."""
    text = str(err or "").lower()
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if text.startswith("tls") or "ssl" in text or "certificate" in text:
        return "tls"
    if text.startswith("robots"):
        return "robots"
    if status:
        return "http_%d" % status
    for needle, kind in _CONN_REASONS:
        if needle in text:
            return kind
    return (text.split(":")[0] or "failed")[:40]


def transient(kind: str, status: Optional[int] = None) -> bool:
    """A failure worth one more try after a wait: a timeout, a dropped connection or a 5xx.
    429 and 503 are not: ``core.webfetch`` already waited on them (Retry-After)."""
    if status is not None and status >= 500:
        return status != 503
    return kind in TRANSIENT


# The archive answers 403 with this text for a page its owner excluded: a fact about that
# page (``blocked`` for this row), not the archive refusing us (which stops the run).
_EXCLUDED_MARKERS = ("blocked site error", "administrativeaccessexception", "excluded from the wayback machine",
                     "this url has been excluded", "robots.txt query exclusion")


def excluded_page(body: str) -> bool:
    text = str(body or "")[:20000].lower()
    return any(m in text for m in _EXCLUDED_MARKERS)


def _ts_date(ts: str) -> Optional[date]:
    try:
        return datetime.strptime(str(ts)[:8], "%Y%m%d").date()
    except ValueError:
        return None


def parse_cdx(payload: Any, url: str, recorded: str) -> List[Tuple[str, str]]:
    """[(timestamp, original)] from a CDX JSON answer (header row first), html 200
    captures only, one per day, closest to a year before ``recorded`` first. Captures
    of another URL (or an aggregator) are dropped."""
    import json
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except ValueError:
        return []
    if not isinstance(data, list) or len(data) < 2 or not isinstance(data[0], list):
        return []
    head = [str(h) for h in data[0]]
    idx = {k: head.index(k) for k in ("timestamp", "original", "statuscode", "mimetype") if k in head}
    if "timestamp" not in idx or "original" not in idx:
        return []
    want = _norm(url)
    t = target_date(recorded)
    seen, out = set(), []
    for item in data[1:]:
        if not isinstance(item, list) or len(item) < len(head):
            continue
        ts, orig = str(item[idx["timestamp"]]), str(item[idx["original"]])
        if "statuscode" in idx and str(item[idx["statuscode"]]) != "200":
            continue
        if "mimetype" in idx and "html" not in str(item[idx["mimetype"]]):
            continue
        d = _ts_date(ts)
        if not d or d in seen or _norm(orig) != want or aggregators.is_aggregator_url(orig):
            continue
        if abs((d - t).days) > WINDOW_DAYS:
            continue
        seen.add(d)
        out.append((ts, orig))
    out.sort(key=lambda p: (abs((_ts_date(p[0]) - t).days), p[0]))
    return out


def _norm(url: str) -> str:
    """Scheme-, www-, default-port- and trailing-slash-insensitive form (the CDX ``original``
    may differ so)."""
    u = str(url or "").strip().split("#")[0]
    u = u.split("://", 1)[-1]
    if u.startswith("www."):
        u = u[4:]
    host, _, rest = u.partition("/")
    host = host.lower()
    for port in (":80", ":443"):
        if host.endswith(port):
            host = host[:-len(port)]
    return host + "/" + rest.rstrip("/")


def match_cycle(windows: Iterable[Dict], recorded: str) -> Optional[Dict]:
    """The archived applicant-deadline window that is the previous cycle: its deadline
    ``MIN_GAP``-``MAX_GAP`` days before ``recorded`` (closest to one year)."""
    rec = date.fromisoformat(recorded)
    best = None
    for w in windows:
        end = w.get("end")
        if not isinstance(end, date):
            continue
        gap = (rec - end).days
        if MIN_GAP <= gap <= MAX_GAP and (best is None or abs(gap - YEAR_DAYS) < abs((rec - best["end"]).days - YEAR_DAYS)):
            best = w
    return best


def backoff_days(fail_count: int) -> int:
    return min(MAX_BACKOFF_DAYS, 2 ** max(0, fail_count - 1))


def record_outcome(row: Dict, outcome: str, checked_at: str, today, capture: Optional[str] = None,
                   reason: Optional[str] = None) -> Dict:
    """Store the lookup result. Never touches status, deadline or lifecycle."""
    if outcome not in OUTCOMES:
        raise ValueError("unknown archive_lookup outcome: %r" % outcome)
    td = _today(today)
    prev = _record(row)
    rec: Dict[str, Any] = {"outcome": outcome, "checked_at": checked_at, "retry_after": None}
    if capture:
        rec["capture"] = capture
    if reason:
        rec["reason"] = reason
    if outcome == FETCH_FAILED:
        fails = int(prev.get("fail_count") or 0) + 1 if prev.get("outcome") == FETCH_FAILED else 1
        rec["fail_count"] = fails
        rec["retry_after"] = (td + timedelta(days=backoff_days(fails))).isoformat()
    elif outcome != FOUND:
        rec["retry_after"] = (td + timedelta(days=RETRY_DAYS[outcome])).isoformat()
    row["archive_lookup"] = rec
    return rec


def accept(row: Dict, window: Dict, recorded: str, capture: str, original: str, today) -> bool:
    """Add the matched archived window to the row's cycle history (history only)."""
    ts = capture[len(CAPTURE_PREFIX):].split("id_/", 1)[0] if capture.startswith(CAPTURE_PREFIX) else ""
    d = _ts_date(ts)
    evidence = {"quote": str(window.get("quote") or "")[:300], "url": capture, "original_url": original,
                "captured_at": d.isoformat() if d else None}
    return cycles.add_archived_cycle(row, window["end"].isoformat(), evidence, today, opens=paired_opening(window))


def paired_opening(window: Dict) -> Optional[str]:
    """The applicant opening the archived window states for its deadline, else None."""
    start, end = window.get("start"), window.get("end")
    if not (isinstance(start, date) and isinstance(end, date)) or not start < end or not window.get("opening_paired"):
        return None
    return start.isoformat() if (end - start).days <= cycles.MAX_WINDOW_DAYS else None
