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
- ``ref_index``: the category's index, the JSON list of ``reference_doc.index_entry`` for
  every slug in ``programme_ref`` (hubs, sitemap, old-id redirects), as content-keyed part
  rows plus a manifest written after them (``pipeline.ref_index``: keys, write order, stale
  parts), the legacy single row while it fits, and the category summary ``<cat>/summary``
  (``pipeline.ref_summary``: counts, hubs, closing-soon and recently-confirmed candidates, for
  readers that must not parse the whole index), written after the manifest it names; the
  category's featured list ``<cat>/featured`` (``pipeline.ref_featured``, rule in
  ``core.featured``: the site's showcase) and its directory ``<cat>/directory`` +
  ``<cat>/directory/<n>`` (``pipeline.ref_directory``: every served programme's name, also
  those with no page; rewritten at most once a day). Each derived row is written only when its
  content changed, and counts in this budget like every index row.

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
from pipeline import ref_directory  # noqa: E402
from pipeline import ref_featured  # noqa: E402
from pipeline import ref_index as ri  # noqa: E402
from pipeline import ref_summary  # noqa: E402
from pipeline import reference_doc as rd  # noqa: E402
from pipeline import store, sync_d1  # noqa: E402

WITHDRAWN = "withdrawn"
# Estimated D1 rows written per operation: the row plus its index entries
# (programme_ref: slug primary key + unique id; ref_index: category primary key, so each
# index row written or deleted, part, manifest or legacy row, costs "index").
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
        self.index = "same"  # same | changed | skipped_budget
        self.index_bytes = 0
        self.index_entries = 0
        self.index_parts = 0
        self.parts_written = 0
        self.parts_deleted = 0
        self.legacy = "same"  # same | written | too_big
        self.summary = "same"  # same | written | skipped_budget
        self.featured = ref_featured.Stats()
        self.directory = ref_directory.Stats()
        self.directory_written = 0
        self.est = 0
        self.reported = 0
        self.rows_read = 0
        self.d1 = "read"
        self.ledger = write_ledger.OFF
        self.meter: Optional[write_ledger.Meter] = None

    def line(self, shard: str) -> str:
        return ("ref sync %s: docs=%d changed=%d written=%d rows_read=%d indexable=%d new=%d updated=%d "
                "withdrawn=%d guarded=%d skipped_budget=%d index=%s index_bytes=%d est_writes=%d "
                "reported_writes=%d d1=%s index_entries=%d index_parts=%d parts_written=%d parts_deleted=%d "
                "legacy_index=%s summary=%s" % (
                    shard, self.c["docs"], self.changed, self.written, self.rows_read, self.c["indexable"],
                    self.c["new"], self.c["updated"], self.c["withdrawn"], self.c["guarded"],
                    self.c["skipped_budget"], self.index, self.index_bytes, self.est, self.reported, self.d1,
                    self.index_entries, self.index_parts, self.parts_written, self.parts_deleted, self.legacy,
                    self.summary)
                + " ledger=%s" % self.ledger + (" " + self.meter.fields() if self.meter else ""))

    def artifact_lines(self, shard: str) -> List[str]:
        """One line per derived artifact: the featured list and the directory."""
        return [self.featured.line(shard), self.directory.line(shard, self.directory_written)]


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


def _entries(docs: List[dict], by_id: Dict[str, dict], existing: Dict[str, dict], written: set,
             skipped_new: set, gone: set, now_iso: str) -> List[dict]:
    """The index entries after this run: every doc D1 holds (a new doc skipped by the budget
    joins when a later run writes it), plus stub entries for slugs whose id has no doc."""
    doc_ids = {d["id"] for d in docs}
    entries = []
    for d in docs:
        if d["slug"] in skipped_new:
            continue
        old = existing.get(d["slug"]) or {}
        stamp = now_iso if d["slug"] in written else (old.get("updated_at") or now_iso)
        entries.append(rd.index_entry(d, by_id[d["id"]], str(stamp)[:10]))
    for slug, row in existing.items():
        if row.get("id") in doc_ids:
            continue
        stamp = now_iso if slug in gone else (row.get("updated_at") or now_iso)
        state = WITHDRAWN if (slug in gone or row.get("state") == WITHDRAWN) else row.get("state")
        entries.append({"slug": slug, "id": row.get("id"), "title": None, "org": None, "state": state,
                        "predicted": False, "deadline": None, "opens": None, "country": None, "level": [],
                        "indexable": False, "lastmod": str(stamp)[:10]})
    entries.sort(key=lambda e: e["slug"])
    return entries


def index_cost(ip: ri.IndexPlan) -> int:
    return COST["index"] * sum(ip.rows().values())


def summary_of(shard: str, today: date):
    """``ref_index.plan``'s ``derive``: the category summary (``pipeline.ref_summary``) of the planned entries."""
    return lambda entries, generation: {ri.summary_key(shard): ref_summary.build(entries, today.isoformat(), generation)}


def derived_of(shard: str, today: date, now_iso: str, rows: List[dict], by_id: Dict[str, dict],
               docs: List[dict], index_rows: Dict[str, dict], st: Stats):
    """``ref_index.plan``'s ``derive``: the summary, the featured list (``pipeline.ref_featured``) and the
    directory (``pipeline.ref_directory``) of the planned entries. What does not depend on the entries (the
    served records, the benchmark matches) is computed once here."""
    day = today.isoformat()
    records = ref_directory.served_records(rows)
    served = {rec["id"] for rec in records}
    famous = ref_featured.famous_ids(shard, [by_id[d["id"]] for d in docs if d["indexable"] and d["id"] in served])
    summary = summary_of(shard, today)

    def derive(entries: List[dict], generation: str) -> Dict[str, Any]:
        out = dict(summary(entries, generation))
        st.featured = ref_featured.Stats()
        chosen = ref_featured.choose(entries, by_id, served, famous, day, st=st.featured)
        out.update(ref_featured.rows(shard, chosen, index_rows, now_iso, st=st.featured))
        st.directory = ref_directory.Stats()
        items = ref_directory.entries(records, ref_directory.page_slugs(entries))
        out.update(ref_directory.rows(shard, items, index_rows, day, now_iso, st=st.directory))
        return out
    return derive


def plan(shard: str, rows: List[dict], registry: Any, existing: Dict[str, dict], today: date,
         now_iso: str, max_writes: int = DEFAULT_MAX_WRITES, force: bool = False,
         index_rows: Optional[Dict[str, dict]] = None, st: Optional[Stats] = None, log=print) -> Dict[str, Any]:
    """What one sync does, without I/O.

    ``existing``: {slug: {slug, id, state, doc_hash, updated_at}} read from D1; ``index_rows``:
    the stored index rows (``read_index_rows``). Returns {registry, writes: [(kind, doc, hash)],
    withdraws: [slug], index: ``ref_index.IndexPlan`` or None, docs}, or None when the shard gives
    no docs (a failed read). The index only names docs D1 holds after the run; the registry keeps
    every slug given out. The index is planned first and its writes reserved before any doc; when
    the budget cannot hold them it is not written at all (the stored generation stays readable)."""
    st = st if st is not None else Stats()
    index_rows = index_rows or {}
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

    # Budget (estimated rows written): the index first (planned as if every change is written),
    # then withdrawals, then indexable docs, then the rest; updates before inserts so existing
    # pages stay current.
    derive = derived_of(shard, today, now_iso, rows, by_id, docs, index_rows, st)
    full = ri.plan(shard, _entries(docs, by_id, existing, {d["slug"] for _, d, _ in changes}, set(),
                                   set(withdraws), now_iso), index_rows, now_iso, derive=derive)
    budget = max_writes - index_cost(full)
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

    ip = full
    if st.c["skipped_budget"]:  # what D1 will hold differs from the full plan: plan the index again
        ip = ri.plan(shard, _entries(docs, by_id, existing, {d["slug"] for _, d, _ in writes}, skipped_new,
                                     set(kept_withdraws), now_iso), index_rows, now_iso, derive=derive)
    st.index_bytes, st.index_entries, st.index_parts = ip.bytes, ip.total, len(ip.parts)
    index = None
    if ip.changed:
        if st.est + index_cost(ip) > max_writes:
            st.index = "skipped_budget"
            st.summary = "skipped_budget" if ip.derived else "same"
            log("::warning::ref sync %s: index needs %d writes, over the budget; the stored index is kept"
                % (shard, index_cost(ip)))
        else:
            index = ip
            st.index = "changed" if (ip.manifest or ip.legacy) else "same"
            st.summary = "written" if any(k == ri.summary_key(shard) for k, _, _ in ip.derived) else "same"
            st.parts_written, st.legacy = len(ip.part_writes), ip.legacy_state
            st.parts_deleted = sum(1 for k in ip.deletes if k.startswith(shard + "/part/"))
            st.directory_written = ref_directory.written(shard, ip)
            st.est += index_cost(ip)
    elif ip.legacy_state == "too_big":
        st.legacy = "too_big"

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
INDEX_DELETE_SQL = "DELETE FROM ref_index WHERE category = ?"
# Every index row of a category (legacy row, manifest with its doc, parts and summary without theirs).
INDEX_READ_SQL = ("SELECT category, doc_hash, updated_at, CASE WHEN category = ? THEN doc END AS doc "
                  "FROM ref_index WHERE category = ? OR (category >= ? AND category < ?)")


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


def read_index_rows(client, title: str, shard: str) -> Dict[str, dict]:
    """{key: {doc_hash, updated_at, doc}} of the category's index rows; ``doc`` only for the manifest."""
    lo, hi = ri.key_range(shard)
    rows, _ = client.query(title, INDEX_READ_SQL, [ri.manifest_key(shard), shard, lo, hi])
    return {r["category"]: r for r in rows}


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
    index_rows: Dict[str, dict] = {}
    if client is not None:
        if not dry_run:
            client.query(title, ex.REF_SCHEMA)  # idempotent; a dry run never writes
        try:
            existing = read_existing(client, title, shard)
            index_rows = read_index_rows(client, title, shard)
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
    p = plan(shard, rows, registry, existing, today, now_iso, meter.budget, force, index_rows, st, log)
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
    # Index rows one by one (each part is one bound parameter, too big for a literal chunk), in
    # ref_index.IndexPlan order: parts, manifest (the switch), legacy row, stale parts.
    for op, key, body, h in (p["index"].order(shard) if p["index"] else []):
        if op == "put":
            _, w = client.query(title, INDEX_SQL, [key, body, h, now_iso])
        else:
            _, w = client.query(title, INDEX_DELETE_SQL, [key])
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
    for line in st.artifact_lines(a.shard):
        print(line)
    if st.featured.top:
        print("featured %s top: %s" % (a.shard, " | ".join(st.featured.top)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
