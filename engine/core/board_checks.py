"""Board check memory: what the last admission check of a candidate board said (pure but load/save).

One record per board in ``data/operations/board_checks.json``, keyed ``platform:token`` (the token in
its own case), holding one ``state`` and the ``checked_at`` date. A remembered board is not checked
again until its recheck is due (``RECHECK_DAYS``). A board with no record is new.

Transitions (``transition``; any state, or new, on each event):

    event                                                   -> result
    empty, dead, no_tech, blocked, flagged                  -> that state, dated today
    admitted                                                -> new (forgotten: the registry holds it)
    anything else (read failure, rate limit, deferral ...)  -> unchanged: it says nothing about the board
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
from typing import Container, Dict, List, Mapping, Optional, Sequence, Tuple

EMPTY, DEAD, NO_TECH, BLOCKED, FLAGGED = "empty", "dead", "no_tech", "blocked", "flagged"
ADMITTED = "admitted"  # an event, never a stored state

# State -> days before the board is checked again.
RECHECK_DAYS = {DEAD: 60, EMPTY: 30, NO_TECH: 14, BLOCKED: 14, FLAGGED: 30}
STATES = tuple(RECHECK_DAYS)

Record = Dict[str, str]  # {"state": ..., "checked_at": "YYYY-MM-DD"}


def key(platform: str, token: str) -> str:
    return "{}:{}".format(platform, token)


def transition(record: Optional[Record], event: str, today: datetime.date) -> Optional[Record]:
    """The board's record after ``event`` (None: nothing remembered)."""
    if event == ADMITTED:
        return None
    if event in RECHECK_DAYS:
        return {"state": event, "checked_at": today.isoformat()}
    return record


def apply(records: Mapping[str, Record], events: Mapping[str, str],
          today: datetime.date) -> Dict[str, Record]:
    """A new memory with each board's event (``{key: event}``) applied."""
    out = dict(records)
    for k, event in events.items():
        record = transition(out.get(k), event, today)
        if record is None:
            out.pop(k, None)
        else:
            out[k] = record
    return out


def _checked_on(record: Optional[Record]) -> Optional[datetime.date]:
    """The record's check date; None for no record or one we cannot read."""
    if not record or record.get("state") not in RECHECK_DAYS:
        return None
    try:
        return datetime.date.fromisoformat(str(record.get("checked_at")))
    except ValueError:
        return None


def is_due(record: Optional[Record], today: datetime.date) -> bool:
    checked = _checked_on(record)
    return checked is None or (today - checked).days >= RECHECK_DAYS[record["state"]]


def plan(platform: str, tokens: Sequence[str], records: Mapping[str, Record], today: datetime.date,
         hinted: Container[str] = ()) -> Tuple[List[str], int]:
    """(tokens to check, in order; how many are skipped as remembered).

    Never-checked boards first (hinted ones ahead), then due rechecks, oldest first. Ties are
    shuffled by a hash of the date, so the order is the same all day but different the next:
    boards that keep failing to read (never remembered) do not stay at the head of the queue."""
    ranked = []
    remembered = 0
    for token in tokens:
        record = records.get(key(platform, token))
        if not is_due(record, today):
            remembered += 1
            continue
        checked = _checked_on(record)
        tie = hashlib.sha1("{}|{}".format(today.isoformat(), key(platform, token)).encode("utf-8")).hexdigest()
        ranked.append(((checked is not None, checked or today, token not in hinted, tie), token))
    return [token for _rank, token in sorted(ranked)], remembered


def load(path: str) -> Dict[str, Record]:
    """The stored memory; a missing file is empty, a corrupt one is an error (never overwritten blind)."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def dumps(records: Mapping[str, Record]) -> str:
    """JSON with one board per line, keys sorted, so diffs and line merges stay small."""
    lines = ["{}: {}".format(json.dumps(k, ensure_ascii=False),
                             json.dumps(records[k], ensure_ascii=False, sort_keys=True))
             for k in sorted(records)]
    return "{\n" + ",\n".join(lines) + ("\n" if lines else "") + "}\n"


def save(path: str, records: Mapping[str, Record]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(dumps(records))
