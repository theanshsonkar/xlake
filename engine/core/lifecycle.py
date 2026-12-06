"""Single definition of an opportunity's lifecycle (pure, no I/O).

``lifecycle`` is derived from the legacy liveness flags (``is_live``,
``needs_confirmation``, ``programme_status``/``status``), which stay the source
of truth in phase 1. It is deliberately NOT called ``status`` (hackathons and
the Supabase table already use that name).

States:
  open        live and accepting applications (or no known deadline)
  upcoming    live next-cycle row (programme_status/status == "upcoming")
  unverified  needs_confirmation: shown only as "check the source"
  closed      not live; carries ``closed_reason`` and ``closed_at``

``reconcile`` runs once per shard at finalize, so every crawl leg ends with
consistent flags: dead stamps are removed from live rows, and open/unverified
rows whose ISO deadline has passed are closed (even if the page fetch failed).

Phase 2 (writers): code that changes a row's liveness calls ``transition(row,
event, now, reason=...)`` (or ``initial(record, state)`` for a freshly built
record, ``parse_confidence`` for an actionable parse record). This module is the
only place that knows how states map to the legacy flags, and every writer here
stamps ``lifecycle`` too; ``tests/test_lifecycle_writers.py`` fails if another
module writes them.

Phase 3 (readers): code that decides liveness or serving calls ``state`` /
``is_live_state`` / ``is_unverified`` / ``is_closed`` / ``is_active`` /
``servable`` / ``pending_confirmation``; the legacy Supabase columns come from
``legacy_columns`` / ``RETIRED_COLUMNS``. ``tests/test_lifecycle_readers.py``
fails if another module reads ``is_live`` / ``needs_confirmation`` (outside a
listed projection copy) and pins the D1/Supabase output.
"""
from __future__ import annotations

from datetime import date
from typing import Dict, Iterable, Optional

OPEN, UPCOMING, UNVERIFIED, CLOSED = "open", "upcoming", "unverified", "closed"
_DEAD_STAMPS = ("went_dead_at", "liveness_reason", "closed_reason", "closed_at")
# hidden_reason values that only describe liveness (set by retire steps). On a row
# that is live again they are stale; quality reasons are left alone.
_LIVENESS_HIDDEN = ("closed_deadline_passed", "stale_needs_confirmation")
LIVENESS_HIDDEN = frozenset(_LIVENESS_HIDDEN)
# hidden_reason values that say another row, category or nobody backs this row
# (WITHDRAWN/HIDDEN reasons that are not liveness). Such a row is never served,
# whatever its flags (``withheld``). Job classification reasons (core.filters)
# are a different axis and are not listed here.
NOT_SERVED_HIDDEN = frozenset({"source_removed", "duplicate_category",
                               "duplicate_same_category", "duplicate_other_category"})
FLAGS = ("is_live", "needs_confirmation") + _DEAD_STAMPS


def _opening(row: Dict) -> Optional[date]:
    """Opening date, only when it is quote-dated (see pipeline.rowshape._dated_opens)."""
    v = row.get("opening_date")
    if not (isinstance(v, str) and len(v) >= 10):
        return None
    try:
        d = date.fromisoformat(v[:10])
    except ValueError:
        return None
    from categories.programme_core import official_opening_quote, opening_date_holds
    if row.get("programme_id") in opening_date_holds():
        return None
    dated = row.get("opens_quote_dated")
    if dated is None:
        q = ((row.get("official_evidence") or {}).get("opening_date") or {}).get("quote")
        dated = bool(official_opening_quote(q, d.isoformat()))
    return d if dated else None


def infer(row: Dict, today: Optional[date] = None) -> str:
    """Lifecycle from legacy flags. A row with no ``is_live`` key counts as live
    (same default as core.retire) unless it needs confirmation. With ``today``, a
    live programme whose official opening date is still ahead is ``upcoming``
    (whatever its programme_status says, e.g. "rolling")."""
    if row.get("needs_confirmation") is True and row.get("is_live") is not True:
        return UNVERIFIED
    if row.get("is_live", True) is True:
        o = _opening(row)
        if today and row.get("record_type") == "programme" and o and o > today:
            return UPCOMING
        if row.get("programme_status") == "upcoming" or row.get("status") == "upcoming":
            return UPCOMING
        return OPEN
    return CLOSED


def _deadline(row: Dict) -> Optional[date]:
    for key in ("deadline", "registration_deadline"):
        v = row.get(key)
        if isinstance(v, str) and len(v) >= 10:
            try:
                return date.fromisoformat(v[:10])
            except ValueError:
                continue
    return None


def deadline_passed(row: Dict, today: Optional[date] = None) -> bool:
    """True when the row has an ISO deadline strictly before ``today`` (UTC)
    and is not an upcoming (next-cycle) row."""
    if row.get("programme_status") == "upcoming" or row.get("status") == "upcoming":
        return False
    o = _opening(row)
    if row.get("record_type") == "programme" and o and o > (today or date.today()):
        return False
    d = _deadline(row)
    if d is None:
        return False
    return d < (today or date.today())


# --- Events -----------------------------------------------------------------
# Derived from what the writers do. Hand verification is not its own event: the
# verified status maps onto SEEN_OPEN / SEEN_CLOSED / NEEDS_CONFIRMATION. Open vs
# upcoming is not an event either: a live row is ``upcoming`` when its own
# programme_status/status (or a quote-dated future opening) says so.
SEEN_OPEN = "seen_open"
"""A successful read, collector listing or verification shows the row open, rolling
or next-cycle. Clears needs_confirmation and every dead stamp."""
SEEN_CLOSED = "seen_closed"
"""A successful read says closed/ended/removed. A verdict: needs_confirmation is
cleared. ``reason`` (optional) is recorded as liveness_reason/closed_reason."""
DEADLINE_PASSED = "deadline_passed"
"""The row's ISO deadline is past. Dies on its deadline date (stable stamp); a
programme becomes programme_status=closed, hidden as closed_deadline_passed."""
NEEDS_CONFIRMATION = "needs_confirmation"
"""Facts cannot be confirmed (uncertain parse, verification expired, URL flag, not
reconfirmed in time). Shown only as "check the source". ``reason`` (optional)
is recorded as liveness_reason."""
HIDDEN = "hidden"
"""Stop serving for a non-liveness reason (duplicate, other owner, stale
unconfirmed, closed with past deadline). ``reason`` is the hidden_reason; a row
already hidden keeps its first reason."""
WITHDRAWN = "withdrawn"
"""No longer backed (seed removed, page stopped listing it, lost a cross-category
tie) but not a closed verdict: is_live becomes False and needs_confirmation is
left as it is, so a row with a pending confirmation is unverified, any other row
closed. ``reason`` (optional) overwrites hidden_reason."""
READ_FAILED = "read_failed"
"""A failed, blocked or partial read. Trust rule: it never closes or retires
anything, so this is an explicit no-op from every state."""

EVENTS = (SEEN_OPEN, SEEN_CLOSED, DEADLINE_PASSED, NEEDS_CONFIRMATION, HIDDEN, WITHDRAWN, READ_FAILED)
STATES = (OPEN, UPCOMING, UNVERIFIED, CLOSED)

LIVE = "live"  # table target: open or upcoming, read from the row after the write
NOT_LIVE = "not_live"  # table target: unverified if needs_confirmation is pending, else closed
SAME = "same"  # table target: no change, nothing is written


class InvalidTransition(ValueError):
    """An event that is not allowed from the row's current state."""


def _table() -> Dict[tuple, Optional[str]]:
    t: Dict[tuple, Optional[str]] = {}
    for s in STATES:
        t[(s, SEEN_OPEN)] = LIVE
        t[(s, SEEN_CLOSED)] = CLOSED
        t[(s, DEADLINE_PASSED)] = CLOSED
        t[(s, NEEDS_CONFIRMATION)] = UNVERIFIED
        t[(s, HIDDEN)] = CLOSED
        t[(s, WITHDRAWN)] = CLOSED
        t[(s, READ_FAILED)] = SAME
    # A pending confirmation is not overturned by a missing source (it is kept on
    # a live row too, where an older writer left needs_confirmation=True).
    for s in (OPEN, UPCOMING, UNVERIFIED):
        t[(s, WITHDRAWN)] = NOT_LIVE
    # Disallowed: a next-cycle row has no current deadline to pass (deadline_passed()
    # is False for it, so reconcile never asks). None = raise InvalidTransition.
    t[(UPCOMING, DEADLINE_PASSED)] = None
    return t


TRANSITIONS: Dict[tuple, Optional[str]] = _table()


def _pop_stamps(row: Dict) -> None:
    for k in _DEAD_STAMPS:
        row.pop(k, None)


def transition(row: Dict, event: str, now: Optional[str] = None, *,
               reason: Optional[str] = None, today: Optional[date] = None) -> str:
    """Apply ``event`` to ``row``: look up (current lifecycle, event) in
    ``TRANSITIONS``, write ``lifecycle`` and every legacy flag for the new state,
    and return the new state. ``now`` is the timestamp for a new dead stamp.

    Flags per resulting state:
      live        is_live=True; needs_confirmation and dead stamps removed
      unverified  is_live=False, needs_confirmation=True; went_dead_at,
                  closed_reason, closed_at removed; on NEEDS_CONFIRMATION
                  liveness_reason=reason or removed
      closed      is_live=False, needs_confirmation=False; an existing went_dead_at
                  is kept, else it is ``now`` (none written when ``now`` is None);
                  with a reason also liveness_reason, closed_reason, closed_at
                  (else reconcile fills closed_reason/closed_at at finalize)
    """
    if event not in EVENTS:
        raise ValueError("unknown lifecycle event: {!r}".format(event))
    current = infer(row, today)
    target = TRANSITIONS[(current, event)]
    if target is None:
        raise InvalidTransition("{} is not allowed from {}".format(event, current))
    if target == SAME:
        return current
    if target == LIVE:
        row["is_live"] = True
        row.pop("needs_confirmation", None)
        _pop_stamps(row)
        row["lifecycle"] = infer(row, today)
        return row["lifecycle"]
    if event == HIDDEN:
        if not reason:
            raise ValueError("HIDDEN needs a reason (the hidden_reason)")
        row["hidden_reason"] = row.get("hidden_reason") or reason
    elif event == WITHDRAWN and reason:
        row["hidden_reason"] = reason
    if target == NOT_LIVE:
        target = UNVERIFIED if row.get("needs_confirmation") is True else CLOSED
    if target == UNVERIFIED:
        row["is_live"] = False
        row["needs_confirmation"] = True
        for k in ("went_dead_at", "closed_reason", "closed_at"):
            row.pop(k, None)
        if event == NEEDS_CONFIRMATION:
            if reason:
                row["liveness_reason"] = reason
            else:
                row.pop("liveness_reason", None)
        row["lifecycle"] = UNVERIFIED
        return UNVERIFIED
    # target == CLOSED
    dead_at = row.get("went_dead_at") or now
    if event == DEADLINE_PASSED:
        reason = "deadline_passed"
        if _deadline(row):
            # Stable: the row died on its deadline, so re-closing it after a
            # collector re-opens it never moves the timestamp.
            dead_at = _deadline(row).isoformat()
    row["is_live"] = False
    row["needs_confirmation"] = False
    if dead_at:
        row["went_dead_at"] = dead_at
    if reason and event in (SEEN_CLOSED, DEADLINE_PASSED):
        row["liveness_reason"] = reason
        row["closed_reason"] = reason
        row["closed_at"] = dead_at
    if event == DEADLINE_PASSED and row.get("record_type") == "programme" \
            and row.get("programme_status") != "upcoming":
        row["programme_status"] = "closed"
        if not row.get("hidden_reason"):
            row["hidden_reason"] = "closed_deadline_passed"  # as retire_closed does
    row["lifecycle"] = CLOSED
    return CLOSED


def not_reconfirmed(row: Dict, now: Optional[str] = None,
                    reason: str = "not_reconfirmed") -> str:
    """A row its source did not return, past the reconfirm window, after a failed
    read. A live or unverified row needs confirmation; a closed row stays closed
    (READ_FAILED: a failed read never revives or closes anything)."""
    if infer(row) == CLOSED:
        return transition(row, READ_FAILED, now)
    return transition(row, NEEDS_CONFIRMATION, now, reason=reason)


def withheld(row: Dict) -> bool:
    """True when the row's hidden_reason says it is not ours to serve (orphaned
    seed, duplicate, other owner): never served, whatever its liveness flags."""
    return row.get("hidden_reason") in NOT_SERVED_HIDDEN


# --- Readers (phase 3) --------------------------------------------------------
# Code outside this module decides liveness through these, never by reading the
# legacy flags (tests/test_lifecycle_readers.py). The flags are still written (the
# legacy Supabase columns) and stay the truth this phase: ``state`` returns the
# stored ``lifecycle`` unless the flags contradict it (open and upcoming never
# contradict each other: they differ only by the opening date / programme_status).
# Every writer here stamps ``lifecycle`` and finalize reconciles it, so on lake rows
# they always agree (tests/test_lifecycle_readers.py checks every writer path).
LIVE_STATES = (OPEN, UPCOMING)


def _coarse(s: str) -> str:
    return OPEN if s in LIVE_STATES else s


def _flag_verdict(row: Dict) -> bool:
    """The legacy flags record a verdict: is_live is present, or a confirmation is
    pending. Without one, infer()'s "live" is only its default."""
    return "is_live" in row or row.get("needs_confirmation") is True


def state(row: Dict, today: Optional[date] = None) -> str:
    """The row's lifecycle: the stored ``lifecycle`` when present and not
    contradicted by the legacy flags, else ``infer(row, today)`` (a record no
    writer has stamped yet, such as an actionable parse record)."""
    stored = row.get("lifecycle")
    if stored in STATES and not _flag_verdict(row):
        return stored
    inferred = infer(row, today)
    if stored in STATES and _coarse(stored) == _coarse(inferred):
        return stored
    return inferred


def is_live_state(row: Dict) -> bool:
    """Open or upcoming (a row with no verdict yet counts as live, as in infer)."""
    return state(row) in LIVE_STATES


def is_unverified(row: Dict) -> bool:
    return state(row) == UNVERIFIED


def is_closed(row: Dict) -> bool:
    return state(row) == CLOSED


def is_active(row: Dict) -> bool:
    """Live or unverified: anything but closed."""
    return state(row) != CLOSED


def servable(row: Dict) -> bool:
    """Liveness half of the serving rule: unverified ("check the source"), or live
    on a recorded verdict. A row whose flags record no verdict (no is_live, no
    pending confirmation) is never served, although ``infer`` counts it as live so a
    retire step can close it. Exactly ``is_live is True or needs_confirmation is True``
    (the serving rule before phase 3)."""
    if not _flag_verdict(row):
        return False
    s = state(row)
    return s == UNVERIFIED or (s in LIVE_STATES and row.get("is_live") is True)


def pending_confirmation(row: Dict) -> bool:
    """A confirmation is pending, whatever the row's state: unverified rows, a parse
    record whose open status is undated, and a live row an older writer left with
    needs_confirmation=True (WITHDRAWN keeps it; see the transition table)."""
    return row.get("needs_confirmation") is True


def has_verdict(row: Dict) -> bool:
    """A liveness verdict is recorded (``lifecycle`` or a legacy flag is present)."""
    return any(k in row for k in ("lifecycle", "is_live", "needs_confirmation"))


RETIRED_COLUMNS = {"is_live": False, "needs_confirmation": False}
"""Legacy Supabase columns of a soft-retired (no longer served) row."""


def is_retired_projection(stored: Dict) -> bool:
    """A stored Supabase row whose legacy columns say it is soft-retired (RETIRED_COLUMNS):
    the store already hides it."""
    return all(stored.get(k) is v for k, v in RETIRED_COLUMNS.items())


def legacy_columns(row: Dict) -> Dict[str, bool]:
    """The legacy Supabase ``is_live`` / ``needs_confirmation`` columns of a served row
    (a projection of the flags, copied as they are)."""
    return {"is_live": bool(row.get("is_live", False)),
            "needs_confirmation": bool(row.get("needs_confirmation", False))}


def without_flags(record: Dict) -> Dict:
    """``record`` minus the liveness flags and ``lifecycle``: facts to overlay on a
    lake row without touching its state."""
    return {k: v for k, v in record.items() if k not in FLAGS and k != "lifecycle"}


def initial(record: Dict, state: str) -> str:
    """Flags and ``lifecycle`` for a freshly built record (a parse result or a new
    collector row) before it reaches the lake. Writes no dead stamps."""
    if state in (OPEN, UPCOMING):
        record["is_live"] = True
        record.pop("needs_confirmation", None)
    elif state == UNVERIFIED:
        record["is_live"] = False
        record["needs_confirmation"] = True
    elif state == CLOSED:
        record["is_live"] = False
        record["needs_confirmation"] = False
    else:
        raise ValueError("unknown lifecycle state: {!r}".format(state))
    record["lifecycle"] = infer(record)
    return record["lifecycle"]


def parse_confidence(record: Dict, dated: bool) -> str:
    """An actionable parse record (open/rolling/opening soon) says whether its open
    status is backed by a date: ``needs_confirmation = not dated``. Unlike
    ``initial`` it writes no ``is_live``: an actionable parse record carries no
    liveness verdict of its own; merge_programmes decides the lake row's state
    (an undated one never overturns a confirmed row). ``lifecycle`` is written
    only when the record already carries one (golden parse snapshots pin the
    record shape); ``state()`` infers it otherwise."""
    record["needs_confirmation"] = not dated
    if "lifecycle" in record:
        record["lifecycle"] = infer(record)
    return infer(record)


def close(row: Dict, now: str, reason: str) -> None:
    """Close ``row`` for ``reason`` (a successful read or rule says it is over)."""
    if reason == "deadline_passed":
        transition(row, DEADLINE_PASSED, now)
        return
    transition(row, SEEN_CLOSED, now, reason=reason)
    if row.get("record_type") == "programme" and row.get("programme_status") != "upcoming":
        row["programme_status"] = "closed"


def reconcile(rows: Iterable[Dict], today: date, now: str) -> Dict[str, int]:
    stats = {OPEN: 0, UPCOMING: 0, UNVERIFIED: 0, CLOSED: 0,
             "revived_cleaned": 0, "deadline_closed": 0, "deadline_unparsed": 0,
             "stale_deadline_dropped": 0}
    for row in rows:
        state = infer(row, today)
        row["lifecycle"] = state
        if state != CLOSED:
            if any(k in row for k in _DEAD_STAMPS):
                stats["revived_cleaned"] += 1
            for k in _DEAD_STAMPS:
                row.pop(k, None)
            if row.get("hidden_reason") in _LIVENESS_HIDDEN:
                row["hidden_reason"] = None
            o = _opening(row)
            if state == UPCOMING and row.get("record_type") == "programme" and o and o > today:
                d = _deadline(row)
                if d and d <= o:  # last cycle's deadline, or the opening date misread
                    row["deadline"] = None
                    stats["stale_deadline_dropped"] += 1
            if state in (OPEN, UNVERIFIED):
                if deadline_passed(row, today):
                    close(row, now, "deadline_passed")
                    state = CLOSED
                    stats["deadline_closed"] += 1
                elif _deadline(row) is None and any(
                        isinstance(row.get(k), str) and row.get(k).strip()
                        for k in ("deadline", "registration_deadline")):
                    stats["deadline_unparsed"] += 1
        if state == CLOSED:
            if not row.get("closed_reason"):
                row["closed_reason"] = (row.get("liveness_reason")
                                        or row.get("hidden_reason") or "unknown")
            if not row.get("closed_at") and row.get("went_dead_at"):
                row["closed_at"] = row["went_dead_at"]
        stats[state] += 1
    return stats
