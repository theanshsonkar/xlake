"""Serving preview: what would the CURRENT lake shard(s) serve under THIS branch's code?

A category dry run re-runs the whole collector (~20 min). Most rule and projection
changes (serving rules, quality gate, row shape, D1/Supabase mapping) do not need a
crawl: they only change what today's shard projects to. This reads the shard(s) that
are already restored under data/lake/shards/ and runs the existing projections
READ-ONLY, then prints the difference a live sync/publish would make:

  D1        served and withheld-by-reason per database (export_d1.route), plus the
            sync plan against live D1 (sync_d1.sync in dry-run: insert/update/touch/
            delete with the removal-guard split, delete-guard warnings). Skipped with a note without a Cloudflare token.
  Supabase  rows build_serving would upsert, dropped by reason, and (with credentials)
            how many existing live rows would be soft-retired and whether the retire
            guard would trip. Skipped with a note without credentials.

Never writes to S3, D1, Supabase or git: clients are wrapped so only reads can pass.
Writes <out-dir>/preview.json and, when $GITHUB_STEP_SUMMARY is set, a markdown summary.

    python3 -m pipeline.preview --shard hackathons [--sample 5]
    python3 -m pipeline.preview --all
CI: .github/workflows/preview.yml.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from collections import Counter
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import backends, lifecycle, shards  # noqa: E402
from core.paths import DATA_ROOT  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402
from pipeline import store, sync_d1  # noqa: E402

DEFAULT_OUT_DIR = os.path.join(DATA_ROOT, "preview")
_GATE_META = ("served", "served_official_over_aggregator")


class ReadOnlyD1:
    """Passes only SELECT statements to a D1 client; anything else is a bug here."""

    def __init__(self, client):
        self._c = client

    def backend(self, db: str) -> str:
        """The wrapped client's store for ``db`` (budgets and ledger keys follow it)."""
        return backends.of(self._c, db)

    def query(self, db: str, sql: str, params: Optional[list] = None):
        if not sql.lstrip().upper().startswith("SELECT"):
            raise RuntimeError("preview is read-only; refused D1 statement: %s" % sql[:60])
        return self._c.query(db, sql, params)


class ReadOnlySupabase:
    """Exposes only the read calls the preview needs."""

    def __init__(self, client):
        self._c = client

    def fetch_all_ids(self, scopes=None):
        return self._c.fetch_all_ids(scopes)

    def fetch_job_ids(self, shard: str):
        return self._c.fetch_job_ids(shard)

    def fetch_foreign_programmes(self, categories):
        return self._c.fetch_foreign_programmes(categories)


def d1_client_from_env():
    """-> (client|None, note). The serving store as the syncs see it (pipeline.store: D1,
    or Turso for the DBs in XLAKE_TURSO_DBS), read-only. A Turso DB without its token is
    an error, never a silent D1 read (pipeline.store)."""
    client = store.client_from_env()
    if client is None:
        return None, "no usable CLOUDFLARE_API_TOKEN or TURSO_TOKEN: store plan skipped (gate counts still shown)"
    return ReadOnlyD1(client), ""


def supabase_client_from_env():
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_KEY")
    if not (url and key):
        return None, "SUPABASE_URL / SUPABASE_SERVICE_KEY not set: would-retire skipped (build counts still shown)"
    return ReadOnlySupabase(ps.Supabase(url, key)), ""


def _gate_json(gate: Dict[str, Counter]) -> Dict[str, Dict[str, Any]]:
    out = {}
    for db, c in gate.items():
        out[db] = {"served": c.get("served", 0),
                   "served_official_over_aggregator": c.get("served_official_over_aggregator", 0),
                   "withheld": {k: v for k, v in sorted(c.items()) if k not in _GATE_META}}
    return out


def preview_d1(shard: str, rows: List[dict], client, no_client_note: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": "ok", "note": "", "gate": {}, "plan": [], "counts": {}, "warnings": []}
    buf = io.StringIO()
    st = sync_d1.Stats()
    try:
        with contextlib.redirect_stdout(buf):
            sync_d1.sync(shard, client, dry_run=True, rows=rows, stats=st, log=lambda *_: None)
    except Exception as e:  # noqa: BLE001  a bad D1 read must not hide the other half
        out["status"], out["note"] = "error", "D1 read failed: %s" % e
    out["gate"] = _gate_json(st.gate)
    out["rows_read"] = st.rows_read  # billed D1 reads of this preview (free plan: 5M/day, whole account)
    out["warnings"] = [ln.replace("::warning::", "").strip() for ln in buf.getvalue().splitlines()
                       if "warning" in ln]
    if client is None:
        out["status"], out["note"] = "skipped", no_client_note or "no D1 client"
    elif out["status"] == "ok":
        out["plan"] = list(st.plan)
        out["counts"] = dict(st.c)
        if not st.plan:
            out["note"] = "shard serves 0 rows: treated as a failed read, nothing planned"
    return out


def preview_supabase(shard: str, rows: List[dict], client, no_client_note: str = "",
                     sample: int = 3) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": "ok", "note": "", "would_upsert": 0, "dropped": {},
                           "samples": {}, "existing": None, "would_retire": None, "guard": "",
                           "retire_split": ""}
    job = shards.is_job_shard(shard)
    scopes = None if job else shards.SHARD_SCOPES[shard]
    foreign: list = []
    if client is not None and scopes and any(t == "programme" for t, _ in scopes):
        try:
            foreign = client.fetch_foreign_programmes({c for t, c in scopes if t == "programme"})
        except Exception as e:  # noqa: BLE001
            out["note"] = "cross-category dedupe skipped: %s" % e
    dropped: Dict[str, str] = {}
    with contextlib.redirect_stdout(io.StringIO()):
        mapped = ps.build_serving(rows, shard, foreign, dropped)
    out["would_upsert"] = len(mapped)
    by_reason = Counter(w.split(":")[0] for w in dropped.values())
    out["dropped"] = dict(sorted(by_reason.items()))
    for rid, why in sorted(dropped.items()):
        bucket = out["samples"].setdefault(why.split(":")[0], [])
        if len(bucket) < sample:
            bucket.append(rid)
    if client is None:
        out["status"] = "skipped"
        out["note"] = no_client_note or "no Supabase client"
        return out
    try:
        existing = client.fetch_job_ids(shard) if job else client.fetch_all_ids(scopes)
        serving_ids = {m["id"] for m in mapped}
        explained = ps.explain_unserved(rows, shard, serving_ids, dropped)
        to_retire, _ = ps.plan_retire(existing, serving_ids, shard, True, explained)
        _, guard = ps.plan_retire(existing, serving_ids, shard, False, explained)
        out.update(existing=len(existing), would_retire=len(to_retire), guard=guard or "",
                   retire_split=ps.retire_split(existing, to_retire, explained, bool(guard)))
    except Exception as e:  # noqa: BLE001
        out["status"], out["note"] = "error", "Supabase read failed: %s" % e
    return out


def preview_shard(shard: str, rows: Optional[List[dict]], d1=None, d1_note: str = "",
                  sb=None, sb_note: str = "", sample: int = 3) -> Dict[str, Any]:
    if rows is None:
        return {"shard": shard, "rows": None, "note": "shard file not found locally (restore it from S3 first)"}
    rows = lifecycle.migrate_rows(rows)  # load_shard already migrates; rows handed in directly too
    return {"shard": shard, "rows": len(rows), "note": "",
            "d1": preview_d1(shard, rows, d1, d1_note),
            "supabase": preview_supabase(shard, rows, sb, sb_note, sample)}


def _wd(d: Dict[str, int]) -> str:
    return ", ".join("%s=%d" % kv for kv in d.items()) or "none"


def render_text(results: List[Dict[str, Any]]) -> List[str]:
    lines: List[str] = []
    for r in results:
        lines.append("== %s: %s rows" % (r["shard"], "?" if r["rows"] is None else r["rows"]))
        if r["note"]:
            lines.append("  " + r["note"])
            continue
        d1, sb = r["d1"], r["supabase"]
        for db, g in d1["gate"].items():
            lines.append("  D1 %-11s served=%d withheld: %s" % (db, g["served"], _wd(g["withheld"])))
        if d1["status"] == "ok":
            for p in d1["plan"]:
                lines.append("  D1 plan %-11s existing=%d current=%d -> insert=%d update=%d claim=%d touch=%d delete=%d"
                             " [%s]"
                             % (p["db"], p["existing"], p["current"], p["insert"], p["update"],
                                p["claim"], p["touch"], p["delete"], p["delete_split"]))
        for w in d1["warnings"]:
            lines.append("  D1 GUARD: " + w)
        if d1["status"] == "ok":
            for p in d1["plan"]:
                for kind, items in (p.get("guarded_sample") or {}).items():
                    lines.append("  D1 guarded e.g. %s %s: %s" % (p["db"], kind, "; ".join(items)))
        if d1["note"]:
            lines.append("  D1 note: " + d1["note"])
        if d1.get("rows_read"):
            lines.append("  D1 rows_read=%d" % d1["rows_read"])
        lines.append("  Supabase would-upsert=%d dropped: %s" % (sb["would_upsert"], _wd(sb["dropped"])))
        if sb["would_retire"] is not None:
            lines.append("  Supabase existing=%d would-retire=%d [%s]"
                         % (sb["existing"], sb["would_retire"], sb["retire_split"]))
        if sb["guard"]:
            lines.append("  Supabase GUARD: " + sb["guard"])
        if sb["note"]:
            lines.append("  Supabase note: " + sb["note"])
        for reason, ids in sb["samples"].items():
            lines.append("  e.g. %s: %s" % (reason, ", ".join(ids)))
    return lines


def render_markdown(results: List[Dict[str, Any]]) -> str:
    out = ["## Serving preview (read-only, nothing written)", "",
           "| shard | rows | D1 served | D1 withheld | D1 ins/upd/del | SB upsert | SB dropped | SB retire |",
           "|---|---|---|---|---|---|---|---|"]
    notes: List[str] = []
    for r in results:
        if r["note"]:
            out.append("| %s | - | %s |  |  |  |  |  |" % (r["shard"], r["note"]))
            continue
        d1, sb = r["d1"], r["supabase"]
        served = sum(g["served"] for g in d1["gate"].values())
        withheld: Counter = Counter()
        for g in d1["gate"].values():
            withheld.update(g["withheld"])
        plan = "n/a"
        if d1["plan"]:
            plan = "%d/%d/%d" % (sum(p["insert"] for p in d1["plan"]), sum(p["update"] for p in d1["plan"]),
                                 sum(p["delete"] for p in d1["plan"]))
        retire = "n/a" if sb["would_retire"] is None else "%d of %d" % (sb["would_retire"], sb["existing"])
        out.append("| %s | %d | %d | %s | %s | %d | %s | %s |" % (
            r["shard"], r["rows"], served, _wd(dict(withheld)), plan, sb["would_upsert"],
            _wd(sb["dropped"]), retire))
        notes += ["- %s D1 guard: %s" % (r["shard"], w) for w in d1["warnings"]]
        if sb["guard"]:
            notes.append("- %s Supabase guard: %s" % (r["shard"], sb["guard"]))
        notes += ["- %s %s: %s" % (r["shard"], k, v["note"]) for k, v in (("D1", d1), ("Supabase", sb)) if v["note"]]
    if notes:
        out += ["", *notes]
    return "\n".join(out) + "\n"


def run(names: List[str], shards_dir: str, d1, d1_note: str, sb, sb_note: str, sample: int) -> List[Dict[str, Any]]:
    return [preview_shard(n, shards.load_shard(n, shards_dir), d1, d1_note, sb, sb_note, sample) for n in names]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--shard", choices=list(shards.ALL_SHARDS))
    g.add_argument("--all", action="store_true", help="every shard present under --shards-dir")
    ap.add_argument("--sample", type=int, default=3, help="example ids listed per withheld reason")
    ap.add_argument("--shards-dir", default=shards.SHARDS_DIR)
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    ap.add_argument("--no-d1", action="store_true")
    ap.add_argument("--no-supabase", action="store_true")
    a = ap.parse_args(argv)

    names = [a.shard] if a.shard else [n for n in shards.ALL_SHARDS
                                       if os.path.exists(shards.shard_path(n, a.shards_dir))]
    try:
        d1, d1_note = (None, "skipped (--no-d1)") if a.no_d1 else d1_client_from_env()
    except backends.ConfigError as e:
        print("::error::preview: %s" % e)
        return 1
    sb, sb_note = (None, "skipped (--no-supabase)") if a.no_supabase else supabase_client_from_env()
    results = run(names, a.shards_dir, d1, d1_note, sb, sb_note, a.sample)

    for line in render_text(results):
        print(line)
    os.makedirs(a.out_dir, exist_ok=True)
    with open(os.path.join(a.out_dir, "preview.json"), "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2, ensure_ascii=False, default=str)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(render_markdown(results))
    return 0 if results and all(r["rows"] is not None for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
