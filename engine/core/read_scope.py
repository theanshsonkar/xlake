"""Read scope of a board read: which part of a board one read covered (pure, no I/O).

Most board reads cover the whole board: a clean read that does not list a posting is
evidence that the posting is gone (``retire.apply``: ``absent_from_board``). Some reads
cover only part of a board on purpose, for example a career site read through its own
country filter (Phenom: United States, then India). Absence from such a read says
nothing about postings outside the part it covered, so the read reports its scope
explicitly and absence is judged per scope.

Scope keys are ISO-2 country codes (``US``, ``IN``), the same codes
``core.roles.job_country`` gives a served row. ``WHOLE`` stands for the whole board.

Per-scope read state (one value per scope a read tried, set by the adapter):

  complete  every posting of the scope was listed (a clean, untruncated read)
  partial   some postings were listed, but not all (page cap, short paging, a failure
            part way, an empty result the site could not confirm)
  failed    the scope was not read (an error, a refusal or a bot challenge before any
            posting was listed); a refusal also ends the board's remaining scopes

Coverage of a read = the scopes in state ``complete``. Only those are judged:

  * a row listed by this read is confirmed (never judged);
  * a row not listed is judged absent only when every scope it was listed under is
    covered (``row_scopes``: the scopes stamped on the row by the reads that listed it;
    a row from before scoped reads falls back to the country it is served in);
  * a row with no known scope is never judged by a scoped read;
  * a failed, partial or blocked scope never closes anything.
"""
from __future__ import annotations

from typing import Dict, FrozenSet, Iterable, Mapping, Optional, Set, Tuple, Union

COMPLETE, PARTIAL, FAILED = "complete", "partial", "failed"
STATES = (COMPLETE, PARTIAL, FAILED)
WHOLE = "*"
WHOLE_BOARD: FrozenSet[str] = frozenset({WHOLE})
NOTHING: FrozenSet[str] = frozenset()

Board = Tuple[str, str]
Coverage = FrozenSet[str]


def scope_state(error: Optional[str], truncated: bool, listed: int,
                confirmed_empty: bool = True) -> str:
    """The state of one scope read from its outcome. ``confirmed_empty``: an empty
    result the site itself confirmed (False when an empty answer cannot be told from
    a filter the site did not understand)."""
    if error:
        return PARTIAL if listed else FAILED
    if truncated or (not listed and not confirmed_empty):
        return PARTIAL
    return COMPLETE


def coverage(scopes: Optional[Mapping[str, str]], whole_clean: bool) -> Coverage:
    """What one board read covered. ``scopes`` (scope -> state) is None for a read of the
    whole board, whose coverage is the whole board when the read was clean (no error, not
    truncated), else nothing."""
    if scopes is None:
        return WHOLE_BOARD if whole_clean else NOTHING
    return frozenset(s for s, st in scopes.items() if st == COMPLETE and s != WHOLE)


def normalise(boards_read: Union[Mapping[Board, Iterable[str]], Iterable[Board], None]
              ) -> Dict[Board, Coverage]:
    """``{board: coverage}`` from either that mapping or a plain set of boards read whole
    (the form callers used before scoped reads)."""
    if not boards_read:
        return {}
    if isinstance(boards_read, Mapping):
        return {b: frozenset(c) for b, c in boards_read.items() if c}
    return {b: WHOLE_BOARD for b in boards_read}


def merge(old, new) -> list:
    """Scopes a row was listed under, old and new together (sorted, upper-case)."""
    out: Set[str] = set()
    for value in (old, new):
        if isinstance(value, str):
            value = [value]
        for s in value or ():
            if isinstance(s, str) and s.strip():
                out.add(s.strip().upper())
    return sorted(out)


def row_scopes(row: Dict) -> FrozenSet[str]:
    """Scopes a lake row belongs to: those stamped by the reads that listed it
    (``read_scopes``), else the country it is served in (rows from before scoped reads),
    else none."""
    stamped = merge(row.get("read_scopes"), None)
    if stamped:
        return frozenset(stamped)
    from core import roles  # local: roles is heavy and only needed for unstamped rows
    country = roles.job_country(row)
    return frozenset({country.upper()}) if country else NOTHING


def judged(row: Dict, covered: Coverage) -> bool:
    """True when a read with coverage ``covered`` that did not list ``row`` is evidence
    that the row is gone."""
    if not covered:
        return False
    if WHOLE in covered:
        return True
    scopes = row_scopes(row)
    return bool(scopes) and scopes <= covered
