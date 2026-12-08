"""Audit-driven re-read: a served row whose deadline the deadline audit calls wrong is
due for a re-read now, ahead of the recheck cadence (``core.recheck``).

Pure, no network. The programme run (``categories.programme_core``) uses three steps:

  plan(rows, today)                  which served rows the audit classes not-ok, split into
                                     ``due`` (re-readable) and ``hand_verified`` (their fix is
                                     a record refresh: reported, never re-read ahead of their
                                     own recheck rules)
  queue(due_seeds, all_seeds, resolve, plan, limit)
                                     the audit-due seeds first (reason ``audit:<class>``),
                                     then the cadence-due ones; at most ``limit`` extra reads
  settle(plan, reads, read_ok, rows, today)
                                     after the run: how many were read, fixed, still wrong

A read that failed, was blocked or capped changes nothing: the row stays wrong and is
neither ``fixed`` nor ``still_wrong`` (truth rule). The parse of a successful read is not
touched: the current parser simply gets to see the page sooner.
"""
import os
import sys
from datetime import date

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import coverage, deadline_audit  # noqa: E402

REASON_PREFIX = "audit:"
DEFAULT_LIMIT = 40  # extra reads per category per run, beyond the cadence
LIMIT_ENV = "XLAKE_AUDIT_REREAD_LIMIT"


def limit_from_env():
    try:
        return max(0, int(os.environ.get(LIMIT_ENV, DEFAULT_LIMIT)))
    except ValueError:
        return DEFAULT_LIMIT


def wrong_class(row, today):
    """The audit class of a served row with a deadline when it is not ok, else None."""
    if not isinstance(row, dict) or not coverage.is_served(row) or not deadline_audit.served_deadline(row):
        return None
    cls = deadline_audit.classify(row, today)["cls"]
    return None if cls == "ok" else cls


def plan(rows, today):
    """-> {"due": {key: cls}, "hand_verified": {key: cls}} over served rows the audit calls wrong.
    The key is the row's programme_id (else its official_url)."""
    out = {"due": {}, "hand_verified": {}}
    for row in rows:
        cls = wrong_class(row, today)
        if cls is None:
            continue
        key = row.get("programme_id") or row.get("official_url")
        if key:
            out["hand_verified" if row.get("manually_verified") else "due"][key] = cls
    return out


def queue(due_seeds, all_seeds, resolve, audit_plan, limit):
    """-> (ordered seeds, reads {official_url: (key, cls)}, no_seed count).

    ``due_seeds`` are due by cadence; ``all_seeds`` is the full registry. Every audit-due
    seed (a seed whose row key is in ``audit_plan["due"]``) goes first, sorted by class then
    key so the order is deterministic. Audit-due seeds that cadence did not already select
    count against ``limit``; once it is spent they stay on cadence. Seeds with no row in the
    plan are untouched. ``no_seed`` counts plan rows no registry seed reads."""
    wanted = audit_plan["due"]
    by_key = {}
    for seed in all_seeds:
        key = resolve(seed)
        if key in wanted:
            by_key.setdefault(key, seed)
    cadence = {id(s) for s in due_seeds}
    first, extras = [], 0
    for key in sorted(by_key, key=lambda k: (wanted[k], str(k))):
        seed = by_key[key]
        if id(seed) not in cadence:
            if extras >= limit:
                continue
            extras += 1
        first.append((seed, key))
    chosen = {id(s) for s, _ in first}
    ordered = [s for s, _ in first] + [s for s in due_seeds if id(s) not in chosen]
    reads = {s.get("official_url"): (key, wanted[key]) for s, key in first}
    return ordered, reads, len(wanted) - len(by_key)


def settle(audit_plan, reads, read_ok, rows, today):
    """Counts after the run. ``reads`` is ``queue``'s map, ``read_ok`` the set of seed
    official_urls whose read succeeded. ``fixed``: read and the row's deadline is no longer
    wrong (ok, or no longer a served deadline); ``still_wrong``: read and still not ok."""
    by_key = {}
    for row in rows:
        if isinstance(row, dict):
            for key in (row.get("programme_id"), row.get("official_url")):
                if key:
                    by_key.setdefault(key, row)
    read = fixed = wrong = 0
    for url, (key, _cls) in reads.items():
        if url not in read_ok:
            continue
        read += 1
        if wrong_class(by_key.get(key), today) is None:
            fixed += 1
        else:
            wrong += 1
    return {"due": len(reads), "read": read, "fixed": fixed, "still_wrong": wrong,
            "hand_verified": len(audit_plan["hand_verified"])}


def log_line(category, counts, no_seed=0):
    return "audit_reread {}: due={} read={} fixed={} still_wrong={} hand_verified={} no_seed={}".format(
        category, counts["due"], counts["read"], counts["fixed"], counts["still_wrong"],
        counts["hand_verified"], no_seed)
