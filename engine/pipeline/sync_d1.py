"""Diff-based sync of one finalized shard into the Cloudflare D1 databases.

    python3 -m pipeline.sync_d1 --shard <shard_name> [--dry-run] [--max-writes 10000]
                                [--max-internship-writes 2000]

Writes only changes (D1 free plan: 100k rows written/day, indexes + FTS count),
only touches rows this shard owns (column ``src``; unowned legacy rows only in the shard's
home DBs, see ``home_dbs``), and never fails the leg. Budgets are
in rows written as D1 reports them, enforced while sending (core.write_budget), and are
daily caps per pool held in the D1 write ledger (core.write_ledger; ``--runs-per-day``,
``--account-daily-cap``).

The store is D1 or Turso per database (pipeline.store, core.backends: ``XLAKE_TURSO_DBS``);
the names "D1" and "d1" below stand for whichever store a DB is on, and a DB on Turso has
its own budget pools (``budget_pool``), ledger keys and account cap.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators, backends, d1_write_cost, fts_migrate, index_migrate, fts_rowids, job_scope, lifecycle, removal_guard, roles, serving_stats, shards, write_budget, write_ledger  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from core.store_errors import D1Error  # noqa: E402,F401  (re-exported: sync_d1.D1Error)

API = "https://api.cloudflare.com/client/v4"
MULTI_SOURCE = ("jobs", "internships")
TOUCH_AFTER = timedelta(hours=12)  # owner: freshness reaches D1 when last_checked moved >12h
# Jobs are re-seen every day, so a 12h refresh would cost ~1 write per job per day;
# the owner approved 72h for the jobs/internships DBs to stay inside 100k writes/day.
TOUCH_AFTER_JOBS = timedelta(hours=72)
# What a touch writes: last_checked and the last confirmation (unindexed, so free in the
# same UPDATE; core.d1_write_cost).
TOUCH_COLUMNS = ("last_checked", "last_confirmed")
NULL_SRC_MAX_AGE = timedelta(days=7)
# Static per-op estimate, kept for syncs without a cost model (sync_pages_d1). This sync
# costs every op from the target table's real indexes instead (core.d1_write_cost).
COST = {"insert": 9, "update": 4, "touch": 1, "delete": 9, "claim": 4}
# Projected real writes per modeled write before a run has observed any: the model matched
# what D1 reported exactly in the 2026-12-13 measurements, so no margin (the pool still
# adapts to what D1 reports, see core.write_budget).
MODEL_PRIOR = 1.0
FTS_SRC = tuple(c for c in ex.FTS_BASE_COLUMNS if c != "id")  # opportunities columns the base FTS indexes
FTS_TABLE = ex.FTS_TABLE  # id is UNINDEXED: delete its rows by rowid (core.fts_rowids)
# Columns an index may hold (API, sync and the old export indexes): read so an update can
# leave an unchanged indexed column out of its SET list (each one SET costs a write per index).
INDEXED_COLS = ("last_checked", "status", "deadline", "country", "expected_opens", "opens", "type", "first_seen", "level")
READ_COLS = ("id", "h", "src") + INDEXED_COLS + FTS_SRC  # status/deadline: also the removal guard
# FTS source columns read only where the table has them (a dry run before the first live
# run that adds ``topics`` reads without it).
OPTIONAL_READ_COLS = ("topics", "family")  # family: indexed by ix_family_country_deadline (jobs, internships)
# Planning reads come in short pages (and the Turso client paces its requests,
# pipeline.turso): a cold page of rows is a burst of table-page reads on the serving group
# the API also reads from. Id-only pages read just the primary-key index, so they stay larger.
PAGE = 500
ID_PAGE = 2000
# Never trust a sharp drop in what is served: if one run would remove more than this share
# of the owned rows D1 serves now (and more than DELETE_GUARD_MIN rows), skip the guarded
# removals: rows missing from the shard and rows newly unserved for a liveness reason.
# Rule removals (aggregator_only, duplicate, quality gate) and liveness removals of rows D1
# already hides are always applied (core.removal_guard).
DELETE_GUARD_RATIO = 0.30
DELETE_GUARD_MIN = 20
RULE_REASONS = aggregators.RULE_WITHHELD_REASONS  # counted in Stats for the official-first report

# Write budgets, in rows written as D1 reports them (every table, index and FTS row).
# COST is only the static per-op estimate; core.write_budget scales it by the ratio D1
# reports in this run and stops a pool before a chunk would cross its budget. The
# internships DB has its own budget, so internship writes never compete with job writes in
# the same leg; --max-writes covers every other DB. The default is conservative: a run
# without the flag or the D1_MAX_INTERNSHIP_WRITES env var spends at most this much on
# internships.
INTERNSHIP_DB = "internships"
DEFAULT_MAX_WRITES = 10000
DEFAULT_MAX_INTERNSHIP_WRITES = 2000


PRINT_CAP = 300


def db_title(name: str) -> str:
    return "xlake-" + name.replace("_", "-")


# Freshness columns left out of the row hash: they move with every read, so they reach the
# DB by touch (touch_due) or with an insert or update, never by a rewrite of their own.
HASH_EXCLUDED = ("last_checked", "last_confirmed")


def rec_hash(rec: Dict[str, Any]) -> str:
    """Hash of the served values (not HASH_EXCLUDED). An added column (export_d1.ADDED_COLUMNS)
    counts only when set, so a row without it keeps its old hash and is not rewritten."""
    vals = [rec.get(c) for c in ex.COLUMNS if c not in HASH_EXCLUDED and c not in ex.ADDED_COLUMNS]
    vals += [[c, rec[c]] for c in ex.ADDED_COLUMNS if c not in HASH_EXCLUDED and rec.get(c) is not None]
    return hashlib.sha1(json.dumps(vals, ensure_ascii=False, separators=(",", ":"),
                                   default=str).encode("utf-8")).hexdigest()


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


class Client:
    """Cloudflare D1 REST client. query() -> (rows, rows_written)."""

    def __init__(self, token: str, account_id: str):
        self.token, self.account = token, account_id
        self._ids: Dict[str, str] = {}
        self.rows_read = 0  # D1 bills rows scanned (free plan: 5M/day for the whole account)

    def _call(self, method: str, url: str, body: Optional[dict] = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        last = ""
        for attempt in range(3):
            req = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    payload = json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")[:500]
                last = "HTTP %d %s" % (e.code, text)
                if e.code >= 500 and attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise D1Error(last)
            except (urllib.error.URLError, TimeoutError) as e:
                last = "network error: %s" % e
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise D1Error(last)
            if not payload.get("success", True):
                raise D1Error("; ".join(str(e.get("message", e)) for e in payload.get("errors", [])) or "unknown error")
            return payload
        raise D1Error(last)

    def db_id(self, title: str) -> str:
        if title in self._ids:
            return self._ids[title]
        page = 1
        while True:
            url = "%s/accounts/%s/d1/database?name=%s&per_page=100&page=%d" % (
                API, self.account, urllib.parse.quote(title), page)
            p = self._call("GET", url)
            res = p.get("result") or []
            for d in res:
                if d.get("name") == title:
                    self._ids[title] = d["uuid"]
                    return d["uuid"]
            info = p.get("result_info") or {}
            if len(res) < 100 or page * 100 >= info.get("total_count", 0):
                raise D1Error("database %s not found" % title)
            page += 1

    def query(self, db: str, sql: str, params: Optional[list] = None) -> Tuple[List[dict], int]:
        body: Dict[str, Any] = {"sql": sql}
        if params is not None:
            body["params"] = params
        url = "%s/accounts/%s/d1/database/%s/query" % (API, self.account, self.db_id(db))
        p = self._call("POST", url, body)
        rows: List[dict] = []
        written = 0
        for r in p.get("result") or []:
            rows.extend(r.get("results") or [])
            meta = r.get("meta") or {}
            written += int(meta.get("rows_written") or 0)
            self.rows_read += int(meta.get("rows_read") or 0)
        return rows, written


class Stats:
    def __init__(self):
        self.c = dict(inserted=0, updated=0, touched=0, deleted=0, claimed=0, foreign=0, skipped_budget=0,
                      skipped_budget_internships=0)
        self.budget = {"main": 0, INTERNSHIP_DB: 0}  # pool -> limit in real writes, set by sync()
        self.spent = {"main": 0, INTERNSHIP_DB: 0}  # pool -> static estimate of the ops written
        self.pools: Dict[str, write_budget.Pool] = {}  # pool -> real writes charged (set by sync())
        self.meters: Dict[str, write_ledger.Meter] = {}  # pool -> its daily ledger key (set by sync())
        self.ledger = write_ledger.OFF  # ledger state for the line: off | ok | unavailable
        self.dry = False
        self.plan: List[dict] = []
        self.gate: Dict[str, Any] = {}  # {db: Counter} served / withheld by reason (export_d1.route)
        self.est = 0
        self.rows_read = 0  # D1 rows scanned by this sync's reads (billed; see Client.rows_read)
        self.rollout_new = 0  # rollout jobs (core.job_scope) inserted by this run
        self.rollout_held = 0  # rollout inserts left for a later day's batch
        self.rows_read_fts_map = 0  # rows scanned reading the FTS id -> rowid map (core.fts_rowids)
        self.rows_read_writes = 0  # rows D1 charged as read while running the write statements
        self.serving_stats: List[str] = []  # per DB: "<db>:<state>[/<total>]" (refresh_stats)
        self.rows_read_stats = 0  # rows scanned counting the served totals (core.serving_stats)
        self.index_build: List[str] = []  # per index not current: "<db>.<index>:<state>[/<rows>]" (migrate_indexes)
        self.fts_rebuild: List[str] = []  # per DB not current: "<db>:<state>[/<rows>]" (migrate_fts)

    def written(self, pool: str) -> int:
        """Real writes charged to a pool: reported by D1, or projected in a dry run."""
        p = self.pools.get(pool)
        return p.written if p else 0

    @property
    def reported(self) -> int:
        return 0 if self.dry else sum(p.written for p in self.pools.values())

    def ratio(self, pool: str) -> str:
        """Reported / estimated writes seen this run (live), else the prior the plan used."""
        p = self.pools.get(pool)
        obs = p.observed() if p else None
        return "%.2f" % (obs if obs is not None else (p.prior if p else write_budget.PRIOR_RATIO))

    def left_over(self, shard: str) -> Optional[str]:
        """A workflow warning when a live run left planned rows unwritten for want of budget, else None.

        The leg stays green (the rows wait for a later run), so without it a save that wrote nothing looks done."""
        n = self.c["skipped_budget"] + self.c["skipped_budget_internships"]
        if self.dry or not n:
            return None
        return ("::warning::d1 sync %s: %d planned rows not written, the write budget is spent (inserted %d, updated %d "
                "this run); they wait for the next run with budget" % (shard, n, self.c["inserted"], self.c["updated"]))

    def line(self, shard: str) -> str:
        out = ("d1 sync %s: %s est_writes=%d est_writes_internships=%d budget=%d budget_internships=%d "
               "reported_writes=%d reported_writes_internships=%d write_ratio=%s write_ratio_internships=%s "
               "rows_read=%d rows_read_fts_map=%d rows_read_writes=%d" % (
                   shard, " ".join("%s=%d" % kv for kv in self.c.items()), self.est, self.spent[INTERNSHIP_DB],
                   self.budget["main"], self.budget[INTERNSHIP_DB], self.reported,
                   0 if self.dry else self.written(INTERNSHIP_DB), self.ratio("main"), self.ratio(INTERNSHIP_DB),
                   self.rows_read, self.rows_read_fts_map, self.rows_read_writes))
        if self.dry:
            out += " projected_writes=%d projected_writes_internships=%d" % (
                self.written("main"), self.written(INTERNSHIP_DB))
        for pool in sorted(p for p in self.pools if p not in ("main", INTERNSHIP_DB)):
            sfx = pool_suffix(pool)
            out += " budget%s=%d %s%s=%d write_ratio%s=%s" % (
                sfx, self.budget.get(pool, 0), "projected_writes" if self.dry else "reported_writes", sfx,
                self.written(pool), sfx, self.ratio(pool))
        out += " serving_stats=%s rows_read_stats=%d" % (serving_stats.describe(self.serving_stats),
                                                         self.rows_read_stats)
        out += " fts_rebuild=%s" % (",".join(self.fts_rebuild) or "none")
        out += " index_build=%s" % (",".join(self.index_build) or "none")
        if job_scope.current().levels:
            out += " rollout_new=%d rollout_held=%d" % (self.rollout_new, self.rollout_held)
        out += " ledger=%s" % self.ledger
        for pool in sorted(self.meters, key=lambda p: (p not in ("main", INTERNSHIP_DB), p)):
            out += " " + self.meters[pool].fields(pool_suffix(pool))
        return out


def ledger_key(shard: str, pool: str) -> str:
    """The write-ledger key of one budget pool of one shard's sync: ``d1:<shard>:main``;
    a pool on Turso (``main@turso``) is ``turso:<shard>:main`` (core.write_ledger.key_for)."""
    base, _, backend = pool.partition("@")
    return write_ledger.key_for("d1:%s:%s" % (shard, base), backend or backends.D1)


def open_ledger(client, dry_run: bool, account_cap: int = write_ledger.ACCOUNT_DAILY_CAP,
                log=print) -> Optional[write_ledger.Ledger]:
    """The day's write ledger in write_ledger.DB through ``client`` (None without a client)."""
    if client is None:
        return None
    return write_ledger.Ledger(lambda sql, params: client.query(write_ledger.DB, sql, params)[0],
                               dry=dry_run, account_cap=account_cap, log=log,
                               turso_cap=write_ledger.turso_cap_from_env())


def add_ledger_args(ap: argparse.ArgumentParser) -> None:
    """CLI flags every D1 sync shares for its daily caps (core.write_ledger)."""
    ap.add_argument("--runs-per-day", type=int, default=1,
                    help="scheduled runs per UTC day: each budget's daily cap is budget x this (default 1)")
    ap.add_argument("--account-daily-cap", type=int, default=None,
                    help="real rows written per UTC day across every sync (default: env %s, else %d)"
                    % (write_ledger.ACCOUNT_CAP_ENV, write_ledger.ACCOUNT_DAILY_CAP))


def ledger_from_args(a: argparse.Namespace, client, log=print) -> Optional[write_ledger.Ledger]:
    cap = a.account_daily_cap if a.account_daily_cap is not None else write_ledger.account_cap_from_env()
    return open_ledger(client, a.dry_run, cap, log)


def budget_pool(db: str, backend: str = backends.D1) -> str:
    """The write budget a DB's ops are charged to: the internships DB has its own;
    every other DB (jobs, categories) shares the main one. Pools are per backend: a DB on
    Turso spends ``<pool>@turso`` (its own budget, ledger key and account cap)."""
    base = INTERNSHIP_DB if db == INTERNSHIP_DB else "main"
    return base if backend == backends.D1 else "%s@%s" % (base, backend)


def pool_base(pool: str) -> str:
    return pool.partition("@")[0]


def pool_suffix(pool: str) -> str:
    """Summary-line suffix of a pool: main '', internships '_internships', main@turso
    '_turso', internships@turso '_internships_turso'."""
    base, _, backend = pool.partition("@")
    return ("" if base == "main" else "_" + base) + ("_" + backend if backend else "")


def _norm(v: Any) -> str:
    return " ".join(str(v or "").split()).casefold()


def pair_key(rec: dict) -> Tuple[str, str]:
    """(org, title), casefolded with whitespace collapsed: one posting repeated per
    location or store shares a key."""
    return _norm(rec.get("org")), _norm(rec.get("title"))


def interleave(*lists: List) -> List:
    """Round robin: a[0], b[0], c[0], a[1], ... skipping a list once it runs out. Budgets
    send a prefix of the plan, so inserts (new rows), scope removals and updates (fresher
    facts on served rows) share every day's budget instead of one waiting on another's
    backlog."""
    out: List = []
    for i in range(max((len(x) for x in lists), default=0)):
        out += [x[i] for x in lists if i < len(x)]
    return out


# Product-scope serving rules (publish_supabase: senior jobs, non-tech jobs and
# internships). Removing a row they withhold is not urgent for correctness (the row is
# still a real, live posting), so these deletes share the budget with inserts and updates
# instead of going first: a large rule change drains a little every run and never starves
# new rows. Every other delete (missing, closed, other rules) still goes first.
SCOPE_REASONS = ("non_tech", "senior_job")


EARLY_LEVELS = ("intern", "entry", "early_career")


def _levels(rec: dict) -> List[str]:
    v = rec.get("level")
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def _level_rank(rec: dict) -> int:
    """0 intern/early-career, 1 mid or no level stated, 2 senior and above."""
    levels = _levels(rec)
    if any(lv in EARLY_LEVELS for lv in levels):
        return 0
    return 2 if any(lv in roles.SENIOR_LEVELS for lv in levels) else 1


def defer_rollout(plan: List[Tuple[str, dict, dict]], rollout_ids: set,
                  room: int) -> Tuple[List[Tuple[str, dict, dict]], int]:
    """Put every op of a rollout job (core.job_scope) after all other row ops, so it never takes
    write budget from early-career rows, and keep at most ``room`` of their inserts. Held
    inserts are simply not sent: the row stays in the shard and a later day's batch takes it.
    Removals are never moved or held. -> (plan, held inserts)."""
    first, last, held, new = [], [], 0, 0
    for op in plan:
        kind, item, _ = op
        if kind == "delete" or item["id"] not in rollout_ids:
            first.append(op)
        elif kind == "insert" and new >= room:
            held += 1
        else:
            new += kind == "insert"
            last.append(op)
    order = {"touch": 0, "claim": 0, "update": 1, "insert": 2}
    return first + sorted(last, key=lambda op: order[op[0]]), held


def insert_tier(rec: dict) -> Tuple[int, int, int]:
    """Insert priority tier (lower first): a tech family (core.roles.TECH_FAMILIES), then the
    level (intern/early-career, mid or unstated, senior and above), then India. Jobs and internships
    only: every other row shares one tier, so category DBs keep their order."""
    if rec.get("type") not in ("job", "internship"):
        return (1, 1, 1)
    return (0 if rec.get("family") in roles.TECH_FAMILIES else 1,
            _level_rank(rec),
            0 if rec.get("country") == "IN" else 1)


def order_inserts(recs: List[dict], served_pairs: set) -> List[dict]:
    """Insert order within a budget: by ``insert_tier`` (tech, then early-career, then India
    first); inside each tier fresh and diverse first. The newest row of each (org, title)
    pair not already served comes first; repeats (of a pair D1 serves or one placed earlier
    in this list, an earlier tier included) follow. Each group is newest last_checked first
    (ties by id). Repeats are only written later, never dropped."""
    newest = sorted(sorted(recs, key=lambda r: r["id"]),
                    key=lambda r: r.get("last_checked") or "", reverse=True)
    tiers: Dict[Tuple[int, int, int], List[dict]] = {}
    for r in newest:
        tiers.setdefault(insert_tier(r), []).append(r)
    seen = set(served_pairs)
    out: List[dict] = []
    for tier in sorted(tiers):
        fresh: List[dict] = []
        repeats: List[dict] = []
        for r in tiers[tier]:
            k = pair_key(r)
            (repeats if k in seen else fresh).append(r)
            seen.add(k)
        out += (by_organiser_in_turn(fresh) if tier == PROGRAMME_TIER else fresh) + repeats
    return out


PROGRAMME_TIER = (1, 1, 1)  # every row that is not a job or internship (insert_tier)


def by_organiser_in_turn(recs: List[dict]) -> List[dict]:
    """The same rows, one organiser at a time in turn (organisers in the order of their first row here; each
    organiser's rows keep their order): when a daily budget cuts a large batch, every organiser gets a share
    instead of the batch's first organiser taking the whole day (seventeen university portals read in one run)."""
    queues: Dict[str, List[dict]] = {}
    for r in recs:
        queues.setdefault(str(r.get("org") or "").casefold(), []).append(r)
    out: List[dict] = []
    lists = [q[::-1] for q in queues.values()]
    while lists:
        lists = [q for q in lists if q]
        out += [q.pop() for q in lists]
    return out


def never_confirmed_in_window(rec: dict, now: datetime) -> bool:
    """A job or internship not confirmed within its window (``lifecycle.POSTING_CONFIRM_DAYS``)."""
    if rec.get("type") not in ("job", "internship"):
        return False
    checked = _parse(rec.get("last_checked"))
    return checked is None or now - checked > timedelta(days=lifecycle.POSTING_CONFIRM_DAYS)


def hold_unconfirmed(plan: List[Tuple[str, dict, dict]], served: set,
                     now: datetime) -> Tuple[List[Tuple[str, dict, dict]], int]:
    """``(plan, held)``: a posting is not served for the first time on an old confirmation. Only
    inserts are dropped, and not of an id in ``served`` (rows any DB of this sync already
    holds, so a served row that changes its DB stays served)."""
    kept = [op for op in plan if not (op[0] == "insert" and op[1]["id"] not in served
                                      and never_confirmed_in_window(op[1], now))]
    return kept, len(plan) - len(kept)


def touch_due(db: str, new_checked: Optional[str], old_checked: Optional[str]) -> bool:
    """Has last_checked moved enough to be written to D1 (TOUCH_AFTER, jobs DBs TOUCH_AFTER_JOBS)?"""
    new, old = _parse(new_checked), _parse(old_checked)
    return bool(new) and (not old or new - old >= (TOUCH_AFTER_JOBS if db in MULTI_SOURCE else TOUCH_AFTER))


def set_columns(db: str, shard: str, item: dict, old: Optional[dict],
                cost: d1_write_cost.TableCost) -> List[str]:
    """The columns an update or claim writes. D1 charges a write per index holding a SET
    column, changed or not, so an indexed column is SET only when its value changed (or its
    old value was not read), and last_checked only when touch_due; unindexed columns cost
    nothing extra and are always SET. ``src`` only when the owner changes; ``h`` always."""
    old = old or {}
    indexed = cost.indexed_columns
    out = []
    for c in ex.COLUMNS:
        if c == "id":
            continue
        if c == "last_checked":
            if "last_checked" not in old or touch_due(db, item.get(c), old.get(c)):
                out.append(c)
        elif c not in indexed or c not in old or old[c] != item.get(c):
            out.append(c)
    if "src" not in old or old.get("src") != shard:
        out.append("src")
    return out + ["h"]


def op_cost(kind: str, ctx: dict, cost: d1_write_cost.TableCost, fts_rows: int = 0,
            row: Optional[dict] = None) -> int:
    """Modeled real rows written for one planned op (core.d1_write_cost). ``fts_rows``: the
    FTS rowids its id holds (deleted one statement each by a removal or an FTS refresh).
    ``row``: the record written, so a partial index is counted only when it holds it."""
    fts = d1_write_cost.FTS_STATEMENT
    if kind == "insert":
        return cost.insert(row) + fts
    if kind == "delete":
        return cost.delete() + fts * fts_rows
    if kind == "touch":
        return cost.update(TOUCH_COLUMNS, row)
    n = cost.update(ctx["cols"], row) if "cols" in ctx else cost.insert(row) - 1
    return n + (fts * (fts_rows + 1) if needs_fts_delete(kind, ctx) else 0)


def table_cost(client, title: str) -> d1_write_cost.TableCost:
    """The opportunities table's cost model as this sync leaves it: its indexes in D1 (one
    small sqlite_master read), without UNUSED_INDEXES (dropped by a live run) and with
    ix_src_id (created by one); the export schema when there is no client."""
    if client is not None:
        rows = client.query(title, d1_write_cost.MASTER_SQL, ["opportunities"])[0]
    else:
        import sqlite3
        con = sqlite3.connect(":memory:")
        con.executescript(ex.SCHEMA)
        rows = [{"name": n, "sql": q} for n, q in con.execute(d1_write_cost.MASTER_SQL, ["opportunities"])]
        con.close()
    return d1_write_cost.from_master(rows, ex.COLUMNS + SYNC_COLUMNS, skip=ex.UNUSED_INDEXES,
                                     extra=[SRC_INDEX], holds=ex.PARTIAL_ROWS)


def _pack(stmts: List[str]) -> List[str]:
    out, cur, size = [], [], 0
    for s in stmts:
        n = len(s.encode("utf-8")) + 1
        if cur and size + n > ex.MAX_STMT_BYTES:
            out.append("\n".join(cur))
            cur, size = [], 0
        cur.append(s)
        size += n
    if cur:
        out.append("\n".join(cur))
    return out


# Owned rows are read through ix_src_id (src, id): one indexed range per owner value, so
# a sync reads the rows its shard owns, not the whole table (D1 bills rows scanned).
SRC_INDEX = "CREATE INDEX IF NOT EXISTS ix_src_id ON opportunities(src, id);"  # after the src column exists


def _read_page(client, db: str, where: str, params: list, cols: str, dry: bool) -> List[dict]:
    sql = "SELECT %s FROM opportunities WHERE %s AND id > ? ORDER BY id LIMIT %d" % (cols, where, PAGE)
    try:
        rows, _ = client.query(db, sql, params)
    except D1Error as e:
        if not (dry and "no such column" in str(e)):
            raise
        legacy = "SELECT id, last_checked, title, org, location, skills FROM opportunities " \
                 "WHERE id > ? ORDER BY id LIMIT %d" % PAGE
        rows, _ = client.query(db, legacy, params[-1:]) if where != "src IS NULL" else ([], 0)
    return rows


def home_dbs(shard: str) -> Tuple[str, ...]:
    """The DBs a shard is the home writer of. A job shard's homes are the jobs and
    internships DBs; a category shard's home is the DB with its own name (none when no DB
    has it). Only in a home DB does a shard also read, claim and delete the legacy
    unowned rows (src IS NULL); in any other DB it is a guest and touches only its own
    rows (src = shard)."""
    if shards.is_job_shard(shard):
        return JOB_SHARD_WRITE_ORDER
    return (shard,) if shard in ex.DB_NAMES else ()


def is_home(db: str, shard: str) -> bool:
    return db in home_dbs(shard)


def _read_existing(client, db: str, shard: str, dry: bool, home: bool = True,
                   read_cols: Tuple[str, ...] = READ_COLS) -> Dict[str, dict]:
    """Rows this shard owns: src = shard, plus (in a home DB only) unowned rows (src IS NULL)."""
    out: Dict[str, dict] = {}
    cols = ", ".join(read_cols)
    wheres = [("src = ?", [shard])] + ([("src IS NULL", [])] if home else [])
    for where, fixed in wheres:
        last = ""
        while True:
            rows = _read_page(client, db, where, fixed + [last], cols, dry)
            for r in rows:
                out[r["id"]] = r
            if len(rows) < PAGE:
                break
            last = rows[-1]["id"]
    return out


FOREIGN_LOOKUP_MAX = 5000  # above this many insert candidates, one id scan is cheaper in requests
ID_CHUNK = 100  # D1 bound-parameter limit per query


def _read_foreign(client, db: str, candidates: List[str], existing: Dict[str, dict]) -> set:
    """Ids among ``candidates`` (shard rows not owned here) that another source already
    holds in this DB. Looked up by primary key, so only those rows are read; a very
    large candidate set (a first sync) falls back to one scan of all ids."""
    if len(candidates) > FOREIGN_LOOKUP_MAX:
        return _read_all_ids(client, db) - set(existing)
    out: set = set()
    for i in range(0, len(candidates), ID_CHUNK):
        chunk = candidates[i:i + ID_CHUNK]
        rows, _ = client.query(db, "SELECT id FROM opportunities WHERE id IN (%s)"
                               % ",".join("?" * len(chunk)), chunk)
        out.update(r["id"] for r in rows)
    return out - set(existing)


def _read_all_ids(client, db: str) -> set:
    out: set = set()
    last = ""
    while True:
        rows, _ = client.query(
            db, "SELECT id FROM opportunities WHERE id > ? ORDER BY id LIMIT %d" % ID_PAGE, [last])
        out.update(r["id"] for r in rows)
        if len(rows) < ID_PAGE:
            return out
        last = rows[-1]["id"]


def explain_excluded(rows: List[dict], routed_ids: set) -> Dict[str, Tuple[str, str]]:
    """{d1 id: (title, reason)} for shard rows present but excluded by the serving filter."""
    out: Dict[str, Tuple[str, str]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        why = ex.ps.unserved_reason(r)
        if not why:
            continue
        try:
            id_ = ex.to_standard(r).get("id")
        except Exception:
            continue
        if id_ and id_ not in routed_ids:
            out[id_] = (str(r.get("title") or r.get("programme_name") or ""), str(why))
    return out


def _plan(db: str, shard: str, recs: List[dict], existing: Dict[str, dict],
          now: datetime, foreign: Optional[set] = None, st: Optional["Stats"] = None,
          explained: Optional[Dict[str, Tuple[str, str]]] = None,
          force: bool = False, home: Optional[bool] = None,
          fts_src: Tuple[str, ...] = FTS_SRC) -> List[Tuple[str, dict, dict]]:
    """-> ordered [(kind, rec_or_row, ctx)] : deletes (except scope removals), claims,
    touches, then inserts, scope removals (``SCOPE_REASONS``) and updates in round robin
    (``interleave``), so a budget stop never starves new rows behind an update or removal
    backlog. ``home`` (default: ``is_home(db, shard)``): only a home writer
    deletes or claims unowned (src IS NULL) rows or counts them as owned. ``fts_src``: the
    opportunities columns the DB's live FTS index holds (a change to one refreshes the FTS row)."""
    if home is None:
        home = is_home(db, shard)
    cur = {r["id"]: r for r in recs}
    explained = explained or {}
    dels, upds, claims, touches, ins = [], [], [], [], []
    for id_, row in existing.items():
        if id_ in cur:
            continue
        if row.get("src") == shard:
            dels.append(("delete", row, {}))
        elif row.get("src") is None and home:
            if db not in MULTI_SOURCE:
                dels.append(("delete", row, {}))
            else:
                lc = _parse(row.get("last_checked"))
                if lc is not None and now - lc > NULL_SRC_MAX_AGE:
                    dels.append(("delete", row, {}))
    for id_, rec in cur.items():
        h = rec_hash(rec)
        row = existing.get(id_)
        if row is None:
            if foreign and id_ in foreign:
                if st:
                    st.c["foreign"] += 1
                continue
            ins.append((rec, {"h": h}))
            continue
        if row.get("src") is None and not home:
            continue  # a guest never claims an unowned row
        if row.get("src") is None and row.get("h") is None:
            claims.append(("claim", rec, {"h": h}))
        elif row.get("h") != h:
            fts = any(rec.get(c) != row.get(c) for c in fts_src)
            upds.append(("update", rec, {"h": h, "fts": fts}))
        else:
            if touch_due(db, rec.get("last_checked"), row.get("last_checked")):
                touches.append(("touch", rec, {}))
    served_pairs = {pair_key(row) for id_, row in existing.items() if id_ in cur}
    ctx_of = {rec["id"]: ctx for rec, ctx in ins}
    ins = [("insert", rec, ctx_of[rec["id"]]) for rec in order_inserts([rec for rec, _ in ins], served_pairs)]
    owned_rows = [r for r in existing.values()
                  if r.get("src") == shard or (r.get("src") is None and home and db not in MULTI_SOURCE)]
    owned = len(owned_rows)
    today = now.date()
    sp = removal_guard.split([d[1]["id"] for d in dels], {i: why for i, (_, why) in explained.items()},
                             existing, removal_guard.already_hidden_d1, today)
    base = removal_guard.guard_base(owned_rows, removal_guard.already_hidden_d1, today, sp)
    risky = set(sp.guarded_ids)
    applied = [d for d in dels if d[1]["id"] not in risky]
    guarded_dels = [d for d in dels if d[1]["id"] in risky]
    guarded = 0
    sample = guarded_sample(sp, explained, existing)
    if len(guarded_dels) > DELETE_GUARD_MIN and len(guarded_dels) > DELETE_GUARD_RATIO * base:
        guarded = len(guarded_dels)
        print("::warning::d1 sync %s/%s: would remove %d guarded rows (newly unserved or missing from the "
              "shard) vs %d served (>%d%%) - treating as a bad read, skipping those removals; removals %s"
              % (shard, db, guarded, base, int(DELETE_GUARD_RATIO * 100), sp.format(guarded)))
        for kind, items in sample.items():
            print("d1 guarded e.g. %s/%s %s: %s" % (shard, db, kind, "; ".join(items)))
        if force:  # a person reviewed the guarded rows (examples above) and asked for them
            print("::warning::d1 sync %s/%s: guard overridden (--force): applying %d guarded removals"
                  % (shard, db, guarded))
            if st:
                st.c["forced_deletes"] = st.c.get("forced_deletes", 0) + guarded
            guarded = 0
        else:
            if st:
                st.c["guarded_deletes"] = st.c.get("guarded_deletes", 0) + guarded
            guarded_dels = []
    dels = applied + guarded_dels
    in_scope = {d[1]["id"] for d in dels
                if removal_guard.reason_key(explained.get(d[1]["id"], ("", ""))[1]) in SCOPE_REASONS}
    scope = [d for d in dels if d[1]["id"] in in_scope]
    first = [d for d in dels if d[1]["id"] not in in_scope]
    if st is not None:
        st.plan.append(dict(db=db, existing=len(existing), current=len(cur), owned=owned,
                            insert=len(ins), update=len(upds), claim=len(claims),
                            touch=len(touches), delete=len(dels), guarded=guarded,
                            delete_split=sp.format(guarded), guarded_sample=sample))
    return first + claims + touches + interleave(ins, scope, upds)


GUARDED_SAMPLE = 8


def guarded_sample(sp, explained: Dict[str, Tuple[str, str]], existing: Dict[str, dict],
                   n: int = GUARDED_SAMPLE) -> Dict[str, List[str]]:
    """A few guarded removals per class, so a person can judge the guard before forcing it:
    missing -> 'id (title, last_checked)'; newly_unserved -> 'id (reason, title)'."""
    def title(i):
        return str((existing.get(i) or {}).get("title") or "")[:60]
    out: Dict[str, List[str]] = {}
    if sp.missing:
        out["missing"] = ["%s (%s, last_checked=%s)" % (i, title(i), (existing.get(i) or {}).get("last_checked"))
                          for i in sp.missing[:n]]
    if sp.newly_unserved:
        out["newly_unserved"] = ["%s (%s, %s)" % (i, (explained.get(i) or ("", ""))[1], title(i))
                                 for i in sp.newly_unserved[:n]]
    return out


def needs_fts_delete(kind: str, ctx: dict) -> bool:
    """A removal, or an update that changes FTS text: its old FTS rows must go."""
    return kind == "delete" or (kind == "update" and bool(ctx.get("fts")))


def fts_map_needed(plan: List[Tuple[str, dict, dict]], dry_run: bool, budget: int) -> bool:
    """Read the DB's FTS id -> rowids map (one pass over its whole FTS content table,
    core.fts_rowids) only when this run can send an op that deletes FTS rows: a live run
    whose pool has budget left. A dry run, or a pool with nothing left today, sends nothing,
    so it does not read the map and costs each FTS delete as ``FTS_ROWS_UNREAD`` rows."""
    return not dry_run and budget > 0 and any(needs_fts_delete(kind, ctx) for kind, _, ctx in plan)


# FTS rows assumed per id when the map was not read: one FTS row per opportunities row is
# the invariant (duplicates are leftovers of past bugs, so a dry run's projection can be a
# few writes low on a DB that still has some).
FTS_ROWS_UNREAD = 1


def fts_rows(id_: str, fts_map: Optional[Dict[str, List[int]]]) -> int:
    """FTS rows an op on ``id_`` deletes: from the map, or ``FTS_ROWS_UNREAD`` without one."""
    return FTS_ROWS_UNREAD if fts_map is None else len(set(fts_map.get(id_, [])))


def _sql_for(kind: str, shard: str, item: dict, ctx: dict,
             fts_map: Dict[str, List[int]], home: bool = True,
             fts_cols: Tuple[str, ...] = ex.FTS_BASE_COLUMNS) -> List[str]:
    """``fts_map`` is the DB's FTS id -> rowids (core.fts_rowids.read_map); FTS rows are
    deleted by rowid only, never filtered by the UNINDEXED id (a full scan). A guest
    (``home`` False) changes only rows with src = shard. ``fts_cols``: the live FTS
    table's columns (export_d1.fts_columns once migrated)."""
    lit = ex.lit
    i = lit(item["id"])
    guest = "" if home else " AND src = %s" % lit(shard)
    if kind == "delete":
        owner = "(src = %s OR src IS NULL)" % lit(shard) if home else "src = %s" % lit(shard)
        return (["DELETE FROM opportunities WHERE id = %s AND %s;" % (i, owner)]
                + fts_rowids.delete_sql(FTS_TABLE, i, fts_map.get(item["id"], [])))
    if kind == "touch":
        sets = ", ".join("%s = %s" % (c, lit(item.get(c))) for c in TOUCH_COLUMNS)
        return ["UPDATE opportunities SET %s WHERE id = %s%s;" % (sets, i, guest)]
    if kind in ("update", "claim"):
        # ctx["cols"] (set_columns): only what costs nothing or changed; default every column.
        cols = ctx.get("cols") or [c for c in ex.COLUMNS if c != "id"] + ["src", "h"]
        vals = dict(item, src=shard, h=ctx["h"])
        sets = ", ".join("%s = %s" % (c, lit(vals.get(c))) for c in cols)
        out = ["UPDATE opportunities SET %s WHERE id = %s%s;" % (sets, i, guest)]
        if needs_fts_delete(kind, ctx):
            out += fts_rowids.delete_sql(FTS_TABLE, i, fts_map.get(item["id"], []))
            out.append(_fts_insert(item, fts_cols))
        return out
    cols = ", ".join(ex.COLUMNS) + ", src, h"
    vals = ", ".join(lit(item[c]) for c in ex.COLUMNS) + ", %s, %s" % (lit(shard), lit(ctx["h"]))
    return ["INSERT INTO opportunities (%s) VALUES (%s);" % (cols, vals), _fts_insert(item, fts_cols)]


def _fts_insert(rec: dict, fts_cols: Tuple[str, ...] = ex.FTS_BASE_COLUMNS) -> str:
    return "INSERT INTO %s (%s) VALUES (%s);" % (
        FTS_TABLE,
        ", ".join(fts_cols),
        ", ".join(ex.lit(rec["id"] if c == "id" else ex._fts_text(rec, c)) for c in fts_cols))


JOB_SHARD_WRITE_ORDER = ("internships", "jobs")
SYNC_COLUMNS = ("src", "h")  # sync bookkeeping (owner, row hash)


TABLE_SQL = "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?"


def ensure_table(client, title: str, dry_run: bool, log=print, schema: str = ex.SCHEMA) -> bool:
    """Does ``opportunities`` exist in ``title`` (after this call)? A new, empty database
    (a first sync into Turso) has no table: a live run creates it from the export schema
    (``schema``: export_d1.schema_for the DB; add_columns and SRC_INDEX follow), a dry run creates nothing and
    plans every shard row as an insert. One small read either way."""
    if client.query(title, TABLE_SQL, ["opportunities"])[0]:
        return True
    if dry_run:
        log("d1 sync: %s has no opportunities table yet: every row is planned as an insert" % title)
        return False
    client.query(title, schema)
    log("d1 sync: created the opportunities schema in %s (empty database)" % title)
    return True


def add_columns(client, title: str) -> None:
    """Add the columns an older table lacks (sync bookkeeping, then export_d1.ADDED_COLUMNS),
    one ALTER each; a column that is already there is fine. Live runs only: a dry run never writes."""
    for col in SYNC_COLUMNS + ex.ADDED_COLUMNS:
        try:
            client.query(title, "ALTER TABLE opportunities ADD COLUMN %s %s;" % (
                col, ex.ADDED_COLUMN_TYPES.get(col, "TEXT")))
        except D1Error as e:
            if "duplicate column" not in str(e).lower():
                raise


LIVE_SCHEMA_SQL = "SELECT name, sql FROM sqlite_master WHERE name IN (?, ?)"


def live_schema(client, title: str) -> Dict[str, str]:
    """{name: CREATE sql} of ``opportunities`` and its FTS table as the DB has them now
    (one small read). The FTS table's declared columns are its schema marker (core.fts_migrate)."""
    rows = client.query(title, LIVE_SCHEMA_SQL, ["opportunities", FTS_TABLE])[0]
    return {r["name"]: r.get("sql") or "" for r in rows}


def has_column(table_sql: str, col: str) -> bool:
    """Does a CREATE TABLE statement (as sqlite_master keeps it, ALTER-added columns
    included) declare ``col``?"""
    return bool(re.search(r"[(,]\s*[\"`\[]?%s[\"`\]]?\s" % re.escape(col), table_sql or ""))


# Per-run budget of the one-time FTS rebuild of one DB, in rows written (scaled for Turso
# like every budget). Programme DBs hold a few hundred rows; a DB above this is reported
# skipped_budget every run instead of half-rebuilt.
FTS_REBUILD_MAX = 5000
# FTS source column -> SQL expression over the opportunities row, giving the same text as
# export_d1._fts_text (skills are stored as a JSON list and indexed as space-joined words).
FTS_REBUILD_EXPRS = {
    "skills": "CASE WHEN json_valid(skills) THEN (SELECT group_concat(value, ' ') "
              "FROM json_each(opportunities.skills)) ELSE skills END",
}


def fts_rebuild_key(db: str) -> str:
    return "fts:" + db


def migrate_fts(client, st: Stats, db: str, title: str, live_cols: Tuple[str, ...], *, home: bool,
                frozen: bool, backlog: int, dry_run: bool, ledger: Optional[write_ledger.Ledger],
                runs_per_day: int = 1, log=print) -> str:
    """Rebuild ``db``'s FTS index once when its live columns (``live_cols``, the schema
    marker) differ from ``export_d1.fts_columns(db)``: drop, create and fill it from the
    DB's own opportunities rows in ONE chunk (core.fts_migrate), so a failure rolls back and
    the old index keeps serving. Runs after this run's row ops (rows then already carry
    their new text), only from the DB's home shard, and only when the whole rebuild fits its
    own budget: ledger key ``fts:<db>`` (``turso:fts:<db>``) under the account cap. Never
    fails the leg. -> the state (core.fts_migrate); a non-current one goes on the sync line."""
    want = ex.fts_columns(db)
    state = fts_migrate.decide(live_cols, want, home=home, frozen=frozen, backlog=backlog, dry=dry_run)
    if state in (fts_migrate.CURRENT, fts_migrate.NO_INDEX):
        return state
    rows = None
    try:
        if state in (fts_migrate.PLANNED, fts_migrate.REBUILD):
            before = getattr(client, "rows_read", 0)
            rows = int(client.query(title, "SELECT count(*) AS n FROM opportunities", [])[0][0]["n"])
            st.rows_read += getattr(client, "rows_read", 0) - before
        if state == fts_migrate.REBUILD:
            backend = backends.of(client, title)
            per_run = backends.scale_budget(FTS_REBUILD_MAX, backend)
            key = write_ledger.key_for(fts_rebuild_key(db), backend)
            m = (ledger.meter(key, per_run, runs_per_day) if ledger else write_ledger.unmetered(key, per_run))
            pool = write_budget.Pool(m.budget, prior=MODEL_PRIOR, meter=m)
            stmts = fts_migrate.rebuild_statements(FTS_TABLE, "opportunities",
                                                   ex.fts_create_sql(want, if_not_exists=False), want,
                                                   FTS_REBUILD_EXPRS)
            done = write_budget.run([(fts_migrate.rebuild_cost(rows), list(stmts))], pool,
                                    lambda chunk: client.query(title, chunk)[1], ex.MAX_STMT_BYTES)
            state = fts_migrate.REBUILT if done else fts_migrate.SKIPPED_BUDGET
            if done:
                log("d1 sync: rebuilt %s in %s with columns %s from %d rows (%d rows written)"
                    % (FTS_TABLE, title, ",".join(want), rows, pool.written))
    except Exception as e:  # one atomic chunk: the old index still serves; retried next run
        log("::warning::fts rebuild %s failed (old index kept): %s" % (db, str(e)[:160]))
        state = fts_migrate.FAILED
    st.fts_rebuild.append("%s:%s%s" % (db, state, "" if rows is None else "/%d" % rows))
    return state


def migrate_indexes(client, st: Stats, db: str, title: str, *, home: bool, frozen: bool, dry_run: bool,
                    ledger: Optional[write_ledger.Ledger], runs_per_day: int = 1, log=print) -> List[str]:
    """Build the read indexes ``export_d1.extra_indexes(db)`` a live DB lacks (one statement
    each, core.index_migrate). Runs after this run's row ops (which were costed on the
    indexes the DB had), only from the DB's home shard, and only when the whole build fits its
    own ledger key (``ix:<db>:<name>``) under the day's account cap: a build writes one row per
    row the index holds, so it is charged like any write and never taken from a leg's row budget. A
    refusal or failure only logs; the next run asks again. Never fails the leg. -> states."""
    states = []
    for name, create_sql in ex.extra_indexes(db):
        rows = None
        try:
            present = bool(client.query(title, "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?",
                                        [name])[0])
            state = index_migrate.decide(present, table=True, home=home, frozen=frozen, dry=dry_run)
            if state in (index_migrate.PLANNED, index_migrate.BUILD):
                before = getattr(client, "rows_read", 0)
                rows = int(client.query(title, index_migrate.held_rows_sql(create_sql), [])[0][0]["n"])
                st.rows_read += getattr(client, "rows_read", 0) - before
            if state == index_migrate.BUILD:
                key = write_ledger.key_for(index_migrate.ledger_key(db, name), backends.of(client, title))
                per_run = index_migrate.BUILD_MAX
                m = ledger.meter(key, per_run, runs_per_day) if ledger else write_ledger.unmetered(key, per_run)
                pool = write_budget.Pool(m.budget, prior=MODEL_PRIOR, meter=m)
                done = write_budget.run([(index_migrate.build_cost(rows), [create_sql])], pool,
                                        lambda chunk: client.query(title, chunk)[1], ex.MAX_STMT_BYTES)
                state = index_migrate.BUILT if done else index_migrate.SKIPPED_BUDGET
                if done:
                    log("d1 sync: built %s in %s over %d rows (%d rows written, ledger key %s)"
                        % (name, title, rows, pool.written, key))
                else:
                    log("::warning::index %s in %s needs ~%d rows written but only %d fit today: not built, retried next run"
                        % (name, title, index_migrate.build_cost(rows), m.budget))
        except Exception as e:  # one statement: nothing half-built; retried next run
            log("::warning::index build %s in %s failed: %s" % (name, title, str(e)[:160]))
            state = index_migrate.FAILED
        if state not in (index_migrate.CURRENT, index_migrate.NO_TABLE):
            st.index_build.append("%s.%s:%s%s" % (db, name, state, "" if rows is None else "/%d" % rows))
        states.append(state)
    return states


def refresh_stats(client, st: Stats, db: str, title: str, now: datetime, dry_run: bool,
                  ledger: Optional[write_ledger.Ledger], log=print) -> str:
    """Count what ``db`` serves now and UPSERT its one ``serving_stats`` row
    (core.serving_stats), after this run's writes to it went out without error. A dry run
    reads and writes nothing. The write has its own small ledger key per DB
    (``stats:<db>``), so a run whose main pool is spent still refreshes the totals; a
    failure only logs (the leg never fails, the old row stays). -> the state for the line:
    ``ok``, ``dry``, ``skipped_budget`` or ``failed``."""
    if dry_run or client is None:
        st.serving_stats.append(serving_stats.summary(db, None, "dry"))
        return "dry"
    q = lambda sql, params, title=title: client.query(title, sql, params)[0]  # noqa: E731
    before = getattr(client, "rows_read", 0)
    counts = None
    try:
        client.query(title, serving_stats.SCHEMA)  # idempotent
        for alter in serving_stats.ADD_COLUMNS:  # columns added after the first schema
            try:
                client.query(title, alter)
            except D1Error as e:
                if "duplicate column" not in str(e).lower():
                    raise
        counts = serving_stats.count(q, db, now)
        st.rows_read_stats += getattr(client, "rows_read", 0) - before
        key = write_ledger.key_for(serving_stats.ledger_key(db), backends.of(client, title))
        m = (ledger.meter(key, serving_stats.WRITES_PER_RUN, serving_stats.RUNS_PER_DAY) if ledger
             else write_ledger.unmetered(key, serving_stats.WRITES_PER_RUN))
        pool = write_budget.Pool(m.budget, prior=MODEL_PRIOR, meter=m)
        sql = serving_stats.upsert_sql(db, counts, serving_stats.as_of(now))
        done = write_budget.run([(serving_stats.WRITE_COST, [sql])], pool,
                                lambda chunk: client.query(title, chunk)[1], ex.MAX_STMT_BYTES)
        state = "ok" if done else "skipped_budget"
    except Exception as e:  # never fail the leg: the previous row stays served
        log("::warning::serving stats %s failed: %s" % (db, str(e)[:160]))
        state = "failed"
    st.serving_stats.append(serving_stats.summary(db, counts if state == "ok" else None, state))
    return state


# The job-level rollout's daily batch (core.job_scope): new jobs sent today, counted in the ledger.
ROLLOUT_DB = "jobs"
ROLLOUT_KEY = write_ledger.COUNT_PREFIX + "senior"


def rollout_room(ledger: Optional[write_ledger.Ledger], per_day: int) -> int:
    """New rollout jobs this run may still insert. With a readable ledger: the day's budget less
    what every leg sent today (``per_day`` already less this run's own when there is none)."""
    day = ledger.read() if ledger is not None else None
    if day is None:
        return max(0, per_day)
    return max(0, job_scope.current().new_rows_per_day - day.get(ROLLOUT_KEY, 0))


def open_pools(st: Stats, shard: str, needed: List[str], max_writes: int, max_internship_writes: int,
               dry_run: bool, ledger: Optional[write_ledger.Ledger], runs_per_day: int,
               turso_max_writes: int = 0, turso_max_internship_writes: int = 0) -> None:
    """One budget pool (and ledger meter) per pool this run may spend: the two D1 pools
    always (the summary line reports them), plus each Turso pool a target DB needs, with
    its per-run budget scaled (core.backends.scale_budget)."""
    names = ["main", INTERNSHIP_DB] + sorted(set(needed) - {"main", INTERNSHIP_DB})
    for name in names:
        base, _, backend = name.partition("@")
        per_run = max_writes if base == "main" else max_internship_writes
        turso = turso_max_writes if base == "main" else turso_max_internship_writes
        st.budget[name] = backends.scale_budget(per_run, backend or backends.D1, turso=turso)
        key = ledger_key(shard, name)
        m = (ledger.meter(key, st.budget[name], runs_per_day) if ledger
             else write_ledger.unmetered(key, st.budget[name]))
        st.meters[name] = m
        st.pools[name] = write_budget.Pool(m.budget, prior=MODEL_PRIOR, dry=dry_run, meter=m,
                                           probe=write_budget.PROBE_SHARE)
    if ledger is not None:
        st.ledger = ledger.state


def level_line(shard: str, recs: List[dict]) -> str:
    """How many served rows state each level, and how many state none: the size of a level filter's answer."""
    counts = Counter(lv for r in recs for lv in json.loads(r.get("level") or "[]") or ["none"])
    return "d1 level %s: rows=%d %s" % (shard, len(recs), " ".join("%s=%d" % kv for kv in sorted(counts.items())))


def sync(shard: str, client, dry_run: bool = False, max_writes: int = DEFAULT_MAX_WRITES,
         now: Optional[datetime] = None, rows: Optional[List[dict]] = None,
         stats: Optional[Stats] = None, log=print, force: bool = False,
         max_internship_writes: int = DEFAULT_MAX_INTERNSHIP_WRITES,
         ledger: Optional[write_ledger.Ledger] = None, runs_per_day: int = 1,
         turso_max_writes: int = 0, turso_max_internship_writes: int = 0) -> Stats:
    """``turso_max_writes`` / ``turso_max_internship_writes``: explicit per-run budgets for the
    main / internships pools of a DB on Turso, in Turso rows written (0: max_writes x the multiplier).
    max_writes budgets every DB but internships; max_internship_writes budgets the
    internships DB alone (see budget_pool). With a ``ledger`` each pool's budget is also a
    daily cap (x ``runs_per_day``) under the account cap (core.write_ledger)."""
    st = stats or Stats()
    st.budget = {"main": max_writes, INTERNSHIP_DB: max_internship_writes}
    st.dry = dry_run
    if dry_run:
        log("d1 sync %s: dry run, real writes projected as modeled x %.1f (nothing sent)"
            % (shard, MODEL_PRIOR))
    now = now or datetime.now(timezone.utc)
    if rows is None:
        rows = shards.load_shard(shard)
        if rows is None:
            raise D1Error("shard %s not found" % shard)
    rows = lifecycle.migrate_rows(rows)  # rows handed in directly may predate the lifecycle field
    gate: Dict[str, Any] = {}
    rollout_ids: set = set()
    routed = ex.route(rows, report=gate, rollout_ids=rollout_ids)
    st.gate = gate
    for line in ex.format_report(gate, "d1 %s " % shard):
        log(line)
    if not shards.is_job_shard(shard):
        log(level_line(shard, [r for recs in routed.values() for r in recs]))
    explained = explain_excluded(rows, {r["id"] for recs in routed.values() for r in recs})
    for _, why in explained.values():
        if why in RULE_REASONS:
            st.c[why] = st.c.get(why, 0) + 1
    targets = [n for n in ex.DB_NAMES if routed[n]]
    if shards.is_job_shard(shard):
        # Internships first (students are the core user); each DB spends its own
        # budget pool, so the order no longer decides who gets the writes.
        targets = list(home_dbs(shard))
    else:
        targets += [db for db in home_dbs(shard) if db not in targets]
    open_pools(st, shard, [budget_pool(db, backends.of(client, db_title(db))) for db in targets],
               max_writes, max_internship_writes, dry_run, ledger, runs_per_day,
               turso_max_writes, turso_max_internship_writes)
    if not any(routed[n] for n in targets):
        log("d1 sync %s: shard serves 0 rows, treating as failed read; nothing synced" % shard)
        return st
    plans = []
    read_before = getattr(client, "rows_read", 0)
    for db in targets:
        title = db_title(db)
        exists = client is not None and ensure_table(client, title, dry_run, log, ex.schema_for(db))
        fts_cols: Tuple[str, ...] = ex.fts_columns(db)  # a new table is created with them
        live_fts: Tuple[str, ...] = ()
        if exists:
            if not dry_run:
                add_columns(client, title)
                client.query(title, SRC_INDEX)  # idempotent; a dry run (read-only) never writes
                client.query(title, ex.DROP_UNUSED_INDEXES)  # idempotent, 0 rows written
            live = live_schema(client, title)
            live_fts = fts_migrate.declared_columns(live.get(FTS_TABLE))
            fts_cols = live_fts or ex.FTS_BASE_COLUMNS
            read_cols = READ_COLS + tuple(c for c in OPTIONAL_READ_COLS
                                          if has_column(live.get("opportunities", ""), c))
            existing = _read_existing(client, title, shard, dry_run, is_home(db, shard), read_cols)
            foreign = _read_foreign(client, title, sorted(set(r["id"] for r in routed[db]) - set(existing)),
                                    existing)
        else:
            existing, foreign = {}, set()  # no client, or a dry run on an empty DB: all new
        cost = table_cost(client if exists else None, title)  # after the index changes above
        fts_src = tuple(c for c in fts_cols if c != "id")
        plans.append((db, title, existing, cost, fts_cols, live_fts,
                      _plan(db, shard, routed[db], existing, now, foreign, st, explained, force,
                            fts_src=fts_src)))
    st.rows_read += getattr(client, "rows_read", 0) - read_before
    served = {i for p in plans for i in p[2]}
    names = {"delete": "deleted", "update": "updated", "touch": "touched",
             "insert": "inserted", "claim": "claimed"}
    for db, title, existing, cost, fts_cols, live_fts, plan in plans:
        pool = budget_pool(db, backends.of(client, title))
        skip_key = "skipped_budget_internships" if pool_base(pool) == INTERNSHIP_DB else "skipped_budget"
        if dry_run:
            dels = [item for kind, item, _ in plan if kind == "delete"][:PRINT_CAP]
            for item in dels:
                t, why = explained.get(item["id"], (item.get("title") or "", "missing_from_shard"))
                log("d1 remove %s/%s: %s | %s | %s" % (shard, db, item["id"], str(t)[:60], why))
        fts_map: Optional[Dict[str, List[int]]] = None  # None: not read (fts_map_needed)
        if client is not None and fts_map_needed(plan, dry_run, st.pools[pool].budget):
            before = getattr(client, "rows_read", 0)
            fts_map = fts_rowids.read_map(lambda sql, params, title=title: client.query(title, sql, params)[0],
                                          FTS_TABLE)
            st.rows_read_fts_map += getattr(client, "rows_read", 0) - before
        home = is_home(db, shard)
        plan, held = hold_unconfirmed(plan, served, now)
        st.c["held_unconfirmed"] = st.c.get("held_unconfirmed", 0) + held
        if db == ROLLOUT_DB and rollout_ids:
            room = rollout_room(ledger, job_scope.current().new_rows_per_day - st.rollout_new)
            plan, st.rollout_held = defer_rollout(plan, rollout_ids, room)
        ops = []
        for kind, item, ctx in plan:
            if kind in ("update", "claim"):
                ctx = dict(ctx, cols=set_columns(db, shard, item, existing.get(item["id"]), cost))
            ops.append((op_cost(kind, ctx, cost, fts_rows(item["id"], fts_map), item),
                        _sql_for(kind, shard, item, ctx, fts_map or {}, home, fts_cols)))

        def sent(i: int, j: int, plan=plan, ops=ops, pool=pool) -> None:
            new = 0
            for k in range(i, j):
                st.spent[pool_base(pool)] += ops[k][0]
                st.est += ops[k][0]
                st.c[names[plan[k][0]]] += 1
                new += plan[k][0] == "insert" and plan[k][1]["id"] in rollout_ids
            st.rollout_new += new
            if new and ledger is not None:
                ledger.count(ROLLOUT_KEY, new)

        def send(sql: str, title=title) -> int:
            return client.query(title, sql)[1]
        before = getattr(client, "rows_read", 0)
        done = write_budget.run(ops, st.pools[pool], None if dry_run else send, ex.MAX_STMT_BYTES, sent)
        st.rows_read_writes += getattr(client, "rows_read", 0) - before  # ledger reads included
        st.c[skip_key] += len(plan) - done
        if client is not None:
            migrate_fts(client, st, db, title, live_fts, home=home, frozen=st.budget.get(pool, 0) <= 0,
                        backlog=len(plan) - done, dry_run=dry_run, ledger=ledger, log=log)
        if client is not None and ex.extra_indexes(db):
            migrate_indexes(client, st, db, title, home=home, frozen=st.budget.get(pool, 0) <= 0,
                            dry_run=dry_run, ledger=ledger, runs_per_day=runs_per_day, log=log)
        if st.budget.get(pool, 0) > 0:  # a per-run budget of 0 freezes the DB: no stats write either
            refresh_stats(client, st, db, title, now, dry_run, ledger, log)
        else:
            st.serving_stats.append(serving_stats.summary(db, None, "skipped_budget"))
        for pl in st.plan:
            if pl["db"] == db:
                log("d1 plan %s/%s: existing=%d current=%d owned=%d -> insert=%d update=%d claim=%d touch=%d "
                    "delete=%d [%s]"
                    % (shard, db, pl["existing"], pl["current"], pl["owned"], pl["insert"], pl["update"],
                       pl["claim"], pl["touch"], pl["delete"], pl["delete_split"]))
    if ledger is not None:
        st.ledger = ledger.state
    return st


def clean_token(raw: str) -> str:
    """A pasted secret can carry stray whitespace, extra lines, or even the whole
    "curl ... -H 'Authorization: Bearer <token>'" test command Cloudflare shows
    next to a new token. Prefer the value after "Bearer", else the first long
    token-like word. Never print it."""
    text = raw or ""
    m = re.search(r"Bearer\s+([A-Za-z0-9_-]{30,})", text)
    if m:
        return m.group(1)
    for word in re.findall(r"[A-Za-z0-9_-]{30,}", text):
        return word
    return ""


def internship_budget_from_env() -> int:
    """D1_MAX_INTERNSHIP_WRITES when it is a non-negative integer, else the conservative default."""
    raw = (os.environ.get("D1_MAX_INTERNSHIP_WRITES") or "").strip()
    try:
        v = int(raw)
    except ValueError:
        return DEFAULT_MAX_INTERNSHIP_WRITES
    return v if v >= 0 else DEFAULT_MAX_INTERNSHIP_WRITES


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--shard", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-writes", type=int, default=DEFAULT_MAX_WRITES,
                    help="write budget for every DB except internships")
    ap.add_argument("--max-internship-writes", type=int, default=None,
                    help="write budget for the internships DB (default: env D1_MAX_INTERNSHIP_WRITES, else %d)"
                    % DEFAULT_MAX_INTERNSHIP_WRITES)
    ap.add_argument("--turso-max-writes", type=int, default=0,
                    help="per-run budget, in Turso rows written, of a DB on Turso (main pool); 0 = --max-writes x "
                    "TURSO_BUDGET_MULTIPLIER. D1 DBs always use --max-writes")
    ap.add_argument("--turso-max-internship-writes", type=int, default=0,
                    help="the same for the internships pool (0 = --max-internship-writes x the multiplier)")
    # Kept so old manual commands still parse: the removal guard decides per row now (no-op).
    ap.add_argument("--cleanup", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--force", action="store_true",
                    help="apply removals the delete guard holds back (one reviewed run; XLAKE_RETIRE_FORCE in CI)")
    add_ledger_args(ap)
    a = ap.parse_args(argv)
    if a.max_internship_writes is None:
        a.max_internship_writes = internship_budget_from_env()
    raw = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    token = clean_token(raw)
    if raw and not token:
        # Shape only, never the value: helps fix a badly pasted secret.
        print("::warning::CLOUDFLARE_API_TOKEN is set but not usable (lines=%d, line lengths=%s; "
              "expected one line of ~40 letters/digits)" % (len(raw.splitlines()), [len(x) for x in raw.splitlines()]))
    from pipeline import store  # store imports this module
    try:
        client = store.client_from_env()
    except backends.ConfigError as e:  # never fall back to D1 for a DB meant for Turso
        print("::error::d1 sync %s: %s" % (a.shard, e))
        return 1
    if client is None and a.dry_run:
        print("d1 sync %s: no usable token - cannot read the store, so no plan (nothing written)" % a.shard)
        return 0
    if client is None:
        print("d1 sync skipped: no CLOUDFLARE_API_TOKEN or TURSO_TOKEN")
        return 0
    print(client.describe())
    st = Stats()
    aborted = False
    try:
        sync(a.shard, client, a.dry_run, a.max_writes, stats=st, force=a.force,
             max_internship_writes=a.max_internship_writes, ledger=ledger_from_args(a, client),
             runs_per_day=a.runs_per_day, turso_max_writes=a.turso_max_writes,
             turso_max_internship_writes=a.turso_max_internship_writes)
    except Exception as e:  # never fail a live leg; a dry run exists to show this
        aborted = True
        print("::%s::d1 sync %s aborted: %s" % ("error" if a.dry_run else "warning", a.shard, e))
    print(st.line(a.shard))
    if st.left_over(a.shard):
        print(st.left_over(a.shard))
    if getattr(client, "paced_s", 0):
        print("d1 sync %s: waited %.0f s in all between Turso requests (pacing, pipeline.turso)"
              % (a.shard, client.paced_s))
    return 1 if aborted and a.dry_run else 0


if __name__ == "__main__":
    raise SystemExit(main())
