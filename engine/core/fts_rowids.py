"""Delete FTS5 rows by rowid, never by their ``id`` column.

The D1 full-text tables (``opportunities_fts``, ``pages_fts``) keep the row's id as an
UNINDEXED column, so ``DELETE FROM <fts> WHERE id = ?`` scans the whole FTS table, and D1
bills every row scanned (free plan: 5M rows read per day for the whole account). A sync
that has to delete FTS rows instead reads the id -> rowids map once per DB (one keyset
pass over the table, ``read_map``) and deletes by rowid (``delete_sql``), which is a
point lookup per row.

Pure: the caller hands in a ``query(sql, params) -> rows`` function, so this module holds
no D1 client and is tested offline.
"""
from __future__ import annotations

from typing import Callable, Dict, List

PAGE = 5000
_MIN_ROWID = -(2 ** 63)

Query = Callable[[str, list], List[dict]]


def read_map(query: Query, table: str, page: int = PAGE) -> Dict[str, List[int]]:
    """{id: [rowid, ...]} for every row of the FTS ``table``, read in rowid order with
    keyset pagination, so the whole read costs one pass of the table.

    Read from the FTS5 content shadow table ``<table>_content`` (``id`` = the FTS rowid,
    ``c0`` = the first declared column, our ``id``): an ordinary rowid table that D1 bills
    one row per row, where a pass over the virtual table bills ~3.7 (measured 2026-12-11:
    149k rows read for ~40k FTS rows). Requires ``id`` to stay the first FTS column
    (export_d1 SCHEMA, sync_pages_d1 schema).

    An id can hold several rowids (duplicates left by past bugs); all are kept so all
    are deleted."""
    out: Dict[str, List[int]] = {}
    last = _MIN_ROWID
    while True:
        # No output alias may be named "id": ORDER BY would bind to it (a full sort by text).
        rows = query("SELECT id AS rid, c0 AS fid FROM %s_content WHERE id > ? ORDER BY id LIMIT %d"
                     % (table, page), [last])
        for r in rows:
            out.setdefault(r["fid"], []).append(int(r["rid"]))
        if len(rows) < page:
            return out
        last = int(rows[-1]["rid"])


def delete_sql(table: str, id_literal: str, rowids: List[int]) -> List[str]:
    """The statement deleting an id's FTS rows by rowid, or none when it has no FTS row.
    ``id_literal`` is the already-quoted SQL literal of the id; the ``id`` check runs on
    the looked-up rows only (no scan) and keeps a rowid reused by another sync safe."""
    # One ``rowid = N`` statement per rowid: a guaranteed point lookup on the FTS5 table
    # (``rowid IN (...)`` depends on the planner handing the list to the virtual table).
    return ["DELETE FROM %s WHERE rowid = %d AND id = %s;" % (table, int(r), id_literal)
            for r in sorted(set(rowids))]
