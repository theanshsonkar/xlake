"""Board read access: does a board let us read it? One explicit state per board (pure).

The state is derived from the board's read history in ``data/operations/tier_state.json``
(``core.tiering.BoardHistory``), which the sweep keeps per board:

  last_served_at  the last read the board answered (it listed postings, or an empty list);
                  every ``tiering.record_sweep`` is such a read. Records written before this
                  field existed fall back to ``last_swept_at`` (a sweep was only ever
                  recorded for a read that answered)
  refused_streak  reads refused in a row since then (HTTP 401/403/429, robots, a bot
                  challenge, or a cluster pacer that gave up on a challenge or 429s:
                  ``core.retire.blocked_label``)
  refused_since   when the current streak began; ``last_refused_at`` / ``last_refusal``
                  the newest refusal and its label

States:

  readable  the board answered our last read, or was refused only briefly (fewer than
            ``BLOCK_AFTER_REFUSALS`` refusals, within ``BLOCK_AFTER_DAYS`` of an answer)
  blocked   ``BLOCK_AFTER_REFUSALS`` refusals in a row, or refused with no answer for
            ``BLOCK_AFTER_DAYS`` days (counted from the last answer, else from the first
            refusal)
  unknown   never answered and not (yet) blocked: no evidence either way

Events and transitions (``served``, ``refused``; any other failure, a timeout or a 5xx,
says nothing about access and changes nothing):

  unknown  --served-->  readable          readable --served--> readable (streak reset)
  unknown  --refused--> unknown, then blocked at N refusals or D days
  readable --refused--> readable while streak < N and the last answer is < D days old,
                        else blocked
  blocked  --served-->  readable          blocked  --refused--> blocked

A blocked board is never read around: its own reads keep being tried politely by the
sweep (and a later answer makes it readable again). What changes is only what other
official sources may do for its rows (``core.front_replace``).

Seeding: the sweep has recorded refusals per board only since this module exists. For a
record that has no access fields yet, ``seed_from_runs`` replays the run log
(``runs.jsonl``: per paced cluster, whether the pacer gave up on a refusal) so the state
starts from evidence already recorded rather than from nothing.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, Mapping, Optional

READABLE, BLOCKED, UNKNOWN = "readable", "blocked", "unknown"
STATES = (READABLE, BLOCKED, UNKNOWN)
SERVED, REFUSED = "served", "refused"

BLOCK_AFTER_REFUSALS = 3
BLOCK_AFTER_DAYS = 7

ACCESS_FIELDS = ("last_served_at", "refused_streak", "refused_since", "last_refused_at",
                 "last_refusal")


def _ts(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(at) -> str:
    if isinstance(at, datetime):
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).isoformat(timespec="seconds")
    return str(at)


def last_served(h) -> Optional[str]:
    """When the board last answered a read (``last_swept_at`` for records from before
    ``last_served_at`` existed: a sweep was only recorded for a read that answered)."""
    return getattr(h, "last_served_at", None) or getattr(h, "last_swept_at", None)


def served(h, at) -> None:
    """The board answered a read: readable, the refusal streak ends."""
    h.last_served_at = _iso(at)
    h.refused_streak = 0
    h.refused_since = None


def refused(h, at, label: str) -> None:
    """The board (or its cluster's pacer) refused a read."""
    at = _iso(at)
    if not getattr(h, "refused_streak", 0):
        h.refused_since = at
    h.refused_streak = int(getattr(h, "refused_streak", 0) or 0) + 1
    h.last_refused_at = at
    h.last_refusal = label


def state(h, now: Optional[datetime] = None) -> str:
    """The board's access state (see the module doc)."""
    if h is None:
        return UNKNOWN
    now = now or datetime.now(timezone.utc)
    streak = int(getattr(h, "refused_streak", 0) or 0)
    answered = _ts(last_served(h))
    if streak:
        if streak >= BLOCK_AFTER_REFUSALS:
            return BLOCKED
        since = answered or _ts(getattr(h, "refused_since", None))
        if since is not None and now - since >= timedelta(days=BLOCK_AFTER_DAYS):
            return BLOCKED
    return READABLE if answered else UNKNOWN


def board_key(platform: str, token: str) -> str:
    """Case-folded ``platform:token``: the key admission and fronts compare boards by."""
    return "{}:{}".format(platform, token or "").lower()


def by_board(histories: Mapping[str, object], now: Optional[datetime] = None) -> Dict[str, str]:
    """``{board_key: state}`` for every board with a history."""
    return {board_key(h.platform, h.token): state(h, now) for h in histories.values()}


def blocked_boards(histories: Mapping[str, object], now: Optional[datetime] = None) -> set:
    """``{(platform, token)}`` of every board in the blocked state."""
    return {(h.platform, h.token) for h in histories.values() if state(h, now) == BLOCKED}


# A paced cluster's pacer gave up for one of these reasons: every unread due board of the
# cluster was refused in that run (core.pacing; core.retire.blocked_label).
_PACER_REFUSALS = ("challenge", "rate_limited", "strikes", "retry_after_too_long")


def seed_from_runs(histories: Mapping[str, object], runs: Iterable[Mapping],
                   lane_of: Callable[[str, str], Optional[str]],
                   due_at: Callable[[object, datetime], bool],
                   unseeded: Iterable[str]) -> int:
    """Replay the run log into histories that have no access record yet (keys in
    ``unseeded``). A run refused a board when the board's cluster pacer gave up on a
    refusal in that run, the board was due then (``due_at``: its tier, from a history
    that has not changed since, because a refused board records no sweep), and the board
    answered no read during or after that run. Returns the number of refusals replayed."""
    todo = [histories[k] for k in unseeded if k in histories]
    n = 0
    for run in runs:
        pacing = run.get("pacing") or {}
        if not pacing:
            continue
        end = _ts(run.get("ts"))
        if end is None:
            continue
        start = end - timedelta(seconds=float(run.get("seconds") or 0))
        for h in todo:
            lane = lane_of(h.platform, h.token)
            p = pacing.get(lane) if lane else None
            if not p or p.get("state") != "exhausted" or p.get("reason") not in _PACER_REFUSALS:
                continue
            answered = _ts(last_served(h))
            if answered is not None and answered >= start:
                continue
            if not due_at(h, start):
                continue
            refused(h, end, "bot_challenge" if p.get("reason") == "challenge" else "http_429")
            n += 1
    return n


def load(tier_path: Optional[str] = None, runs_path: Optional[str] = None,
         lane_of: Optional[Callable[[str, str], Optional[str]]] = None):
    """The tier histories (``core.tiering.load_tier_state``) with access seeded from the
    run log for records saved before access was recorded. Missing files give no records."""
    import json
    import os
    from core import tiering
    from core.paths import RUNS_PATH
    histories = tiering.load_tier_state(tier_path) if tier_path else tiering.load_tier_state()
    unseeded = [k for k, h in histories.items() if not getattr(h, "access_recorded", True)]
    runs_path = runs_path or RUNS_PATH
    if unseeded and os.path.exists(runs_path):
        if lane_of is None:
            from adapters.boards import board_lane as lane_of
        runs = []
        with open(runs_path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    runs.append(json.loads(line))
                except ValueError:
                    continue
        seed_from_runs(histories, runs, lane_of, tiering.sweep_due, unseeded)
    for k in unseeded:
        histories[k].access_recorded = True
    return histories
