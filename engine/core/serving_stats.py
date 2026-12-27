"""Live warehouse totals: one small ``serving_stats`` row per category in its serving DB.

The site and API show how many jobs, internships, open-source issues, ... Xlake serves
right now. Counting the ``opportunities`` table on every request is too expensive (a full
scan per count, per edge colo), so the sync that changes a DB counts it once, after its
writes, and stores the result in that same DB:

    serving_stats(category PK, total, open, upcoming, unverified, india, us, as_of,
                  listed, recheck_due)

``category`` is the serving DB's name (``export_d1.DB_NAMES``: ``jobs``, ``internships``,
``open_source``, ...). The counts use the API's own serving rule (mcp/src/query.ts), so
the total is exactly what a reader can be served on that UTC day: status open, upcoming,
listed or recheck_due (or the pre-split ``unverified`` a row not rewritten yet still
holds), no deadline before today, and in the jobs DB (``TECH_ONLY_DBS``) only the
tech families (``roles.TECH_FAMILIES``, ``other`` and no family yet; servedFamilyTerm).
``india`` / ``us`` count served rows whose ``country`` is ``IN`` / ``US``. ``listed`` /
``recheck_due`` count those statuses (a legacy ``unverified`` row counts as recheck_due, as
the API reads it); ``unverified`` stays their sum for readers of the old column. The two
columns came after the first schema (2026-12-18): ``ADD_COLUMNS`` adds them to an older
table (one idempotent ALTER each, before the count).

When it runs (``pipeline.sync_d1``): after a live sync of a DB finished without error.
A dry run, a shard that served 0 rows (a failed read) or a sync that raised never writes
it, so a failed read never changes what the site shows. The count is one aggregate query
(rows read = rows in the table) and the UPSERT one row written (WITHOUT ROWID, so no
separate key index); its ledger key is ``stats:<db>`` (``turso:stats:<db>`` on Turso).
Two legs may count the same DB at once: the UPSERT keeps the newer ``as_of`` only.

Pure: the caller passes ``query(sql, params) -> rows`` bound to one DB (as core.fts_rowids).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import roles  # noqa: E402

TABLE = "serving_stats"
SCHEMA = ("CREATE TABLE IF NOT EXISTS serving_stats (category TEXT PRIMARY KEY, total INTEGER NOT NULL, "
          "open INTEGER NOT NULL, upcoming INTEGER NOT NULL, unverified INTEGER NOT NULL, "
          "india INTEGER NOT NULL, us INTEGER NOT NULL, as_of TEXT NOT NULL, "
          "listed INTEGER NOT NULL DEFAULT 0, recheck_due INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID;")
ADDED_FIELDS = ("listed", "recheck_due")
# One ALTER per column added after the first schema; "duplicate column" means it is there.
ADD_COLUMNS = tuple("ALTER TABLE serving_stats ADD COLUMN %s INTEGER NOT NULL DEFAULT 0;" % c
                    for c in ADDED_FIELDS)
FIELDS = ("total", "open", "upcoming", "unverified", "india", "us") + ADDED_FIELDS
# The stored statuses served: the five lifecycle states but closed, plus the pre-split
# ``unverified`` (rows the sync has not rewritten yet; served as recheck_due).
SERVED_STATUSES = ("open", "upcoming", "listed", "recheck_due", "unverified")
TECH_ONLY_DBS = ("jobs",)  # full-time jobs are tech-only; internships are served in every family
SERVED_FAMILIES = tuple(sorted(roles.TECH_FAMILIES)) + ("other",)
WRITE_COST = 1  # rows one UPSERT writes (WITHOUT ROWID: the row is the key)
# Per-run and daily write budget of one stats ledger key (one key per DB, shared by every
# shard that syncs it): a refresh costs 1, the sweep syncs the jobs and internships DBs
# 16 times a day, and the rest is headroom for hand-dispatched runs.
WRITES_PER_RUN = 4
RUNS_PER_DAY = 48

Query = Callable[[str, list], List[dict]]


def ledger_key(db: str) -> str:
    """The D1 ledger key of a DB's stats writes (write_ledger.key_for adds ``turso:``)."""
    return "stats:%s" % db


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def count_sql(db: str) -> str:
    """One aggregate over ``opportunities``; its one parameter is the UTC day (YYYY-MM-DD)."""
    where = ["status IN (%s)" % ", ".join(_lit(s) for s in SERVED_STATUSES),
             "(deadline IS NULL OR deadline >= ?)"]
    if db in TECH_ONLY_DBS:
        where.append("(family IS NULL OR family IN (%s))" % ", ".join(_lit(f) for f in SERVED_FAMILIES))
    return ("SELECT COUNT(*) AS total, "
            "COALESCE(SUM(status = 'open'), 0) AS open, "
            "COALESCE(SUM(status = 'upcoming'), 0) AS upcoming, "
            "COALESCE(SUM(status IN ('listed', 'recheck_due', 'unverified')), 0) AS unverified, "
            "COALESCE(SUM(status = 'listed'), 0) AS listed, "
            "COALESCE(SUM(status IN ('recheck_due', 'unverified')), 0) AS recheck_due, "
            "COALESCE(SUM(country = 'IN'), 0) AS india, "
            "COALESCE(SUM(country = 'US'), 0) AS us "
            "FROM opportunities WHERE " + " AND ".join(where))


def as_of(now: datetime) -> str:
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def count(query: Query, db: str, now: datetime) -> Dict[str, int]:
    """{field: n} for ``db`` as served on ``now``'s UTC day (one aggregate query)."""
    day = as_of(now)[:10]
    rows = query(count_sql(db), [day])
    row = rows[0] if rows else {}
    return {f: int(row.get(f) or 0) for f in FIELDS}


def upsert_sql(db: str, counts: Dict[str, int], stamp: str) -> str:
    """One literal UPSERT (sent as a write chunk). A row with a newer ``as_of`` wins, so an
    older count from a leg that finished first never overwrites a newer one."""
    vals = ", ".join([_lit(db)] + [str(int(counts.get(f) or 0)) for f in FIELDS] + [_lit(stamp)])
    sets = ", ".join("%s = excluded.%s" % (c, c) for c in FIELDS + ("as_of",))
    return ("INSERT INTO serving_stats (category, %s, as_of) VALUES (%s) "
            "ON CONFLICT(category) DO UPDATE SET %s WHERE excluded.as_of >= serving_stats.as_of;"
            % (", ".join(FIELDS), vals, sets))


def summary(db: str, counts: Optional[Dict[str, int]], state: str) -> str:
    """``db:state`` plus the total when counted, for the sync line."""
    return "%s:%s" % (db, state) + ("/%d" % counts["total"] if counts else "")


def describe(results: Sequence[str]) -> str:
    return ",".join(results) if results else "none"
