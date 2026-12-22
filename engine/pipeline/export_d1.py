"""Export serving rows to one D1-compatible SQL file (and optional SQLite db) per category.

    python3 -m pipeline.export_d1 <shards_dir> <out_dir> [--sqlite]
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import sqlite3
import sys
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators, audience, company_tags, jobmeta, lifecycle, roles, tech_field  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402
from categories.programme_enrich import is_placeholder  # noqa: E402
from pipeline.rowshape import scrub, to_standard  # noqa: E402

TABLE_SCHEMA = """CREATE TABLE IF NOT EXISTS opportunities (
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
  family TEXT, city TEXT,
  topics TEXT,
  tech INTEGER,
  last_confirmed TEXT, recheck_reason TEXT,
  audience TEXT, experience_required TEXT,
  scope TEXT,
  pay TEXT,
  company_tags TEXT
);
CREATE INDEX IF NOT EXISTS ix_deadline_checked ON opportunities(deadline, last_checked DESC);
CREATE INDEX IF NOT EXISTS ix_opens_coalesce ON opportunities(COALESCE(expected_opens, opens));
"""

# Full-text index, one row per opportunities row. Its columns are per DB: the programme DBs
# (TOPIC_DBS) also index ``topics`` (subject / field-of-study words, see ``topics_text``) so
# "computer science" finds a scholarship whose title does not say it. Jobs, internships and
# open source keep the five base columns (their rows have no topic text; a rebuild of their
# large indexes would cost tens of thousands of writes for nothing). FTS5 cannot add a column
# in place: a DB whose live index lacks a column is rebuilt once from its own rows
# (core.fts_migrate, sync_d1.migrate_fts); the declared columns are the schema marker.
FTS_TABLE = "opportunities_fts"
FTS_TOKENIZE = "tokenize='unicode61 remove_diacritics 2'"
FTS_BASE_COLUMNS = ("id", "title", "org", "location", "skills")
FTS_TOPIC_COLUMNS = FTS_BASE_COLUMNS + ("topics",)
TOPIC_DBS = ("fellowships", "scholarships", "grants", "research", "hackathons", "startup", "community")
TOPICS_MAX = 600  # indexed only, never served as text


def fts_columns(db: Optional[str]) -> tuple:
    """The FTS columns the DB ``db`` should have (``id`` first: core.fts_rowids reads it as c0)."""
    return FTS_TOPIC_COLUMNS if db in TOPIC_DBS else FTS_BASE_COLUMNS


def fts_create_sql(columns: Sequence[str], if_not_exists: bool = True) -> str:
    cols = ", ".join(c + " UNINDEXED" if c == "id" else c for c in columns)
    return "CREATE VIRTUAL TABLE %s%s USING fts5(%s, %s);" % (
        "IF NOT EXISTS " if if_not_exists else "", FTS_TABLE, cols, FTS_TOKENIZE)


def schema_for(db: Optional[str]) -> str:
    """The full serving schema of one DB (table, read indexes, its FTS columns)."""
    return TABLE_SCHEMA + "".join(sql + "\n" for _, sql in extra_indexes(db)) + fts_create_sql(fts_columns(db)) + "\n"


# Read indexes only some DBs carry: {db: ((name, CREATE INDEX IF NOT EXISTS ...), ...)}. A new DB
# gets them from schema_for; a live DB gets them once from sync_d1.migrate_indexes (budgeted,
# core.index_migrate), never from the API's deploy (xlake-frontend mcp/schema applies its
# indexes to every DB). Owner 2026-12-19: role searches without a country need
# (family, country, deadline, last_checked) in jobs and internships.
FAMILY_INDEX = "ix_family_country_deadline"
_FAMILY_INDEX_SQL = ("CREATE INDEX IF NOT EXISTS %s ON opportunities(family, country, deadline, last_checked DESC);"
                     % FAMILY_INDEX)
# Partial index of the jobs DB: only senior-and-above rows (roles.SENIOR_LEVELS), in the order a
# senior list is read. SQLite uses it only for a query that repeats its WHERE, so the API
# (xlake-frontend mcp/src/seniorIndex.ts) holds the same text. CREATE INDEX IF NOT EXISTS never
# changes a live index: a different WHERE needs a new index name.
SENIOR_INDEX = "ix_senior_country_deadline"
SENIOR_WHERE = " OR ".join("instr(level, '\"%s\"') > 0" % lv for lv in roles.SENIOR_LEVELS)
_SENIOR_INDEX_SQL = ("CREATE INDEX IF NOT EXISTS %s ON opportunities(country, deadline, last_checked DESC) WHERE %s;"
                     % (SENIOR_INDEX, SENIOR_WHERE))


def holds_senior(rec: Dict[str, Any]) -> bool:
    """Would SENIOR_INDEX hold this serving record? The same text test as SENIOR_WHERE; a
    record without ``level`` counts as held (the write estimate is then an upper bound)."""
    if "level" not in rec:
        return True
    level = rec["level"] or ""
    return any('"%s"' % lv in level for lv in roles.SENIOR_LEVELS)


# {partial index name: which records it holds} (core.d1_write_cost).
PARTIAL_ROWS = {SENIOR_INDEX: holds_senior}
EXTRA_INDEXES = {"jobs": ((FAMILY_INDEX, _FAMILY_INDEX_SQL), (SENIOR_INDEX, _SENIOR_INDEX_SQL)),
                 "internships": ((FAMILY_INDEX, _FAMILY_INDEX_SQL),)}


def extra_indexes(db: Optional[str]) -> tuple:
    return EXTRA_INDEXES.get(db or "", ())


# The base schema: no topic search, no extra indexes (tests and DBs of no particular kind).
SCHEMA = schema_for(None)

# Indexes no reader uses (the API walks ix_deadline_checked, ix_opens_coalesce and its own
# ix_country_deadline; the sync reads by ix_src_id). Every index costs one D1 row written per
# insert, and one per update that SETs one of its columns (core.d1_write_cost), so the sync
# drops these from older DBs (DROP INDEX writes 0 rows). Never re-create them.
UNUSED_INDEXES = ("ix_status_deadline", "ix_type_status", "ix_country", "ix_expected_opens", "ix_first_seen")
DROP_UNUSED_INDEXES = "\n".join("DROP INDEX IF EXISTS %s;" % n for n in UNUSED_INDEXES)

# Reference-site programme documents (pipeline.sync_ref_d1), in the scholarships,
# fellowships, research and grants DBs only. A separate projection: the
# ``opportunities`` table above (row shape v2) is not touched. ``doc`` is the JSON
# of ``reference_doc.reference_doc``; ``ref_index`` holds each category's list of
# ``reference_doc.index_entry`` as part rows plus a manifest (and the legacy single
# row while it fits), keyed under the category (``pipeline.ref_index``).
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
    "first_seen", "last_checked", "family", "city", "topics", "tech",
    "last_confirmed", "recheck_reason", "audience", "experience_required",
    "scope", "pay", "company_tags",
)
# Columns added after the first D1 schema (role facts of jobs and internships,
# core.roles; ``topics`` of programme rows): sync_d1 adds them to an existing table, and
# its row hash counts them only when set, so adding them rewrote no row that has none
# (programme rows have no role facts; jobs and internships have no topics). ``tech``
# (core.tech_field, 1/0) is set on programme and hackathon rows only: job and internship
# postings are tech by serving scope (owner decision 2026-12-13) and open-source
# contributions by nature, so their column stays NULL and adding it rewrote none of them.
# ``last_confirmed`` (lifecycle.last_confirmed, ISO) and ``recheck_reason`` (set on
# recheck_due rows only) came with the listed / recheck_due split (2026-12-18).
# recheck_reason counts in the row hash only when set, so it rewrites only rows whose
# status changes anyway; last_confirmed is left out of the hash like last_checked
# (sync_d1.HASH_EXCLUDED: it moves with every read) and is written with inserts, updates
# and touches, never by a write of its own.
# ``audience`` (core.audience kind: student, school, postdoc, experienced, unknown) and
# ``experience_required`` (the quoted official experienced-only sentence, else NULL) came
# with the audience rules (2026-12-19). Both are set on programme and hackathon rows only
# (like ``tech``); neither is indexed or searched, so a rewrite of a row for them costs one
# row written, and only programme rows are rewritten (once; jobs and internships keep NULL).
# ``scope`` (owner decision 2026-12-20): ``core.audience.INSTITUTION_SCOPES`` on a programme
# limited to one university's own current or incoming students (``core.university_portals``,
# university award databases), NULL on every other row (``scope_of``). Served are only the scopes
# in ``core.audience.SERVED_INSTITUTION_SCOPES`` (entrance awards; the rest: rule
# ``single_institution``); readers label them and rank them after programmes open to everyone. Unindexed and unsearched; only rows that carry an institution scope are rewritten (once).
ADDED_COLUMNS = ("family", "city", "topics", "tech", "last_confirmed", "recheck_reason",
                 "audience", "experience_required", "scope", "pay", "company_tags")
# ``pay`` (core.jobmeta.served_pay): one JSON object {min, max, currency, period} on job and
# internship rows whose employer's own posting states it, NULL on every other row. Neither
# indexed nor searched; only rows that state pay are rewritten (once).
# ``company_tags`` (core.company_tags): a JSON list ("startup", "yc") on job and internship rows of a company
# with official evidence, NULL on every other row. Neither indexed nor searched.
# SQL type of an added column (sync_d1.add_columns); TEXT when not named.
ADDED_COLUMN_TYPES = {"tech": "INTEGER"}
# Record types whose rows carry ``tech`` (publish_supabase.record_type).
TECH_RECORD_TYPES = ("programme", "hackathon")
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
        "topics": topics_text(row, s) if _TYPE_DB.get(s.get("type") or "") in TOPIC_DBS else None,
        "tech": tech_of(row, s),
        "scope": scope_of(row),
        "pay": pay_of(row, s),
        "company_tags": company_tags_of(row, s),
    })
    return {k: rec.get(k) for k in COLUMNS}


def tech_of(row: dict, std: Dict[str, Any]) -> Optional[int]:
    """1 / 0 for a programme or hackathon row (core.tech_field.row_tech), None for any other row."""
    if ps.record_type(row) not in TECH_RECORD_TYPES:
        return None
    return 1 if tech_field.row_tech(row, std) else 0


POSTING_RECORD_TYPES = ("job", "internship")


def pay_of(row: dict, std: Dict[str, Any]) -> Optional[str]:
    """The served ``pay`` JSON of a job or internship row (core.jobmeta.served_pay), else None."""
    if ps.record_type(row) not in POSTING_RECORD_TYPES:
        return None
    pay = jobmeta.served_pay(row, std.get("country"))
    return _json(pay) if pay else None


def company_tags_of(row: dict, std: Dict[str, Any]) -> Optional[str]:
    """The company labels of a job or internship row (core.company_tags), else None."""
    if ps.record_type(row) not in POSTING_RECORD_TYPES:
        return None
    found = company_tags.row_tags(row, std.get("org"))
    return _json(found) if found else None


def scope_of(row: dict) -> Optional[str]:
    """The served ``scope`` of a programme row limited to one institution's own students
    (``core.audience.INSTITUTION_SCOPES``); None for every other row (open programmes, postings,
    hackathons, contributions), so a row without one keeps its hash."""
    if ps.record_type(row) != "programme":
        return None
    value = audience.scope_of(row)
    return value if value in audience.INSTITUTION_SCOPES else None


SUBJECTS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "subjects.json")


@functools.lru_cache(maxsize=1)
def curated_subjects() -> Dict[str, List[str]]:
    """Subjects a programme's official page names where its description does not (config/subjects.json)."""
    with open(SUBJECTS_PATH, encoding="utf-8") as handle:
        return {k: v for k, v in json.load(handle).items() if isinstance(v, list)}


def topics_text(row: dict, std: Dict[str, Any]) -> Optional[str]:
    """Words a search for a subject should find a programme by: its eligibility text (already
    served as ``eligibility.other``), the official page's short description and any stated
    themes or tracks (hackathons), and curated subjects. Otherwise only text the row already holds, scrubbed (no emails or
    phones), parts deduplicated, at most TOPICS_MAX characters. Indexed in the FTS table,
    never shown, so it carries no long copy. None when the row has none."""
    elig = (std.get("eligibility") or {}).get("other")
    subjects = ", ".join(curated_subjects().get(row.get("programme_id")) or [])  # first: never cut off
    parts = [subjects, elig, scrub(row.get("description"))]
    for key in ("themes", "tracks"):
        vals = row.get(key)
        if isinstance(vals, list):
            parts.append(scrub(", ".join(str(v) for v in vals if isinstance(v, str) and v.strip())))
    out: List[str] = []
    seen: set = set()
    for p in parts:
        if not p or is_placeholder(p) or p.casefold() in seen:
            continue
        seen.add(p.casefold())
        out.append(p)
    text = " | ".join(out)[:TOPICS_MAX].rstrip()
    return text or None


def route(rows: Iterable[dict],
          report: Optional[Dict[str, Counter]] = None,
          rollout_ids: Optional[set] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Serving rows -> {db_name: [records]}, deduped by id (latest last_checked wins).

    ``rollout_ids`` is filled with the ids of jobs served through the job-level rollout.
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
        if rollout_ids is not None and ps.rollout_job(r):
            rollout_ids.add(rec["id"])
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
            if any(r.get("tech") is not None for r in recs):
                c["served_tech"] += sum(1 for r in recs if r.get("tech") == 1)
    return out


def format_report(report: Dict[str, Counter], prefix: str = "") -> List[str]:
    """One line per database: served vs withheld (by reason)."""
    lines = []
    for name in DB_NAMES:
        c = report.get(name)
        if not c:
            continue
        withheld = " ".join("%s=%d" % (k, v) for k, v in sorted(c.items())
                            if k not in ("served", "served_official_over_aggregator", "served_tech"))
        tech = " tech=%d (%d%%)" % (c["served_tech"], round(100 * c["served_tech"] / c["served"])) \
            if "served_tech" in c and c["served"] else ""
        lines.append("%sserving %s: served=%d%s (official link over an aggregator listing=%d) withheld: %s" % (
            prefix, name, c["served"], tech, c["served_official_over_aggregator"], withheld or "none"))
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


def build_sql(recs: List[Dict[str, Any]], db: Optional[str] = None) -> str:
    fts = fts_columns(db)
    parts = [schema_for(db), "DELETE FROM opportunities;", "DELETE FROM opportunities_fts;"]
    parts += _chunks(["(%s)" % ", ".join(lit(r[c]) for c in COLUMNS) for r in recs],
                     "INSERT INTO opportunities (%s) VALUES\n" % ", ".join(COLUMNS))
    parts += _chunks(["(%s)" % ", ".join(lit(r["id"] if c == "id" else _fts_text(r, c))
                                         for c in fts) for r in recs],
                     "INSERT INTO opportunities_fts (%s) VALUES\n" % ", ".join(fts))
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
        sql = build_sql(recs, name)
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
