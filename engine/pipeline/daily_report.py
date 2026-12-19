"""The daily programme report, read from the committed health history (no S3, no network).

    python3 -m pipeline.daily_report [--history data/operations/health_history.json]

``data-health`` (daily) appends one snapshot to ``data/operations/health_history.json``; this prints the
latest one as the report the owner asked for (2026-12-19), with the change since the previous day's:

  * new programmes per category and per country (yesterday-or-today / 7 days) and the tech share,
  * served by lifecycle state (open, upcoming, listed, recheck_due),
  * served rows per seed origin and each source's recent gains: a source with three small gains in a
    row is a stop candidate (``discovery_stats.source_gains``),
  * rows written per store from the write ledger (``core.ledger_report``): today so far and yesterday.

The same figures are in the data-health job summary; the full ledger keys are only in the ledger.
Pure over the history: a snapshot without a key says "no data" for it.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import ledger_report  # noqa: E402
from pipeline import discovery_stats as ds  # noqa: E402
from pipeline import health_report  # noqa: E402


def _previous(history, when):
    """The discovery value of the newest snapshot dated before ``when`` (None when there is none)."""
    older = [(d, v) for d, v in ds._with_discovery(history) if d < when]
    return older[-1] if older else (None, None)


def _ledger(history):
    """[(day, summary)] from the newest snapshot that carries a ledger value."""
    for entry in reversed(history):
        value = entry.get("ledger") if isinstance(entry, dict) else None
        if isinstance(value, dict) and value:
            return [(day, ledger_report.expand(v)) for day, v in sorted(value.items())]
    return []


def render(history):
    entries = ds._with_discovery(history)
    if not entries:
        return "no discovery data in the health history yet\n"
    when, now = entries[-1]
    prev_when, prev = _previous(history, when)
    lines = ["# Programme report {} (since {})".format(when.isoformat(), prev_when.isoformat() if prev_when else "no earlier snapshot"),
             "", "| category | served | change | tech % | new 1d | new 7d | open | upcoming | listed | recheck_due |",
             "|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|"]
    life, new1 = now.get("life") or {}, now.get("new_1d") or {}
    for cat in ds.CATEGORIES:
        a, b = ds._row(now, cat), ds._row(prev, cat)
        if a is None:
            lines.append("| {} | unread | | | | | | | | |".format(cat))
            continue
        change = "%+d" % (a["served"] - b["served"]) if b else "no data"
        lf = life.get(cat)
        lcols = [str(lf.get(k, 0)) for k in ds.LIFE_COLUMNS] if lf is not None else ["no data"] * 4
        lines.append("| {} | {} | {} | {} | {} | {} | {} |".format(
            cat, a["served"], change, ds._fmt_pct(ds._pct(a["tech"], a["served"])),
            new1.get(cat, "no data"), a["new_7d"], " | ".join(lcols)))
    total = {k: sum((ds._row(now, c) or {}).get(k, 0) for c in ds.CATEGORIES) for k in ("served", "tech")}
    lines += ["", "All programme categories: {} served, {} tech ({}).".format(
        total["served"], total["tech"], ds._fmt_pct(ds._pct(total["tech"], total["served"])))]
    lines += ["", "New by country (1d/7d; `-` = no country stated):"]
    cc = now.get("new_cc")
    if cc is None:
        lines.append("- no data")
    for cat in ds.CATEGORIES:
        for country, (n1, n7) in list((cc or {}).get(cat, {}).items())[:ds.NEW_COUNTRIES_SHOWN]:
            lines.append("- {} {}: {}/{}".format(cat, country, n1, n7))
    lines += ["", ds.render_sources(history).rstrip("\n")]
    led = _ledger(history)
    lines += ["", "Write ledger (rows written per UTC day; Turso cap {}):".format(led[0][1]["turso"]["cap"] if led else "n/a"), ""]
    lines.append(ledger_report.render(led).rstrip("\n") if led else "no ledger data in the history yet")
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--history", default=health_report.HISTORY_PATH)
    args = ap.parse_args(argv)
    print(render(health_report.load_history(args.history)), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
