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
                    a hidden_reason, prediction_expired ...; recheck_due: an
                    EXPIRY_REASONS value (the confirmation window passed) or a
                    reason the facts are in doubt: not_reconfirmed,
                    deadline_unbacked, verification_expired, stale_activity ...).
                    Never on a live or listed row.
  lifecycle_basis   "predicted" on an upcoming row that no page showed live: a
                    recurring programme's next cycle predicted from evidence
                    (``core.cycles``; the prediction itself is ``cycle_prediction``).
                    Absent on every other row. Only CYCLE_PREDICTED sets it; every
                    other event that writes the state removes it.

States (owner decision 2026-12-18: the old ``unverified`` is split in two honest states):
  open        live and accepting applications (or no known deadline)
  upcoming    live next-cycle row (programme_status/status == "upcoming", a
              quote-dated opening date still ahead, or an opening month the official
              page states still ahead), or a closed recurring
              programme whose next cycle is predicted (lifecycle_basis)
  listed      the official page (or the company's own board) was read successfully
              within the confirmation window and the opportunity is on it, but it
              states no deadline or status: "Listed on the official page · no deadline
              stated · checked <last_confirmed>"
  recheck_due not confirmed within the window, the site could not be read, or the
              stored facts are in doubt (lifecycle_reason says which): "Last confirmed
              <last_confirmed> · check the official page before applying"
  closed      not live

listed and recheck_due are the two PENDING_STATES (served, never called open). Which
of the two a pending row is follows from evidence the row already carries:

Confirmation (``last_confirmed``): the time of the last SUCCESSFUL read that found the
row on its official page or board. It is not a new stored key: it is read from the
field each collector moves only on a successful read (``CONFIRMED_BY``): a
programme's ``last_checked_at`` (programme_core moves it only for a successful
observation or a hand verification), and ``last_seen`` for every other row (board
postings, list postings, hackathons, contributions: set only when a read returned the
row). A failed, blocked or partial read moves neither, so it never moves
last_confirmed. Window (``confirm_window``): 7 days for postings (jobs and internship
postings: rows with no record_type), 14 days for every programme category,
hackathons and contributions.

Time-driven transition: ``reconcile`` (every finalize, with the run clock) applies
CONFIRMATION_EXPIRED to an open or listed row whose last_confirmed is older than its
window (recheck_due, reason ``expiry_reason``: blocked / site_unreachable when the
last read failed, else not_confirmed_recently), and re-derives a programme row in
recheck_due for an expiry reason as listed once a successful read confirmed it again.
An upcoming row never expires (it describes a future cycle; core.recheck re-reads it
weekly) and an open row with no last_confirmed at all is left open (no evidence of its
age; counted as ``no_confirmation``).

Legacy ``unverified``: lake rows written before the split are converted on load by
``migrate`` (``_from_unverified``, the same rule as the NEEDS_CONFIRMATION event); a
row that somehow still carries it reads as recheck_due (never live).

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
/ ``is_pending`` (``is_unverified`` is its old name, kept as an alias) / ``is_listed``
/ ``is_recheck_due`` / ``is_closed`` / ``is_active`` / ``servable`` /
``pending_confirmation`` / ``last_confirmed`` / ``recheck_reason``. The legacy Supabase ``is_live`` / ``needs_confirmation``
columns are derived from the state by ``legacy_columns`` / ``RETIRED_COLUMNS``.
``tests/test_lifecycle_readers.py`` fails if another module reads the legacy flags
and pins the D1/Supabase output.

Migration (phase 4): lake rows written before phase 4 carry the legacy flags
(``is_live``, ``needs_confirmation``) and dead stamps (``went_dead_at``,
``liveness_reason``, ``closed_reason``, ``closed_at``). ``migrate(row)`` converts
such a row in place when it enters the engine (every lake loader calls
``migrate_rows``); it is the only code that reads those keys on a row.

``reconcile`` runs once per shard at finalize: open/listed/recheck_due rows whose
ISO deadline has passed are closed (even if the page fetch failed), open vs
upcoming is re-derived from the row's dates, and confirmations expire (above).
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, NamedTuple, Optional

OPEN, UPCOMING, LISTED, RECHECK_DUE, CLOSED = "open", "upcoming", "listed", "recheck_due", "closed"
STATES = (OPEN, UPCOMING, LISTED, RECHECK_DUE, CLOSED)
LIVE_STATES = (OPEN, UPCOMING)
# Served, never called open: what the old "unverified" state covered.
PENDING_STATES = (LISTED, RECHECK_DUE)
# The pre-split stored value. Never written; ``migrate`` converts it on load, and a row
# that still carries it reads as RECHECK_DUE.
UNVERIFIED = "unverified"

# Confirmation windows (owner decision 2026-12-18).
POSTING_CONFIRM_DAYS = 7      # job and internship postings (rows with no record_type)
PROGRAMME_CONFIRM_DAYS = 14   # programmes, hackathons, contributions
# Where a row's last successful confirming read is recorded (see the module docstring).
CONFIRMED_BY = {"programme": "last_checked_at"}
CONFIRMED_BY_DEFAULT = "last_seen"
# recheck_due reasons the window sets (soft: a later successful read clears them).
NOT_CONFIRMED_RECENTLY = "not_confirmed_recently"
BLOCKED = "blocked"                   # the last read was refused (read_blocked: 403/429/bot check)
SITE_UNREACHABLE = "site_unreachable"  # the official page answered 404/410 (link_fail_count)
EXPIRY_REASONS = (NOT_CONFIRMED_RECENTLY, BLOCKED, SITE_UNREACHABLE)
# Served recheck_reason of every other (hard) reason: the stored facts are in doubt.
DETAILS_UNCONFIRMED = "details_unconfirmed"
RECHECK_REASONS = EXPIRY_REASONS + (DETAILS_UNCONFIRMED,)
# Legacy reasons that only said "not confirmed in time" (core.retire before the split).
_LEGACY_EXPIRY = re.compile(r"^unconfirmed_\d+d$")
# A source that did not return the row after a failed read is not a doubt about its facts.
_NOT_CONFIRMED_REASONS = ("not_reconfirmed",)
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
    from categories.programme_core import numeric_date_order, official_opening_quote, opening_date_holds
    if row.get("programme_id") in opening_date_holds():
        return None
    dated = row.get("opens_quote_dated")
    item = (row.get("official_evidence") or {}).get("opening_date") or {}
    q = item.get("quote")
    if dated is None or (dated and q):
        order = numeric_date_order(item.get("url") or row.get("official_url") or row.get("url"), q)
        dated = bool(official_opening_quote(q, d.isoformat(), order))  # today's rule, not the flag's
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
    """The row's state with open vs upcoming re-derived from its facts: listed,
    recheck_due and closed are what is stored (a legacy ``unverified`` reads as
    recheck_due), and so is a predicted upcoming row (no fact makes it live;
    CYCLE_PREDICTED did); any other live row, or one with no verdict (counted as
    live, as in core.retire), is open or upcoming by ``_live_state``."""
    stored = row.get("lifecycle")
    if stored == UNVERIFIED:
        return RECHECK_DUE
    if stored in (LISTED, RECHECK_DUE, CLOSED) or _predicted(row):
        return stored
    return _live_state(row, today)


# --- Confirmation (last_confirmed and its window) --------------------------------

def _parse_ts(v) -> Optional[datetime]:
    if not isinstance(v, str) or len(v) < 10:
        return None
    try:
        d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def is_posting(row: Dict) -> bool:
    """A job or internship posting from a board or list sweep (no record_type)."""
    return not row.get("record_type")


def confirm_window(row: Dict) -> timedelta:
    """How long a successful read keeps the row confirmed: 7 days for postings, 14 for the rest."""
    return timedelta(days=POSTING_CONFIRM_DAYS if is_posting(row) else PROGRAMME_CONFIRM_DAYS)


def last_confirmed(row: Dict) -> Optional[str]:
    """ISO time of the last successful read that found the row on its official page or
    board (``CONFIRMED_BY``), or None when the row records none. Never moved by a failed read."""
    v = row.get(CONFIRMED_BY.get(row.get("record_type"), CONFIRMED_BY_DEFAULT))
    return v if _parse_ts(v) else None


def _clock(now=None, today: Optional[date] = None) -> datetime:
    """The judging time: ``now`` (ISO text or datetime), else the end of ``today``, else the clock."""
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    t = _parse_ts(now) if isinstance(now, str) else None
    if t:
        return t
    if today:
        return datetime(today.year, today.month, today.day, 23, 59, 59, tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def confirmed_recently(row: Dict, now=None, today: Optional[date] = None) -> bool:
    """last_confirmed is known and within the row's window at ``now``."""
    t = _parse_ts(last_confirmed(row))
    return bool(t) and _clock(now, today) - t <= confirm_window(row)


def confirmation_expired(row: Dict, now=None, today: Optional[date] = None) -> bool:
    """last_confirmed is known and older than the row's window (no record: not expired)."""
    t = _parse_ts(last_confirmed(row))
    return bool(t) and _clock(now, today) - t > confirm_window(row)


def expiry_reason(row: Dict) -> str:
    """Why a confirmation lapsed: the last read was refused (``read_blocked``), the page
    is gone (``link_fail_count``), else it was simply not confirmed in time."""
    if row.get("read_blocked"):
        return BLOCKED
    if int(row.get("link_fail_count") or 0) > 0:
        return SITE_UNREACHABLE
    return NOT_CONFIRMED_RECENTLY


def _pending(row: Dict, reason: Optional[str], now=None, today: Optional[date] = None):
    """(state, reason) of a row whose facts are not confirmed as open: recheck_due with
    ``reason`` when one is given (the facts are in doubt); else listed when a successful
    read confirmed it within its window; else recheck_due for ``expiry_reason``."""
    if reason:
        return RECHECK_DUE, reason
    if confirmed_recently(row, now, today):
        return LISTED, None
    return RECHECK_DUE, expiry_reason(row)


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
"""Facts are not confirmed as open (a successful read that states no deadline or status,
verification expired, a stored date no longer backed, not reconfirmed in time). The
target is a pending state (``_pending``): with ``reason`` recheck_due (lifecycle_reason =
reason: the facts are in doubt); without one listed when the row's last_confirmed is
within its window at ``now``, else recheck_due for ``expiry_reason``."""
HIDDEN = "hidden"
"""Stop serving for a non-liveness reason (duplicate, other owner, stale
unconfirmed, closed with past deadline). ``reason`` is the hidden_reason; a row
already hidden keeps its first reason, which is also the lifecycle_reason."""
WITHDRAWN = "withdrawn"
"""No longer backed (seed removed, page stopped listing it, lost a cross-category
tie) but not a closed verdict: a live row is closed (lifecycle_reason = ``reason``),
a listed or recheck_due row stays as it is (its confirmation is still pending).
``reason`` (optional) overwrites hidden_reason."""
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

CONFIRMATION_EXPIRED = "confirmation_expired"
"""Time-driven (``reconcile``, run clock): an open or listed row whose last_confirmed is
older than its window becomes recheck_due (lifecycle_reason = ``reason``, default
``expiry_reason``). Upcoming, recheck_due and closed rows are left as they are; a row
with no verdict raises (nothing was ever confirmed, nothing can expire)."""

EVENTS = (SEEN_OPEN, SEEN_CLOSED, DEADLINE_PASSED, NEEDS_CONFIRMATION, HIDDEN, WITHDRAWN, READ_FAILED,
          CYCLE_PREDICTED, PREDICTION_EXPIRED, CONFIRMATION_EXPIRED)

LIVE = "live"  # table target: open or upcoming, read from the row's facts
PENDING = "pending"  # table target: listed or recheck_due (``_pending``)
SAME = "same"  # table target: no change, nothing is written


class InvalidTransition(ValueError):
    """An event that is not allowed from the row's current state."""


def _table() -> Dict[tuple, Optional[str]]:
    t: Dict[tuple, Optional[str]] = {}
    for s in STATES:
        t[(s, SEEN_OPEN)] = LIVE
        t[(s, SEEN_CLOSED)] = CLOSED
        t[(s, DEADLINE_PASSED)] = CLOSED
        t[(s, NEEDS_CONFIRMATION)] = PENDING
        t[(s, HIDDEN)] = CLOSED
        t[(s, WITHDRAWN)] = CLOSED
        t[(s, READ_FAILED)] = SAME
        t[(s, CONFIRMATION_EXPIRED)] = SAME
    # A pending confirmation is not overturned by a missing source (the state and its
    # reason stay; the withdrawal's hidden_reason is still recorded).
    for s in PENDING_STATES:
        t[(s, WITHDRAWN)] = s
    # The window: open and listed rows lapse to recheck_due.
    t[(OPEN, CONFIRMATION_EXPIRED)] = RECHECK_DUE
    t[(LISTED, CONFIRMATION_EXPIRED)] = RECHECK_DUE
    # Disallowed: a next-cycle row has no current deadline to pass (deadline_passed()
    # is False for it, so reconcile never asks). None = raise InvalidTransition.
    t[(UPCOMING, DEADLINE_PASSED)] = None
    # Predictions: only a closed row is predicted; only a predicted row expires
    # (transition checks lifecycle_basis for UPCOMING -> CLOSED).
    t[(CLOSED, CYCLE_PREDICTED)] = UPCOMING
    t[(UPCOMING, CYCLE_PREDICTED)] = SAME
    t[(OPEN, CYCLE_PREDICTED)] = None
    t[(UPCOMING, PREDICTION_EXPIRED)] = CLOSED
    t[(CLOSED, PREDICTION_EXPIRED)] = SAME
    t[(OPEN, PREDICTION_EXPIRED)] = None
    for s in PENDING_STATES:
        t[(s, CYCLE_PREDICTED)] = None
        t[(s, PREDICTION_EXPIRED)] = None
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
    dated = pred.get("expected_opens") or pred.get("expected_deadline")
    if dated and (anchor is None or on >= anchor):
        return False
    based_on = _iso_date(pred.get("based_on"))
    for key in ("deadline", "registration_deadline", "last_deadline"):
        d = _iso_date(row.get(key))
        if d and (based_on is None or d > based_on):
            return False
    return True

# Events whose same-state write keeps the row's lifecycle_reason when no reason is
# given (a closed row closed again or hidden again).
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
    if new in LIVE_STATES or new == LISTED:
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
      listed      no reason (NEEDS_CONFIRMATION without one, confirmed recently)
      recheck_due lifecycle_reason = reason (NEEDS_CONFIRMATION, CONFIRMATION_EXPIRED)
                  or ``expiry_reason``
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
    if event == CONFIRMATION_EXPIRED and not has_verdict(row):
        raise InvalidTransition("confirmation_expired needs a recorded verdict")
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
    if target == PENDING:
        new, why = _pending(row, reason, now, today)
        return _record(row, new, event, now, why)
    if event == CONFIRMATION_EXPIRED:
        return _record(row, target, event, now, reason or expiry_reason(row))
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
    read. A live or pending row becomes recheck_due (``reason``); a closed row stays closed and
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
    return row.get("lifecycle") in STATES or row.get("lifecycle") == UNVERIFIED


def state(row: Dict, today: Optional[date] = None) -> str:
    """The stored ``lifecycle`` (a legacy ``unverified`` reads as recheck_due); for a
    row with no verdict, ``infer(row, today)`` (live by default)."""
    stored = row.get("lifecycle")
    if stored == UNVERIFIED:
        return RECHECK_DUE
    return stored if stored in STATES else infer(row, today)


def reason(row: Dict) -> Optional[str]:
    """Why the row is in its state (``lifecycle_reason``; None on a live row)."""
    return row.get("lifecycle_reason")


def is_live_state(row: Dict) -> bool:
    """Open or upcoming (a row with no verdict yet counts as live, as in infer)."""
    return state(row) in LIVE_STATES


def is_pending(row: Dict) -> bool:
    """Listed or recheck_due: served, never called open (the old ``unverified``)."""
    return state(row) in PENDING_STATES


# The pre-split name of ``is_pending`` (listed or recheck_due), kept for old readers.
is_unverified = is_pending


def is_listed(row: Dict) -> bool:
    return state(row) == LISTED


def is_recheck_due(row: Dict) -> bool:
    return state(row) == RECHECK_DUE


def is_closed(row: Dict) -> bool:
    return state(row) == CLOSED


def is_active(row: Dict) -> bool:
    """Live or pending: anything but closed."""
    return state(row) != CLOSED


def servable(row: Dict) -> bool:
    """Liveness half of the serving rule: live, listed or recheck_due on a recorded
    verdict. A row with no verdict is never served, although ``infer`` counts it as
    live so a retire step can close it."""
    return has_verdict(row) and state(row) != CLOSED


def pending_confirmation(row: Dict) -> bool:
    """A confirmation is pending: the row is listed or recheck_due."""
    return is_pending(row)


def recheck_reason(row: Dict) -> Optional[str]:
    """The served reason of a recheck_due row (one of RECHECK_REASONS), None otherwise:
    a window reason as stored; a source that did not return the row is
    not_confirmed_recently; any other stored reason means the stored facts are in doubt."""
    if state(row) != RECHECK_DUE:
        return None
    why = row.get("lifecycle_reason")
    if why in EXPIRY_REASONS:
        return why
    if not why or why in _NOT_CONFIRMED_REASONS or _LEGACY_EXPIRY.match(str(why)):
        return NOT_CONFIRMED_RECENTLY
    return DETAILS_UNCONFIRMED


# --- Served status (the stored state read against today) -------------------------
# What the row's own dates and words say today, strongest first. ``served`` is the only place that turns
# them into a status; the stored row is not changed.
OPENS_AHEAD = "opens_ahead"      # a stated opening day still ahead
OPENS_LATER = "opens_later"      # its words say applications will open in a period that has not begun
OLD_DATES = "old_dates"          # the newest date it has is over a whole cycle old, no recurring statement
SAYS_CLOSED = "says_closed"      # its words say applications have closed (and no deadline is proven)
NOT_YET_OPEN = "not_yet_open"    # its words say applications will open, naming no day
ROLLED_YEAR = "rolled_year"      # the deadline's year was inferred and that day has just passed
NOTHING_AGAINST = "nothing_against"
EVIDENCE = (OPENS_AHEAD, OPENS_LATER, OLD_DATES, SAYS_CLOSED, NOT_YET_OPEN, ROLLED_YEAR, NOTHING_AGAINST)
# (state, evidence) -> served status; a pair not listed leaves the state as it is.
SERVED = {
    (OPEN, OPENS_AHEAD): UPCOMING,
    (LISTED, OPENS_AHEAD): UPCOMING,
    (OPEN, OPENS_LATER): UPCOMING,
    (LISTED, OPENS_LATER): UPCOMING,
    (OPEN, SAYS_CLOSED): RECHECK_DUE,
    (OPEN, NOT_YET_OPEN): RECHECK_DUE,
    (OPEN, ROLLED_YEAR): RECHECK_DUE,
    (OPEN, OLD_DATES): RECHECK_DUE,
    (UPCOMING, OLD_DATES): RECHECK_DUE,
}


def served(current: str, evidence: str) -> str:
    """The status served for a row in state ``current`` given today's ``evidence``."""
    if evidence not in EVIDENCE:
        raise ValueError("unknown status evidence: {!r}".format(evidence))
    return SERVED.get((current, evidence), current)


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
    listed or recheck_due (the old unverified)."""
    s = state(row)
    return LegacyColumns(is_live=s in LIVE_STATES and servable(row),
                         needs_confirmation=s in PENDING_STATES)


def without_state(record: Dict) -> Dict:
    """``record`` minus its lifecycle fields and parse confidence: facts to overlay
    on a lake row without touching its state."""
    return {k: v for k, v in record.items() if k not in LIFECYCLE_KEYS and k != "status_dated"}


def initial(record: Dict, state: str, now: Optional[str] = None) -> str:
    """``lifecycle`` for a freshly built record (a parse result or a new collector
    row) before it reaches the lake. ``now`` (optional) is when it was observed.
    Open vs upcoming is read from the record's facts. A record from a successful read
    that states no deadline or status is LISTED (the merge re-judges it with
    NEEDS_CONFIRMATION, so its window runs from its last_confirmed)."""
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
    hidden_reasons on live rows, close open/listed/recheck_due rows whose ISO
    deadline has passed, apply the confirmation window at ``now`` and give every
    closed row a lifecycle_reason. A row with no verdict stays undecided unless its
    deadline has passed (then it is closed).

    The window (time-driven, one place): an open or listed row whose last_confirmed
    is older than ``confirm_window`` (or a listed row with none) gets
    CONFIRMATION_EXPIRED (recheck_due, ``expiry_reason``; counted ``expired``); a
    programme-side row in recheck_due only for a window reason whose last_confirmed is
    recent again (a successful read since) is re-judged with NEEDS_CONFIRMATION
    (listed; ``relisted``). A posting is reopened only by a board read (SEEN_OPEN).
    ``no_confirmation`` counts open rows with no last_confirmed (left open)."""
    stats = {OPEN: 0, UPCOMING: 0, LISTED: 0, RECHECK_DUE: 0, CLOSED: 0, "no_verdict": 0,
             "deadline_closed": 0, "deadline_unparsed": 0, "stale_deadline_dropped": 0,
             "expired": 0, "relisted": 0, "no_confirmation": 0}
    clock = _clock(now, today)
    for row in rows:
        verdict = has_verdict(row)
        if row.get("lifecycle") == UNVERIFIED:
            _from_unverified(row, clock)  # a row no loader migrated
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
            if current in (OPEN, LISTED, RECHECK_DUE):
                if deadline_passed(row, today):
                    close(row, now, "deadline_passed")
                    current = CLOSED
                    verdict = True
                    stats["deadline_closed"] += 1
                elif _deadline(row) is None and any(
                        isinstance(row.get(k), str) and row.get(k).strip()
                        for k in ("deadline", "registration_deadline")):
                    stats["deadline_unparsed"] += 1
            if verdict and current != CLOSED:
                current = _apply_window(row, current, now, clock, stats)
        if current == CLOSED and not row.get("lifecycle_reason"):
            row["lifecycle_reason"] = row.get("hidden_reason") or "unknown"
        stats[current if verdict else "no_verdict"] += 1
    return stats


def _apply_window(row: Dict, current: str, now: str, clock: datetime, stats: Dict[str, int]) -> str:
    """The confirmation window of one decided, not closed row (see ``reconcile``)."""
    if current == OPEN and last_confirmed(row) is None:
        stats["no_confirmation"] += 1
        return current
    if current in (OPEN, LISTED) and (confirmation_expired(row, clock)
                                      or (current == LISTED and last_confirmed(row) is None)):
        stats["expired"] += 1
        return transition(row, CONFIRMATION_EXPIRED, now)
    if (current == RECHECK_DUE and not is_posting(row)
            and row.get("lifecycle_reason") in EXPIRY_REASONS and confirmed_recently(row, clock)):
        stats["relisted"] += 1
        return transition(row, NEEDS_CONFIRMATION, now)
    return current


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
        if row.get("lifecycle") == UNVERIFIED:
            _from_unverified(row, _clock(None, today))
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
    if new == UNVERIFIED:
        _from_unverified(row, _clock(None, today))
    return row


def from_unverified(row: Dict, now=None) -> tuple:
    """(state, lifecycle_reason) a stored ``unverified`` row maps to (pure; see
    ``_from_unverified``). ``now``: the judging time (default the clock)."""
    reason = row.get("lifecycle_reason")
    if not reason and row.get("verification_flag"):
        reason = "verification_expired"  # a hand verification expired (programme_core)
    if reason and _LEGACY_EXPIRY.match(str(reason)):
        reason = None  # core.retire's "not confirmed in time": the window decides
        if is_posting(row):
            return RECHECK_DUE, expiry_reason(row)
    return _pending(row, reason, now)


def _from_unverified(row: Dict, now=None) -> None:
    """Convert a pre-split ``unverified`` row in place by the NEEDS_CONFIRMATION rule:
    a doubt reason (deadline_unbacked, stale_activity, not_reconfirmed, an expired
    hand verification) is recheck_due with it; otherwise listed when the row's
    last_confirmed is within its window, else recheck_due (``expiry_reason``).
    lifecycle_at is kept (the row has not changed; only the state's name has)."""
    new, why = from_unverified(row, now)
    row["lifecycle"] = new
    if why:
        row["lifecycle_reason"] = why
    else:
        row.pop("lifecycle_reason", None)


def migrate_rows(rows: Iterable) -> List:
    """``migrate`` every row of one loaded lake file (non-dict entries are kept as
    is). The file counts as pre-phase-4 when any row carries a legacy key. A row
    stored ``unverified`` (before the listed / recheck_due split) is converted too."""
    out = list(rows) if rows is not None else []
    legacy_file = any(isinstance(r, dict) and _has_legacy_keys(r) for r in out)
    for r in out:
        migrate(r, legacy_file=legacy_file)
    return out
