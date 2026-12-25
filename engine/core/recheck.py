"""Smart recheck schedule for programme seeds (pure, no I/O).

A daily run used to re-fetch every seed. Now each seed is fetched only when it
is "due", judged from its existing lake row:

* no row, or no readable ``last_checked_at``      -> due now ("new")
* open/listed/recheck_due, deadline within 14 days or none -> check every day
* open/listed/recheck_due, deadline more than 14 days away -> check every 7 days
* upcoming (next cycle)                            -> check every 7 days
* closed                                           -> check every 30 days

A row storing a level that none of its own words prove (``core.level_proof.unproven``) is also read once,
sooner than its interval, so the reader can keep the page's level sentence (``level_rereads``). Any successful
read stamps ``level_read``, so it is not asked again; a few rows per host are taken in one run.

A seed is due once its age reaches the interval minus 2 hours, so a daily cron
that drifts a little earlier still counts. Set XLAKE_RECHECK_ALL=1 to fetch all.
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Collection, Dict, Iterable, Optional, Set, Tuple
from urllib.parse import urlsplit

from core import level_proof, lifecycle

NEAR_DEADLINE_DAYS = 14
INTERVAL_NEAR = timedelta(days=1)
INTERVAL_FAR = timedelta(days=7)
INTERVAL_UPCOMING = timedelta(days=7)
INTERVAL_CLOSED = timedelta(days=30)
TOLERANCE = timedelta(hours=2)
LEVEL_UNPROVEN = "level_unproven"
LEVEL_READER = 1  # ``level_read`` of a row read by the current level reader; raise it to ask once more
LEVEL_PER_HOST = 8  # extra reads of one host in one category's run


def _parse_ts(value) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def level_rereads(rows: Iterable[Dict], now: datetime) -> Set[str]:
    """``programme_id`` of the rows to read this run for their level: read from an official page, not hand
    verified, not closed, not yet read by ``LEVEL_READER``, level unproven; at most ``LEVEL_PER_HOST`` a host,
    in an order that changes daily so a page that keeps failing never holds the others back."""
    waiting: Dict[str, list] = {}
    for row in rows:
        key = row.get("programme_id")
        if (not key or row.get("level_read") == LEVEL_READER or row.get("source_mechanism") != "official_html"
                or row.get("manually_verified") or row.get("verification_basis")
                or lifecycle.state(row) == lifecycle.CLOSED or not level_proof.unproven(row)):
            continue
        waiting.setdefault(urlsplit(str(row.get("official_url") or "")).netloc.lower(), []).append(key)
    day = now.date().isoformat()
    return {key for keys in waiting.values()
            for key in sorted(keys, key=lambda k: hashlib.sha1((day + k).encode()).hexdigest())[:LEVEL_PER_HOST]}


def programme_due(row: Optional[Dict], now: datetime, rereads: Collection[str] = ()) -> Tuple[bool, str]:
    """Return (due, reason). Reasons: new, open_near, open_far, upcoming, closed, and ``level_unproven`` for a
    row of ``rereads`` (``level_rereads``) its interval would skip."""
    last = _parse_ts(row.get("last_checked_at")) if row else None
    if last is None:
        return True, "new"
    state = lifecycle.state(row)
    if state == lifecycle.CLOSED:
        reason, interval = "closed", INTERVAL_CLOSED
    elif state == lifecycle.UPCOMING:
        reason, interval = "upcoming", INTERVAL_UPCOMING
    else:
        deadline = lifecycle._deadline(row)
        if deadline is None or (deadline - now.date()).days <= NEAR_DEADLINE_DAYS:
            reason, interval = "open_near", INTERVAL_NEAR
        else:
            reason, interval = "open_far", INTERVAL_FAR
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if now - last >= interval - TOLERANCE:
        return True, reason
    if row.get("programme_id") in rereads:
        return True, LEVEL_UNPROVEN
    return False, reason
