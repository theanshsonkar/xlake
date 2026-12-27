"""Was a day's history saved for every shard? (pure, no I/O)

Each live run of a shard leaves a ``changes`` file (empty when nothing changed), a job shard also a
``boards`` file, and a dated copy of the shard itself. The copies prove which runs happened, so a run
whose history was lost is found even when another run of the same day saved its own.

States of a shard's day: ``saved``; ``missing`` (no file); ``incomplete`` (a run without its file, a
file that cannot be read, no board counted, or far fewer boards than the day before); ``unproven``
(no changes file, from before runs that found no change wrote one). ``missing`` and ``incomplete`` fail.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, NamedTuple, Optional

from core import history
from core.lake_copies import Copy
from core.shards import ALL_SHARDS, is_job_shard

SAVED, MISSING, INCOMPLETE, UNPROVEN = "saved", "missing", "incomplete", "unproven"
FAILING = (MISSING, INCOMPLETE)
BOARDS, CHANGES = "boards", "changes"
# First full day on which every run writes a changes file, also when nothing changed.
EMPTY_FILES_SINCE = date(2026, 12, 29)
# A leg that lists under half of the boards it listed the day before did not record the whole day.
MIN_BOARD_SHARE = 0.5
RUN_REACH = timedelta(days=1)


class File(NamedTuple):
    kind: str
    shard: str
    at: datetime
    records: Optional[List[Dict]]  # None: the file cannot be read


class Result(NamedTuple):
    shard: str
    state: str
    why: List[str]
    boards: int
    changes: int


def kinds_of(shard: str) -> tuple:
    return (BOARDS, CHANGES) if is_job_shard(shard) else (CHANGES,)


def _counted(records: Iterable[Dict]) -> int:
    return sum(1 for r in records if r.get("state") in history.COUNTED)


def _most_boards(files: Iterable[File]) -> int:
    return max((len(f.records) for f in files if f.kind == BOARDS and f.records), default=0)


def _check_shard(shard: str, day: date, files: List[File], runs: List[datetime]) -> Result:
    today = [f for f in files if f.at.date() == day]
    readable = [f for f in today if f.records is not None]
    missing, broken, unproven = [], [], []
    for kind in kinds_of(shard):
        old_gap = kind == CHANGES and day < EMPTY_FILES_SINCE
        times = [f.at for f in files if f.kind == kind]
        if not any(f.kind == kind for f in today):
            (unproven if old_gap else missing).append("no {} file".format(kind))
            continue
        damaged = sum(1 for f in today if f.kind == kind and f.records is None)
        if damaged:
            broken.append("{} {} file(s) cannot be read".format(damaged, kind))
        for i, run in enumerate(runs):
            since = runs[i - 1] if i else run - RUN_REACH
            if run.date() == day and not any(since < t <= run for t in times):
                (unproven if old_gap else broken).append(
                    "the run saved at {:%H:%M} UTC has no {} file".format(run, kind))
    if any(f.kind == BOARDS for f in readable):
        if not any(_counted(f.records) for f in readable if f.kind == BOARDS):
            broken.append("no board was read")
        now = _most_boards(readable)
        before = _most_boards(f for f in files if f.at.date() == day - timedelta(days=1))
        if now < before * MIN_BOARD_SHARE:
            broken.append("{} boards recorded, {} the day before".format(now, before))
    state = MISSING if missing else INCOMPLETE if broken else UNPROVEN if unproven else SAVED
    return Result(shard, state, missing + broken + unproven, _most_boards(readable),
                  sum(len(f.records) for f in readable if f.kind == CHANGES))


def check_day(day: date, files: Iterable[File], copies: Iterable[Copy]) -> List[Result]:
    """``files`` and ``copies``: those of ``day`` and of the day before."""
    files, copies = list(files), list(copies)
    return [_check_shard(shard, day, [f for f in files if f.shard == shard],
                         sorted(c.at for c in copies if c.shard == shard and not c.hidden))
            for shard in ALL_SHARDS]


def last_full_day(now: datetime) -> date:
    return now.astimezone(timezone.utc).date() - timedelta(days=1)
