"""Export serving rows to one D1-compatible SQL file (and optional SQLite db) per category.

    python3 -m pipeline.export_d1 <shards_dir> <out_dir> [--sqlite]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators, lifecycle  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402
from pipeline.rowshape import to_standard  # noqa: E402

SCHEMA = """CREATE TABLE IF NOT EXISTS opportunities (
  id TEXT PRIMARY KEY, type TEXT NOT NULL, title TEXT NOT NULL, org TEXT, logo TEXT,
  url TEXT NOT NULL, apply_url TEXT, status TEXT NOT NULL,
  deadline TEXT, opens TEXT, posted_at TEXT, last_deadline TEXT, next_cycle TEXT,
  expected_opens TEXT, expected_deadline TEXT,
  eligibility TEXT,
  level TEXT,
  skills TEXT,
  location TEXT, country TEXT, workplace TEXT,
  funding TEXT, funding_amount REAL, currency TEXT, duration TEXT, cost_to_apply TEXT,
  proof_quote TEXT, proof_url TEXT, proof_kind TEXT,
  first_seen TEXT, last_checked TEXT,
  family TEXT, city TEXT
);
CREATE INDEX IF NOT EXISTS ix_deadline_checked ON opportunities(deadline, last_checked DESC);
CREATE INDEX IF NOT EXISTS ix_opens_coalesce ON opportunities(COALESCE(expected_opens, opens));
CREATE VIRTUAL TABLE IF NOT EXISTS opportunities_fts USING fts5(id UNINDEXED, title, org, location, skills, tokenize='unicode61 remove_diacritics 2');
"""

# Indexes no reader uses (the API walks ix_deadline_checked, ix_opens_coalesce and its own
# ix_country_deadline; the sync reads by ix_src_id). Every index costs one D1 row written per
# insert, and one per update that SETs one of its columns (core.d1_write_cost), so the sync
# drops these from older DBs (DROP INDEX writes 0 rows). Never re-create them.
UNUSED_INDEXES = ("ix_status_deadline", "ix_type_status", "ix_country", "ix_expected_opens", "ix_first_seen")
DROP_UNUSED_INDEXES = "\n".join("DROP INDEX IF EXISTS %s;" % n for n in UNUSED_INDEXES)

# Reference-site programme documents (pipeline.sync_ref_d1), in the scholarships,
# fellowships, research and grants DBs only. A separate projection: the
# ``opportunities`` table above (row shape v2) is not touched. ``doc`` is the JSON
# of ``reference_doc.reference_doc``; ``ref_index`` holds one row per category whose
# ``doc`` is the JSON list of ``reference_doc.index_entry``.
REF_SCHEMA = """CREATE TABLE IF NOT EXISTS programme_ref (
  slug TEXT PRIMARY KEY, id TEXT UNIQUE, category TEXT, state TEXT, indexable INTEGER,
  doc TEXT, doc_hash TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS ref_index (
  category TEXT PRIMARY KEY, doc TEXT, doc_hash TEXT, updated_at TEXT
);
"""

COLUMNS = (
    "id", "type", "title", "org", "logo", "url", "apply_url", "status",
    "deadline", "opens", "posted_at", "last_deadline", "next_cycle",
    "expected_opens", "expected_deadline", "eligibility", "level", "skills",
    "location", "country", "workplace", "funding", "funding_amount", "currency",
    "duration", "cost_to_apply", "proof_quote", "proof_url", "proof_kind",
    "first_seen", "last_checked", "family", "city",
)
# Columns added after the first D1 schema (role facts of jobs and internships,
# core.roles): sync_d1 adds them to an existing table, and its row hash counts them
# only when set, so adding them rewrote no row that has none (programme rows).
ADDED_COLUMNS = ("family", "city")
FTS_COLUMNS = ("id", "title", "org", "location", "skills")
BATCH = 100
MAX_STMT_BYTES = 90_000

DB_NAMES = ("jobs", "internships", "fellowships", "scholarships", "grants", "research",
            "hackathons", "open_source", "startup", "community")
_TYPE_DB = {"job": "jobs", "internship": "internships", "fellowship": "fellowships",
            "scholarship": "scholarships", "grant": "grants", "research": "research",
            "hackathon": "hackathons", "open_source": "open_source",
            "startup": "startup", "community": "community"}


def _json(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def to_record(row: dict) -> Optional[Dict[str, Any]]:
    s = to_standard(row)
    if not s.get("type") or not s.get("id") or not s.get("title") or not s.get("url"):
        return None
    proof = s.get("proof") or {}
    rec = {k: s.get(k) for k in COLUMNS if k in s}
    rec.update({
        "eligibility": _json(s.get("eligibility") or {}),
        "level": _json(s.get("level") or []),
        "skills": _json(s.get("skills") or []),
        "proof_quote": proof.get("quote"), "proof_url": proof.get("url"),
        "proof_kind": proof.get("kind"),
        "expected_opens": row.get("expected_opens"),
        "expected_deadline": row.get("expected_deadline"),
        "first_seen": row.get("first_seen"),
    })
    return {k: rec.get(k) for k in COLUMNS}


def route(rows: Iterable[dict],
          report: Optional[Dict[str, Counter]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Serving rows -> {db_name: [records]}, deduped by id (latest last_checked wins).

    ``report`` ({db_name: Counter}) is filled with ``served``, ``served_official_over_aggregator``
    (listed on an aggregator, served with the row's official link) and, per quality-gate reason,
    the serving-eligible rows withheld (e.g. ``aggregator_only``: no official link). Rows
    pass through ``lifecycle.migrate`` first (a pre-phase-4 shard is read as it was served)."""
    rows = lifecycle.migrate_rows([dict(r) for r in rows if isinstance(r, dict)])
    best: Dict[str, Dict[str, Any]] = {}
    listed: set = set()
    for r in rows:
        # Same decision as the Supabase publish: serving-eligible AND passes the quality gate.
        if not ps.is_serving(r):
            continue
        why = ps.quality_reason(r)
        if why:
            if report is not None:
                name = _TYPE_DB.get(to_standard(r).get("type") or "")
                if name:
                    report.setdefault(name, Counter())[why] += 1
            continue
        rec = to_record(r)
        if rec is None:
            continue
        if any(aggregators.is_aggregator_url(u) for u in aggregators.row_links(r)):
            listed.add(rec["id"])
        old = best.get(rec["id"])
        if old is None or (rec["last_checked"] or "") >= (old["last_checked"] or ""):
            best[rec["id"]] = rec
    out: Dict[str, List[Dict[str, Any]]] = {n: [] for n in DB_NAMES}
    for rec in best.values():
        name = _TYPE_DB.get(rec["type"])
        if name:
            out[name].append(rec)
    for name, recs in out.items():
        recs.sort(key=lambda r: r["id"])
        if report is not None and recs:
            c = report.setdefault(name, Counter())
            c["served"] += len(recs)
            c["served_official_over_aggregator"] += sum(1 for r in recs if r["id"] in listed)
    return out


def format_report(report: Dict[str, Counter], prefix: str = "") -> List[str]:
    """One line per database: served vs withheld (by reason)."""
    lines = []
    for name in DB_NAMES:
        c = report.get(name)
        if not c:
            continue
        withheld = " ".join("%s=%d" % (k, v) for k, v in sorted(c.items())
                            if k not in ("served", "served_official_over_aggregator"))
        lines.append("%sserving %s: served=%d (official link over an aggregator listing=%d) withheld: %s" % (
            prefix, name, c["served"], c["served_official_over_aggregator"], withheld or "none"))
    return lines


def lit(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''").replace("\x00", "") + "'"


def _fts_text(rec: Dict[str, Any], col: str) -> Optional[str]:
    v = rec.get(col)
    if col == "skills" and v:
        try:
            v = " ".join(json.loads(v))
        except ValueError:
            pass
    return v


def _chunks(values: List[str], head: str) -> List[str]:
    """Group VALUES tuples into INSERT statements of at most MAX_STMT_BYTES
    (D1 rejects statements over ~100 KB with SQLITE_TOOBIG) and BATCH rows."""
    out, cur, size = [], [], len(head)
    for v in values:
        n = len(v.encode("utf-8")) + 2
        if cur and (size + n > MAX_STMT_BYTES or len(cur) >= BATCH):
            out.append(head + ",\n".join(cur) + ";")
            cur, size = [], len(head)
        cur.append(v)
        size += n
    if cur:
        out.append(head + ",\n".join(cur) + ";")
    return out


def build_sql(recs: List[Dict[str, Any]]) -> str:
    parts = [SCHEMA, "DELETE FROM opportunities;", "DELETE FROM opportunities_fts;"]
    parts += _chunks(["(%s)" % ", ".join(lit(r[c]) for c in COLUMNS) for r in recs],
                     "INSERT INTO opportunities (%s) VALUES\n" % ", ".join(COLUMNS))
    parts += _chunks(["(%s)" % ", ".join(lit(r["id"] if c == "id" else _fts_text(r, c))
                                         for c in FTS_COLUMNS) for r in recs],
                     "INSERT INTO opportunities_fts (%s) VALUES\n" % ", ".join(FTS_COLUMNS))
    return "\n".join(parts) + "\n"


def load_rows(shards_dir: str) -> List[dict]:
    rows: List[dict] = []
    for fn in sorted(os.listdir(shards_dir)):
        if not fn.endswith(".json"):
            continue
        with open(os.path.join(shards_dir, fn), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data = data.get("rows") or data.get("opportunities") or []
        rows.extend(lifecycle.migrate_rows([x for x in data if isinstance(x, dict)]))
    return rows


def export(shards_dir: str, out_dir: str, sqlite: bool = False) -> Dict[str, Dict[str, Any]]:
    os.makedirs(out_dir, exist_ok=True)
    gate: Dict[str, Counter] = {}
    routed = route(load_rows(shards_dir), report=gate)
    report: Dict[str, Dict[str, Any]] = {}
    for name, recs in routed.items():
        sql = build_sql(recs)
        path = os.path.join(out_dir, name + ".sql")
        with open(path, "w", encoding="utf-8") as f:
            f.write(sql)
        if sqlite:
            dbp = os.path.join(out_dir, name + ".db")
            if os.path.exists(dbp):
                os.remove(dbp)
            con = sqlite3.connect(dbp)
            con.executescript(sql)
            con.commit()
            con.close()
        report[name] = {"rows": len(recs), "bytes": os.path.getsize(path),
                        "status": dict(Counter(r["status"] for r in recs))}
    for line in format_report(gate):
        print(line)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("shards_dir")
    ap.add_argument("out_dir")
    ap.add_argument("--sqlite", action="store_true", help="also write <out>/<name>.db")
    a = ap.parse_args(argv)
    for name, r in export(a.shards_dir, a.out_dir, a.sqlite).items():
        print("%-12s rows=%-6d size=%-9d status=%s" % (name, r["rows"], r["bytes"], r["status"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
