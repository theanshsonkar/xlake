"""Freshness / retirement guard for the job lake (pure, offline-testable).

Rules (the "never retire on a failed fetch" invariant is the first one):

* a row on a board that was attempted but NOT read cleanly (failed, partial,
  truncated, or a sharp drop: ``sharp_drop``) is never retired, however old it is; when the failure says the site
  refused us (``core.read_state``: HTTP 401/403/429, robots, a bot challenge) the row
  is labelled ``read_blocked`` (a label only, as on programme rows), so its
  confirmation lapses as ``blocked`` rather than ``not_confirmed_recently``;
* a row absent from a board that WAS read cleanly is retired at once; a read that
  covered only part of a board (``core.read_scope``: a country-filtered career site)
  judges only the rows inside the scopes it read completely;
* a row of a BLOCKED board (``core.board_access``) that the employer's own careers site,
  read completely for the row's country, no longer lists is closed as
  ``not_on_employer_site`` (``core.front_replace``: the careers site's live rows replace
  the board's old rows);
* a row whose board is no longer in the registry (and is not a self-managed
  source) and that has not been confirmed for ``days`` days is retired.

A live posting not confirmed by a board read within its window (7 days,
``lifecycle.POSTING_CONFIRM_DAYS``) is NOT closed: ``lifecycle.reconcile`` (finalize)
moves it to recheck_due (the one time-driven rule for every row). A later clean read
that lists it re-opens it (the sweep's SEEN_OPEN, which also clears ``read_blocked``);
a clean read that no longer lists it closes it (absent_from_board), as for a live row.

Retiring closes the row (``lifecycle.close``) so it
stops serving; it is kept in the lake with the reason.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, Optional, Set, Tuple

from core import front_replace, lifecycle, read_scope, read_state, shards

RETIRE_DAYS = 21
# Platforms whose rows are refreshed by their own collector, not by board sweeps.
SELF_MANAGED_PLATFORMS = frozenset({"zshah101-list"})


def sharp_drop(before: int, listed: int) -> bool:
    """A read that lists far fewer postings than the board's live rows (the shard drop guard's
    thresholds): taken as cut off, so it closes nothing. Small boards are not judged."""
    return before >= shards.DROP_GUARD_MIN_ROWS and listed < before * shards.DROP_GUARD_RATIO


def _parse(ts) -> Optional[datetime]:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _retire(r: Dict, now: str, reason: str) -> None:
    lifecycle.close(r, now, reason)


def _guarded(r: Dict) -> bool:
    """The sweep decides this posting's liveness: a board-sweep posting (no
    record_type; programmes and hackathons pass through untouched) that is live, or
    recheck_due only because no board read confirmed it in time (its lifecycle_reason
    is a window reason, ``lifecycle.EXPIRY_REASONS``; another writer's reason is left alone)."""
    if r.get("record_type"):
        return False
    return lifecycle.is_live_state(r) or (
        lifecycle.is_recheck_due(r) and lifecycle.reason(r) in lifecycle.EXPIRY_REASONS)


# A board deferred because its cluster's pacer gave up (core.pacing ``*_exhausted_<reason>``):
# the reasons that mean the site refused us. ``budget``/``deadline`` only mean time ran out.
_PACER_REFUSALS = {"challenge": "bot_challenge", "rate_limited": "http_429", "strikes": "http_429",
                   "retry_after_too_long": "http_429"}


def blocked_label(reason) -> Optional[str]:
    """The ``read_blocked`` label of a failed or deferred board read that the site refused
    (a short bucket such as ``http_429`` or ``bot_challenge``), None for any other failure."""
    text = str(reason or "").lower()
    if "exhausted_" in text:
        return _PACER_REFUSALS.get(text.rsplit("exhausted_", 1)[1].strip())
    # An adapter prefix ("phenom_search_http_403") hides the status code from the
    # classifier's word boundaries, so it reads the text with "_" as spaces too.
    if read_state.BLOCKED not in (read_state.classify_reason(reason),
                                  read_state.classify_reason(text.replace("_", " "))):
        return None
    for bucket in read_state.BLOCKED_REASONS:
        if bucket in text or bucket.replace("_", " ") in text:
            return bucket
    if "429" in text:
        return "http_429"
    if "403" in text or "401" in text:
        return "http_403"
    return "blocked"


def _closed_by_front(r: Dict) -> bool:
    """Closed because the employer's careers site did not list it (a later read may)."""
    return (not r.get("record_type") and lifecycle.is_closed(r)
            and lifecycle.reason(r) == front_replace.NOT_ON_EMPLOYER_SITE)


def apply(rows: Iterable[Dict], found_keys_of: Set[int], boards_read,
          attempted: Optional[Set[Tuple[str, str]]], registry_boards: Optional[Set[Tuple[str, str]]],
          now: str, days: int = RETIRE_DAYS,
          failures: Optional[Dict[Tuple[str, str], str]] = None,
          front_reads=None, blocked: Optional[Set[Tuple[str, str]]] = None,
          requisition_of=None) -> Dict[str, int]:
    """``found_keys_of`` holds id(row) of rows confirmed this run. ``failures``: board ->
    the failure text of a board attempted but not read cleanly (labels ``read_blocked``).
    ``boards_read``: ``{board: coverage}`` (``core.read_scope``), or a set of boards read
    whole and clean. ``front_reads``: ``{board key: [FrontRead]}`` of the employer career
    sites that front a board (``core.front_replace.by_board``); ``blocked``: the boards in
    the blocked access state; ``requisition_of``: row -> requisition."""
    rows = list(rows)
    gone_elsewhere, listed_elsewhere = {}, {}
    if front_reads and blocked and requisition_of:
        judgeable = [r for r in rows if id(r) not in found_keys_of
                     and (_guarded(r) or _closed_by_front(r))]
        listed_elsewhere = front_replace.present(judgeable, front_reads, blocked, requisition_of)
        gone_elsewhere = front_replace.absent(
            [r for r in judgeable if _guarded(r)], front_reads, blocked, requisition_of)
    covered_by = read_scope.normalise(boards_read)
    attempted = attempted or set()
    failures = failures or {}
    stats = {"absent_from_board": 0, "board_gone_unconfirmed": 0,
             "blocked_failed_board": 0, "read_blocked": 0, "outside_read_scope": 0,
             front_replace.NOT_ON_EMPLOYER_SITE: 0, "confirmed_by_front": 0}
    now_dt = _parse(now) or datetime.now(timezone.utc)
    cutoff = now_dt - timedelta(days=days)
    for r in rows:
        if id(r) in found_keys_of:
            r.pop("read_blocked", None)  # a read listed it: the last read was not refused
            continue
        if id(r) in listed_elsewhere:
            fr = listed_elsewhere[id(r)]
            lifecycle.transition(r, lifecycle.SEEN_OPEN, fr.read_at)
            r["last_seen"] = fr.read_at
            r["confirmed_by_front"] = fr.front
            r.pop("closed_by_front", None)
            r.pop("read_blocked", None)
            stats["confirmed_by_front"] += 1
            continue
        if not _guarded(r):
            continue
        board = (r.get("platform"), r.get("token"))
        if board in covered_by and read_scope.judged(r, covered_by[board]):
            _retire(r, now, "absent_from_board")
            stats["absent_from_board"] += 1
        elif id(r) in gone_elsewhere:
            _retire(r, now, front_replace.NOT_ON_EMPLOYER_SITE)
            r.pop("read_blocked", None)
            r["closed_by_front"] = gone_elsewhere[id(r)].front
            stats[front_replace.NOT_ON_EMPLOYER_SITE] += 1
        elif board in covered_by and board not in failures:
            stats["outside_read_scope"] += 1  # read clean, but not the part this row is in
        elif board in attempted:
            stats["blocked_failed_board"] += 1  # failed read never retires
            label = blocked_label(failures.get(board))
            if label:
                r["read_blocked"] = label
                stats["read_blocked"] += 1
        elif (registry_boards is not None and board not in registry_boards
              and board[0] not in SELF_MANAGED_PLATFORMS):
            seen = _parse(r.get("last_seen"))
            if seen is not None and seen < cutoff:
                _retire(r, now, "board_gone_unconfirmed_{}d".format(days))
                stats["board_gone_unconfirmed"] += 1
    return stats
