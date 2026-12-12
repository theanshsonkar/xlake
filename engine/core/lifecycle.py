"""Single definition of an opportunity's lifecycle (pure, no I/O).

A lake row stores its liveness in ONE field, ``lifecycle``, plus transition
metadata. It is deliberately NOT called ``status`` (hackathons and the Supabase
table already use that name).

Stored shape:
  lifecycle         one of STATES (absent: no verdict yet, see below)
  lifecycle_at      ISO time the row entered its current state. Every writer
                    records it; null when not known (a row migrated from the
                    legacy flags with no dead stamp, or a writer with no clock).
                    It does not move while the state stays the same (a removed
                    row keeps its first death time); a closed row closed by its
                    deadline is stamped with the deadline date.
  lifecycle_reason  why (closed: deadline_passed, ended_or_removed, source_removed,
                    a hidden_reason, prediction_expired ...; unverified:
                    not_reconfirmed, unconfirmed_14d (core.retire) ...).
                    Never on a live row.
  lifecycle_basis   "predicted" on an upcoming row that no page showed live: a
                    recurring programme's next cycle predicted from evidence
                    (``core.cycles``; the prediction itself is ``cycle_prediction``).
                    Absent on every other row. Only CYCLE_PREDICTED sets it; every
                    other event that writes the state removes it.

States:
  open        live and accepting applications (or no known deadline)
  upcoming    live next-cycle row (programme_status/status == "upcoming", a
              quote-dated opening date still ahead, or an opening month the official
              page states still ahead), or a closed recurring
              programme whose next cycle is predicted (lifecycle_basis)
  unverified  facts not confirmed: shown only as "check the source"
  closed      not live

No verdict: a row with no ``lifecycle`` has not been decided by any writer. It is
never served (``servable`` is False), but ``infer``/``state`` count it as live so
retire steps can still close it.

``programme_status`` is NOT liveness: it is what the official page said (open,
rolling, closed, upcoming, needs_confirmation ...), an observation that feeds
transitions (``deadline_passed`` and the open/upcoming split read it). Parse
records carry ``status_dated`` (parse confidence: is the open status backed by a
date?); it is not lifecycle either.

Writers: code that changes a row's liveness calls ``transition(row, event, now,
reason=...)`` (or ``initial(record, state)`` for a freshly built record). A table
maps (state, event) to the new state. ``tests/test_lifecycle_writers.py`` fails if
another module writes the lifecycle fields or the legacy flags.

Readers: code that decides liveness or serving calls ``state`` / ``is_live_state``
/ ``is_unverified`` / ``is_closed`` / ``is_active`` / ``servable`` /
``pending_confirmation``. The legacy Supabase ``is_live`` / ``needs_confirmation``
columns are derived from the state by ``legacy_columns`` / ``RETIRED_COLUMNS``.
``tests/test_lifecycle_readers.py`` fails if another module reads the legacy flags
and pins the D1/Supabase output.

Migration (phase 4): lake rows written before phase 4 carry the legacy flags
(``is_live``, ``needs_confirmation``) and dead stamps (``went_dead_at``,
``liveness_reason``, ``closed_reason``, ``closed_at``). ``migrate(row)`` converts
such a row in place when it enters the engine (every lake loader calls
``migrate_rows``); it is the only code that reads those keys on a row.

``reconcile`` runs once per shard at finalize: open/unverified rows whose ISO
deadline has passed are closed (even if the page fetch failed), and open vs
upcoming is re-derived from the row's dates.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, Iterable, List, NamedTuple, Optional

OPEN, UPCOMING, UNVERIFIED, CLOSED = "open", "upcoming", "unverified", "closed"
STATES = (OPEN, UPCOMING, UNVERIFIED, CLOSED)
LIVE_STATES = (OPEN, UPCOMING)
# The stored lifecycle fields: the state and its transition metadata.
LIFECYCLE_KEYS = ("lifecycle", "lifecycle_at", "lifecycle_reason", "lifecycle_basis")
PREDICTED = "predicted"  # lifecycle_basis of a predicted next-cycle row
# Pre-phase-4 liveness keys. Only ``migrate`` reads them on a row.
LEGACY_KEYS = ("is_live", "needs_confirmation", "went_dead_at", "liveness_reason",
               "closed_reason", "closed_at")
# hidden_reason values that only describe liveness (set by retire steps). On a row
# that is live again they are stale; quality reasons are left alone.
_LIVENESS_HIDDEN = ("closed_deadline_passed", "stale_needs_confirmation")
LIVENESS_HIDDEN = frozenset(_LIVENESS_HIDDEN)
# hidden_reason values that say another row, category or nobody backs this row
# (WITHDRAWN/HIDDEN reasons that are not liveness). Such a row is never served,
# whatever its state (``withheld``). Job classification reasons (core.filters)
# are a different axis and are not listed here.
NOT_SERVED_HIDDEN = frozenset({"source_removed", "duplicate_category",
                               "duplicate_same_category", "duplicate_other_category"})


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


def _says_upcoming(row: Dict) -> bool:
    return row.get("programme_status") == "upcoming" or row.get("status") == "upcoming"


def stated_opening(pattern) -> Optional[date]:
    """The opening a year-bound ``opens_pattern`` states ({month, day|None, year}: "applications
    will open in June 2027", ``opportunity_text.detect_stated_opening``): that day, else the
    first of the month. None for a recurring statement (no year) or anything malformed."""
    if not isinstance(pattern, dict):
        return None
    month, year, day = pattern.get("month"), pattern.get("year"), pattern.get("day")
    if not (isinstance(month, int) and isinstance(year, int) and 1 <= month <= 12):
        return None
    try:
        return date(year, month, day if isinstance(day, int) else 1)
    except ValueError:
        return date(year, month, 1)


# A programme_status that says the current cycle is accepting applications now.
_OPEN_NOW_STATUSES = ("open", "rolling", "live")


def _stated_next_cycle(row: Dict, today: date) -> bool:
    """The official page states a future opening month (a year-bound ``opens_pattern``), so the
    programme is not open now, unless the row also holds a current deadline still ahead and
    before that opening with an open-now status (the current cycle is open; the statement is
    about the one after). A passed deadline is left to ``deadline_passed`` (closed; then
    ``core.cycles`` predicts the next cycle from the same statement)."""
    s = stated_opening(row.get("opens_pattern"))
    if not (s and s > today):
        return False
    d = _deadline(row)
    if d is None or d >= s:
        return True
    if d < today:
        return False
    return row.get("programme_status") not in _OPEN_NOW_STATUSES


def _live_state(row: Dict, today: Optional[date] = None) -> str:
    """Open or upcoming, from the row's facts. With ``today``, a programme whose
    official opening date is still ahead, or whose official page states a future
    opening month (``_stated_next_cycle``), is ``upcoming`` (whatever its
    programme_status says, e.g. "rolling" or "opening_soon")."""
    o = _opening(row)
    if today and row.get("record_type") == "programme" and o and o > today:
        return UPCOMING
    if today and row.get("record_type") == "programme" and _stated_next_cycle(row, today):
        return UPCOMING
    return UPCOMING if _says_upcoming(row) else OPEN


def _predicted(row: Dict) -> bool:
    return row.get("lifecycle") == UPCOMING and row.get("lifecycle_basis") == PREDICTED


def infer(row: Dict, today: Optional[date] = None) -> str:
    """The row's state with open vs upcoming re-derived from its facts: unverified
    and closed are what is stored, and so is a predicted upcoming row (no fact makes
    it live; CYCLE_PREDICTED did); any other live row, or one with no verdict
    (counted as live, as in core.retire), is open or upcoming by ``_live_state``."""
    stored = row.get("lifecycle")
    if stored in (UNVERIFIED, CLOSED) or _predicted(row):
        return stored
    return _live_state(row, today)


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
    if _says_upcoming(row):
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
or next-cycle. A live row carries no lifecycle_reason."""
SEEN_CLOSED = "seen_closed"
"""A successful read says closed/ended/removed. ``reason`` (optional) is recorded as
lifecycle_reason (a closed row keeps its earlier reason when none is given)."""
DEADLINE_PASSED = "deadline_passed"
"""The row's ISO deadline is past. Dies on its deadline date (stable lifecycle_at);
a programme becomes programme_status=closed, hidden as closed_deadline_passed."""
NEEDS_CONFIRMATION = "needs_confirmation"
"""Facts cannot be confirmed (uncertain parse, verification expired, URL flag, not
reconfirmed in time). Shown only as "check the source". ``reason`` (optional) is
recorded as lifecycle_reason (removed when none is given)."""
HIDDEN = "hidden"
"""Stop serving for a non-liveness reason (duplicate, other owner, stale
unconfirmed, closed with past deadline). ``reason`` is the hidden_reason; a row
already hidden keeps its first reason, which is also the lifecycle_reason."""
WITHDRAWN = "withdrawn"
"""No longer backed (seed removed, page stopped listing it, lost a cross-category
tie) but not a closed verdict: a live row is closed (lifecycle_reason = ``reason``),
an unverified row stays unverified (its confirmation is still pending). ``reason``
(optional) overwrites hidden_reason."""
READ_FAILED = "read_failed"
"""A failed, blocked or partial read. Trust rule: it never closes or retires
anything, so this is an explicit no-op from every state."""
CYCLE_PREDICTED = "cycle_predicted"
"""A closed recurring programme's next cycle is predicted from evidence (cycle
history or an official recurring statement; ``core.cycles.settle_predictions``):
closed -> upcoming with lifecycle_basis = predicted. The row must carry the
prediction (``cycle_prediction`` with status predicted). An upcoming row is left
as it is; an open or unverified row raises (only a closed row is predicted)."""
PREDICTION_EXPIRED = "prediction_expired"
"""A predicted next cycle ends without any page showing it live (the expected
opening passed + grace, or the evidence is gone): a predicted upcoming row is
closed (lifecycle_reason = ``reason``, default prediction_expired). A closed row
stays closed; an open, unverified or observed (not predicted) upcoming row raises."""

EVENTS = (SEEN_OPEN, SEEN_CLOSED, DEADLINE_PASSED, NEEDS_CONFIRMATION, HIDDEN, WITHDRAWN, READ_FAILED,
          CYCLE_PREDICTED, PREDICTION_EXPIRED)

LIVE = "live"  # table target: open or upcoming, read from the row's facts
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
    # A pending confirmation is not overturned by a missing source.
    t[(UNVERIFIED, WITHDRAWN)] = UNVERIFIED
    # Disallowed: a next-cycle row has no current deadline to pass (deadline_passed()
    # is False for it, so reconcile never asks). None = raise InvalidTransition.
    t[(UPCOMING, DEADLINE_PASSED)] = None
    # Predictions: only a closed row is predicted; only a predicted row expires
    # (transition checks lifecycle_basis for UPCOMING -> CLOSED).
    t[(CLOSED, CYCLE_PREDICTED)] = UPCOMING
    t[(UPCOMING, CYCLE_PREDICTED)] = SAME
    t[(OPEN, CYCLE_PREDICTED)] = None
    t[(UNVERIFIED, CYCLE_PREDICTED)] = None
    t[(UPCOMING, PREDICTION_EXPIRED)] = CLOSED
    t[(CLOSED, PREDICTION_EXPIRED)] = SAME
    t[(OPEN, PREDICTION_EXPIRED)] = None
    t[(UNVERIFIED, PREDICTION_EXPIRED)] = None
    return t


TRANSITIONS: Dict[tuple, Optional[str]] = _table()

# A predicted upcoming row (lifecycle_basis predicted) overrides these entries while
# the read agrees with the prediction (``_read_agrees``): a page still closed BEFORE
# the expected opening, with no newer closed cycle than the prediction is based on,
# says nothing new. No-op: the marker, lifecycle_at and reason are kept (no churn).
# Otherwise the TRANSITIONS entry applies (closed; core.cycles re-judges or expires).
PREDICTED_OVERRIDES: Dict[str, str] = {SEEN_CLOSED: SAME}


def _iso_date(v) -> Optional[date]:
    if isinstance(v, str) and len(v) >= 10:
        try:
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def prediction_anchor(pred: Dict) -> Optional[date]:
    """A prediction's expected opening: expected_opens, else expected_deadline - 30 days."""
    o = _iso_date(pred.get("expected_opens"))
    if o:
        return o
    d = _iso_date(pred.get("expected_deadline"))
    return d - timedelta(days=30) if d else None


def _read_agrees(row: Dict, on: date) -> bool:
    """A closed read on ``on`` is consistent with the row's prediction: before the
    expected opening, and no closed-cycle deadline on the row newer than the one
    the prediction is based on (``based_on``)."""
    pred = row.get("cycle_prediction")
    if not isinstance(pred, dict):
        return False
    anchor = prediction_anchor(pred)
    if anchor is None or on >= anchor:
        return False
    based_on = _iso_date(pred.get("based_on"))
    for key in ("deadline", "registration_deadline", "last_deadline"):
        d = _iso_date(row.get(key))
        if d and (based_on is None or d > based_on):
            return False
    return True

# Events whose same-state write keeps the row's lifecycle_reason when no reason is
# given (a closed row closed again, an unverified row withdrawn again).
_KEEP_REASON = (SEEN_CLOSED, HIDDEN, WITHDRAWN)


def _record(row: Dict, new: str, event: str, now: Optional[str], reason: Optional[str],
            at: Optional[str] = None, fill: bool = True) -> str:
    """Write ``new`` and its metadata. lifecycle_at moves only when the state
    changes (``at`` overrides it); with ``fill`` a null one is set to ``now``."""
    changed = row.get("lifecycle") != new
    keep_basis = event == CYCLE_PREDICTED or (event == "" and new == UPCOMING and _predicted(row))
    row["lifecycle"] = new
    if keep_basis:
        row["lifecycle_basis"] = PREDICTED
    else:
        row.pop("lifecycle_basis", None)
    if at:
        row["lifecycle_at"] = at
    elif changed or (fill and not row.get("lifecycle_at")):
        row["lifecycle_at"] = now
    else:
        row.setdefault("lifecycle_at", None)
    if new in LIVE_STATES:
        row.pop("lifecycle_reason", None)
    elif reason:
        row["lifecycle_reason"] = reason
    elif changed or event not in _KEEP_REASON:
        row.pop("lifecycle_reason", None)
    return new


def transition(row: Dict, event: str, now: Optional[str] = None, *,
               reason: Optional[str] = None, today: Optional[date] = None) -> str:
    """Apply ``event`` to ``row``: look up (current state, event) in ``TRANSITIONS``,
    write ``lifecycle`` / ``lifecycle_at`` / ``lifecycle_reason`` and return the new
    state. ``now`` is the timestamp of a state change.

    Per resulting state:
      live        lifecycle open/upcoming (from the row's facts); no reason
      unverified  lifecycle_reason = reason (NEEDS_CONFIRMATION) or removed
      closed      lifecycle_reason = reason (SEEN_CLOSED), "deadline_passed"
                  (DEADLINE_PASSED, lifecycle_at = the deadline date), the
                  hidden_reason (HIDDEN) or reason (WITHDRAWN); a row closed
                  without one gets it at finalize (``reconcile``)
    """
    if event not in EVENTS:
        raise ValueError("unknown lifecycle event: {!r}".format(event))
    current = infer(row, today)
    target = TRANSITIONS[(current, event)]
    if event in PREDICTED_OVERRIDES and _predicted(row) and _read_agrees(
            row, _iso_date(now) or today or date.today()):
        target = PREDICTED_OVERRIDES[event]
    if target is None:
        raise InvalidTransition("{} is not allowed from {}".format(event, current))
    if event == CYCLE_PREDICTED and not has_verdict(row):
        raise InvalidTransition("cycle_predicted needs a recorded closed verdict")
    if event == CYCLE_PREDICTED and target is not SAME:
        pred = row.get("cycle_prediction")
        if not (isinstance(pred, dict) and pred.get("status") == PREDICTED):
            raise InvalidTransition("cycle_predicted needs a cycle_prediction with status predicted")
    if event == PREDICTION_EXPIRED and current == UPCOMING and not _predicted(row):
        raise InvalidTransition("prediction_expired is not allowed from an observed upcoming row")
    if target == SAME:
        return current
    if event == CYCLE_PREDICTED:
        if row.get("hidden_reason") in _LIVENESS_HIDDEN:
            row["hidden_reason"] = None  # live again, as reconcile does
        return _record(row, UPCOMING, event, now, None)
    if event == PREDICTION_EXPIRED:
        reason = reason or "prediction_expired"
    if target == LIVE:
        return _record(row, _live_state(row, today), event, now, None)
    at = None
    if event == HIDDEN:
        if not reason:
            raise ValueError("HIDDEN needs a reason (the hidden_reason)")
        row["hidden_reason"] = row.get("hidden_reason") or reason
        reason = row["hidden_reason"] if current != CLOSED else None
    elif event == WITHDRAWN:
        if reason:
            row["hidden_reason"] = reason
        if current not in LIVE_STATES:
            reason = None  # an unverified or closed row keeps its reason
    elif event == DEADLINE_PASSED:
        reason = "deadline_passed"
        if _deadline(row):
            # Stable: the row died on its deadline, so re-closing it after a
            # collector re-opens it never moves the timestamp.
            at = _deadline(row).isoformat()
        if row.get("record_type") == "programme" and row.get("programme_status") != "upcoming":
            row["programme_status"] = "closed"
            if not row.get("hidden_reason"):
                row["hidden_reason"] = "closed_deadline_passed"  # as retire_closed does
    return _record(row, target, event, now, reason, at)


def not_reconfirmed(row: Dict, now: Optional[str] = None,
                    reason: str = "not_reconfirmed") -> str:
    """A row its source did not return, past the reconfirm window, after a failed
    read. A live or unverified row needs confirmation; a closed row stays closed and
    a predicted row stays predicted (READ_FAILED: a failed read never revives or
    closes anything, and a predicted row was never shown live by its source)."""
    if infer(row) == CLOSED or _predicted(row):
        # A predicted row was closed; a missing source never makes it "check the source".
        return transition(row, READ_FAILED, now)
    return transition(row, NEEDS_CONFIRMATION, now, reason=reason)


def withheld(row: Dict) -> bool:
    """True when the row's hidden_reason says it is not ours to serve (orphaned
    seed, duplicate, other owner): never served, whatever its state."""
    return row.get("hidden_reason") in NOT_SERVED_HIDDEN


# --- Readers ------------------------------------------------------------------
# Code outside this module decides liveness through these, never by reading the
# stored fields or the legacy flags (tests/test_lifecycle_readers.py).

def is_predicted(row: Dict) -> bool:
    """An upcoming row served from a predicted next cycle (CYCLE_PREDICTED), not
    from a page that showed it live."""
    return _predicted(row)


def has_verdict(row: Dict) -> bool:
    """A writer has decided the row's state (``lifecycle`` is stored)."""
    return row.get("lifecycle") in STATES


def state(row: Dict, today: Optional[date] = None) -> str:
    """The stored ``lifecycle``; for a row with no verdict, ``infer(row, today)``
    (live by default)."""
    stored = row.get("lifecycle")
    return stored if stored in STATES else infer(row, today)


def reason(row: Dict) -> Optional[str]:
    """Why the row is in its state (``lifecycle_reason``; None on a live row)."""
    return row.get("lifecycle_reason")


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
    """Liveness half of the serving rule: live or unverified ("check the source")
    on a recorded verdict. A row with no verdict is never served, although
    ``infer`` counts it as live so a retire step can close it."""
    return has_verdict(row) and state(row) != CLOSED


def pending_confirmation(row: Dict) -> bool:
    """A confirmation is pending: the row is unverified."""
    return state(row) == UNVERIFIED


class LegacyColumns(NamedTuple):
    """The legacy Supabase liveness columns of a row (a projection of its state)."""
    is_live: bool
    needs_confirmation: bool


RETIRED_COLUMNS = {"is_live": False, "needs_confirmation": False}
"""Legacy Supabase columns of a soft-retired (no longer served) row."""


def is_retired_projection(stored: Dict) -> bool:
    """A stored Supabase row whose legacy columns say it is soft-retired (RETIRED_COLUMNS):
    the store already hides it."""
    return all(stored.get(k) is v for k, v in RETIRED_COLUMNS.items())


def is_pending_projection(payload: Dict) -> bool:
    """A Supabase payload (or stored row) shown as "check the source"."""
    return payload.get("needs_confirmation") is True


def legacy_columns(row: Dict) -> LegacyColumns:
    """The legacy Supabase ``is_live`` / ``needs_confirmation`` columns, derived
    from the state: is_live = live on a recorded verdict; needs_confirmation =
    unverified."""
    s = state(row)
    return LegacyColumns(is_live=s in LIVE_STATES and servable(row),
                         needs_confirmation=s == UNVERIFIED)


def without_state(record: Dict) -> Dict:
    """``record`` minus its lifecycle fields and parse confidence: facts to overlay
    on a lake row without touching its state."""
    return {k: v for k, v in record.items() if k not in LIFECYCLE_KEYS and k != "status_dated"}


def initial(record: Dict, state: str, now: Optional[str] = None) -> str:
    """``lifecycle`` for a freshly built record (a parse result or a new collector
    row) before it reaches the lake. ``now`` (optional) is when it was observed.
    Open vs upcoming is read from the record's facts."""
    if state in LIVE_STATES:
        state = _live_state(record)
    elif state not in STATES:
        raise ValueError("unknown lifecycle state: {!r}".format(state))
    record["lifecycle"] = state
    record["lifecycle_at"] = now
    record.pop("lifecycle_reason", None)
    record.pop("lifecycle_basis", None)
    return state


def close(row: Dict, now: str, reason: str) -> None:
    """Close ``row`` for ``reason`` (a successful read or rule says it is over)."""
    if reason == "deadline_passed":
        transition(row, DEADLINE_PASSED, now)
        return
    transition(row, SEEN_CLOSED, now, reason=reason)
    if row.get("record_type") == "programme" and row.get("programme_status") != "upcoming":
        row["programme_status"] = "closed"


def reconcile(rows: Iterable[Dict], today: date, now: str) -> Dict[str, int]:
    """Finalize a shard: re-derive open vs upcoming, clear stale liveness
    hidden_reasons on live rows, close open/unverified rows whose ISO deadline has
    passed and give every closed row a lifecycle_reason. A row with no verdict
    stays undecided unless its deadline has passed (then it is closed)."""
    stats = {OPEN: 0, UPCOMING: 0, UNVERIFIED: 0, CLOSED: 0, "no_verdict": 0,
             "deadline_closed": 0, "deadline_unparsed": 0, "stale_deadline_dropped": 0}
    for row in rows:
        verdict = has_verdict(row)
        current = infer(row, today)
        if verdict:
            _record(row, current, "", now, row.get("lifecycle_reason"), fill=False)
        if current != CLOSED:
            if row.get("hidden_reason") in _LIVENESS_HIDDEN:
                row["hidden_reason"] = None
            o = _opening(row)
            if current == UPCOMING and row.get("record_type") == "programme" and o and o > today:
                d = _deadline(row)
                if d and d <= o:  # last cycle's deadline, or the opening date misread
                    row["deadline"] = None
                    stats["stale_deadline_dropped"] += 1
            if current in (OPEN, UNVERIFIED):
                if deadline_passed(row, today):
                    close(row, now, "deadline_passed")
                    current = CLOSED
                    verdict = True
                    stats["deadline_closed"] += 1
                elif _deadline(row) is None and any(
                        isinstance(row.get(k), str) and row.get(k).strip()
                        for k in ("deadline", "registration_deadline")):
                    stats["deadline_unparsed"] += 1
        if current == CLOSED and not row.get("lifecycle_reason"):
            row["lifecycle_reason"] = row.get("hidden_reason") or "unknown"
        stats[current if verdict else "no_verdict"] += 1
    return stats


# --- Migration from the legacy flags (phase 4) --------------------------------

def _legacy_state(row: Dict, today: date) -> Optional[str]:
    """The state the pre-phase-4 readers gave a row (``state(row, today)`` then):
    the flags win over a stored ``lifecycle`` that contradicts them (open and
    upcoming never contradict each other); ``None`` when the flags record no verdict
    (no is_live, no pending confirmation), which the legacy serving rule never
    served."""
    if "is_live" not in row and row.get("needs_confirmation") is not True:
        return None
    if row.get("needs_confirmation") is True and row.get("is_live") is not True:
        flagged = UNVERIFIED
    elif row.get("is_live") is True:
        flagged = _live_state(row, today)
    else:
        flagged = CLOSED
    stored = row.get("lifecycle")
    coarse = (lambda s: OPEN if s in LIVE_STATES else s)
    if stored in STATES and coarse(stored) == coarse(flagged):
        return stored
    return flagged


def _has_legacy_keys(row: Dict) -> bool:
    return any(k in row for k in LEGACY_KEYS)


def migrate(row: Dict, *, legacy_file: bool = False, today: Optional[date] = None) -> Dict:
    """Convert a pre-phase-4 lake row in place (idempotent; a phase-4 row is
    returned unchanged). The state is the legacy reading (``_legacy_state``); a
    row with no flag verdict is left with no verdict. Dead stamps become
    lifecycle_at (went_dead_at, else closed_at) and lifecycle_reason (closed_reason,
    else liveness_reason) on a closed row; liveness_reason is the reason of an
    unverified row; a live row's stamps were stale. The legacy keys are removed.
    ``today`` (default: the clock) splits open/upcoming for a row that stored no
    lifecycle, as the legacy readers did.

    ``legacy_file``: the row comes from a lake file written before phase 4. The old
    finalize stamped ``lifecycle`` on every row, also on rows whose flags held no
    verdict (never served), so in such a file a row with a ``lifecycle`` but no
    ``lifecycle_at`` (which every phase-4 writer records) is migrated too."""
    if not isinstance(row, dict):
        return row
    if not (_has_legacy_keys(row)
            or (legacy_file and "lifecycle" in row and "lifecycle_at" not in row)):
        return row
    new = _legacy_state(row, today or date.today())
    at = reason = None
    if new == CLOSED:
        at = row.get("went_dead_at") or row.get("closed_at")
        reason = row.get("closed_reason") or row.get("liveness_reason")
    elif new == UNVERIFIED:
        reason = row.get("liveness_reason")
    for k in LEGACY_KEYS + LIFECYCLE_KEYS:
        row.pop(k, None)
    if new is not None:
        row["lifecycle"] = new
        row["lifecycle_at"] = at
        if reason:
            row["lifecycle_reason"] = reason
    return row


def migrate_rows(rows: Iterable) -> List:
    """``migrate`` every row of one loaded lake file (non-dict entries are kept as
    is). The file counts as pre-phase-4 when any row carries a legacy key."""
    out = list(rows) if rows is not None else []
    legacy_file = any(isinstance(r, dict) and _has_legacy_keys(r) for r in out)
    for r in out:
        migrate(r, legacy_file=legacy_file)
    return out
