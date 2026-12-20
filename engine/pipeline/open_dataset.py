"""Open dataset export: every served programme's name, organiser, category, country and official link.

    python3 -m pipeline.open_dataset --out DIR [--from-store | --shards DIR [--slugs DIR]] [--today YYYY-MM-DD]

Writes ``xlake-db.csv``, ``xlake-db.json`` (a list of the same rows) and ``metadata.json``
into ``DIR``. Nothing is published: the command only writes files.

Every row comes from a category's directory entries (``pipeline.ref_directory``), so the dataset and the site's
directory pages never disagree: ``--from-store`` (default) reads the stored directory rows
(``<cat>/directory/<n>`` in each reference category's serving DB, read only); ``--shards`` builds the same
entries offline from local lake shards (and their slug registries for page links). ``build`` is the pure part.

Columns (``COLUMNS``), nothing else: ``name, organiser, category, country, official_url, xlake_url``.
``category`` is the site's category path (``SITE_PATH``); ``xlake_url`` is
``https://xlake.site/<category>/<slug>`` when the programme has a reference page, else empty. No deadlines,
statuses, quotes or summaries. Licence: ``LICENCE`` (the live API stays under its own terms).
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import lifecycle, shards  # noqa: E402
from pipeline import ref_directory  # noqa: E402
from pipeline import reference_doc as rd  # noqa: E402

COLUMNS = ("name", "organiser", "category", "country", "official_url", "xlake_url")
SITE = "https://xlake.site"
# Reference shard -> the site's category path (xlake-frontend worker/lib/ref.ts CATEGORIES).
SITE_PATH = {
    "scholarships": "scholarships", "fellowships": "fellowships", "research": "research", "grants": "grants",
    "internship_programmes": "internships", "hackathons": "hackathons", "open_source": "open-source",
    "startup": "startups", "community": "communities",
}
LICENCE = "CC BY 4.0 — Data by Xlake (xlake.site)"
CSV_NAME, JSON_NAME, META_NAME = "xlake-db.csv", "xlake-db.json", "metadata.json"


def row(shard: str, e: Dict[str, Any]) -> Dict[str, str]:
    """One dataset row of a directory entry: exactly ``COLUMNS``, strings ('' for none)."""
    path = SITE_PATH[shard]
    slug = e.get("slug")
    return {"name": str(e.get("name") or ""), "organiser": str(e.get("org") or ""), "category": path,
            "country": str(e.get("country") or ""), "official_url": str(e.get("url") or ""),
            "xlake_url": "%s/%s/%s" % (SITE, path, slug) if slug else ""}


def build(directories: Dict[str, List[Dict[str, Any]]], generated: str) -> Tuple[List[Dict[str, str]], Dict[str, Any]]:
    """(rows, metadata) of ``directories`` ({reference shard: directory entries}), in ``SITE_PATH`` order, each
    category's rows in directory order."""
    rows: List[Dict[str, str]] = []
    counts: Dict[str, int] = {}
    for shard in SITE_PATH:
        # Open programmes only: an award for one university's own entrants or students (``own``) stays in the API
        # and the site's directory, not in the open file (owner decision 2026-12-20).
        mine = [row(shard, e) for e in directories.get(shard) or ()
                if e.get("name") and e.get("url") and not e.get("own")]
        counts[SITE_PATH[shard]] = len(mine)
        rows += mine
    meta = {"generated": generated, "rows": len(rows), "rows_per_category": counts, "columns": list(COLUMNS),
            "licence": LICENCE, "source": SITE}
    return rows, meta


def to_csv(rows: Iterable[Dict[str, str]]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: r[k] for k in COLUMNS})
    return buf.getvalue()


def to_json(rows: Iterable[Dict[str, str]]) -> str:
    """A JSON list, one row per line."""
    return "[\n" + ",\n".join(json.dumps({k: r[k] for k in COLUMNS}, ensure_ascii=False) for r in rows) + "\n]\n"


def write(out_dir: str, rows: List[Dict[str, str]], meta: Dict[str, Any]) -> List[str]:
    os.makedirs(out_dir, exist_ok=True)
    paths = [os.path.join(out_dir, n) for n in (CSV_NAME, JSON_NAME, META_NAME)]
    for p, text in zip(paths, (to_csv(rows), to_json(rows),
                               json.dumps(meta, ensure_ascii=False, indent=2) + "\n")):
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    return paths


# --------------------------------------------------------------------------- #
# Sources of directory entries
# --------------------------------------------------------------------------- #
def from_rows(shard: str, rows: List[dict], registry: Any, today: date) -> List[Dict[str, Any]]:
    """A category's directory entries built offline from its lake rows, as a live sync builds them (page slugs
    from the docs the slug registry gives)."""
    rows = [r for r in lifecycle.migrate_rows(rows) if isinstance(r, dict)]
    docs = rd.docs_for(rows, today, rd.registry_ids(registry))
    slugs = ref_directory.page_slugs({"id": d["id"], "slug": d["slug"], "title": d.get("title"), "state": d["state"],
                                      "withheld": d.get("noindex_reason") == "withheld"} for d in docs)
    return ref_directory.entries(ref_directory.served_records(rows), slugs)


def from_store(client, shard: str) -> Optional[List[Dict[str, Any]]]:
    """The stored directory of a category (its pages in order), or None when it has none or a page is missing."""
    from pipeline import sync_ref_d1 as sr
    title = sr.ref_db(shard)
    lo = shard + "/directory/"
    rows, _ = client.query(title, "SELECT category, doc FROM ref_index WHERE category = ? OR "
                                  "(category >= ? AND category < ?)", [ref_directory.meta_key(shard), lo, lo + "~"])
    by_key = {r["category"]: r.get("doc") for r in rows}
    try:
        meta = json.loads(by_key.get(ref_directory.meta_key(shard)) or "null")
    except ValueError:
        meta = None
    if not isinstance(meta, dict) or not isinstance(meta.get("pages"), int):
        return None
    out: List[Dict[str, Any]] = []
    for n in range(1, meta["pages"] + 1):
        page, items = ref_directory.parse_page(by_key.get(ref_directory.page_key(shard, n)))
        if page != n:
            return None
        out += items
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--from-store", action="store_true", help="read the stored directory rows (default)")
    src.add_argument("--shards", help="build from local lake shards in this directory")
    ap.add_argument("--slugs", default=shards.SLUGS_DIR, help="slug registries for --shards")
    ap.add_argument("--today", default=None, help="YYYY-MM-DD (default: today, UTC)")
    a = ap.parse_args(argv)
    today = date.fromisoformat(a.today) if a.today else datetime.now(timezone.utc).date()
    directories: Dict[str, List[Dict[str, Any]]] = {}
    if a.shards:
        for shard in SITE_PATH:
            rows = shards.load_shard(shard, a.shards)
            if rows is None:
                print("open dataset: no shard %s in %s" % (shard, a.shards))
                continue
            directories[shard] = from_rows(shard, rows, shards.load_slugs(shard, a.slugs), today)
    else:
        from pipeline import store
        client = store.client_from_env()
        if client is None:
            print("::error::open dataset: no CLOUDFLARE_API_TOKEN or TURSO_TOKEN for --from-store")
            return 1
        for shard in SITE_PATH:
            got = from_store(client, shard)
            if got is None:
                print("::warning::open dataset: no complete stored directory for %s" % shard)
                continue
            directories[shard] = got
    missing = [s for s in SITE_PATH if not directories.get(s)]
    if missing:  # a category with 0 rows is a failed read: never write a dataset that silently lost one
        print("::error::open dataset: no rows for %s; nothing written" % ", ".join(missing))
        return 1
    rows, meta = build(directories, today.isoformat())
    for p in write(a.out, rows, meta):
        print("wrote %s" % p)
    per = " ".join("%s=%d" % kv for kv in meta["rows_per_category"].items())
    print("open dataset: rows=%d %s" % (meta["rows"], per))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
