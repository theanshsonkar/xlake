from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core.paths import OPPORTUNITIES_PATH, OPERATIONS_DIR
from categories import programme_core as _core
from categories.programme_core import (
    APPLICANT_ACTION_TOKENS, APPLICANT_DEADLINE_TOKENS, APPLY_LINK_TOKENS,
    FORMAL_PROGRAMME_TOKENS, MONTHS, MONTH_PATTERN, ORGANIZER_WINDOW_TOKENS,
    ROLLING_TOKENS, ProgrammeConfig, _VisibleText, _application_url,
    _atomic_json, _default_fetch, _evidence, _later_timestamp, _load_json,
    _month_number, _observation, _quote_with, _sentences, _text, _timestamp,
    _year_near, classify_status, detect_applicant_windows, load_generated_seeds,
    parse_date, parse_dates, run_module_cli, validate_verification,
)

SOURCE_REGISTRY = (
    {"source_id": "mitacs-globalink-gri", "programme_id": "research-mitacs-globalink-research-internship", "programme_name": "Mitacs Globalink Research Internship", "organizer": "Mitacs", "official_url": "https://www.mitacs.ca/our-programs/globalink-research-internship-students/", "allowed_path_hints": ["our-programs/globalink-research-internship-students", "globalink"], "check_cadence": "monthly"},
    {"source_id": "daad-rise-germany", "programme_id": "research-daad-rise-germany", "programme_name": "DAAD RISE Germany (Research Internships in Science and Engineering)", "organizer": "DAAD (German Academic Exchange Service)", "official_url": "https://www.daad.de/rise/en/", "allowed_path_hints": ["rise"], "check_cadence": "monthly"},
    {"source_id": "cern-summer-student", "programme_id": "research-cern-summer-student", "programme_name": "CERN Summer Student Programme", "organizer": "CERN", "official_url": "https://home.cern/summer-student-programme/", "allowed_path_hints": ["summer-student-programme", "summer"], "check_cadence": "monthly"},
    {"source_id": "desy-summer-student", "programme_id": "research-desy-summer-student", "programme_name": "DESY Summer Student Programme", "organizer": "DESY (Deutsches Elektronen-Synchrotron)", "official_url": "https://summerstudents.desy.de/", "allowed_path_hints": ["application", ""], "check_cadence": "monthly"},
    {"source_id": "eth-zurich-ssrf", "programme_id": "research-eth-zurich-summer-research-fellowship", "programme_name": "ETH Zurich Student Summer Research Fellowship", "organizer": "ETH Zurich – Department of Computer Science", "official_url": "https://www.inf.ethz.ch/studies/summer-research-fellowship.html", "allowed_path_hints": ["studies/summer-research-fellowship", "summer-research-fellowship"], "check_cadence": "monthly"},
    {"source_id": "epfl-summer", "programme_id": "research-epfl-summer-research", "programme_name": "Summer@EPFL Research Fellowship", "organizer": "EPFL – School of Computer and Communication Sciences", "official_url": "https://summer.epfl.ch/", "allowed_path_hints": [""], "check_cadence": "monthly"},
    {"source_id": "amgen-scholars", "programme_id": "research-amgen-scholars", "programme_name": "Amgen Scholars Program", "organizer": "Amgen Foundation", "official_url": "https://amgenscholars.com/", "allowed_path_hints": [""], "check_cadence": "monthly"},
    {"source_id": "caltech-surf", "programme_id": "research-caltech-surf", "programme_name": "Caltech Summer Undergraduate Research Fellowships (SURF)", "organizer": "Caltech – Student-Faculty Programs", "official_url": "https://sfp.caltech.edu/undergraduate-research/programs/surf", "allowed_path_hints": ["undergraduate-research/programs/surf", "surf"], "check_cadence": "monthly"},
    {"source_id": "riken-ipa", "programme_id": "research-riken-ipa", "programme_name": "RIKEN International Program Associate (IPA)", "organizer": "RIKEN", "official_url": "https://www.riken.jp/en/careers/programs/ipa/index.html", "allowed_path_hints": ["careers/programs/ipa", "ipa"], "check_cadence": "monthly"},
    {"source_id": "nsf-reu", "programme_id": "research-nsf-reu", "programme_name": "NSF Research Experiences for Undergraduates (REU)", "organizer": "U.S. National Science Foundation (NSF)", "official_url": "https://www.nsf.gov/funding/initiatives/reu", "allowed_path_hints": ["funding/initiatives/reu", "reu"], "check_cadence": "monthly"},
)
_SEED_FILE = os.path.join(os.path.dirname(__file__), "research_seeds.json")
if os.path.isfile(_SEED_FILE):
    with open(_SEED_FILE, encoding="utf-8") as _handle:
        SOURCE_REGISTRY = SOURCE_REGISTRY + tuple(json.load(_handle))
STATIC_SOURCE_REGISTRY = SOURCE_REGISTRY


def _combined_source_registry() -> tuple:
    result = list(STATIC_SOURCE_REGISTRY)
    seen_urls = {seed["official_url"] for seed in result}
    seen_ids = {seed["source_id"] for seed in result} | {seed["programme_id"] for seed in result}
    from categories.open_source.programmes import SOURCE_REGISTRY as _oss_registry  # research stays disjoint from open source
    oss_urls = {seed["official_url"] for seed in _oss_registry}
    for seed in load_generated_seeds("research"):
        if (seed["official_url"] in seen_urls
                or seed["official_url"] in oss_urls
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
OBSERVATIONS_PATH = os.path.join(OPERATIONS_DIR, "research_programmes_observations.json")
VERIFICATIONS_PATH = os.path.join(OPERATIONS_DIR, "research_programme_verifications.json")

RESEARCH_CONFIG = ProgrammeConfig(
    category="research",
    opportunity_type="research_programme",
    source_registry=SOURCE_REGISTRY,
    observations_path=OBSERVATIONS_PATH,
    verifications_path=VERIFICATIONS_PATH,
    needs_confirmation_floor=True,
    next_cycle=True,
)


def _base(seed, checked, evidence):
    return _core._base(seed, checked, evidence, RESEARCH_CONFIG)


def parse_programme(seed: Dict, html: str, checked_at: Optional[datetime] = None, final_url: Optional[str] = None) -> Tuple[Optional[Dict], Dict]:
    return _core.parse_programme(seed, html, checked_at, final_url, config=RESEARCH_CONFIG)


def apply_verifications(rows: Iterable[Dict], verifications: Iterable[Dict], now,
                        recheck: Optional[_core.RecheckResult] = None) -> List[Dict]:
    return _core.apply_verifications(rows, verifications, now, config=RESEARCH_CONFIG, recheck=recheck)


def load_verifications(path: str = VERIFICATIONS_PATH) -> List[Dict]:
    return _core.load_verifications(path)


def merge_programmes(records: Iterable[Dict], observations: Iterable[Dict], lake_path: str = OPPORTUNITIES_PATH, observations_path: str = OBSERVATIONS_PATH, now: Optional[str] = None) -> List[Dict]:
    return _core.merge_programmes(records, observations, lake_path, observations_path, now)


def _print_research_stats(stats: Dict) -> None:
    title_rejected = dict(stats.get("title_rejected") or {})
    records_by_status = dict(stats.get("records_by_status") or {})
    print("RESEARCH_STATS")
    print("hand_seeds={}".format(stats.get("hand_seeds", 0)))
    print("generated_seeds={}".format(stats.get("generated_seeds", 0)))
    print("title_rejected_by_reason={}".format(json.dumps(title_rejected, sort_keys=True)))
    print("page_noun_accepted={}".format(stats.get("page_noun_accepted", 0)))
    print("page_noun_dropped={}".format(stats.get("page_noun_dropped", 0)))
    print("name_not_on_page={}".format(stats.get("name_not_on_page", 0)))
    print("fetched={}".format(stats.get("fetched", 0)))
    print("fetch_errors={}".format(stats.get("fetch_errors", 0)))
    print("robots_blocked={}".format(stats.get("robots_blocked", 0)))
    print("cap_skips={}".format(stats.get("cap_skips", 0)))
    print("records_by_status={}".format(json.dumps(records_by_status, sort_keys=True)))
    print("records_with_deadline={}".format(stats.get("records_with_deadline", 0)))


def collect(fetch: Callable[[str], str] = _core._default_fetch, checked_at: Optional[datetime] = None, lake_path: str = OPPORTUNITIES_PATH, observations_path: str = OBSERVATIONS_PATH,
            recheck_fetch: Optional[Callable] = None) -> Dict:
    result = _core.collect(
        RESEARCH_CONFIG,
        fetch=fetch,
        checked_at=checked_at,
        lake_path=lake_path,
        observations_path=observations_path,
        recheck_fetch=recheck_fetch,
    )
    _print_research_stats(result.get("stats", {}))
    return result


def _run_research_cli() -> None:
    if "--apply-verifications" in sys.argv[1:]:
        run_module_cli(RESEARCH_CONFIG)
        return
    result = collect()
    print(json.dumps({"records": len(result["records"]), "observations": len(result["observations"])}, indent=2))


if __name__ == "__main__":
    _run_research_cli()
