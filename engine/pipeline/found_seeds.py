#!/usr/bin/env python3
"""Reviewed research hand-overs -> programme seeds (``generated_seeds/found_<category>.json``).

Input: a JSONL file, one programme a line, with ``name``, ``organiser``, ``category``, ``official_url`` and an optional
``region`` ("US", "India", ...). Only those are used: a seed says which official page to read and what the programme is
called. Status, dates, levels and eligibility are always read from that page by the category's collector, never taken
from the hand-over. The shared seed gate applies (``core.list_leads.build_seeds``), and a page some other seed or an
aggregator owns is left out. Adding is by page: a second run with the same file changes nothing, and nothing is removed.

    python3 -m pipeline.found_seeds FILE [--write]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from core import aggregators, list_leads, no_read, strong_facts

SEED_ORIGIN = "research_found"
STEMS = ("scholarships", "fellowships", "research", "grants", "internship_programmes", "startup_founder", "community",
         "open_source")
PREFIX = "found_"


def seed_of(entry: Dict[str, Any], category: str, taken: Set[Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(seed, "") or (None, why it is left out)."""
    url, name, organiser = (str(entry.get(k) or "").strip() for k in ("official_url", "name", "organiser"))
    if not (url.startswith("http") and name and organiser):
        return None, "incomplete"
    if not aggregators.is_official_url(url):
        return None, "not_official"
    if no_read.stopped(url):
        return None, no_read.SOURCE_TERMS
    if list_leads.page_identity(url) in taken:
        return None, "already_a_seed"
    parts = urlsplit(url)
    host = re.sub(r"[^a-z0-9]+", "-", (parts.hostname or "").lower()).strip("-")
    key = "{}-found-{}-{}".format(category, host[:40], hashlib.sha256(url.encode()).hexdigest()[:8])
    return {
        "source_id": key, "programme_id": key, "programme_name": name, "organizer": organiser, "official_url": url,
        "allowed_path_hints": [parts.path.strip("/")], "check_cadence": "monthly",
        "region_hint": str(entry.get("region") or "Global"), "seed_origin": SEED_ORIGIN, "source_kind": "official",
        strong_facts.FIELD: strong_facts.STRONG,  # a single page of unknown layout
    }, ""


def build(entries: Iterable[Dict[str, Any]], taken: Set[Any]) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    numbered = [dict(entry, id=i) for i, entry in enumerate(entries)]
    return list_leads.build_seeds(
        numbered, lambda e: (e.get("category"), "") if e.get("category") in STEMS else (None, "unknown_category"),
        lambda e, category: seed_of(e, category, taken))


def pages_already_read(seeds_dir: str) -> Set[Any]:
    """Page identities of every committed seed, whatever wrote it, and of the collectors' own registries."""
    from pipeline import benchmark_seeds
    seeds: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(seeds_dir)):
        if name.endswith(".json") and name != "review_rejected.json":
            with open(os.path.join(seeds_dir, name), encoding="utf-8") as handle:
                loaded = json.load(handle)
            seeds += [s for s in loaded if isinstance(s, dict)] if isinstance(loaded, list) else []
    for category in benchmark_seeds.CATEGORY_STEM:
        seeds += list(benchmark_seeds.existing_seeds(category))
    return {list_leads.page_identity(s["official_url"]) for s in seeds if s.get("official_url")}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file")
    parser.add_argument("--seeds-dir", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                            "data", "operations", "generated_seeds"))
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    with open(args.file, encoding="utf-8") as handle:
        entries = [json.loads(line) for line in handle if line.strip()]
    seeds, skipped = build(entries, pages_already_read(args.seeds_dir))
    print("found_seeds: entries={} seeds={} skipped={}".format(
        len(entries), dict(Counter({c: len(s) for c, s in seeds.items()})), skipped))
    if args.write:
        for category, fresh in seeds.items():
            path = os.path.join(args.seeds_dir, PREFIX + category + ".json")
            old = []
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as handle:
                    old = json.load(handle)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(sorted(old + fresh, key=lambda s: s["programme_id"]), handle, indent=1, ensure_ascii=False)
                handle.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
