"""One-time rebuild of an FTS5 table whose declared columns differ from the wanted ones.

FTS5 cannot add a column in place (no ALTER TABLE ... ADD COLUMN on a virtual table), so a
serving DB whose full-text index predates a new column (``opportunities_fts`` gaining
``topics``) is rebuilt from the rows it already holds. The index is derived data: nothing
is fetched or invented, the rows in ``opportunities`` are copied into a fresh index.

Schema marker: the live index's own declared columns (``sqlite_master.sql`` of the FTS
table, ``declared_columns``). It cannot drift from the index it describes and it changes in
the same transaction as the rebuild, so no separate version row is kept.

Failure safety: the rebuild is ONE chunk of statements (drop, create, fill) sent as one
D1 query / one Turso BEGIN..COMMIT batch, which is all-or-nothing; a failed rebuild leaves
the old index serving, never an empty one, and the marker still says "rebuild" so a later
run tries again.

``decide`` is the explicit state of one DB's index for this run (one transition table,
tested per state); ``rebuild_statements`` is the SQL. Pure: no I/O.
"""
from __future__ import annotations

import re
from typing import Mapping, Optional, Sequence, Tuple

# States of one DB's index in one sync run (reported on the sync line).
CURRENT = "current"            # live columns == wanted: nothing to do
NO_INDEX = "no_index"          # no live FTS table read (dry run on an empty DB, or missing): nothing to do here
FROZEN = "skipped_frozen"      # the DB's per-run budget is 0: no writes at all
GUEST = "skipped_guest"        # only the DB's home shard migrates its schema
BACKLOG = "deferred_backlog"   # this run's row ops did not all go out: rows still lack their new text
PLANNED = "planned"            # dry run: would rebuild now
REBUILD = "rebuild"            # live run: ask the budget, then rebuild (becomes REBUILT / SKIPPED_BUDGET / FAILED)
SKIPPED_BUDGET = "skipped_budget"  # the rebuild alone would cross its budget / today's cap
REBUILT = "rebuilt"            # sent and committed
FAILED = "failed"              # the store raised: rolled back, the old index still serves

_ARG = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)")


def _split_args(body: str) -> Sequence[str]:
    """Top-level comma split of an argument list (quotes and parentheses respected)."""
    out, cur, depth, quote = [], [], 0, ""
    for ch in body:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    if cur:
        out.append("".join(cur))
    return out


def declared_columns(create_sql: Optional[str]) -> Tuple[str, ...]:
    """The column names a ``CREATE VIRTUAL TABLE ... USING fts5(...)`` declares, in order
    (options such as ``tokenize=...`` and the ``UNINDEXED`` flag left out); () without SQL."""
    if not create_sql:
        return ()
    m = re.search(r"\bfts5\s*\(", create_sql, re.IGNORECASE)
    if not m:
        return ()
    body = create_sql[m.end():]
    body = body[:body.rfind(")")] if ")" in body else body
    cols = []
    for arg in _split_args(body):
        if "=" in arg:
            continue
        w = _ARG.match(arg)
        if w:
            cols.append(w.group(1))
    return tuple(cols)


def decide(live: Tuple[str, ...], want: Sequence[str], *, home: bool, frozen: bool,
           backlog: int, dry: bool) -> str:
    """What to do with one DB's index this run (before the budget is asked).

    ``live``: its declared columns (``declared_columns``, () when not read); ``home``: this
    shard is the DB's home writer; ``frozen``: the DB's per-run budget is 0; ``backlog``:
    this run's planned row ops left unsent (a rebuild waits for them, so rows already carry
    their new text when the index is copied, and no row pays for an FTS refresh later)."""
    if not live:
        return NO_INDEX
    if tuple(live) == tuple(want):
        return CURRENT
    if not home:
        return GUEST
    if frozen:
        return FROZEN
    if backlog > 0:
        return BACKLOG
    return PLANNED if dry else REBUILD


def rebuild_statements(table: str, source: str, create_sql: str, columns: Sequence[str],
                       exprs: Optional[Mapping[str, str]] = None) -> Sequence[str]:
    """Drop ``table``, create it with ``create_sql`` and fill it from ``source``: one row per
    source row, column ``c`` from ``exprs[c]`` (an SQL expression over the source row) or the
    source column of the same name. Sent as one chunk, so it commits whole or not at all."""
    exprs = exprs or {}
    sel = ", ".join(exprs.get(c, c) for c in columns)
    return [
        "DROP TABLE IF EXISTS %s;" % table,
        create_sql,
        "INSERT INTO %s (%s) SELECT %s FROM %s;" % (table, ", ".join(columns), sel, source),
    ]


def rebuild_cost(rows: int) -> int:
    """Modeled rows written: one per FTS row inserted, plus the create (its config rows).
    A DROP TABLE is free like a DROP INDEX (core.d1_write_cost); the pool's reported ratio
    corrects the model on the first chunk."""
    return rows + 1
