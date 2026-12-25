"""Programme growth per category: served, tech, confirmed with a deadline, new in 7 days, by seed origin.

Pure counting over lake rows (no fetch, no S3); ``health_report --shards-dir`` feeds it the shards it
already downloaded and appends the compact result to the history snapshot under ``discovery``.

Per category (``coverage.CATEGORIES``; the open_source shard's contribution rows are not programmes and
are left out):

  served      ``coverage.is_served`` (``publish_supabase.is_serving`` plus the quality gate export_d1 applies)
  tech        served rows that ``core.tech_field.row_tech`` calls tech (share = tech / served)
  confirmed   served rows whose lifecycle is ``open`` (not listed, recheck_due or upcoming) AND whose deadline
              (``deadline_audit.served_deadline``) is today or later
  new_7d      served rows whose ``first_seen`` date is within the last 7 days (today included); new_7d_tech
  origin      served count per seed origin. A row does not carry its origin, so it is joined by
              ``programme_id`` to the committed generated seeds: the seed's ``seed_origin`` when it has one,
              else its registry file (hub, finder, benchmark, reu, list, uni, cc). A row with no generated
              seed (hand-written config seeds, platform feeds such as hackathons) is ``unmatched``.

A category whose shard cannot be read is in ``unread`` with the reason: never counted as 0.

Also per category (owner 2026-12-19, the daily programme report):

  life        served rows per lifecycle state (open, upcoming, listed, recheck_due, unverified, ...)
  new_1d      served rows first seen today or yesterday (the last full day plus today so far)
  new_cc      new rows by country (``rowshape.to_standard(row)["country"]``, the country the site serves;
              "-" when none is stated): ``{country: [new_1d, new_7d]}``

Snapshot (``compact``): ``{"cats": {category: [served, tech, confirmed, new_7d, new_7d_tech]},
"origin": {origin: served}, "unread": [category], "life": {category: {state: n}},
"new_1d": {category: n}, "new_cc": {category: {country: [new_1d, new_7d]}}}``. ``trend`` / ``render_trend``
compare the latest entry that has this key with the one exactly 7 days earlier; a day with no entry says
"no data". ``source_gains`` reads the history for the per-source yield: a seed origin whose served count
grew by less than ``SMALL_GAIN`` in each of the last ``SMALL_RUNS`` daily snapshots is a stop candidate
(rule 11 of CLAUDE.md: stop a source after three small gains).
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta

from core import lifecycle, tech_field
from pipeline import coverage, deadline_audit, rowshape

CATEGORIES = coverage.CATEGORIES
NEW_DAYS = 7
NEW_RECENT_DAYS = 1  # "new" in the daily report: first seen yesterday or today
NO_COUNTRY = "-"
SMALL_GAIN = 5   # a source that adds fewer served rows than this in a day made a small gain
SMALL_RUNS = 3   # ... this many days in a row: stop candidate
UNMATCHED = "unmatched"
LIFE_COLUMNS = (lifecycle.OPEN, lifecycle.UPCOMING, lifecycle.LISTED, lifecycle.RECHECK_DUE)
NEW_COUNTRIES_SHOWN = 8
FIELDS = ("served", "tech", "confirmed", "new_7d", "new_7d_tech")
# Registry file name prefix -> origin label (a file named exactly <category> holds hub seeds).
FILE_ORIGINS = (("finder_", "finder"), ("benchmark_", "benchmark"), ("reu_", "reu"), ("list_", "list"),
                ("uni_", "uni"), ("cc_", "cc"), ("found_", "found"))
HUB = "hub"


# --------------------------------------------------------------------------- #
# Seed origins
# --------------------------------------------------------------------------- #
def origin_of_file(name):
    """Origin label of a generated-seed registry file name (without .json)."""
    for prefix, label in FILE_ORIGINS:
        if name.startswith(prefix):
            return label
    return HUB


def seed_origins(seed_files):
    """{file name: [seeds]} -> {programme_id: origin}. The first file listed wins a shared id."""
    out = {}
    for name, seeds in seed_files.items():
        for seed in seeds or ():
            if not isinstance(seed, dict) or not seed.get("programme_id"):
                continue
            out.setdefault(seed["programme_id"], str(seed.get("seed_origin") or origin_of_file(name)))
    return out


def load_seed_origins(seeds_dir):
    """Read every ``*.json`` registry in a generated-seeds directory -> ``seed_origins`` map.
    An unreadable or non-list file is skipped (its rows count as unmatched, never as an error)."""
    files = {}
    if seeds_dir and os.path.isdir(seeds_dir):
        for fn in sorted(os.listdir(seeds_dir)):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(seeds_dir, fn), encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                continue
            if isinstance(data, list):
                files[fn[:-5]] = data
    return seed_origins(files)


# --------------------------------------------------------------------------- #
# Counting
# --------------------------------------------------------------------------- #
def _first_seen(row):
    return rowshape.to_date(row.get("first_seen"))


def count_rows(rows, today, origins=None):
    """Lake rows of one category -> ``{served, tech, confirmed, new_7d, new_7d_tech, origin: {label: n}}``."""
    origins = origins or {}
    since = (today - timedelta(days=NEW_DAYS)).isoformat()
    out = {k: 0 for k in FIELDS}
    out["origin"] = {}
    out["life"] = {}
    out["new_1d"] = 0
    out["new_cc"] = {}
    recent = (today - timedelta(days=NEW_RECENT_DAYS)).isoformat()
    for row in rows:
        if row.get("record_type") == "contribution" or not coverage.is_served(row):
            continue
        out["served"] += 1
        tech = tech_field.row_tech(row)
        out["tech"] += tech
        deadline = deadline_audit.served_deadline(row)
        if lifecycle.state(row) == lifecycle.OPEN and deadline and deadline >= today.isoformat():
            out["confirmed"] += 1
        state = lifecycle.state(row)
        out["life"][state] = out["life"].get(state, 0) + 1
        seen = _first_seen(row)
        if seen and since <= seen <= today.isoformat():
            out["new_7d"] += 1
            out["new_7d_tech"] += tech
            cc = out["new_cc"].setdefault(rowshape.to_standard(row).get("country") or NO_COUNTRY, [0, 0])
            cc[1] += 1
            if seen >= recent:
                out["new_1d"] += 1
                cc[0] += 1
        label = origins.get(row.get("programme_id")) or UNMATCHED
        out["origin"][label] = out["origin"].get(label, 0) + 1
    return out


def run(shards_dir, today, origins=None, read_shard=None, categories=CATEGORIES):
    """-> (results {category: counts}, unread {category: why}). ``read_shard(dir, name)`` returns
    ``(rows, why)`` like ``health_report._read_shard``; a category with a ``why`` is unread."""
    results, unread = {}, {}
    for cat in categories:
        rows, why = read_shard(shards_dir, cat)
        if why:
            unread[cat] = why
            continue
        results[cat] = count_rows(rows, today, origins)
    return results, unread


def _pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else None


def compact(results, unread=None):
    """Health-history snapshot value."""
    origin = {}
    for counts in results.values():
        for label, n in counts["origin"].items():
            origin[label] = origin.get(label, 0) + n
    return {"cats": {cat: [c[k] for k in FIELDS] for cat, c in sorted(results.items())},
            "origin": dict(sorted(origin.items(), key=lambda kv: (-kv[1], kv[0]))),
            "unread": sorted(unread or {}),
            "life": {cat: dict(sorted(c["life"].items())) for cat, c in sorted(results.items())},
            "new_1d": {cat: c["new_1d"] for cat, c in sorted(results.items())},
            "new_cc": {cat: dict(sorted(c["new_cc"].items(), key=lambda kv: (-kv[1][1], kv[0])))
                       for cat, c in sorted(results.items()) if c["new_cc"]}}


def summary(results, unread):
    """Full per-category figures for the JSON report."""
    return {"categories": {cat: dict(c, tech_pct=_pct(c["tech"], c["served"])) for cat, c in sorted(results.items())},
            "unread": dict(unread)}


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def _cell(counts):
    return "{} | {} | {} | {} ({})".format(
        counts["served"], _fmt_pct(_pct(counts["tech"], counts["served"])), counts["confirmed"],
        counts["new_7d"], counts["new_7d_tech"])


def _fmt_pct(value):
    return "n/a" if value is None else "{:.0f}%".format(value)


def render_markdown(results, unread=None):
    lines = ["# Programme discovery", "",
             "Served programme rows per category; tech by `core.tech_field.row_tech`; confirmed = open with a future "
             "deadline; new 7d = first seen in the last 7 days. Reported only, never a failure.", "",
             "| category | served | tech % | confirmed with deadline | new 7d (tech) |", "|---|--:|--:|--:|--:|"]
    for cat in CATEGORIES:
        if cat in results:
            lines.append("| {} | {} |".format(cat, _cell(results[cat])))
        elif cat in (unread or {}):
            lines.append("| {} | unread | | | |".format(cat))
    snap = compact(results)
    lines += ["", "Served by lifecycle (listed = official page found, status not confirmed yet; recheck_due = "
              "confirmation expired):", "", "| category | open | upcoming | listed | recheck_due | other |",
              "|---|--:|--:|--:|--:|--:|"]
    for cat in CATEGORIES:
        if cat in snap["life"]:
            life = snap["life"][cat]
            main = [life.get(k, 0) for k in LIFE_COLUMNS]
            lines.append("| {} | {} | {} |".format(cat, " | ".join(str(n) for n in main),
                                                  sum(life.values()) - sum(main)))
    lines += ["", "New programmes by country (new yesterday-or-today / new in 7 days; `-` = no country stated):", ""]
    for cat in CATEGORIES:
        cc = snap["new_cc"].get(cat)
        if cc:
            top = list(cc.items())[:NEW_COUNTRIES_SHOWN]
            lines.append("- {} ({} new in 1d): {}".format(cat, snap["new_1d"].get(cat, 0),
                                                         ", ".join("{} {}/{}".format(c, a, b) for c, (a, b) in top)))
    origin = snap["origin"]
    if origin:
        lines += ["", "Served by seed origin: " + ", ".join("{} {}".format(k, v) for k, v in origin.items())]
    if unread:
        lines.append("")
        lines += ["- {} unread: {}".format(cat, why) for cat, why in sorted(unread.items())]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# Trend from the committed history
# --------------------------------------------------------------------------- #
def _entry_date(entry):
    try:
        return datetime.fromisoformat(str(entry.get("ts")).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _with_discovery(history):
    """[(date, discovery)] of entries that carry the key, oldest first (last entry of a day wins)."""
    by_day = {}
    for entry in history:
        d = _entry_date(entry) if isinstance(entry, dict) else None
        if d and isinstance(entry.get("discovery"), dict):
            by_day[d] = entry["discovery"]
    return sorted(by_day.items())


def trend(history, days=NEW_DAYS):
    """-> (today_date, now, before) where ``now`` is the latest entry's discovery value and ``before`` the
    one exactly ``days`` earlier (None when that day has no entry). (None, None, None) with no data."""
    entries = _with_discovery(history)
    if not entries:
        return None, None, None
    when, now = entries[-1]
    return when, now, dict(entries).get(when - timedelta(days=days))


def _row(value, cat):
    """-> dict of FIELDS for a snapshot's category, or None (absent or unread)."""
    arr = ((value or {}).get("cats") or {}).get(cat)
    return dict(zip(FIELDS, arr)) if isinstance(arr, list) and len(arr) == len(FIELDS) else None


def _one(counts, key):
    if counts is None:
        return "no data"
    if key == "tech_pct":
        return _fmt_pct(_pct(counts["tech"], counts["served"]))
    if key == "new":
        return "{} ({})".format(counts["new_7d"], counts["new_7d_tech"])
    return str(counts[key])


def render_trend(history):
    when, now, before = trend(history)
    if now is None:
        return "no discovery data in the health history yet\n"
    lines = ["Programme discovery trend: {} vs {}".format(
        when.isoformat(), (when - timedelta(days=NEW_DAYS)).isoformat() + ("" if before else " (no data)")), "",
        "| category | served | tech % | confirmed with deadline | new 7d (tech) |", "|---|--:|--:|--:|--:|"]
    for cat in CATEGORIES:
        a, b = _row(now, cat), _row(before, cat)
        cells = []
        for key in ("served", "tech_pct", "confirmed", "new"):
            cells.append("{} (was {})".format(_one(a, key) if a else "unread", _one(b, key)))
        lines.append("| {} | {} |".format(cat, " | ".join(cells)))
    return "\n".join(lines) + "\n\n" + render_sources(history)


# --------------------------------------------------------------------------- #
# Per-source yield from the committed history
# --------------------------------------------------------------------------- #
def source_gains(history, small=SMALL_GAIN, runs=SMALL_RUNS):
    """Per seed origin, its served-count gain in each of the last ``runs`` daily snapshots (oldest first).

    -> ``[(origin, now, [gain, ...], verdict)]`` sorted by ``now`` descending. ``verdict``: ``stop`` when
    ``runs`` gains exist and every one is below ``small`` (a drop counts as a small gain: the source
    adds nothing), ``new`` when fewer than ``runs`` gains exist, else ``working``. ``unmatched`` (rows
    no generated seed lists: hand-written config seeds and platform feeds) is not a source and is left out."""
    entries = _with_discovery(history)
    if not entries:
        return []
    series = [d.get("origin") or {} for _, d in entries]
    out = []
    for origin, now in sorted((series[-1]).items(), key=lambda kv: (-kv[1], kv[0])):
        if origin == UNMATCHED:
            continue
        counts = [snap.get(origin) for snap in series[-(runs + 1):]]
        gains = [b - a for a, b in zip(counts, counts[1:]) if a is not None and b is not None]
        if len(gains) < runs:
            verdict = "new"
        elif all(g < small for g in gains):
            verdict = "stop"
        else:
            verdict = "working"
        out.append((origin, now, gains, verdict))
    return out


def render_sources(history, small=SMALL_GAIN, runs=SMALL_RUNS):
    rows = source_gains(history, small, runs)
    if not rows:
        return "no per-source history yet\n"
    lines = ["Per-source yield (served rows by seed origin; gain = change since the previous daily snapshot; "
             "stop = gain under {} in each of the last {} snapshots):".format(small, runs), "",
             "| source | served | gains (oldest first) | verdict |", "|---|--:|---|---|"]
    for origin, now, gains, verdict in rows:
        lines.append("| {} | {} | {} | {} |".format(origin, now, ", ".join("%+d" % g for g in gains) or "-", verdict))
    return "\n".join(lines) + "\n"
