from __future__ import annotations

import json
import os
import sys
from copy import deepcopy
from datetime import date, datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core import lifecycle, shards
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

SOURCE_REGISTRY = (
    {"source_id": "grant-otf-internet-freedom-fund", "programme_id": "grant-otf-internet-freedom-fund", "programme_name": "Open Technology Fund — Internet Freedom Fund", "organizer": "Open Technology Fund", "official_url": "https://www.opentech.fund/funds/internet-freedom-fund/", "allowed_path_hints": ["funds/internet-freedom-fund"], "check_cadence": "monthly"},
    {"source_id": "grant-ethereum-ecosystem-support-program", "programme_id": "grant-ethereum-ecosystem-support-program", "programme_name": "Ethereum Foundation — Ecosystem Support Program", "organizer": "Ethereum Foundation", "official_url": "https://esp.ethereum.foundation/", "allowed_path_hints": [""], "check_cadence": "monthly"},
    {"source_id": "grant-awesome-foundation-grant-application", "programme_id": "grant-awesome-foundation-grant-application", "programme_name": "Awesome Foundation — Grant Application", "organizer": "Awesome Foundation", "official_url": "https://www.awesomefoundation.org/en/submissions/new", "allowed_path_hints": ["en/submissions/new"], "check_cadence": "monthly"},
    {"source_id": "grant-pollination-daily-grants", "programme_id": "grant-pollination-daily-grants", "programme_name": "The Pollination Project — Daily Grants", "organizer": "The Pollination Project", "official_url": "https://thepollinationproject.org/apply/", "allowed_path_hints": ["apply"], "check_cadence": "monthly"},
    {"source_id": "grant-national-geographic-okavango-ecosystem-dynamics", "programme_id": "grant-national-geographic-okavango-ecosystem-dynamics", "programme_name": "National Geographic Society — Understanding Ecosystem Dynamics and the Ecology of the Okavango River Basin", "organizer": "National Geographic Society", "official_url": "https://funding.nationalgeographic.org/s/fundingopportunity/119Hr000000byRrIAI/understanding-ecosystem-dynamics-ecology-of-the-okavango-river-basin", "allowed_path_hints": ["s/fundingopportunity/119Hr000000byRrIAI"], "check_cadence": "monthly"},
)


def _load_seed_file() -> tuple:
    path = os.path.join(os.path.dirname(__file__), "grant_seeds.json")
    with open(path, encoding="utf-8") as handle:
        seeds = json.load(handle)
    if not isinstance(seeds, list):
        raise ValueError("seed file must be a JSON array")
    return tuple(seeds)


# Hand-picked official programme seeds (hubs stay discovery-only).
STATIC_SOURCE_REGISTRY = SOURCE_REGISTRY + _load_seed_file()


def _combined_source_registry() -> tuple:
    result = list(STATIC_SOURCE_REGISTRY)
    seen_urls = {seed["official_url"] for seed in result}
    seen_ids = {seed["source_id"] for seed in result} | {seed["programme_id"] for seed in result}
    for seed in load_generated_seeds("grants"):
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
OBSERVATIONS_PATH = os.path.join(OPERATIONS_DIR, "grant_programmes_observations.json")
VERIFICATIONS_PATH = os.path.join(OPERATIONS_DIR, "grant_programme_verifications.json")
GRANT_CONFIG = ProgrammeConfig(
    category="grant",
    opportunity_type="grant",
    source_registry=SOURCE_REGISTRY,
    observations_path=OBSERVATIONS_PATH,
    verifications_path=VERIFICATIONS_PATH,
    needs_confirmation_floor=True,
    next_cycle=True,
)


def _base(seed, checked, evidence):
    return _core._base(seed, checked, evidence, GRANT_CONFIG)


def parse_programme(seed: Dict, html: str, checked_at: Optional[datetime] = None, final_url: Optional[str] = None) -> Tuple[Optional[Dict], Dict]:
    return _core.parse_programme(seed, html, checked_at, final_url, config=GRANT_CONFIG)


_FACT_EVIDENCE_KEYS = {
    "programme_status": ("status", "programme_status"),
    "opening_date": ("opening_date", "status"),
    "deadline": ("deadline",),
    "eligibility": ("eligibility",),
    "funding": ("funding",),
    "international_eligibility": ("international_eligibility",),
}


def _verified_by_id(verifications: Iterable[Dict]) -> Dict[str, Dict]:
    verified = {}
    for verification in verifications:
        programme_id = verification.get("programme_id")
        if programme_id in SOURCE_BY_ID and validate_verification(verification)[0]:
            verified[programme_id] = verification
    return verified


def _fact_is_backed(verification: Dict, field: str) -> bool:
    value = verification.get(field)
    if value in (None, ""):
        return False
    evidence = verification.get("official_evidence")
    if not isinstance(evidence, dict):
        return False
    return any(
        isinstance(evidence.get(key), dict)
        and str(evidence[key].get("quote", "")).strip()
        and str(evidence[key].get("url", "")).strip()
        for key in _FACT_EVIDENCE_KEYS[field]
    )


def _postprocess(rows: Iterable[Dict], verifications: Iterable[Dict], today: Optional[date] = None) -> List[Dict]:
    """Overlay quote-backed manual verification onto parser output.

    Parser facts already carry page quotes as evidence, so they are kept;
    a valid verification record only overrides the fields it backs.
    """
    result = deepcopy(list(rows))
    verified_by_id = _verified_by_id(verifications)
    fact_fields = ("programme_status", "opening_date", "deadline", "eligibility", "funding", "international_eligibility")

    for row in result:
        if row.get("record_type") != "programme" or row.get("programme_id") not in SOURCE_BY_ID:
            continue
        verification = verified_by_id.get(row["programme_id"])
        if verification:
            evidence = row.get("official_evidence")
            if not isinstance(evidence, dict):
                evidence = {}
                row["official_evidence"] = evidence
            for field in fact_fields:
                if _fact_is_backed(verification, field):
                    row[field] = verification[field]
                    for key in _FACT_EVIDENCE_KEYS[field]:
                        if key in verification.get("official_evidence", {}):
                            evidence[key] = deepcopy(verification["official_evidence"][key])
        status = row.get("programme_status")
        if (status in ("open", "opening_soon", "rolling", "upcoming") and not lifecycle.pending_confirmation(row)
                and not lifecycle.deadline_passed(row, today=today)):
            lifecycle.transition(row, lifecycle.SEEN_OPEN)
        elif status in ("closed", "ended"):
            lifecycle.transition(row, lifecycle.SEEN_CLOSED)
        elif status not in ("open", "opening_soon", "rolling", "upcoming"):
            lifecycle.transition(row, lifecycle.NEEDS_CONFIRMATION)
    return result


def apply_verifications(rows: Iterable[Dict], verifications: Iterable[Dict], now,
                        recheck: Optional[_core.RecheckResult] = None) -> List[Dict]:
    verifications = list(verifications)
    return _postprocess(
        _core.apply_verifications(rows, verifications, now, config=GRANT_CONFIG, recheck=recheck),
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
        GRANT_CONFIG,
        fetch=fetch,
        checked_at=checked_at,
        lake_path=lake_path,
        observations_path=observations_path,
        recheck_fetch=recheck_fetch,
    )
    verifications = load_verifications(GRANT_CONFIG.verifications_path)
    merged = apply_verifications(
        shards.read_rows(lake_path), verifications,
        (checked_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        recheck=result.get("recheck"),
    )
    _atomic_json(lake_path, merged)
    result["merged"] = merged
    return result


def _apply_verifications_cli(config: ProgrammeConfig = GRANT_CONFIG) -> None:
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


def run_module_cli(config: ProgrammeConfig = GRANT_CONFIG, argv=None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if "--apply-verifications" in args:
        _apply_verifications_cli(config)
    else:
        result = collect()
        print(json.dumps({"records": len(result["records"]), "observations": len(result["observations"])}, indent=2))


if __name__ == "__main__":
    run_module_cli(GRANT_CONFIG)
