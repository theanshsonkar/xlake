"""Read-only preview of reference-site programme docs per category.

    python3 -m pipeline.reference_preview <shards_dir> [--today YYYY-MM-DD] [--samples 3]

Reads ``<category>.json`` shards for ``reference_doc.CATEGORIES`` and prints, per
category: lake rows, docs, indexable docs, the most common noindex reasons and a
few sample docs as JSON. Writes nothing.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import date
from typing import List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import shards  # noqa: E402
from pipeline import reference_doc as rd  # noqa: E402


def samples(docs: List[dict], n: int) -> List[dict]:
    """Indexable docs with varied states (predicted, closed, open, upcoming first)."""
    pool = [d for d in docs if d["indexable"]] or docs
    picks: List[dict] = []
    for want in (lambda d: d["predicted"], lambda d: d["state"] == "closed",
                 lambda d: d["state"] == "open", lambda d: d["state"] == "upcoming"):
        hit = next((d for d in pool if want(d) and d not in picks), None)
        if hit and len(picks) < n:
            picks.append(hit)
    picks += [d for d in pool if d not in picks][:n - len(picks)]
    return picks


def preview(rows: List[dict], today: date):
    docs = rd.docs_for(rows, today)
    reasons = Counter(d["noindex_reason"] for d in docs if not d["indexable"])
    return docs, reasons


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("shards_dir")
    ap.add_argument("--today", default=None)
    ap.add_argument("--samples", type=int, default=3)
    args = ap.parse_args(argv)
    today = date.fromisoformat(args.today) if args.today else date.today()
    for cat in rd.CATEGORIES:
        path = os.path.join(args.shards_dir, cat + ".json")
        if not os.path.exists(path):
            print("== %s: no shard" % cat)
            continue
        rows = shards.read_rows(path)  # rows enter through lifecycle.migrate
        docs, reasons = preview(rows, today)
        n_idx = sum(1 for d in docs if d["indexable"])
        print("== %s: rows=%d docs=%d indexable=%d" % (cat, len(rows), len(docs), n_idx))
        print("   states(indexable): %s" % dict(Counter(d["state"] for d in docs if d["indexable"])))
        print("   noindex: %s" % (" ".join("%s=%d" % kv for kv in reasons.most_common(8)) or "none"))
        for d in samples(docs, args.samples):
            print(json.dumps(d, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
