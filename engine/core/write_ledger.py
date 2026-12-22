"""Daily D1 write ledger: real rows written per UTC day, per budget key, in one D1 table.

D1's free plan allows 100k rows written per day for the whole account (reset 00:00 UTC),
but a sync's write budget (``core.write_budget``) holds per run. Scheduled runs land hours
late and runs are also dispatched by hand, so two runs of one leg can share a UTC day.
The ledger turns each budget into a DAILY cap per key and adds one account-wide cap:

    budget for this run = min(per-run budget, daily cap - spent today for the key,
                              account cap - spent today by every key), floored at 0

Keys name one budget pool of one job: ``d1:<shard>:main``, ``d1:<shard>:internships``
(``sync_d1``), ``pages:<db>`` (``sync_pages_d1``), ``ref:<category>`` (``sync_ref_d1``).
A key's daily cap is its per-run budget times the runs it has per day (default 1).

The table lives in ONE database, ``DB`` (xlake-community: the shared database that
already holds the crawler pages and the API key tables, so it needs no new database on a
10-database plan, and no category's own data lives with it). Every sent chunk is added
as it goes, and the day's row is read back after it, so legs running at the same time
see each other and a pool stops once the day is spent (``Meter.written``).

States, per meter: ``off`` (no ledger: the per-run budget only), ``ok`` (read; live runs
record), ``unavailable`` (a read or a record failed: the per-run budget holds, nothing is
recorded for the rest of the run, the leg never fails). ``ok -> unavailable`` is the only
transition after a meter is made. A dry run reads the ledger (its preview shows the real
effective budget) and never writes it. A missing table reads as an empty day (a live run
creates it first).

Its own writes: one UPSERT per sent chunk on a WITHOUT ROWID table writes 1 row; each is
recorded with its chunk (``SELF_COST``), so the account cap counts them.

Backends (core.backends): a key that starts with ``turso:`` (``key_for``) is a pool on
Turso. The account cap is per backend: D1 keys share ``ACCOUNT_DAILY_CAP`` (95k), Turso
keys share ``TURSO_DAILY_CAP`` (300k of its ~330k/day free share; env
``TURSO_ACCOUNT_DAILY_CAP``), and each backend's total sums only its own keys. The ledger
itself stays on D1, so a Turso chunk's ledger UPSERT is a D1 write: it is recorded in the
same statement under the D1 key ``SELF_KEY_TURSO`` (2 rows: ``SELF_COST_TURSO``), and D1's
cap counts it.

Pure: the caller passes ``query(sql, params) -> rows`` bound to ``DB`` (as core.fts_rowids).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from typing import Callable, Dict, List, NamedTuple, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import backends  # noqa: E402

DB = "xlake-community"
TABLE = "write_ledger"
SCHEMA = ("CREATE TABLE IF NOT EXISTS write_ledger (day TEXT NOT NULL, key TEXT NOT NULL, "
          "written INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, key)) WITHOUT ROWID;")
# Account-wide real rows written per UTC day across every key: 5k under the 100k free
# limit for writes outside the ledger (schema statements, the API's own writes).
ACCOUNT_DAILY_CAP = 95_000
ACCOUNT_CAP_ENV = "D1_ACCOUNT_DAILY_CAP"
SELF_COST = 1  # rows one ledger UPSERT writes; recorded with the chunk it follows
TURSO_PREFIX = backends.TURSO + ":"
TURSO_DAILY_CAP = 300_000
TURSO_CAP_ENV = "TURSO_ACCOUNT_DAILY_CAP"
# Part of the Turso day only programme keys may spend. Posting keys stop at the cap minus this, and a programme key may
# always use what is left of it, so one large load of job postings never leaves grants or scholarships unsaved.
TURSO_PROGRAMME_RESERVE = 80_000
SELF_KEY_TURSO = "ledger:turso"  # D1 key: the ledger writes made for Turso keys
SELF_COST_TURSO = 2  # rows the two-row UPSERT of a Turso chunk writes (on D1)
# Keys that count something other than rows written (``rows:senior``: new rollout jobs sent today).
# No account total includes them.
COUNT_PREFIX = "rows:"

OFF, OK, UNAVAILABLE = "off", "ok", "unavailable"

Query = Callable[[str, list], List[dict]]

READ_SQL = "SELECT key, written FROM write_ledger WHERE day = ?"
ADD_SQL = ("INSERT INTO write_ledger (day, key, written) VALUES (?, ?, ?) "
           "ON CONFLICT(day, key) DO UPDATE SET written = written + excluded.written")
ADD2_SQL = ("INSERT INTO write_ledger (day, key, written) VALUES (?, ?, ?), (?, ?, ?) "
            "ON CONFLICT(day, key) DO UPDATE SET written = written + excluded.written")


class Spent(NamedTuple):
    key: int    # real rows written today under this key
    total: int  # real rows written today under every key of the same backend
    programmes: int = 0  # the part of ``total`` written under programme keys (not ``is_posting``)


def backend_of(key: str) -> str:
    return backends.TURSO if key.startswith(TURSO_PREFIX) else backends.D1


def is_posting(key: str) -> bool:
    """Whether a Turso key writes job or internship postings (a sweep shard, or upkeep of their databases).
    The internship programmes shard is a programme category that shares the internships database."""
    return "internships-programmes" not in key and any(part.startswith(("jobs", "xlake-jobs", "xlake-internships")) for part in key.split(":"))


def key_for(key: str, backend: str) -> str:
    """A D1 ledger key as the key of the same pool on ``backend``: unchanged on D1;
    on Turso ``d1:<shard>:<pool>`` -> ``turso:<shard>:<pool>``, ``ref:x`` -> ``turso:ref:x``."""
    if backend != backends.TURSO or key.startswith(TURSO_PREFIX):
        return key
    return TURSO_PREFIX + (key[3:] if key.startswith("d1:") else key)


def utc_day(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc)
    return now.strftime("%Y-%m-%d")


def account_cap_from_env(default: int = ACCOUNT_DAILY_CAP, env: str = ACCOUNT_CAP_ENV) -> int:
    """D1_ACCOUNT_DAILY_CAP (or ``env``) when it is a non-negative integer, else ``default``."""
    try:
        v = int((os.environ.get(env) or "").strip())
    except ValueError:
        return default
    return v if v >= 0 else default


def read_day(query: Query, day: str) -> Dict[str, int]:
    """{key: written} for ``day``: one query over that day's rows (one per key)."""
    return {str(r["key"]): int(r["written"] or 0) for r in query(READ_SQL, [day])}


def turso_cap_from_env() -> int:
    return account_cap_from_env(TURSO_DAILY_CAP, TURSO_CAP_ENV)


def spent(day_rows: Dict[str, int], key: str) -> Spent:
    b = backend_of(key)
    rows = {k: v for k, v in day_rows.items() if backend_of(k) == b and not k.startswith(COUNT_PREFIX)}
    return Spent(day_rows.get(key, 0), sum(rows.values()), sum(v for k, v in rows.items() if not is_posting(k)))


def add(query: Query, day: str, key: str, n: int) -> None:
    query(ADD_SQL, [day, key, int(n)])


def record(query: Query, day: str, key: str, n: int) -> int:
    """Record a chunk's ``n`` rows and the ledger's own write; -> rows added under ``key``.
    A D1 key carries its own UPSERT (``SELF_COST``); a Turso key's UPSERT is a D1 write, so
    it goes to the D1 key ``SELF_KEY_TURSO`` in the same statement."""
    if backend_of(key) == backends.TURSO:
        query(ADD2_SQL, [day, key, int(n), day, SELF_KEY_TURSO, SELF_COST_TURSO])
        return int(n)
    add(query, day, key, int(n) + SELF_COST)
    return int(n) + SELF_COST


def account_room(s: Spent, account_cap: int, key: str = "") -> int:
    """Rows the backend's account cap still leaves for ``key``. On Turso a reserve is kept for programmes
    (``TURSO_PROGRAMME_RESERVE``, at most half the cap); on D1 every key shares one cap."""
    if backend_of(key) != backends.TURSO:
        return account_cap - s.total
    reserve = min(TURSO_PROGRAMME_RESERVE, account_cap // 2)
    if is_posting(key):
        return account_cap - reserve - (s.total - s.programmes) - max(0, s.programmes - reserve)
    return max(account_cap - s.total, reserve - s.programmes)


def room(s: Spent, daily_cap: int, account_cap: int, key: str = "") -> int:
    """Rows this key may still write today."""
    return max(0, min(daily_cap - s.key, account_room(s, account_cap, key)))


def effective(per_run: int, daily_cap: int, account_cap: int, s: Spent, key: str = "") -> int:
    return max(0, min(per_run, room(s, daily_cap, account_cap, key)))


def _missing_table(e: Exception) -> bool:
    return "no such table" in str(e).lower()


class Ledger:
    """One run's view of the ledger. Reads happen when a meter is made; nothing at init."""

    def __init__(self, query: Query, dry: bool = False, account_cap: int = ACCOUNT_DAILY_CAP,
                 now: Optional[datetime] = None, log=print, turso_cap: int = TURSO_DAILY_CAP):
        self.query = query
        self.dry = dry
        self.account_cap = account_cap  # D1
        self.turso_cap = turso_cap
        self.day = utc_day(now)
        self.log = log
        self.state = OK  # OK -> UNAVAILABLE on the first failure; never back
        self._table = False  # created (or seen) in this run

    def cap(self, key: str) -> int:
        """The account cap of the backend ``key`` is on."""
        return self.turso_cap if backend_of(key) == backends.TURSO else self.account_cap

    def _fail(self, what: str, e: Exception) -> None:
        if self.state == OK:
            self.log("::warning::write ledger %s failed (%s): per-run budgets only, ledger=unavailable"
                     % (what, str(e)[:120]))
        self.state = UNAVAILABLE

    def read(self) -> Optional[Dict[str, int]]:
        """Today's {key: written}, or None when the ledger cannot be read."""
        if self.state != OK:
            return None
        try:
            rows = read_day(self.query, self.day)
            self._table = True
            return rows
        except Exception as e:  # never fail the leg
            if not _missing_table(e):
                self._fail("read", e)
                return None
        if self.dry:
            return {}  # no table yet: nothing spent; a dry run never creates it
        try:
            self.query(SCHEMA, [])
            self._table = True
            return {}
        except Exception as e:
            self._fail("create", e)
            return None

    def add(self, key: str, n: int) -> Optional[int]:
        """Record ``n`` rows under ``key``; -> rows added under it, None when not recorded."""
        if self.dry or self.state != OK:
            return None
        try:
            return record(self.query, self.day, key, n)
        except Exception as e:
            self._fail("record", e)
            return None

    def count(self, key: str, n: int) -> None:
        """Add ``n`` to a count key (``COUNT_PREFIX``). Its own 1-row write is not recorded."""
        if self.dry or self.state != OK or not n:
            return
        try:
            add(self.query, self.day, key, n)
        except Exception as e:
            self._fail("record", e)

    def meter(self, key: str, per_run: int, runs_per_day: int = 1) -> "Meter":
        return Meter(key, per_run, per_run * max(1, runs_per_day), self)


class Meter:
    """One budget key for one run: its effective budget and its recording hook."""

    def __init__(self, key: str, per_run: int, daily_cap: int, ledger: Optional[Ledger] = None):
        self.key = key
        self.per_run = per_run
        self.daily_cap = daily_cap
        self.ledger = ledger
        self.spent = Spent(0, 0)  # spent today when the run started: what set ``budget``
        self.latest = self.spent  # spent today at the last read (after this run's last chunk)
        self.recorded = 0  # rows this run added to the ledger (own UPSERTs included)
        if ledger is None:
            self.state, self.budget = OFF, per_run
            return
        rows = ledger.read()
        if rows is None:
            self.state, self.budget = UNAVAILABLE, per_run
            return
        self.state = OK
        self.spent = self.latest = spent(rows, key)
        self.budget = effective(per_run, daily_cap, ledger.cap(key), self.spent, key)

    def written(self, n: int) -> Optional[int]:
        """Record ``n`` real rows just written; -> rows this key may still write today
        (re-read, so other legs count), or None when unknown (off, dry, unavailable)."""
        if self.state != OK or self.ledger is None or self.ledger.dry:
            return None
        added = self.ledger.add(self.key, n)
        if added is None:
            self.state = UNAVAILABLE
            return None
        self.recorded += added
        rows = self.ledger.read()
        if rows is None:
            self.state = UNAVAILABLE
            return None
        self.latest = spent(rows, self.key)
        return room(self.latest, self.daily_cap, self.ledger.cap(self.key), self.key)

    def fields(self, suffix: str = "") -> str:
        """Summary-line fields (spent as read at the start); ``suffix`` tells two pools apart."""
        return "ledger_spent_key%s=%d ledger_spent_total%s=%d budget_effective%s=%d" % (
            suffix, self.spent.key, suffix, self.spent.total, suffix, self.budget)


def unmetered(key: str, per_run: int) -> Meter:
    """A meter with no ledger (state ``off``): the per-run budget, nothing recorded."""
    return Meter(key, per_run, per_run, None)
