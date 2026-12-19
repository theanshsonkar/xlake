"""Diff-based sync of reference-site programme docs into the category's D1 database.

    python3 -m pipeline.sync_ref_d1 --shard <reference category> [--dry-run]
                                    [--max-writes 5000] [--force] [--today YYYY-MM-DD]
    python3 -m pipeline.sync_ref_d1 --list-categories   (one per line; the workflow's gate)

Projects the finalized shard through ``reference_doc.docs_for`` into two tables of
the category's existing D1 database (``ref_db``: ``reference_doc.CATEGORY_DB``, e.g.
``internship_programmes`` -> ``xlake-internships``) (``export_d1.REF_SCHEMA``):

- ``programme_ref``: one row per slug, the doc as JSON. Only docs whose ``doc_hash``
  changed are written. Nothing is deleted: closed programmes keep their page, and a
  doc whose id no longer gets a doc (the row left the lake, or lost its official
  link) is marked ``withdrawn`` (noindex) in place, so its URL still resolves.
- ``ref_index``: one row per category, the JSON list of ``reference_doc.index_entry``
  for every slug in ``programme_ref`` (hubs, sitemap and old-id redirects read 1 row).

Slugs come from the category's slug registry (``core.shards.load_slugs``, S3
``lake/slugs/<category>.json``): an assigned slug never changes or moves to another
id. D1 is read first: a slug it already serves stays with its id even if the
registry lost it (a failed registry upload). A live run saves the updated registry before it writes to D1.

Writes stay inside ``--max-writes`` (estimated rows written, indexes included, as
``sync_d1``; with no FTS here the estimate is about what D1 reports), which is also a
daily cap held in the D1 write ledger (core.write_ledger, key ``ref:<category>``, every
sent chunk recorded); a sharp rise in withdrawals is treated as a bad read and skipped (the
``sync_d1`` delete guard ratio) unless ``--force``. A shard with no docs is a failed
read: nothing is synced. ``--dry-run`` writes nothing; without credentials it plans
against an empty D1. Never fails the leg.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import backends, lifecycle, shards, write_ledger  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402
from pipeline import reference_doc as rd  # noqa: E402
from pipeline import store, sync_d1  # noqa: E402

WITHDRAWN = "withdrawn"
# Estimated D1 rows written per operation: the row plus its index entries
# (programme_ref: slug primary key + unique id; ref_index: category primary key).
COST = {"insert": 3, "update": 2, "withdraw": 2, "index": 2}
DEFAULT_MAX_WRITES = 5000
PAGE = sync_d1.PAGE
READ_COLS = "slug, id, state, doc_hash, updated_at"


def ref_db(shard: str) -> str:
    """The D1 DB title a reference category's pages live in (``reference_doc.CATEGORY_DB``)."""
    return sync_d1.db_title(rd.CATEGORY_DB[shard])


def doc_hash(doc: Any) -> str:
    return hashlib.sha1(json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                                   default=str).encode("utf-8")).hexdigest()


def _json(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


class Stats:
    def __init__(self):
        self.c = dict(docs=0, indexable=0, new=0, updated=0, withdrawn=0, skipped_budget=0, guarded=0)
        self.changed = 0  # docs whose hash differs from D1 (new + updated) plus withdrawals
        self.written = 0  # programme_ref rows written this run (0 in a plan)
        self.index = "same"
        self.index_bytes = 0
        self.est = 0
        self.reported = 0
        self.rows_read = 0
        self.d1 = "read"
        self.ledger = write_ledger.OFF
        self.meter: Optional[write_ledger.Meter] = None

    def line(self, shard: str) -> str:
        return ("ref sync %s: docs=%d changed=%d written=%d rows_read=%d indexable=%d new=%d updated=%d "
                "withdrawn=%d guarded=%d skipped_budget=%d index=%s index_bytes=%d est_writes=%d "
                "reported_writes=%d d1=%s" % (
                    shard, self.c["docs"], self.changed, self.written, self.rows_read, self.c["indexable"],
                    self.c["new"], self.c["updated"], self.c["withdrawn"], self.c["guarded"],
                    self.c["skipped_budget"], self.index, self.index_bytes, self.est, self.reported, self.d1)
                + " ledger=%s" % self.ledger + (" " + self.meter.fields() if self.meter else ""))


# --------------------------------------------------------------------------- #
# Plan (pure)
# --------------------------------------------------------------------------- #
def assigned_slugs(registry: Any, existing: Dict[str, dict]) -> Dict[str, str]:
    """{id: slug}: what D1 serves first (a published URL never moves), then the
    registry for ids D1 does not hold, when no other id holds that slug."""
    out: Dict[str, str] = {}
    held = set()
    for slug, row in sorted(existing.items()):
        rid = row.get("id")
        if rid and rid not in out:
            out[rid] = slug
            held.add(slug)
    for rid, slug in rd.registry_ids(registry).items():
        if rid not in out and slug not in held:
            out[rid] = slug
            held.add(slug)
    return out


def plan(shard: str, rows: List[dict], registry: Any, existing: Dict[str, dict], today: date,
         now_iso: str, max_writes: int = DEFAULT_MAX_WRITES, force: bool = False,
         index_hash: Optional[str] = None, st: Optional[Stats] = None, log=print) -> Dict[str, Any]:
    """What one sync does, without I/O.

    ``existing``: {slug: {slug, id, state, doc_hash, updated_at}} read from D1.
    Returns {registry, writes: [(kind, doc, hash)], withdraws: [slug], index: (json, hash) or None,
    docs}, or None when the shard gives no docs (a failed read). The index only names
    docs D1 holds after the run (a new doc skipped by the budget joins it when a later
    run writes it); the registry keeps every slug given out."""
    st = st if st is not None else Stats()
    rows = [r for r in lifecycle.migrate_rows(rows) if isinstance(r, dict)]
    assigned = assigned_slugs(registry, existing)
    docs = rd.docs_for(rows, today, assigned)
    if not docs:
        log("ref sync %s: shard gives 0 docs, treating as failed read; nothing synced" % shard)
        return None
    by_id: Dict[str, dict] = {}
    for r in rows:
        by_id.setdefault(ps.stable_id(r), r)
    st.c["docs"] = len(docs)
    st.c["indexable"] = sum(1 for d in docs if d["indexable"])
    doc_ids = {d["id"] for d in docs}

    changes = []
    for d in docs:
        h = doc_hash(d)
        old = existing.get(d["slug"])
        if old is None:
            changes.append(("insert", d, h))
        elif old.get("doc_hash") != h or old.get("id") != d["id"]:
            changes.append(("update", d, h))
    withdraws = sorted(slug for slug, row in existing.items()
                       if row.get("id") not in doc_ids and row.get("state") != WITHDRAWN)
    live = sum(1 for row in existing.values() if row.get("state") != WITHDRAWN)
    if (len(withdraws) > sync_d1.DELETE_GUARD_MIN and len(withdraws) > sync_d1.DELETE_GUARD_RATIO * live):
        log("::warning::ref sync %s: would withdraw %d of %d docs (>%d%%) - treating as a bad read%s; e.g. %s"
            % (shard, len(withdraws), live, int(sync_d1.DELETE_GUARD_RATIO * 100),
               " (guard overridden by --force)" if force else ", skipping withdrawals",
               ", ".join(withdraws[:8])))
        if not force:
            st.c["guarded"] = len(withdraws)
            withdraws = []

    # Budget (estimated rows written): the index row first, then withdrawals, then
    # indexable docs, then the rest; updates before inserts so existing pages stay current.
    budget = max_writes - COST["index"]
    kept_withdraws, writes = [], []
    for slug in withdraws:
        if st.est + COST["withdraw"] > budget:
            st.c["skipped_budget"] += 1
            continue
        st.est += COST["withdraw"]
        kept_withdraws.append(slug)
    skipped_new = set()
    for kind, d, h in sorted(changes, key=lambda t: (not t[1]["indexable"], t[0] != "update", t[1]["slug"])):
        if st.est + COST[kind] > budget:
            st.c["skipped_budget"] += 1
            if kind == "insert":
                skipped_new.add(d["slug"])
            continue
        st.est += COST[kind]
        st.c["new" if kind == "insert" else "updated"] += 1
        writes.append((kind, d, h))
    st.c["withdrawn"] = len(kept_withdraws)
    st.changed = len(changes) + len(withdraws)

    written = {d["slug"] for _, d, _ in writes}
    entries = []
    for d in docs:
        if d["slug"] in skipped_new:
            continue
        old = existing.get(d["slug"]) or {}
        stamp = now_iso if d["slug"] in written else (old.get("updated_at") or now_iso)
        entries.append(rd.index_entry(d, by_id[d["id"]], str(stamp)[:10]))
    gone = set(kept_withdraws)
    for slug, row in existing.items():
        if row.get("id") in doc_ids:
            continue
        stamp = now_iso if slug in gone else (row.get("updated_at") or now_iso)
        state = WITHDRAWN if (slug in gone or row.get("state") == WITHDRAWN) else row.get("state")
        entries.append({"slug": slug, "id": row.get("id"), "title": None, "org": None, "state": state,
                        "predicted": False, "deadline": None, "opens": None, "country": None, "level": [],
                        "indexable": False, "lastmod": str(stamp)[:10]})
    entries.sort(key=lambda e: e["slug"])
    index_json = _json(entries)
    ih = doc_hash(entries)
    st.index_bytes = len(index_json.encode("utf-8"))
    index = None
    if ih != index_hash:
        index = (index_json, ih)
        st.index = "changed"
        st.est += COST["index"]

    return {"registry": rd.update_registry({"ids": assigned}, {d["id"]: d["slug"] for d in docs}), "writes": writes, "withdraws": kept_withdraws,
            "index": index, "docs": docs}


# --------------------------------------------------------------------------- #
# SQL
# --------------------------------------------------------------------------- #
_UPSERT_COLS = ("slug", "id", "category", "state", "indexable", "doc", "doc_hash", "updated_at")


def upsert_sql(shard: str, doc: dict, h: str, now_iso: str) -> str:
    vals = (doc["slug"], doc["id"], shard, doc["state"], 1 if doc["indexable"] else 0, _json(doc), h, now_iso)
    sets = ", ".join("%s = excluded.%s" % (c, c) for c in _UPSERT_COLS if c != "slug")
    return "INSERT INTO programme_ref (%s) VALUES (%s) ON CONFLICT(slug) DO UPDATE SET %s;" % (
        ", ".join(_UPSERT_COLS), ", ".join(ex.lit(v) for v in vals), sets)


def withdraw_sql(slug: str, now_iso: str) -> str:
    return ("UPDATE programme_ref SET state = %s, indexable = 0, "
            "doc = json_set(doc, '$.state', %s, '$.indexable', json('false'), '$.noindex_reason', %s), "
            "doc_hash = %s || COALESCE(doc_hash, ''), updated_at = %s WHERE slug = %s;" % (
                ex.lit(WITHDRAWN), ex.lit(WITHDRAWN), ex.lit(WITHDRAWN), ex.lit(WITHDRAWN + ":"),
                ex.lit(now_iso), ex.lit(slug)))


INDEX_SQL = ("INSERT INTO ref_index (category, doc, doc_hash, updated_at) VALUES (?, ?, ?, ?) "
             "ON CONFLICT(category) DO UPDATE SET doc = excluded.doc, doc_hash = excluded.doc_hash, "
             "updated_at = excluded.updated_at")


# --------------------------------------------------------------------------- #
# D1 reads
# --------------------------------------------------------------------------- #
def _missing_table(e: Exception) -> bool:
    return "no such table" in str(e).lower()


def read_existing(client, title: str, shard: str) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    last = ""
    while True:
        rows, _ = client.query(title, "SELECT %s FROM programme_ref WHERE category = ? AND slug > ? "
                                      "ORDER BY slug LIMIT %d" % (READ_COLS, PAGE), [shard, last])
        for r in rows:
            out[r["slug"]] = r
        if len(rows) < PAGE:
            return out
        last = rows[-1]["slug"]


def read_index_hash(client, title: str, shard: str) -> Optional[str]:
    rows, _ = client.query(title, "SELECT doc_hash FROM ref_index WHERE category = ?", [shard])
    return rows[0]["doc_hash"] if rows else None


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #
def sync(shard: str, client, dry_run: bool = False, max_writes: int = DEFAULT_MAX_WRITES,
         now: Optional[datetime] = None, today: Optional[date] = None, rows: Optional[List[dict]] = None,
         registry: Any = None, save_registry: Optional[Callable[[dict], Any]] = None,
         stats: Optional[Stats] = None, log=print, force: bool = False,
         ledger: Optional[write_ledger.Ledger] = None, runs_per_day: int = 1,
         turso_max_writes: int = 0) -> Stats:
    """With a ``ledger``, ``max_writes`` is also a daily cap (x ``runs_per_day``) under the
    account cap (core.write_ledger); each sent chunk is recorded there."""
    st = stats or Stats()
    if client is None:
        st.d1 = "unread"
    now = now or datetime.now(timezone.utc)
    today = today or now.date()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if shard not in rd.CATEGORIES:
        log("ref sync %s: not a reference category (%s); nothing to do" % (shard, ", ".join(rd.CATEGORIES)))
        return st
    if rows is None:
        rows = shards.load_shard(shard)
        if rows is None:
            raise sync_d1.D1Error("shard %s not found" % shard)
    if registry is None:
        registry = shards.load_slugs(shard)
    if save_registry is None:
        save_registry = lambda reg: shards.save_slugs(shard, reg)  # noqa: E731
    title = ref_db(shard)
    read_before = getattr(client, "rows_read", 0)
    existing: Dict[str, dict] = {}
    index_hash = None
    if client is not None:
        if not dry_run:
            client.query(title, ex.REF_SCHEMA)  # idempotent; a dry run never writes
        try:
            existing = read_existing(client, title, shard)
            index_hash = read_index_hash(client, title, shard)
        except sync_d1.D1Error as e:
            if not (dry_run and _missing_table(e)):
                raise
            st.d1 = "no_table"
    st.rows_read += getattr(client, "rows_read", 0) - read_before
    backend = backends.of(client, title)
    key = write_ledger.key_for("ref:%s" % shard, backend)
    max_writes = backends.scale_budget(max_writes, backend, turso=turso_max_writes)
    meter = ledger.meter(key, max_writes, runs_per_day) if ledger else write_ledger.unmetered(key, max_writes)
    st.meter = meter
    if ledger is not None:
        st.ledger = ledger.state
    p = plan(shard, rows, registry, existing, today, now_iso, meter.budget, force, index_hash, st, log)
    if p is None or dry_run:
        return st
    # The registry is saved before any D1 write: a slug D1 serves is always in it
    # (and D1 itself backs it up, see ``assigned_slugs``).
    save_registry(p["registry"])
    stmts = [withdraw_sql(s, now_iso) for s in p["withdraws"]]
    stmts += [upsert_sql(shard, d, h, now_iso) for _, d, h in p["writes"]]
    for chunk in sync_d1._pack(stmts):
        _, w = client.query(title, chunk)
        st.reported += w
        meter.written(w)  # the plan already fits the budget; recorded so other legs see it
    st.written = len(p["writes"]) + len(p["withdraws"])
    if p["index"]:
        _, w = client.query(title, INDEX_SQL, [shard, p["index"][0], p["index"][1], now_iso])
        st.reported += w
        meter.written(w)
    if ledger is not None:
        st.ledger = ledger.state
    return st


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shard")
    ap.add_argument("--list-categories", action="store_true", help="print the reference categories and exit")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-writes", type=int, default=DEFAULT_MAX_WRITES)
    ap.add_argument("--turso-max-writes", type=int, default=0,
                    help="per-run budget in Turso rows written when the DB is on Turso (0 = --max-writes x the multiplier)")
    ap.add_argument("--force", action="store_true",
                    help="apply withdrawals the guard holds back (one reviewed run; XLAKE_RETIRE_FORCE in CI)")
    sync_d1.add_ledger_args(ap)
    ap.add_argument("--today", default=None, help="YYYY-MM-DD (default: today, UTC)")
    a = ap.parse_args(argv)
    if a.list_categories:
        print("\n".join(rd.CATEGORIES))
        return 0
    if not a.shard:
        ap.error("--shard is required")
    try:
        client = store.client_from_env()
    except backends.ConfigError as e:  # never fall back to D1 for a DB meant for Turso
        print("::error::ref sync %s: %s" % (a.shard, e))
        return 1
    if client is None and not a.dry_run:
        print("ref sync skipped: no CLOUDFLARE_API_TOKEN or TURSO_TOKEN")
        return 0
    if client is not None:
        print(client.describe())
    st = Stats()
    try:
        sync(a.shard, client, a.dry_run, a.max_writes, stats=st, force=a.force,
             today=date.fromisoformat(a.today) if a.today else None,
             ledger=sync_d1.ledger_from_args(a, client), runs_per_day=a.runs_per_day,
             turso_max_writes=a.turso_max_writes)
    except Exception as e:  # never fail the leg
        print("::warning::ref sync %s aborted: %s" % (a.shard, e))
    print(st.line(a.shard))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
