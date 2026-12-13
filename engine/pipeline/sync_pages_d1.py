"""Publish crawler starting-point pages to the `pages` table in D1 (default host db: xlake-community;
the free plan allows only 10 databases, so pages share the community db like the API key tables).

    python3 -m pipeline.sync_pages_d1 --in <crawl-result dir> [--dry-run] [--max-writes 2000] [--db xlake-community]
        [--pending DIR] [--write-pending] [--runs-per-day N] [--account-daily-cap N]

Incremental: only this run's rows are read/written (never a full replace). Always exits 0.
The budget is in rows written as D1 reports them, enforced while sending (core.write_budget,
as sync_d1), and is a daily cap held in the D1 write ledger (core.write_ledger, key
``pages:<db>``). Ops the budget leaves out are deferred to the pending file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import backends, fts_rowids, write_budget, write_ledger  # noqa: E402
from crawler import pagerow  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import store  # noqa: E402
from pipeline.sync_d1 import (API, COST, TOUCH_AFTER, D1Error, _parse, add_ledger_args,  # noqa: E402
                              ledger_from_args)

COLUMNS = ("id", "url", "site", "title", "org", "kind", "tags", "status", "status_quote", "deadline",
           "summary", "language", "funding_date", "funding_quote", "funding_proof",
           "first_seen", "last_checked", "h")
HASH_COLS = tuple(c for c in COLUMNS if c not in ("last_checked", "first_seen", "h"))
FTS_COLS = ("title", "org", "summary", "kind", "tags")
FTS_TABLE = "pages_fts"  # id is UNINDEXED: delete its rows by rowid (core.fts_rowids)
PENDING_FILE = "pages-pending.jsonl"
PENDING_CAP = 50000
PROGRAMME_KINDS = ("fellowship", "scholarship", "grant", "internship", "hackathon", "accelerator")
DEFAULT_MAX_WRITES = 2000  # real rows written per run (indexes and FTS included)
CHUNK = 90  # D1 allows 100 bound parameters per statement

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS pages (id TEXT PRIMARY KEY, url TEXT NOT NULL, site TEXT, title TEXT NOT NULL, "
    "org TEXT, kind TEXT NOT NULL, tags TEXT, status TEXT NOT NULL, status_quote TEXT, deadline TEXT, "
    "summary TEXT, language TEXT, funding_date TEXT, funding_quote TEXT, funding_proof TEXT, "
    "first_seen TEXT, last_checked TEXT, h TEXT);",
    "CREATE INDEX IF NOT EXISTS ix_pages_kind_status ON pages(kind, status);",
    "CREATE INDEX IF NOT EXISTS ix_pages_site ON pages(site);",
    "CREATE INDEX IF NOT EXISTS ix_pages_checked ON pages(last_checked);",
    "CREATE INDEX IF NOT EXISTS ix_pages_funding ON pages(funding_date);",
    "CREATE INDEX IF NOT EXISTS ix_pages_kind_checked ON pages(kind, last_checked DESC);",
    "CREATE INDEX IF NOT EXISTS ix_pages_site_checked ON pages(site, last_checked DESC);",
    "CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(id UNINDEXED, title, org, summary, kind, tags, "
    "tokenize='unicode61 remove_diacritics 2');",
]


def to_db(row: Dict[str, Any]) -> Dict[str, Any]:
    r = dict(row)
    r["tags"] = json.dumps(row.get("tags") or [], ensure_ascii=False) if row.get("tags") else None
    r.pop("recheck_dead", None)
    return r


def row_hash(rec: Dict[str, Any]) -> str:
    vals = [rec.get(c) for c in HASH_COLS]
    return hashlib.sha1(json.dumps(vals, ensure_ascii=False, separators=(",", ":"),
                                   default=str).encode("utf-8")).hexdigest()


class Stats:
    def __init__(self):
        self.rows = 0
        self.c = dict(insert=0, update=0, touch=0, delete=0, deferred=0)
        self.writes = 0  # static estimate (sync_d1.COST) of the ops sent
        self.reported = 0  # rows written as D1 reported them (dry run: projected, see write_budget)
        self.budget = 0
        self.ledger = write_ledger.OFF
        self.meter: Optional[write_ledger.Meter] = None
        self.pending: List[dict] = []
        self.originals: Dict[str, dict] = {}  # id -> the input row (deferred rows go to pending as-is)
        self.rows_read = 0  # D1 rows scanned reading the run's existing rows (billed; Client.rows_read)
        self.rows_read_fts_map = 0  # rows scanned reading the FTS id -> rowid map (core.fts_rowids)
        self.rows_read_writes = 0  # rows D1 charged as read while running the write statements

    def line(self, dry: bool) -> str:
        out = ("pages sync: rows=%d insert=%d update=%d touch=%d delete=%d deferred=%d writes=%d %s=%d budget=%d "
               "pending=%d rows_read=%d rows_read_fts_map=%d rows_read_writes=%d dry_run=%s ledger=%s" % (
                   self.rows, self.c["insert"], self.c["update"], self.c["touch"], self.c["delete"],
                   self.c["deferred"], self.writes, "projected_writes" if dry else "reported_writes",
                   self.reported, self.budget, len(self.pending), self.rows_read, self.rows_read_fts_map,
                   self.rows_read_writes, str(bool(dry)).lower(), self.ledger))
        if self.meter is not None:
            out += " " + self.meter.fields()
        return out


def value_group(r: Dict[str, Any]) -> int:
    if r.get("status_quote") is not None:
        return 0
    if r.get("funding_date"):
        return 1
    if r.get("kind") in PROGRAMME_KINDS:
        return 2
    return 3


def value_sort(rows: List[dict]) -> List[dict]:
    """Best first: quoted status, funded, programme kinds, rest; newest last_checked first inside a group."""
    out = sorted(rows, key=lambda r: r.get("last_checked") or "", reverse=True)
    out.sort(key=value_group)
    return out


def load_pending(d: Optional[str]) -> List[dict]:
    out: List[dict] = []
    if not d:
        return out
    f = Path(d) / PENDING_FILE
    if not f.exists():
        return out
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("id"):
            out.append(r)
    return out


def write_pending(d: str, rows: List[dict]) -> int:
    rows = value_sort(rows)[:PENDING_CAP]
    Path(d).mkdir(parents=True, exist_ok=True)
    tmp = Path(d) / (PENDING_FILE + ".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows), encoding="utf-8")
    os.replace(tmp, Path(d) / PENDING_FILE)
    return len(rows)


def merge_pending(rows: List[dict], dead_ids: List[str], pending: List[dict]) -> List[dict]:
    by_id = {r["id"]: r for r in pending}
    for d in dead_ids:
        by_id.pop(d, None)
    for r in rows:
        by_id[r["id"]] = r
    return list(by_id.values())


def _fts_insert(r: Dict[str, Any]) -> str:
    return "INSERT INTO %s (id, %s) VALUES (%s, %s);" % (
        FTS_TABLE, ", ".join(FTS_COLS), ex.lit(r["id"]), ", ".join(ex.lit(r.get(c)) for c in FTS_COLS))


def needs_fts_delete(kind: str, r: Dict[str, Any]) -> bool:
    """A removal, or an update that changes FTS text: its old FTS rows must go."""
    return kind == "delete" or (kind == "update" and bool(r.get("_fts")))


def _sql(kind: str, r: Dict[str, Any], h: str, fts_map: Dict[str, List[int]]) -> List[str]:
    """``fts_map`` is pages_fts id -> rowids (core.fts_rowids.read_map); FTS rows are deleted
    by rowid only, never filtered by the UNINDEXED id (a full scan)."""
    lit, i = ex.lit, ex.lit(r["id"])
    old_fts = fts_rowids.delete_sql(FTS_TABLE, i, fts_map.get(r["id"], []))
    if kind == "delete":
        return ["DELETE FROM pages WHERE id = %s;" % i] + old_fts
    if kind == "touch":
        return ["UPDATE pages SET last_checked = %s WHERE id = %s;" % (lit(r["last_checked"]), i)]
    if kind == "update":
        cols = [c for c in COLUMNS if c not in ("id", "first_seen", "h")]
        sets = ", ".join("%s = %s" % (c, lit(r.get(c))) for c in cols) + ", h = %s" % lit(h)
        out = ["UPDATE pages SET %s WHERE id = %s;" % (sets, i)]
        if needs_fts_delete(kind, r):
            out += old_fts + [_fts_insert(r)]
        return out
    full = dict(r, first_seen=r["last_checked"], h=h)
    return ["INSERT INTO pages (%s) VALUES (%s);" % (", ".join(COLUMNS), ", ".join(lit(full.get(c)) for c in COLUMNS)),
            _fts_insert(r)]


def _read_existing(client, db: str, ids: List[str]) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    cols = "id, h, last_checked, " + ", ".join(FTS_COLS)
    for k in range(0, len(ids), CHUNK):
        part = ids[k:k + CHUNK]
        rows, _ = client.query(db, "SELECT %s FROM pages WHERE id IN (%s)" % (cols, ",".join("?" * len(part))), part)
        for r in rows:
            out[r["id"]] = r
    return out


def op_cost(kind: str, r: Dict[str, Any]) -> int:
    """Static estimated rows written for one op (an update without FTS: 3)."""
    return 3 if (kind == "update" and not r.get("_fts")) else COST[kind]


def plan(rows: List[dict], dead_ids: List[str], existing: Dict[str, dict]) -> Tuple[List[Tuple[str, dict, str]], Stats]:
    """-> (ordered ops [(kind, db row, hash)]: deletes, updates, touches, inserts (best first), Stats).
    The budget is applied while sending (``sync``)."""
    st = Stats()
    st.rows = len(rows)
    items: List[Tuple[str, dict, str]] = []
    for id_ in dead_ids:
        if id_ in existing:
            items.append(("delete", {"id": id_}, ""))
    dead = set(dead_ids)
    ins, upd, touch = [], [], []
    orig = {row["id"]: row for row in rows}
    for row in rows:
        if row["id"] in dead:
            continue
        r = to_db(row)
        h = row_hash(r)
        old = existing.get(r["id"])
        if old is None:
            ins.append(("insert", r, h))
        elif old.get("h") != h:
            r["_fts"] = any(r.get(c) != old.get(c) for c in FTS_COLS)
            upd.append(("update", r, h))
        else:
            new, was = _parse(r.get("last_checked")), _parse(old.get("last_checked"))
            if (new and was and new - was >= TOUCH_AFTER) or (new and not was):
                touch.append(("touch", r, h))
    ins.sort(key=lambda it: it[1].get("last_checked") or "", reverse=True)
    ins.sort(key=lambda it: value_group(it[1]))
    items += upd + touch + ins
    st.originals = orig
    return items, st


def ensure_db(client, name: str) -> None:
    try:
        uuid = client.db_id(name)
    except D1Error as e:
        if "not found" not in str(e):
            raise
        p = client._call("POST", "%s/accounts/%s/d1/database" % (API, client.account), {"name": name})
        uuid = client._ids[name] = (p.get("result") or {})["uuid"]
        print("pages sync: created D1 database %s" % name)
    print("pages sync: database %s id %s" % (name, uuid))  # the MCP worker's DB_PAGES binding needs this id


def sync(rows: List[dict], dead_ids: List[str], client, db: str = "xlake-community", dry_run: bool = False,
         max_writes: int = DEFAULT_MAX_WRITES, log=print,
         pending_rows: Optional[List[dict]] = None,
         ledger: Optional[write_ledger.Ledger] = None, runs_per_day: int = 1) -> Stats:
    """``max_writes`` is in real rows written; with a ``ledger`` it is also a daily cap
    (x ``runs_per_day``) under the account cap (core.write_ledger)."""
    if not rows:
        log("pages sync: 0 rows, treating as failed read; nothing synced")
        return Stats()
    if client is None:
        st = Stats()
        st.rows = len(rows)
        log("pages sync: no token: plan only, %d rows ready" % len(rows))
        return st
    if pending_rows:
        rows = merge_pending(rows, dead_ids, pending_rows)
    existing: Dict[str, dict] = {}
    ids = [r["id"] for r in rows] + list(dead_ids)
    read_before = getattr(client, "rows_read", 0)
    if not dry_run:
        if backends.of(client, db) == backends.D1:  # a Turso database is made outside the engine
            ensure_db(getattr(client, "d1", client), db)
        for stmt in SCHEMA:
            client.query(db, stmt)
        existing = _read_existing(client, db, ids)
    else:
        try:
            existing = _read_existing(client, db, ids)
        except D1Error as e:  # db or table not created yet: everything is new
            log("pages sync: dry-run could not read %s (%s); assuming empty" % (db, str(e)[:80]))
    items, st = plan(rows, dead_ids, existing)
    st.rows_read = getattr(client, "rows_read", 0) - read_before
    fts_map: Dict[str, List[int]] = {}
    if any(needs_fts_delete(kind, r) for kind, r, _ in items):
        before = getattr(client, "rows_read", 0)
        # A bounded read (one pass of pages_fts), in dry runs too so they report the real cost.
        fts_map = fts_rowids.read_map(lambda sql, params: client.query(db, sql, params)[0], FTS_TABLE)
        st.rows_read_fts_map = getattr(client, "rows_read", 0) - before
    backend = backends.of(client, db)
    key = write_ledger.key_for("pages:%s" % db, backend)
    max_writes = backends.scale_budget(max_writes, backend)
    meter = ledger.meter(key, max_writes, runs_per_day) if ledger else write_ledger.unmetered(key, max_writes)
    st.meter, st.budget = meter, meter.budget
    pool = write_budget.Pool(meter.budget, dry=dry_run, meter=meter)
    ops = [(op_cost(kind, r), _sql(kind, r, h, fts_map)) for kind, r, h in items]

    def sent(i: int, j: int) -> None:
        for k in range(i, j):
            st.c[items[k][0]] += 1
            st.writes += ops[k][0]

    def send(sql: str) -> int:
        return client.query(db, sql)[1]
    before = getattr(client, "rows_read", 0)
    done = write_budget.run(ops, pool, None if dry_run else send, ex.MAX_STMT_BYTES, sent)
    if not dry_run:
        st.rows_read_writes = getattr(client, "rows_read", 0) - before  # ledger reads included
    st.reported = pool.written
    for kind, r, _ in items[done:]:
        st.c["deferred"] += 1
        if kind != "delete":
            st.pending.append(st.originals[r["id"]])
    if ledger is not None:
        st.ledger = ledger.state
    return st


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-writes", type=int, default=DEFAULT_MAX_WRITES,
                    help="real rows written per run (default %d)" % DEFAULT_MAX_WRITES)
    ap.add_argument("--db", default="xlake-community")
    ap.add_argument("--pending", default=None, help="dir holding pages-pending.jsonl (deferred rows)")
    ap.add_argument("--write-pending", action="store_true", help="write the pending file even in --dry-run")
    add_ledger_args(ap)
    a = ap.parse_args(argv)
    st = Stats()
    try:
        rows, dead = pagerow.rows_from_merged(Path(a.inp) / "pages-merged.jsonl")
        client = store.client_from_env()
        pend = load_pending(a.pending)
        st = sync(rows, dead, client, a.db, a.dry_run, a.max_writes, pending_rows=pend,
                  ledger=ledger_from_args(a, client), runs_per_day=a.runs_per_day)
        if a.pending and client is not None and rows and (not a.dry_run or a.write_pending):
            write_pending(a.pending, st.pending)
    except backends.ConfigError as e:  # never fall back to D1 for a DB meant for Turso
        print("::error::pages sync: %s" % e)
        return 1
    except Exception as e:  # never fail the workflow
        print("::warning::pages sync aborted: %s" % e)
    print(st.line(a.dry_run))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
