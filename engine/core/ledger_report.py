"""The write ledger as a daily report: rows written per UTC day, by store and by kind of job.

``core.write_ledger`` keeps one number per (day, key). This module turns a day's rows into the
figures the daily programme report prints and the health history keeps: what each store has
used against its cap, and where it went (job sweeps, programme categories, reference docs,
crawler pages, one-off migrations, the ledger's own rows). Pure: the caller reads the rows.

Key kinds (after the store prefix ``turso:`` is taken off):
  ``<shard>:<pool>``   a sync of one shard (``jobs-workday:main``, ``fellowships:main``); the
                       job shards (``jobs-*``) are ``sweep``, every other shard ``category``
  ``ref:<category>``   reference docs (programme_ref)      -> ``ref``
  ``pages:<db>``       crawler pages                       -> ``pages``
  ``fts:<db>`` / ``ix:<db>:<index>``  one-off rebuilds / index builds -> ``migration``
  ``stats:<db>``       serving totals                      -> ``stats``
  ``ledger:turso`` / anything else                          -> ``other``
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Mapping

from core import backends, write_ledger

SWEEP, CATEGORY, REF, PAGES, MIGRATION, STATS, OTHER = (
    "sweep", "category", "ref", "pages", "migration", "stats", "other")
KINDS = (SWEEP, CATEGORY, REF, PAGES, MIGRATION, STATS, OTHER)


def kind_of(key: str) -> str:
    """The kind of job a ledger key belongs to (see the module doc)."""
    k = key[len(write_ledger.TURSO_PREFIX):] if key.startswith(write_ledger.TURSO_PREFIX) else key
    if k.startswith("d1:"):
        k = k[3:]
    head = k.split(":", 1)[0]
    if head == "ref":
        return REF
    if head == "pages":
        return PAGES
    if head in ("fts", "ix"):
        return MIGRATION
    if head == "stats":
        return STATS
    if head == "ledger":
        return OTHER
    if ":" in k:
        return SWEEP if head.startswith("jobs-") else CATEGORY
    return OTHER


def summarize(day_rows: Mapping[str, int], turso_cap: int = write_ledger.TURSO_DAILY_CAP,
              d1_cap: int = write_ledger.ACCOUNT_DAILY_CAP) -> Dict[str, dict]:
    """``{store: {"written": n, "cap": c, "kinds": {kind: n}}}`` for ``turso`` and ``d1`` from one
    day's ledger rows ``{key: written}``."""
    out = {b: {"written": 0, "cap": cap, "kinds": {}}
           for b, cap in ((backends.TURSO, turso_cap), (backends.D1, d1_cap))}
    for key, n in day_rows.items():
        if key.startswith(write_ledger.COUNT_PREFIX):
            continue
        store = out[write_ledger.backend_of(key)]
        n = int(n or 0)
        store["written"] += n
        kind = kind_of(key)
        store["kinds"][kind] = store["kinds"].get(kind, 0) + n
    return out


def compact(summary: Mapping[str, dict]) -> Dict[str, list]:
    """Health-history value: ``{store: [written, cap, {kind: n}]}`` (kinds with rows only)."""
    return {b: [s["written"], s["cap"], {k: v for k, v in sorted(s["kinds"].items()) if v}]
            for b, s in summary.items()}


def expand(compact_value: Mapping[str, list]) -> Dict[str, dict]:
    """Inverse of ``compact`` (a history snapshot's ledger value back into a summary)."""
    out = {}
    for store in (backends.TURSO, backends.D1):
        written, cap, kinds = (list(compact_value.get(store) or [0, 0, {}]) + [0, 0, {}])[:3]
        out[store] = {"written": int(written), "cap": int(cap), "kinds": dict(kinds or {})}
    return out


def render(days: Iterable[tuple]) -> str:
    """Markdown table for ``[(day, summary)]`` (newest last)."""
    lines: List[str] = ["| day (UTC) | store | rows written | cap | used | where it went |", "|---|---|--:|--:|--:|---|"]
    for day, s in days:
        for store in (backends.TURSO, backends.D1):
            v = s[store]
            used = "{:.0f}%".format(100.0 * v["written"] / v["cap"]) if v["cap"] else "n/a"
            where = ", ".join("{} {}".format(k, n) for k, n in sorted(v["kinds"].items(), key=lambda kv: -kv[1]) if n)
            lines.append("| {} | {} | {} | {} | {} | {} |".format(day, store, v["written"], v["cap"], used,
                                                                    where or "-"))
    return "\n".join(lines) + "\n"
