"""D1 write budgets enforced on REAL writes (rows written as D1 reports them).

D1 counts every table, index and FTS row an op touches, so a static per-op estimate
(``sync_d1.COST``) runs 1.6-2.5x low once a DB carries extra read indexes. A budget is
therefore held in reported writes: ops are sent in order, packed into chunks (an op's
statements always travel together), and before each chunk its real cost is projected as
``est x ratio``, where ratio is what this pool has reported per estimated write so far in
the run (``PRIOR_RATIO`` before the first chunk). A chunk that would cross the budget is
not sent and the pool stops: every op after it is skipped (a later run writes it).

Overshoot: a sent chunk can write more than projected when the ratio moves. Chunks are
kept to at most half the budget left (never less than ``CHUNK_FLOOR`` of the budget, and
always one op), so near the limit chunks are small and the overshoot stays around 1% of
the budget. A pool with a ``probe`` share (one whose prior carries no margin) sends its
first live chunk at most that share of the budget, so a ratio far above the prior is
learned before much is sent.

A dry run sends nothing: each chunk is charged its projection at the prior, so the plan
predicts what a live run would write under the same budget.

Daily caps: a pool may carry a ``meter`` (``core.write_ledger.Meter``). After each sent
chunk the meter records its real writes in the day's ledger and answers how many rows the
key may still write today; the pool's budget shrinks to fit, so a pool also stops when the
day is spent (by this run or by another leg running at the same time).

Pure: the caller passes ``send(sql) -> rows_written``; no I/O here.
"""
from __future__ import annotations

import math
from typing import Callable, List, Optional, Sequence, Tuple

# Reported / estimated writes before anything is observed. Seen 2026-12-09 after the API
# added 3 read indexes to every opportunities table: 2.2 (category, 35 -> 77) and 2.55
# (open-source, 9,998 -> 25,464). Kept at the high end so a first chunk and dry runs err low.
PRIOR_RATIO = 2.5
# Never project below the static estimate (guards against a DB that reports 0 writes).
MIN_RATIO = 1.0
CHUNK_SHARE = 0.5   # a chunk projects at most this share of the budget left...
CHUNK_FLOOR = 0.01  # ...or this share of the whole budget, whichever is larger
PROBE_SHARE = 0.01  # a probing pool's first live chunk projects at most this share of the budget

Op = Tuple[int, List[str]]  # (static estimated writes, the op's SQL statements)


class Pool:
    """One write budget, in real (reported) rows written, and what this run spent of it."""

    def __init__(self, budget: int, prior: float = PRIOR_RATIO, dry: bool = False, meter=None,
                 probe: Optional[float] = None):
        self.budget = budget
        self.probe = probe  # first live chunk at most this share of the budget (None: no probe)
        self.meter = meter  # optional core.write_ledger.Meter: written(n) -> rows left today or None
        self.prior = prior
        self.dry = dry
        self.est_sent = 0   # static estimate of the ops sent (dry run: charged)
        self.written = 0    # rows written charged to the budget: reported live, projected dry
        self.stopped = False

    def observed(self) -> Optional[float]:
        """Reported / estimated writes of the chunks sent so far (None before any)."""
        if self.dry or not self.est_sent:
            return None
        return self.written / self.est_sent

    def ratio(self) -> float:
        obs = self.observed()
        return max(MIN_RATIO, self.prior if obs is None else obs)

    def project(self, est: int) -> float:
        return est * self.ratio()

    def left(self) -> float:
        return self.budget - self.written


def _size(stmts: Sequence[str]) -> int:
    return sum(len(s.encode("utf-8")) + 1 for s in stmts)


def run(ops: Sequence[Op], pool: Pool, send: Optional[Callable[[str], int]], max_bytes: int,
        on_chunk: Optional[Callable[[int, int], None]] = None) -> int:
    """Send ``ops`` in order within ``pool``; returns how many were sent (always a prefix).

    ``send(sql)`` runs one chunk and returns D1's rows_written; it is not called in a dry
    run (``pool.dry``), where the projection is charged instead. ``on_chunk(i, j)`` is
    called after ops[i:j] went out, so counts stay right if a later chunk raises."""
    i = 0
    while i < len(ops) and not pool.stopped:
        cap = max(pool.left() * CHUNK_SHARE, pool.budget * CHUNK_FLOOR)
        if pool.probe is not None and not pool.dry and pool.observed() is None:
            cap = min(cap, pool.budget * pool.probe)
        stmts: List[str] = []
        est = size = 0
        j = i
        while j < len(ops):
            e, op_stmts = ops[j]
            proj = pool.project(est + e)
            if pool.written + proj > pool.budget:
                break
            n = _size(op_stmts)
            if stmts and (size + n > max_bytes or proj > cap):
                break
            stmts.extend(op_stmts)
            est += e
            size += n
            j += 1
        if j == i:  # the next op alone would cross the budget
            pool.stopped = True
            break
        if pool.dry or send is None:
            w = math.ceil(pool.project(est))
        else:
            w = send("\n".join(stmts))
        pool.est_sent += est
        pool.written += w
        if pool.meter is not None and not pool.dry:
            left_today = pool.meter.written(w)
            if left_today is not None:
                pool.budget = min(pool.budget, pool.written + left_today)
        if on_chunk:
            on_chunk(i, j)
        i = j
    return i
