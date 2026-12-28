#!/usr/bin/env python3
"""Quoted facts of a reviewed research hand-over -> verification records, beside the seeds of ``pipeline.found_seeds``.

Input: the same JSONL file as ``found_seeds``, whose entries may also carry facts and, for each fact, the sentence of the
official page that states it: ``evidence`` = {"about" | "status" | "deadline" | "opening_date" | "funding" |
"eligibility": {"quote", "url"}}. A fact without its own quote is left out, never copied. ``programme_status`` "listed"
(the page does not say whether it is open) writes no status: the collector's read of the page decides. Only entries whose
seed is committed get a record, and an existing record is never replaced.

    python3 -m pipeline.found_records FILE --date YYYY-MM-DD [--write]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Set, Tuple

from categories import programme_core
from core import list_leads
from pipeline import found_seeds

RECORD_FILES = {"startup_founder": "startup_founder_programme_verifications.json",
                "grants": "grant_programme_verifications.json",
                "fellowships": "fellowship_programme_verifications.json"}
STATUSES = ("open", "rolling", "upcoming")
# record field -> the evidence key that must quote it
FACTS = {"deadline": "deadline", "opening_date": "opening_date", "funding": "funding", "eligibility": "eligibility"}

# A page in these countries writes "$" for its own dollar; standing alone in our record it would read as US dollars.
OWN_DOLLAR = {"CA": "CAD", "AU": "AUD", "NZ": "NZD"}
_BARE_DOLLAR = re.compile(r"(?<![A-Za-z$])(?:CA|AU|NZ|[CA])?\$\s?(?=\d)(?![\d.,]+\s?(?:[kKmM]|million)?\s?(?:USD|CAD|AUD|NZD)\b)")


def own_dollars(text: str, country: Any) -> str:
    """``text`` with a bare "$5,000" of a Canadian, Australian or New Zealand programme as "CAD 5,000"."""
    code = OWN_DOLLAR.get(str(country or "").upper())
    return re.sub(r"\b(%s) \1 " % code, r"\1 ", _BARE_DOLLAR.sub(code + " ", text)) if code and text else text


def _quoted(item: Any) -> bool:
    return isinstance(item, dict) and all(str(item.get(k) or "").strip() for k in ("quote", "url"))


def record_of(entry: Dict[str, Any], seed: Dict[str, Any], day: date) -> Dict[str, Any]:
    """The verification record of one entry: what the entry states and quotes, nothing else."""
    evidence = {k: v for k, v in (entry.get("evidence") or {}).items() if _quoted(v)}
    record: Dict[str, Any] = {
        "programme_id": seed["programme_id"], "title": entry["name"], "organizer": entry["organiser"],
        "verified_at": day.isoformat() + "T00:00:00Z", "verified_by": "manual-ai",
        "recheck_after": (day + timedelta(days=programme_core.DEFAULT_RECHECK_DAYS)).isoformat(),
        "official_url": seed["official_url"], "region": seed["region_hint"]}
    if entry.get("programme_status") in STATUSES and "status" in evidence:
        record["programme_status"] = entry["programme_status"]
    for field, key in FACTS.items():
        if entry.get(field) and key in evidence:
            record[field] = own_dollars(entry[field], entry.get("region")) if field in ("funding", "eligibility") else entry[field]
    if entry.get("apply_url") and "status" in evidence:
        record["application_url"] = entry["apply_url"]
    if entry.get("summary") and "about" in evidence:
        record["summary"] = own_dollars(entry["summary"], entry.get("region"))
    record["official_evidence"] = {k: {"quote": v["quote"], "url": v["url"]} for k, v in evidence.items()}
    return record


def build(entries: Iterable[Dict[str, Any]], seeds: Dict[str, List[Dict[str, Any]]], recorded: Set[str],
          day: date) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """({category: records}, {why left out: count}). ``seeds``: the committed ``found_`` seeds per category."""
    by_page = {(category, list_leads.page_identity(s["official_url"])): s for category, rows in seeds.items() for s in rows}
    out: Dict[str, List[Dict[str, Any]]] = {}
    skipped: Counter = Counter()
    done = set(recorded)
    for entry in entries:
        category = entry.get("category")
        if category not in RECORD_FILES:
            skipped["unknown_category"] += 1
            continue
        seed = by_page.get((category, list_leads.page_identity(str(entry.get("official_url") or ""))))
        if seed is None or seed["programme_id"] in done:
            skipped["no_seed" if seed is None else "already_recorded"] += 1
            continue
        record = record_of(entry, seed, day)
        valid, why = programme_core.validate_verification(record)
        if not valid or not record["official_evidence"]:
            skipped[why or "no_evidence"] += 1
            continue
        done.add(seed["programme_id"])
        out.setdefault(category, []).append(record)
    return out, dict(skipped)


def _load(path: str) -> List[Dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def main(argv=None) -> int:
    default = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "operations")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file")
    parser.add_argument("--date", required=True, type=date.fromisoformat, help="the day the pages were read")
    parser.add_argument("--operations-dir", default=default)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    with open(args.file, encoding="utf-8") as handle:
        entries = [json.loads(line) for line in handle if line.strip()]
    ops = args.operations_dir
    seeds = {c: _load(os.path.join(ops, "generated_seeds", found_seeds.PREFIX + c + ".json")) for c in RECORD_FILES}
    held = {c: _load(os.path.join(ops, name)) for c, name in RECORD_FILES.items()}
    records, skipped = build(entries, seeds, {r["programme_id"] for rows in held.values() for r in rows}, args.date)
    print("found_records: entries={} records={} skipped={}".format(
        len(entries), {c: len(r) for c, r in records.items()}, skipped))
    if args.write:
        for category, fresh in records.items():
            with open(os.path.join(ops, RECORD_FILES[category]), "w", encoding="utf-8") as handle:
                json.dump(held[category] + fresh, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
