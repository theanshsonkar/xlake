"""Check that the history of one UTC day (default: yesterday) was saved for every shard.

    python3 -m pipeline.history_check [--day YYYY-MM-DD]

Reads S3 only (lists and downloads); writes nothing there. Exit 0 saved, 1 the day is missing or
incomplete, 2 S3 could not be read, so nothing is known. Only counts are printed.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import tempfile
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from core import history_check as check
from core import lake_copies
from pipeline import lake_store

_NAME = re.compile(r"([a-z_-]+)-(\d{6})\.jsonl\.gz")


def read_records(path: str, day: str) -> Optional[List[Dict]]:
    """The file's records, or None when it is cut off, damaged or holds another day."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            records = [json.loads(line) for line in fh]
    except (OSError, EOFError, ValueError):
        return None
    return records if all(isinstance(r, dict) and r.get("day") == day for r in records) else None


def load_files(day: date, root: str) -> List[check.File]:
    out = []
    for kind in (check.BOARDS, check.CHANGES):
        folder = os.path.join(root, kind, day.isoformat())
        lake_store.folder("history/{}/day={}/".format(kind, day.isoformat()), folder)
        for name in sorted(os.listdir(folder)):
            m = _NAME.fullmatch(name)
            if m:
                at = datetime.strptime(day.isoformat() + m[2], "%Y-%m-%d%H%M%S").replace(tzinfo=timezone.utc)
                out.append(check.File(kind, m[1], at, read_records(os.path.join(folder, name), day.isoformat())))
    return out


def report(day: date, results: List[check.Result]) -> str:
    lines = ["## History of {} (UTC)".format(day), "", "| Shard | State | Boards | Changes | Why |", "|---|---|---|---|---|"]
    lines += ["| {} | {} | {} | {} | {} |".format(r.shard, r.state, r.boards or "", r.changes, "; ".join(r.why))
              for r in results]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--day", type=date.fromisoformat, default=None)
    day = ap.parse_args(argv).day or check.last_full_day(datetime.now(timezone.utc))
    try:
        with tempfile.TemporaryDirectory() as tmp:
            files = load_files(day - timedelta(days=1), tmp) + load_files(day, tmp)
        parsed = [lake_copies.parse(k) for k in lake_store.list_keys(lake_copies.RUNS)]
    except lake_store.StoreError as exc:
        print("::error::history of {} NOT CHECKED, S3 could not be read: {}".format(day, exc))
        return 2
    results = check.check_day(day, files, [c for c in parsed if c and 0 <= (day - c.at.date()).days <= 1])
    text = report(day, results)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(text + "\n")
    bad = [r for r in results if r.state in check.FAILING]
    if bad:
        print("::error::history of {} is NOT complete: {}".format(
            day, "; ".join("{} {} ({})".format(r.shard, r.state, ", ".join(r.why)) for r in bad)))
        return 1
    unproven = sum(r.state == check.UNPROVEN for r in results)
    print("history of {} saved for {} of {} shards{}".format(
        day, len(results) - unproven, len(results), ", {} unproven".format(unproven) if unproven else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
