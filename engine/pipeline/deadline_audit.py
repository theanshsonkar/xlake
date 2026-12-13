"""Deadline audit: is each served deadline backed by its own evidence quote?

Read-only and deterministic. Usage:
    python3 -m pipeline.deadline_audit <shards_dir> [--json-out f] [--md-out f] [--today YYYY-MM-DD]

For every served row (``coverage.is_served``: ``publish_supabase.is_serving`` plus the
quality gate export_d1 applies) with a deadline, the deadline is checked against the
row's evidence quote (``official_evidence.deadline``, else the status quote, else the
source date fields a hackathon row was built from). Each row gets one class:

  ok                        the quote has the date, its label is a deadline cue (or it
                            ends an application/registration window), and the year is
                            stated or safely inferred
  opening_date_as_deadline  the date's label is an opening cue (opens, launch, starts)
  event_date_as_deadline    the date's label is an event, result, interview, programme
                            start or programme period ("Work: Jan 23 - Mar 20")
  date_not_in_quote         the quote does not write the date out
  no_quote                  the row has no evidence quote for its deadline
  range_start               the deadline is the first date of a range
  year_rolled               the quote states no year for the date and the deadline is not
                            the current cycle ``infer_year`` (or ``infer_rule`` for a
                            weekday rule) gives at the row's check (a
                            date that passed weeks ago, served as next year's)
  ambiguous                 no cue labels the date, or a single date under a window label

Date labels come from ``core.opportunity_text.date_roles`` (the same cue lists the
parser uses). Benchmark items with ``closes_month`` that match a served row are
compared (+-1 month), reported only. A shard that is missing or unreadable is a FAILED
check, never 100%.
"""
import argparse
import json
import os
import re
import sys
from datetime import date, datetime

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.opportunity_text import date_roles, infer_rule, infer_year  # noqa: E402
from pipeline import coverage, rowshape  # noqa: E402

CLASSES = ("ok", "opening_date_as_deadline", "event_date_as_deadline", "date_not_in_quote",
           "no_quote", "range_start", "year_rolled", "ambiguous")
CATEGORIES = coverage.CATEGORIES
EXAMPLES_PER_CLASS = 5
BENCH_TOLERANCE_MONTHS = coverage.DATE_TOLERANCE_MONTHS
_TIMESTAMP = re.compile(r"\b(20\d{2}-\d{2}-\d{2})T[\d:.]+(?:Z|[+-]\d{2}:?\d{2})?")
_YEAR = re.compile(r"\b20\d{2}\b")
# Flat source date fields (hackathon rows built from a platform's date fields): the
# field name is the label. Read in this order, like rowshape's proof.
_SOURCE_FIELD_LABELS = (
    ("start_regn_dt", "Registration opens"), ("end_regn_dt", "Registration closes"),
    ("starts_at", "Event starts"), ("reg_ends_at", "Registration ends"),
    ("start", "Event starts"), ("end", "Event ends"),
)


def served_deadline(row):
    """The deadline a served row shows (rowshape's choice), else None."""
    return rowshape.to_date(row.get("deadline") or row.get("registration_deadline"))


def deadline_quote(row):
    """The evidence text behind a row's deadline, else ''."""
    ev = row.get("official_evidence")
    if not isinstance(ev, dict):
        return ""
    for key in ("deadline", "programme_status", "status", "application_window"):
        item = ev.get(key)
        if isinstance(item, dict) and str(item.get("quote") or "").strip():
            return str(item["quote"]).strip()
    parts = ["{}: {}".format(label, ev[key]) for key, label in _SOURCE_FIELD_LABELS
             if isinstance(ev.get(key), str) and ev[key].strip()]
    parts += ["{}: {}".format(key.replace("_", " "), value) for key, value in sorted(ev.items())
              if key.endswith("dates") and isinstance(value, str) and value.strip()]
    return _TIMESTAMP.sub(r"\1", "; ".join(parts))


def _checked(row, today):
    value = row.get("last_checked_at") or row.get("last_checked")
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return today


def _judge(item, deadline):
    """(class, reason) for one date in the quote that equals the deadline."""
    role, cue = item.get("role"), item.get("cue")
    is_end = deadline == item["end"] and item.get("range") in ("range", "end")
    if deadline == item["start"] and item.get("range") in ("range", "start") and item["start"] != item["end"]:
        return "range_start", "first date of a range ({})".format(cue or "no label")
    if item.get("range") == "start":
        return "range_start", "first date of a range ({})".format(cue or "no label")
    if role == "event":
        return "event_date_as_deadline", "label: {}".format(cue)
    if role == "deadline":
        return "ok", "label: {}".format(cue)
    if role in ("window", "opening") and is_end:
        return "ok", "end of a window ({})".format(cue)
    if role == "opening":
        return "opening_date_as_deadline", "label: {}".format(cue)
    if role == "window":
        return "ambiguous", "single date under a window label ({})".format(cue)
    return "ambiguous", "no cue labels the date"


def classify(row, today=None):
    """-> {cls, reason, deadline, quote, title} for one served row with a deadline."""
    today = today or date.today()
    deadline = served_deadline(row)
    title = str(row.get("programme_name") or row.get("title") or row.get("name") or "")[:80]
    quote = deadline_quote(row)
    out = {"deadline": deadline, "quote": quote[:300], "title": title}
    cls, reason = judge_quote(quote, deadline, _checked(row, today))
    return dict(out, cls=cls, reason=reason)


def judge_quote(quote, deadline, checked):
    """(class, reason) for one evidence quote behind the ISO ``deadline``, read on ``checked``
    (the classes above; ``classify`` judges a row's own deadline quote with it)."""
    if not quote:
        return "no_quote", "no evidence quote"
    want = date.fromisoformat(deadline)
    matches = [d for d in date_roles(quote, want.year) if want in (d["start"], d["end"])]
    if not matches:
        return "date_not_in_quote", "quote does not state {}".format(deadline)
    judged = [(_judge(d, want), d) for d in matches]
    (cls, reason), item = min(judged, key=lambda j: CLASSES.index(j[0][0]))
    if cls == "ok" and not _YEAR.search(item.get("quote") or ""):
        try:
            # An official recurring rule ("last Friday in January") names a different day each year.
            current = infer_rule(item["rule"], checked) if item.get("rule") else infer_year(want.month, want.day, checked)
        except ValueError:
            current = want
        if current != want:
            return "year_rolled", "year not stated; read on {} it is {}".format(checked, current)
    return cls, reason


def bench_check(items, rows):
    """Served rows matching a benchmark item with ``closes_month``: {matched, disagree, examples}."""
    matched, examples = 0, []
    for item in items:
        if item.get("closes_month") is None:
            continue
        for row in coverage.best_match(item, rows):
            deadline = served_deadline(row)
            if not deadline:
                continue
            matched += 1
            gap = coverage._month_gap(int(deadline[5:7]), item["closes_month"])
            if gap > BENCH_TOLERANCE_MONTHS:
                examples.append({"item": item.get("name"), "title": str(row.get("programme_name") or row.get("title") or "")[:80],
                                 "deadline": deadline, "closes_month": item["closes_month"]})
    return {"matched": matched, "disagree": len(examples), "examples": examples[:EXAMPLES_PER_CLASS]}


def audit_rows(rows, today=None, items=()):
    """One category: {n, ok, pct, counts, examples, bench}."""
    served = [r for r in rows if coverage.is_served(r) and served_deadline(r)]
    counts = {c: 0 for c in CLASSES}
    examples = {c: [] for c in CLASSES}
    for row in sorted(served, key=lambda r: (served_deadline(r), str(r.get("programme_name") or r.get("title") or ""))):
        found = classify(row, today)
        counts[found["cls"]] += 1
        if len(examples[found["cls"]]) < EXAMPLES_PER_CLASS:
            examples[found["cls"]].append({k: found[k] for k in ("title", "deadline", "quote", "reason")})
    n = len(served)
    return {"n": n, "ok": counts["ok"], "pct": round(100.0 * counts["ok"] / n, 1) if n else None,
            "counts": counts, "examples": {c: e for c, e in examples.items() if e},
            "bench": bench_check(items, served)}


def shard_paths(shards_dir, category):
    return [os.path.join(shards_dir, f) for f in (category + ".json", category.replace("_", "-") + ".json")]


def run(shards_dir, today=None, categories=CATEGORIES, bench_dir=coverage.BENCH_DIR):
    """-> (results {category: audit}, failed {category: why}). A missing, unreadable or
    empty shard is named in ``failed`` and left out: never 0 rows checked, never 100%."""
    today = today or date.today()
    items = coverage.load_benchmarks(bench_dir)
    results, failed = {}, {}
    for cat in categories:
        if not any(os.path.exists(p) for p in shard_paths(shards_dir, cat)):
            failed[cat] = "shard {} not found in {}".format(cat, shards_dir)
            continue
        try:
            rows = coverage.load_category(shards_dir, cat)
        except Exception as error:  # noqa: BLE001
            failed[cat] = "shard {} unreadable: {}".format(cat, str(error)[:200])
            continue
        if not rows:
            failed[cat] = "shard {} has 0 rows".format(cat)
            continue
        results[cat] = audit_rows(rows, today, [i for i in items if i["category"] == cat])
    return results, failed


def compact(results):
    """Health-history snapshot: {category: [ok, checked]}."""
    return {cat: [r["ok"], r["n"]] for cat, r in sorted(results.items())}


def summary(results, failed):
    total = sum(r["n"] for r in results.values())
    ok = sum(r["ok"] for r in results.values())
    return {"checked": total, "ok": ok, "pct": round(100.0 * ok / total, 1) if total else None,
            "categories": {cat: {"n": r["n"], "ok": r["ok"], "pct": r["pct"], "counts": r["counts"],
                                 "bench_matched": r["bench"]["matched"], "bench_disagree": r["bench"]["disagree"]}
                           for cat, r in sorted(results.items())},
            "failed": failed}


def _cell(text, limit=160):
    return str(text or "").replace("|", "/").replace("\n", " ")[:limit]


def render_markdown(results, failed=None):
    lines = ["# Deadline audit", "",
             "Served rows with a deadline, checked against their own evidence quote.", "",
             "| category | n | % ok | " + " | ".join(CLASSES) + " | bench disagree |",
             "|---|--:|--:|" + "--:|" * len(CLASSES) + "--:|"]
    for cat, r in sorted(results.items()):
        lines.append("| {} | {} | {} | {} | {}/{} |".format(
            cat, r["n"], "n/a" if r["pct"] is None else "{:.1f}%".format(r["pct"]),
            " | ".join(str(r["counts"][c]) for c in CLASSES), r["bench"]["disagree"], r["bench"]["matched"]))
    for cat in sorted(failed or {}):
        lines.append("| {} | FAILED | | {} |".format(cat, " | " * (len(CLASSES) - 1)))
    for cat, r in sorted(results.items()):
        bad = [c for c in CLASSES[1:] if c in r["examples"]]
        if not bad and not r["bench"]["examples"]:
            continue
        lines += ["", "### {}".format(cat)]
        for c in bad:
            lines += ["", "**{}** ({})".format(c, r["counts"][c]), "", "| title | deadline | quote | why |", "|---|---|---|---|"]
            for e in r["examples"][c]:
                lines.append("| {} | {} | {} | {} |".format(_cell(e["title"], 60), e["deadline"], _cell(e["quote"]), _cell(e["reason"], 80)))
        if r["bench"]["examples"]:
            lines += ["", "**benchmark closes_month disagrees** (report only)", "", "| item | row | deadline | closes_month |", "|---|---|---|--:|"]
            for e in r["bench"]["examples"]:
                lines.append("| {} | {} | {} | {} |".format(_cell(e["item"], 60), _cell(e["title"], 60), e["deadline"], e["closes_month"]))
    for cat, why in sorted((failed or {}).items()):
        lines += ["", "- {} FAILED: {}".format(cat, why)]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m pipeline.deadline_audit")
    ap.add_argument("shards_dir")
    ap.add_argument("--json-out")
    ap.add_argument("--md-out")
    ap.add_argument("--today", help="YYYY-MM-DD (default: today)")
    args = ap.parse_args(argv)
    today = date.fromisoformat(args.today) if args.today else date.today()
    results, failed = run(args.shards_dir, today)
    markdown = render_markdown(results, failed)
    print(markdown)
    if args.md_out:
        with open(args.md_out, "w") as handle:
            handle.write(markdown)
    if args.json_out:
        with open(args.json_out, "w") as handle:
            json.dump({"summary": summary(results, failed), "results": results}, handle, indent=1, default=str)
    for cat, why in sorted(failed.items()):
        print("ERROR: deadline audit {}: {}".format(cat, why), file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
