from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core import shards
from core.paths import OPPORTUNITIES_PATH, OPERATIONS_DIR
from categories import programme_core as _core
from categories.programme_core import (
    APPLICANT_ACTION_TOKENS, APPLICANT_DEADLINE_TOKENS, APPLY_LINK_TOKENS,
    FORMAL_PROGRAMME_TOKENS, MONTHS, MONTH_PATTERN, ORGANIZER_WINDOW_TOKENS,
    ROLLING_TOKENS, ProgrammeConfig, _VisibleText, _application_url,
    _atomic_json, _default_fetch, _evidence, _later_timestamp,
    _month_number, _observation, _quote_with, _sentences, _text, _timestamp,
    _year_near, classify_status, detect_applicant_windows, load_generated_seeds,
    parse_date, parse_dates, validate_verification,
)

def _load_static_seed_registry() -> tuple:
    path = os.path.join(os.path.dirname(__file__), "startup_founder_seeds.json")
    with open(path, encoding="utf-8") as handle:
        seeds = json.load(handle)
    if not isinstance(seeds, list):
        raise ValueError("startup seed registry must be a JSON array")
    return tuple(seeds)


# Hand-picked official programme seeds.  Hub files remain discovery inputs only.
STATIC_SOURCE_REGISTRY = _load_static_seed_registry()


def _combined_source_registry() -> tuple:
    result = list(STATIC_SOURCE_REGISTRY)
    seen_urls = {seed["official_url"] for seed in result}
    seen_ids = {seed["source_id"] for seed in result} | {seed["programme_id"] for seed in result}
    for seed in load_generated_seeds("startup_founder"):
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
OBSERVATIONS_PATH = os.path.join(OPERATIONS_DIR, "startup_founder_programmes_observations.json")
VERIFICATIONS_PATH = os.path.join(OPERATIONS_DIR, "startup_founder_programme_verifications.json")
STARTUP_FOUNDER_CONFIG = ProgrammeConfig(
    category="startup-founder",
    opportunity_type="programme",
    source_registry=SOURCE_REGISTRY,
    observations_path=OBSERVATIONS_PATH,
    verifications_path=VERIFICATIONS_PATH,
    needs_confirmation_floor=True,
    next_cycle=True,
    yearless_horizon_days=150,  # a founder round is open for weeks, not half a year
)


def _base(seed, checked, evidence):
    return _core._base(seed, checked, evidence, STARTUP_FOUNDER_CONFIG)


def parse_programme(seed: Dict, html: str, checked_at: Optional[datetime] = None, final_url: Optional[str] = None) -> Tuple[Optional[Dict], Dict]:
    return _core.parse_programme(seed, html, checked_at, final_url, config=STARTUP_FOUNDER_CONFIG)


def _postprocess(rows: Iterable[Dict], verifications: Iterable[Dict], today: Optional[date] = None) -> List[Dict]:
    """Quote-backed manual verification over parser output (``programme_core.overlay_verifications``)."""
    return _core.overlay_verifications(rows, verifications, SOURCE_BY_ID, today)


def apply_verifications(rows: Iterable[Dict], verifications: Iterable[Dict], now,
                        recheck: Optional[_core.RecheckResult] = None) -> List[Dict]:
    verifications = list(verifications)
    return _postprocess(
        _core.apply_verifications(rows, verifications, now, config=STARTUP_FOUNDER_CONFIG, recheck=recheck),
        verifications,
        _core.clock_date(now),
    )


def load_verifications(path: str = VERIFICATIONS_PATH) -> List[Dict]:
    return _core.load_verifications(path)


def merge_programmes(records: Iterable[Dict], observations: Iterable[Dict], lake_path: str = OPPORTUNITIES_PATH, observations_path: str = OBSERVATIONS_PATH, now: Optional[str] = None) -> List[Dict]:
    return _core.merge_programmes(records, observations, lake_path, observations_path, now)


def collect(fetch: Callable[[str], str] = _core._default_fetch, checked_at: Optional[datetime] = None, lake_path: str = OPPORTUNITIES_PATH, observations_path: str = OBSERVATIONS_PATH,
            recheck_fetch: Optional[Callable] = None) -> Dict:
    result = _core.collect(
        STARTUP_FOUNDER_CONFIG,
        fetch=fetch,
        checked_at=checked_at,
        lake_path=lake_path,
        observations_path=observations_path,
        recheck_fetch=recheck_fetch,
    )
    verifications = load_verifications(STARTUP_FOUNDER_CONFIG.verifications_path)
    merged = apply_verifications(
        shards.read_rows(lake_path), verifications,
        (checked_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        recheck=result.get("recheck"),
    )
    _atomic_json(lake_path, merged)
    result["merged"] = merged
    return result


def _apply_verifications_cli(config: ProgrammeConfig = STARTUP_FOUNDER_CONFIG) -> None:
    rows = shards.read_rows(OPPORTUNITIES_PATH)
    verifications = load_verifications(config.verifications_path)
    valid_count = sum(1 for verification in verifications if validate_verification(verification)[0])
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rechecked, _counts = _core.recheck_and_report(verifications, config.category, now)
    updated = apply_verifications(rows, verifications, now, recheck=rechecked)
    _atomic_json(OPPORTUNITIES_PATH, updated)
    print(json.dumps({
        "verification_records": len(verifications),
        "valid_records": valid_count,
        "programme_rows": sum(1 for row in updated if row.get("record_type") == "programme"),
    }, indent=2))


def run_module_cli(config: ProgrammeConfig = STARTUP_FOUNDER_CONFIG, argv=None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if "--apply-verifications" in args:
        _apply_verifications_cli(config)
    else:
        result = collect()
        print(json.dumps({"records": len(result["records"]), "observations": len(result["observations"])}, indent=2))


if __name__ == "__main__":
    run_module_cli(STARTUP_FOUNDER_CONFIG)
