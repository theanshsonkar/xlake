"""Write the daily history files (core.history) beside the lake; a workflow step uploads them.

``<lake>/history/<kind>/day=YYYY-MM-DD/<shard>-<HHMMSS>.jsonl.gz``, one new file per run
(never rewritten), S3 ``history/`` with the same layout. ``kind``: ``boards`` or ``changes``.
A run that found no change writes an empty file, so "nothing changed" is never mistaken for
"not saved" (``core.history_check`` relies on it).
Nothing here raises: a failure is printed as a warning and in the run's step summary. Only
counts and byte sizes are ever printed.
"""
from __future__ import annotations

import collections
import gzip
import json
import os
from datetime import datetime
from typing import Dict, List

from core import history
from core.paths import LAKE_DIR

HISTORY_DIR = os.path.join(LAKE_DIR, "history")


def _say(text: str, warning: bool = False) -> None:
    print(("::warning::" if warning else "") + text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a") as fh:
                fh.write(("WARNING: " if warning else "") + text + "\n\n")
        except OSError:
            pass


def write(kind: str, shard: str, records: List[Dict], now: datetime, root: str = HISTORY_DIR) -> int:
    """Write one run's records (none: an empty file); returns the compressed bytes."""
    folder = os.path.join(root, kind, "day=" + now.strftime("%Y-%m-%d"))
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "{}-{}.jsonl.gz".format(shard, now.strftime("%H%M%S")))
    data = gzip.compress("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"
                                 for r in records).encode("utf-8"))
    with open(path + ".tmp", "wb") as fh:
        fh.write(data)
    os.replace(path + ".tmp", path)
    return len(data)


def save_boards(tally: history.Tally, shard: str, now: datetime, root: str = HISTORY_DIR) -> None:
    try:
        records = tally.records(now.strftime("%Y-%m-%d"), now.isoformat(timespec="seconds"),
                                os.environ.get("GITHUB_SHA", "")[:8])
        size = write("boards", shard, records, now, root)
        states = collections.Counter(r["state"] for r in records)
        _say("history boards {}: {} records, {} postings, {} bytes ({})".format(
            shard, len(records), sum(r.get("listed", 0) for r in records), size,
            " ".join("{}={}".format(k, v) for k, v in sorted(states.items()))))
        if tally.errors:
            _say("history boards {}: {} faults, first {}".format(shard, len(tally.errors), tally.errors[0]), True)
    except Exception as exc:  # noqa: BLE001 - history never fails a run
        _say("history boards {} not written: {}".format(shard, type(exc).__name__), True)


def save_changes(shard: str, load_previous, new_rows: List[Dict], now: datetime,
                 root: str = HISTORY_DIR) -> None:
    """``load_previous()``: the shard's rows as restored, or None."""
    try:
        previous = load_previous()
        if previous is None:
            _say("history changes {}: no earlier shard, nothing to compare".format(shard))
            return
        from pipeline.publish_supabase import stable_id
        records = history.changes(previous, new_rows, now.strftime("%Y-%m-%d"),
                                  now.isoformat(timespec="seconds"), stable_id)
        size = write("changes", shard, records, now, root)
        fields = collections.Counter(r["field"] for r in records)
        _say("history changes {}: {} records, {} bytes ({}; reparse={})".format(
            shard, len(records), size, " ".join("{}={}".format(k, v) for k, v in sorted(fields.items())) or "none",
            sum(1 for r in records if r.get("reparse"))))
    except Exception as exc:  # noqa: BLE001
        _say("history changes {} not written: {}".format(shard, type(exc).__name__), True)
