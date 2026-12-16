"""Organiser names for programme rows that know their organiser only as a host (the I/O half of ``core/org_names``).

Runs in every ``shard_run finalize``. A programme row whose served organiser (``rowshape.programme_org``) is a
bare host ("krellinst.org") and whose own page stated no name at read time (``organizer_name`` from
``categories/programme_enrich``) gets the name its organiser's homepage states:

  1. ``apply`` (every run, no fetch): each such row takes ``core.org_names.stated_name`` of its host's record as
     ``organizer_name`` ({name, source, url}); a homepage-derived name whose host no longer has one is removed.
     A name read from the row's own page (source ``page_*``) is never touched here.
  2. ``run``: hosts whose record is ``due`` (``core.org_names.due``) are read, most rows first, at most
     ``XLAKE_ORG_NAME_READS`` homepages per run (default 40) and within ``XLAKE_ORG_NAME_SECONDS`` (default 240).
     One read per host: ``PoliteReader.homepage`` (the reader ``pipeline/deep_links`` uses: robots through
     ``core.webfetch``, global and per-host delay, a host refusing twice is skipped; a bot-challenge page is a failed
     read). Aggregator, platform and
     shared-hosting hosts (``official_link.is_excluded_host``) are never read: their homepage names someone else.

Records live in ``data/operations/org_names/<shard>.json`` ({"version": 1, "hosts": {host: record}}), one file
per category so concurrent category runs never overwrite each other's commits; every run reads all files (the
newest record per host wins), so a host read by one category is not read again by another.
"""
from __future__ import annotations

import glob
import json
import os
import time
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from core import aggregators, bot_challenge, org_names
from core import official_link as ol
from core.paths import OPERATIONS_DIR
from pipeline import rowshape

STATE_DIR = os.path.join(OPERATIONS_DIR, "org_names")
DEFAULT_CAP = 40
DEFAULT_SECONDS = 240.0
KEY = "organizer_name"


def read_cap() -> int:
    try:
        return max(0, int(os.environ.get("XLAKE_ORG_NAME_READS", DEFAULT_CAP)))
    except ValueError:
        return DEFAULT_CAP


def time_budget() -> float:
    try:
        return max(0.0, float(os.environ.get("XLAKE_ORG_NAME_SECONDS", DEFAULT_SECONDS)))
    except ValueError:
        return DEFAULT_SECONDS


# --------------------------------------------------------------------------- state files
def _load_file(path: str) -> Dict[str, dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    hosts = data.get("hosts") if isinstance(data, dict) else None
    return {h: r for h, r in hosts.items() if isinstance(r, dict)} if isinstance(hosts, dict) else {}


def _stamp(rec: dict) -> str:
    return max(str(rec.get("checked_at") or ""), str(rec.get("last_attempt") or ""))


def load_all(state_dir: str = STATE_DIR) -> Dict[str, dict]:
    """Every category's records, the newest per host."""
    merged: Dict[str, dict] = {}
    for path in sorted(glob.glob(os.path.join(state_dir, "*.json"))):
        for host, rec in _load_file(path).items():
            if host not in merged or _stamp(rec) > _stamp(merged[host]):
                merged[host] = rec
    return merged


def save(category: str, records: Dict[str, dict], state_dir: str = STATE_DIR) -> str:
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, "%s.json" % category)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "hosts": dict(sorted(records.items()))}, fh, indent=1, sort_keys=True,
                  ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------- rows
def needs_name(row: Any) -> str:
    """The host a programme row's served organiser is (it has no name yet), else ''."""
    if not isinstance(row, dict) or row.get("record_type") != "programme":
        return ""
    stated = row.get(KEY)
    if isinstance(stated, dict) and str(stated.get("source") or "").startswith("page_"):
        return ""
    without = {k: v for k, v in row.items() if k != KEY}
    host = org_names.host_of_name(rowshape.programme_org(without))
    if not host or ol.is_excluded_host(host) or aggregators.is_platform_host(host):
        return ""
    return host


def apply(rows: List[Dict], records: Dict[str, dict]) -> Dict[str, int]:
    """Set (or clear) homepage-derived names on rows from the host records. No fetch."""
    counts = Counter()
    for row in rows:
        host = needs_name(row)
        if not host:
            continue
        counts["hostname_rows"] += 1
        stated = org_names.stated_name(records.get(host))
        if stated:
            counts["named_rows"] += 1
            if row.get(KEY) != stated:
                row[KEY] = stated
                counts["changed"] += 1
        elif KEY in row:
            row.pop(KEY)
            counts["changed"] += 1
    return dict(counts)


def run(rows: List[Dict], category: str, now: Optional[datetime] = None, fetch: Optional[Callable] = None,
        cap: Optional[int] = None, seconds: Optional[float] = None, state_dir: str = STATE_DIR,
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
        allowed: Optional[Callable[[str], bool]] = None, dry_run: bool = False) -> Dict[str, Any]:
    """Read due homepages (capped), store the records, and apply names to ``rows``."""
    from pipeline import find_programmes as fp
    from pipeline.polite_reader import PoliteReader
    now = now or datetime.now(timezone.utc)
    today = now.date()
    cap = read_cap() if cap is None else cap
    seconds = time_budget() if seconds is None else seconds
    records = load_all(state_dir)
    own = _load_file(os.path.join(state_dir, "%s.json" % category))
    wanted = Counter(h for h in (needs_name(r) for r in rows) if h)
    due = sorted((h for h in wanted if org_names.due(records.get(h), today)), key=lambda h: (-wanted[h], h))
    counts: Dict[str, Any] = {"hosts": len(wanted), "due": len(due), "read": 0, "named": 0, "no_name": 0,
                              "failed": 0, "blocked": 0, "deferred": 0}
    examples: List[str] = []
    if due and cap:
        if fetch is None:
            from core import webfetch
            fetch = webfetch.fetch_page
        # A bot-challenge page is a failed read, never a homepage without a name (core.bot_challenge).
        reader = PoliteReader(bot_challenge.guard_status(fetch), fp.Budget(cap, sleep=sleep, clock=clock), allowed=allowed)
        start = clock()
        for host in due:
            if reader.budget.left <= 0 or clock() - start > seconds:
                counts["deferred"] += 1
                continue
            kind, html, final = reader.homepage(host)
            if kind == "skipped":
                counts["deferred"] += 1
                continue
            counts["read"] += 1
            named = org_names.home_name(html, host) if kind == "ok" else None
            outcome = "ok" if kind == "ok" else ("robots" if kind == "robots" else "failed")
            rec = org_names.next_record(records.get(host), outcome, today, final or "https://%s/" % host, named)
            records[host] = own[host] = rec
            counts[{"ok": "named" if named else "no_name", "robots": "blocked"}.get(outcome, "failed")] += 1
            if named:
                examples.append("%s -> %s (%s)" % (host, named[0], named[1]))
        if not dry_run:
            save(category, own, state_dir)
    counts.update(apply(rows, records))
    counts["examples"] = examples
    for line in examples:
        print("org_names %s: %s" % (category, line), flush=True)
    return counts


def summary_line(category: str, c: Dict[str, Any]) -> str:
    return ("org names %s: hostname_rows=%d named_rows=%d changed=%d hosts=%d due=%d read=%d named=%d no_name=%d "
            "failed=%d blocked=%d deferred=%d" % (
                category, c.get("hostname_rows", 0), c.get("named_rows", 0), c.get("changed", 0), c.get("hosts", 0),
                c.get("due", 0), c.get("read", 0), c.get("named", 0), c.get("no_name", 0), c.get("failed", 0),
                c.get("blocked", 0), c.get("deferred", 0)))


def main(argv: Optional[List[str]] = None) -> int:
    """Read and report on a shard file without writing anything: ``python3 -m pipeline.org_names SHARD.json CAT``."""
    import sys
    args = argv if argv is not None else sys.argv[1:]
    with open(args[0], encoding="utf-8") as fh:
        rows = json.load(fh)
    print(summary_line(args[1], run(rows, args[1], dry_run=True)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
