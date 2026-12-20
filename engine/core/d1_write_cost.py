"""Real D1 rows written per sync op, from the indexes a table actually has.

D1 bills ``rows_written`` as its SQLite build counts them (the workerd row-count patch):
one per table row inserted, updated or deleted, plus one per index entry INSERTED. An
UPDATE re-inserts the entry of every index that holds a column in its SET list, whether or
not the value changed; index entries a DELETE removes are not counted; an FTS5 statement
counts 1 (the shadow-table writes FTS5 runs are its own statements, so neither they nor
segment merges are counted). Measured on the jobs DB with fake rows (2026-12-13, 10 index
b-trees including the primary key):

    INSERT (every column)              11 = 1 row + 10 index entries
    UPDATE of an unindexed column       1
    UPDATE ... SET last_checked         3 = 1 + the 2 indexes that hold last_checked
    UPDATE ... SET every column         9
    UPDATE ... SET deadline             4 = 1 + 3 indexes that hold deadline
    DELETE                              1
    FTS5 INSERT / DELETE by rowid       1 each
    DROP INDEX                          0

So an op costs 1 + one per index whose columns it writes (+1 per FTS statement); what
dominates is the number of indexes, never FTS. ``TableCost`` is that rule for one table;
``from_master`` builds it from ``sqlite_master`` rows, so a DB that gains or loses an index
is costed as it is. An expression index counts as holding every column it names (an
upper bound). A partial index ``... WHERE <col> IS NULL`` (scholarships' open-walk indexes,
export_d1.OPEN_INDEXES) holds an entry only for a row whose ``<col>`` is NULL, so an op on a
row known to have a value there writes no entry in it (``null_only``; an op without its row
is counted as if it had one: an upper bound). SQLite treats a column of the WHERE clause as
one of the index's columns on UPDATE, so SETting it re-inserts the entry. Pure: no I/O.
"""
from __future__ import annotations

import re
from typing import FrozenSet, Iterable, Mapping, Optional, Sequence

FTS_STATEMENT = 1  # rows written by one FTS5 insert or delete statement
MASTER_SQL = "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ?"

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ON = re.compile(r"\bON\s+[\"'`\[]?\w+[\"'`\]]?\s*\(", re.IGNORECASE)
_NULL_ONLY = re.compile(r"\)\s*WHERE\s+(\w+)\s+IS\s+NULL\s*;?\s*$", re.IGNORECASE)


class TableCost:
    """Rows written by row ops on one table with these indexes (each a set of column names,
    the primary-key index included). ``null_only``: per index, the column a partial index
    requires to be NULL (``WHERE <col> IS NULL``), else None."""

    def __init__(self, indexes: Iterable[Iterable[str]], null_only: Iterable[Optional[str]] = ()):
        self.indexes = tuple(frozenset(i) for i in indexes)
        given = tuple(null_only)
        self.null_only = given + (None,) * (len(self.indexes) - len(given))

    def _holds(self, i: int, row: Optional[Mapping[str, object]]) -> bool:
        """Does index ``i`` hold an entry for ``row`` (None: unknown, counted)?"""
        col = self.null_only[i]
        return col is None or row is None or row.get(col) is None

    @property
    def indexed_columns(self) -> FrozenSet[str]:
        return frozenset().union(*self.indexes) if self.indexes else frozenset()

    def insert(self, row: Optional[Mapping[str, object]] = None) -> int:
        """An INSERT of ``row`` (None: every index counted)."""
        return 1 + sum(1 for i in range(len(self.indexes)) if self._holds(i, row))

    def update(self, columns: Iterable[str], row: Optional[Mapping[str, object]] = None) -> int:
        """An UPDATE whose SET list names ``columns``, leaving the row as ``row`` (None:
        unknown, every index holding a SET column counted)."""
        cols = set(columns)
        return 1 + sum(1 for i, ix in enumerate(self.indexes) if ix & cols and self._holds(i, row))

    @staticmethod
    def delete() -> int:
        return 1


def index_columns(sql: str, columns: Iterable[str]) -> FrozenSet[str]:
    """The table columns a CREATE INDEX statement names (key, expression or WHERE clause)."""
    m = _ON.search(sql or "")
    tail = sql[m.end():] if m else (sql or "")
    known = set(columns)
    return frozenset(w for w in _WORD.findall(tail) if w in known)


def null_only_column(sql: str) -> Optional[str]:
    """The column of a partial index's ``WHERE <col> IS NULL`` (its only condition), else None."""
    m = _NULL_ONLY.search(sql or "")
    return m.group(1) if m else None


def from_master(rows: Sequence[Mapping[str, object]], columns: Iterable[str],
                pk: Sequence[str] = ("id",), skip: Iterable[str] = (),
                extra: Iterable[str] = ()) -> TableCost:
    """TableCost from ``sqlite_master`` index rows (``MASTER_SQL``: name, sql) of one table.

    An index without SQL is an automatic one (the TEXT primary key: ``pk``). ``skip``:
    index names to leave out (being dropped); ``extra``: CREATE INDEX statements of
    indexes about to be created."""
    cols = tuple(columns)
    skipped = set(skip)
    out, names, nulls = [], set(), []
    for r in rows:
        name = str(r.get("name") or "")
        if name in skipped or name in names:
            continue
        names.add(name)
        sql = r.get("sql")
        out.append(frozenset(pk) if not sql else index_columns(str(sql), cols))
        nulls.append(null_only_column(str(sql)) if sql else None)
    for sql in extra:
        m = re.search(r"INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", sql, re.IGNORECASE)
        if m and m.group(1) not in names and m.group(1) not in skipped:
            names.add(m.group(1))
            out.append(index_columns(sql, cols))
            nulls.append(null_only_column(sql))
    return TableCost(out, nulls)
