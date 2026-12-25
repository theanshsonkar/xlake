from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core import shards
from core.paths import OPPORTUNITIES_PATH, OPERATIONS_DIR
from categories import official_listings, programme_core as _core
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
    {"source_id": "scholarship-fulbright", "programme_id": "scholarship-fulbright-foreign-student-program", "programme_name": "Fulbright Foreign Student Program", "organizer": "U.S. Department of State / Institute of International Education", "official_url": "https://foreign.fulbrightonline.org/about/foreign-student-program", "allowed_path_hints": ["about/foreign-student-program"], "check_cadence": "monthly"},
    # The scholarship's page on ox.ac.uk refuses readers; the Law Faculty's page is the university's own and states the same scheme.
    {"source_id": "scholarship-clarendon", "programme_id": "scholarship-clarendon", "programme_name": "Clarendon Scholarships", "organizer": "University of Oxford", "official_url": "https://www.law.ox.ac.uk/admissions/scholarships-index/other-sources-funding-index/clarendon-scholarships", "allowed_path_hints": ["clarendon-scholarships"], "check_cadence": "monthly", "fact_policy": "strong"},
    {"source_id": "scholarship-rhodes", "programme_id": "scholarship-rhodes", "programme_name": "Rhodes Scholarship", "organizer": "Rhodes Trust", "official_url": "https://www.rhodeshouse.ox.ac.uk/scholarships/the-rhodes-scholarship/", "allowed_path_hints": ["scholarships/the-rhodes-scholarship"], "check_cadence": "monthly"},
    {"source_id": "scholarship-gates-cambridge", "programme_id": "scholarship-gates-cambridge", "programme_name": "Gates Cambridge Scholarships", "organizer": "Gates Cambridge Trust", "official_url": "https://www.gatescambridge.org/apply/eligibility/", "allowed_path_hints": ["apply/eligibility"], "check_cadence": "monthly"},
    {"source_id": "scholarship-knight-hennessy", "programme_id": "scholarship-knight-hennessy", "programme_name": "Knight-Hennessy Scholars", "organizer": "Stanford University", "official_url": "https://knight-hennessy.stanford.edu/admission", "allowed_path_hints": ["admission"], "check_cadence": "monthly"},
    {"source_id": "scholarship-daad", "programme_id": "scholarship-daad", "programme_name": "DAAD Scholarships & Funding", "organizer": "DAAD", "official_url": "https://www.daad.de/en/studying-in-germany/scholarships/", "allowed_path_hints": ["en/studying-in-germany/scholarships"], "check_cadence": "monthly"},
    {"source_id": "scholarship-schwarzman", "programme_id": "scholarship-schwarzman", "programme_name": "Schwarzman Scholars", "organizer": "Schwarzman Scholars", "official_url": "https://www.schwarzmanscholars.org/admissions/", "allowed_path_hints": ["admissions"], "check_cadence": "monthly"},
    {"source_id": "scholarship-commonwealth-masters", "programme_id": "scholarship-commonwealth-masters", "programme_name": "Commonwealth Master's Scholarships", "organizer": "Commonwealth Scholarship Commission in the UK", "official_url": "https://cscuk.fcdo.gov.uk/scholarships/commonwealth-masters-scholarships/", "allowed_path_hints": ["scholarships/commonwealth-masters-scholarships"], "check_cadence": "monthly"},
    {"source_id": "scholarship-erasmus-mundus", "programme_id": "scholarship-erasmus-mundus-joint-masters", "programme_name": "Erasmus Mundus Joint Masters", "organizer": "European Commission", "official_url": "https://erasmus-plus.ec.europa.eu/opportunities/opportunities-for-individuals/students/erasmus-mundus-joint-masters", "allowed_path_hints": ["opportunities/opportunities-for-individuals/students/erasmus-mundus-joint-masters"], "check_cadence": "monthly"},
    {"source_id": "scholarship-stipendium-hungaricum", "programme_id": "scholarship-stipendium-hungaricum", "programme_name": "Stipendium Hungaricum", "organizer": "Tempus Public Foundation", "official_url": "https://stipendiumhungaricum.hu/", "allowed_path_hints": [""], "check_cadence": "monthly"},
    {"source_id": "scholarship-turkiye", "programme_id": "scholarship-turkiye", "programme_name": "Türkiye Scholarships", "organizer": "Presidency for Turks Abroad and Related Communities (YTB)", "official_url": "https://www.turkiyeburslari.gov.tr/", "allowed_path_hints": [""], "check_cadence": "monthly"},
)


def _load_seed_file() -> tuple:
    path = os.path.join(os.path.dirname(__file__), "scholarship_seeds.json")
    with open(path, encoding="utf-8") as handle:
        seeds = json.load(handle)
    if not isinstance(seeds, list):
        raise ValueError("seed file must be a JSON array")
    return tuple(seeds)


# Hand-picked official programme seeds (hubs stay discovery-only).
STATIC_SOURCE_REGISTRY = SOURCE_REGISTRY + _load_seed_file()
GENERATED_SEEDS_ENV = _core.GENERATED_SEEDS_ENV
REQUIRED_SEED_FIELDS = _core.REQUIRED_SEED_FIELDS


def _combined_source_registry() -> tuple:
    result = list(STATIC_SOURCE_REGISTRY)
    seen_urls = {seed["official_url"] for seed in result}
    seen_ids = {seed["source_id"] for seed in result} | {seed["programme_id"] for seed in result}
    for seed in load_generated_seeds("scholarships"):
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
OBSERVATIONS_PATH = os.path.join(OPERATIONS_DIR, "scholarship_programmes_observations.json")
VERIFICATIONS_PATH = os.path.join(OPERATIONS_DIR, "scholarship_programme_verifications.json")

SCHOLARSHIP_CONFIG = ProgrammeConfig(
    category="scholarship",
    opportunity_type="scholarship",
    source_registry=SOURCE_REGISTRY,
    observations_path=OBSERVATIONS_PATH,
    verifications_path=VERIFICATIONS_PATH,
    needs_confirmation_floor=True,
    next_cycle=True,
    listings=official_listings.load_specs("scholarship"),
)


def _base(seed, checked, evidence):
    return _core._base(seed, checked, evidence, SCHOLARSHIP_CONFIG)


def parse_programme(seed: Dict, html: str, checked_at: Optional[datetime] = None, final_url: Optional[str] = None) -> Tuple[Optional[Dict], Dict]:
    return _core.parse_programme(seed, html, checked_at, final_url, config=SCHOLARSHIP_CONFIG)


def _postprocess(rows: Iterable[Dict], verifications: Iterable[Dict], today: Optional[date] = None) -> List[Dict]:
    """Quote-backed manual verification over parser output (``programme_core.overlay_verifications``)."""
    return _core.overlay_verifications(rows, verifications, SOURCE_BY_ID, today)


def apply_verifications(rows: Iterable[Dict], verifications: Iterable[Dict], now,
                        recheck: Optional[_core.RecheckResult] = None) -> List[Dict]:
    verifications = list(verifications)
    applied = _core.apply_verifications(rows, verifications, now, config=SCHOLARSHIP_CONFIG, recheck=recheck)
    return _postprocess(applied, verifications, _core.clock_date(now))


def load_verifications(path: str = VERIFICATIONS_PATH) -> List[Dict]:
    return _core.load_verifications(path)


def merge_programmes(records: Iterable[Dict], observations: Iterable[Dict], lake_path: str = OPPORTUNITIES_PATH, observations_path: str = OBSERVATIONS_PATH, now: Optional[str] = None) -> List[Dict]:
    return _core.merge_programmes(records, observations, lake_path, observations_path, now)


def collect(fetch: Callable[[str], str] = _core._default_fetch, checked_at: Optional[datetime] = None, lake_path: str = OPPORTUNITIES_PATH, observations_path: str = OBSERVATIONS_PATH,
            recheck_fetch: Optional[Callable] = None) -> Dict:
    result = _core.collect(
        SCHOLARSHIP_CONFIG,
        fetch=fetch,
        checked_at=checked_at,
        lake_path=lake_path,
        observations_path=observations_path,
        recheck_fetch=recheck_fetch,
    )
    verifications = load_verifications(SCHOLARSHIP_CONFIG.verifications_path)
    merged = apply_verifications(
        shards.read_rows(lake_path), verifications,
        (checked_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        recheck=result.get("recheck"),
    )
    try:
        from categories import guideline_funding
        merged = guideline_funding.enrich_rows(merged)
    except Exception as error:  # enrichment is best-effort; never block collection
        print("guideline funding enrichment skipped: {}".format(error), file=sys.stderr)
    _atomic_json(lake_path, merged)
    result["merged"] = merged
    return result


def _apply_verifications_cli(config: ProgrammeConfig = SCHOLARSHIP_CONFIG) -> None:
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


def run_module_cli(config: ProgrammeConfig = SCHOLARSHIP_CONFIG, argv=None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if "--apply-verifications" in args:
        _apply_verifications_cli(config)
    else:
        result = collect()
        print(json.dumps({"records": len(result["records"]), "observations": len(result["observations"])}, indent=2))


if __name__ == "__main__":
    run_module_cli(SCHOLARSHIP_CONFIG)
