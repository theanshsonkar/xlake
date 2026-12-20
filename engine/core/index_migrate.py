"""One-time, budgeted build of a read index that a live serving DB does not have yet.

Some read indexes belong to one DB only (``export_d1.EXTRA_INDEXES``: jobs and internships
carry ``ix_family_country_deadline``). A NEW DB gets them from its schema. A DB that
already holds rows gets them from the sync of its home shard, once: ``CREATE INDEX IF NOT
EXISTS`` writes one index row per table row (a Turso / D1 row write each), so the build is
charged to its own ledger key (``ix:<db>``; ``turso:ix:<db>``), refused when the day's
account room cannot hold it, and retried by the next run. It is a single statement, so a
failure leaves the DB as it was.

After the build every insert costs one more row and every update that SETs one of the
index's columns (last_checked included: a freshness touch) costs one more; the sync reads
the live indexes from ``sqlite_master`` (core.d1_write_cost), so its budgets follow. A
partial index (``... WHERE scope IS NULL``: scholarships' open-walk indexes) is built over,
charged for and kept up only for the rows its WHERE clause holds (``count_sql``).

``decide`` is the explicit state of one (DB, index) for this run, one transition table, a
test per state. Pure: no I/O.
"""
from __future__ import annotations

import math
import re
from typing import Optional

# States of one (DB, index) in one sync run (reported on the sync line).
CURRENT = "current"                # the live DB has the index: nothing to do
NO_TABLE = "no_table"              # no opportunities table read (dry run on an empty DB): nothing to do
GUEST = "skipped_guest"            # only the DB's home shard builds its indexes
FROZEN = "skipped_frozen"          # the DB's per-run budget is 0: no writes at all
PLANNED = "planned"                # dry run: would build now
BUILD = "build"                    # live run: ask the budget, then build (-> BUILT / SKIPPED_BUDGET / FAILED)
SKIPPED_BUDGET = "skipped_budget"  # the build alone would cross its budget / today's cap
BUILT = "built"                    # sent and committed
FAILED = "failed"                  # the store raised: nothing built, retried next run

# Ceiling of ONE build, in rows written, on either store (not scaled by the Turso
# multiplier: it bounds a single statement). Jobs + internships hold ~56k rows together.
BUILD_MAX = 60_000
# Safety margin on the row count when asking the budget (a DB may report a few more rows).
MARGIN = 0.10


def decide(live_present: bool, *, table: bool, home: bool, frozen: bool, dry: bool) -> str:
    """What to do with one index of one DB this run (before the budget is asked).

    ``live_present``: the index is in ``sqlite_master`` now; ``table``: the DB has an
    opportunities table; ``home``: this shard is the DB's home writer; ``frozen``: the DB's
    per-run budget is 0."""
    if not table:
        return NO_TABLE
    if live_present:
        return CURRENT
    if not home:
        return GUEST
    if frozen:
        return FROZEN
    return PLANNED if dry else BUILD


def build_cost(rows: int) -> int:
    """Rows written the budget is asked for: one index row per table row plus a margin."""
    return int(math.ceil(max(0, rows) * (1 + MARGIN))) + 2


_PARTIAL_WHERE = re.compile(r"\)\s*WHERE\s+(.+?)\s*;?\s*$", re.IGNORECASE | re.DOTALL)


def partial_where(create_sql: str) -> Optional[str]:
    """The WHERE clause of a partial index's CREATE INDEX statement, or None (a full index)."""
    m = _PARTIAL_WHERE.search(create_sql or "")
    return m.group(1) if m else None


def count_sql(create_sql: str) -> str:
    """The count of the rows a build of ``create_sql`` writes: every table row, or for a
    partial index only the rows its WHERE clause holds (an institution row of the open-walk
    indexes writes nothing), so the budget is asked for what the build really costs."""
    where = partial_where(create_sql)
    return "SELECT count(*) AS n FROM opportunities" + (" WHERE %s" % where if where else "")


def ledger_key(db: str, name: str) -> str:
    """Ledger key of one DB's index build (core.write_ledger.key_for adds ``turso:``)."""
    return "ix:%s:%s" % (db, name)
