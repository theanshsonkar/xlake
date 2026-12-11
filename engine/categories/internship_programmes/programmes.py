"""Internship programmes: schemes with an application window (government internship schemes,
company student programmes, international-organisation traineeships). Single job postings
stay with the board sweep; these rows serve as type ``internship`` in the internships DB.

    python3 -m categories.internship_programmes.programmes [--apply-verifications]
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core.paths import OPPORTUNITIES_PATH, OPERATIONS_DIR
from categories import programme_core as _core
from categories.programme_core import ProgrammeConfig, load_generated_seeds, run_module_cli

STEM = "internship_programmes"  # generated-seed stem and shard name


def _load_static_seed_registry() -> tuple:
    path = os.path.join(os.path.dirname(__file__), STEM + "_seeds.json")
    with open(path, encoding="utf-8") as handle:
        seeds = json.load(handle)
    if not isinstance(seeds, list):
        raise ValueError("internship programme seed registry must be a JSON array")
    return tuple(seeds)


STATIC_SOURCE_REGISTRY = _load_static_seed_registry()


def _combined_source_registry() -> tuple:
    result = list(STATIC_SOURCE_REGISTRY)
    seen_urls = {seed["official_url"] for seed in result}
    seen_ids = {seed["source_id"] for seed in result} | {seed["programme_id"] for seed in result}
    for seed in load_generated_seeds(STEM):
        if (seed["official_url"] in seen_urls
                or seed["source_id"] in seen_ids
                or seed["programme_id"] in seen_ids):
            continue
        result.append(seed)
        seen_urls.add(seed["official_url"])
        seen_ids.update((seed["source_id"], seed["programme_id"]))
    return tuple(result)


SOURCE_REGISTRY = _combined_source_registry()
SEEDS = SOURCE_REGISTRY
SEED_BY_URL = {seed["official_url"]: seed for seed in SOURCE_REGISTRY}
SOURCE_BY_ID = {seed["programme_id"]: seed for seed in SOURCE_REGISTRY}
OBSERVATIONS_PATH = os.path.join(OPERATIONS_DIR, "internship_programmes_observations.json")
VERIFICATIONS_PATH = os.path.join(OPERATIONS_DIR, "internship_programme_verifications.json")

INTERNSHIP_CONFIG = ProgrammeConfig(
    category="internship",
    opportunity_type="internship_programme",
    source_registry=SOURCE_REGISTRY,
    observations_path=OBSERVATIONS_PATH,
    verifications_path=VERIFICATIONS_PATH,
    needs_confirmation_floor=True,
    next_cycle=True,
)


def parse_programme(seed: Dict, html: str, checked_at: Optional[datetime] = None,
                    final_url: Optional[str] = None) -> Tuple[Optional[Dict], Dict]:
    return _core.parse_programme(seed, html, checked_at, final_url, config=INTERNSHIP_CONFIG)


def apply_verifications(rows: Iterable[Dict], verifications: Iterable[Dict], now,
                        recheck: Optional[_core.RecheckResult] = None) -> List[Dict]:
    return _core.apply_verifications(rows, verifications, now, config=INTERNSHIP_CONFIG, recheck=recheck)


def load_verifications(path: str = VERIFICATIONS_PATH) -> List[Dict]:
    return _core.load_verifications(path)


def merge_programmes(records: Iterable[Dict], observations: Iterable[Dict], lake_path: str = OPPORTUNITIES_PATH,
                     observations_path: str = OBSERVATIONS_PATH, now: Optional[str] = None) -> List[Dict]:
    return _core.merge_programmes(records, observations, lake_path, observations_path, now)


def collect(fetch: Callable[[str], str] = _core._default_fetch, checked_at: Optional[datetime] = None,
            lake_path: str = OPPORTUNITIES_PATH, observations_path: str = OBSERVATIONS_PATH,
            recheck_fetch: Optional[Callable] = None) -> Dict:
    result = _core.collect(
        INTERNSHIP_CONFIG,
        fetch=fetch,
        checked_at=checked_at,
        lake_path=lake_path,
        observations_path=observations_path,
        recheck_fetch=recheck_fetch,
    )
    stats = result.get("stats", {})
    print("INTERNSHIP_PROGRAMME_STATS hand_seeds={} generated_seeds={} fetched={} fetch_errors={} "
          "robots_blocked={} records_by_status={}".format(
              len(STATIC_SOURCE_REGISTRY), len(SOURCE_REGISTRY) - len(STATIC_SOURCE_REGISTRY),
              stats.get("fetched", 0), stats.get("fetch_errors", 0), stats.get("robots_blocked", 0),
              json.dumps(dict(stats.get("records_by_status") or {}), sort_keys=True)))
    return result


def main(argv: Optional[List[str]] = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if "--apply-verifications" in args:
        run_module_cli(INTERNSHIP_CONFIG)
        return
    result = collect()
    print(json.dumps({"records": len(result["records"]), "observations": len(result["observations"])}, indent=2))


if __name__ == "__main__":
    main()
