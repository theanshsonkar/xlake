"""Generic, data-driven collection of official open-source programmes."""
from __future__ import annotations

import difflib
import json
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html import unescape as _html_unescape
from html.parser import HTMLParser
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from core import aggregators, audience, bot_challenge
from core import deadline_followup as followup
from core import cycles, date_source, evidence_page, fact_owner, fact_quotes, lifecycle, main_content, name_match, org_names, page_sections, page_subject, pagetext, pdftext, recheck, robots, shards, strong_facts
from categories import programme_enrich as enrich
from categories.stem import is_junk_title, is_stem_programme, is_vacancy_text
from core.paths import OPPORTUNITIES_PATH, OPERATIONS_DIR
from core import applicant_countries, apply_label, listed_page, programme_reads, read_state, seed_health, serving_quality, similar_pairs
from core import audience as audience_rules
from core.seed_filters import _merge_seed_filter_reason, heal_seed_urls, non_page_host_reason
from core.award_db import is_missing_page
from core.opportunity_text import not_yet_open_statement, stated_closed
from core.opportunity_text import (  # noqa: F401 - re-exported for existing callers
    current_cycle,
    deadlines_of_different_items, soonest_of_groups,
    APPLICANT_ACTION_TOKENS,
    APPLICANT_DEADLINE_TOKENS,
    MONTHS,
    MONTH_PATTERN,
    OPENING_QUOTE_MAX,
    ORGANIZER_WINDOW_TOKENS,
    ROLLING_TOKENS,
    cell_kind,
    classify_status,
    closing_from_opening_quote,
    detect_applicant_windows,
    detect_deadline_pattern,
    numeric_date_order,
    detect_deadline_varies,
    detect_next_opening,
    detect_recurrence,
    detect_opens_pattern,
    detect_stated_opening,
    is_quality_evidence,
    official_opening_quote,
    parse_date,
    parse_dates,
    quote_has_date,
    rolling_quote,
    _ABBREV_DOT,
    _APPLY_WORD,
    _CLOSED_CONTEXT_PATTERN,
    _CLOSED_PATTERNS,
    _DEADLINE_EXCLUSION_TOKENS,
    _DEGREE_DATE,
    _GENERIC_CLOSED_PATTERN,
    _LEXICAL_RELEVANCE_TOKENS,
    _MONTH_NUM,
    _NOT_OPENING,
    _OPENING_CUE,
    _OPENING_PATTERNS,
    _OPENS_VERB,
    _OPEN_NEGATION,
    _OPEN_NOW_PATTERNS,
    _ORD,
    _PAST_HINT,
    _RANGE_JOIN,
    _RECUR,
    _clean_quote,
    _deadline_candidate,
    _deadline_cue_matches,
    _evidence,
    _infer_date,
    _lexical_status,
    final_date,
    _month_number,
    _open_now,
    _open_now_sentence,
    last_occurrence,
    says_open,
    _opening_ok,
    _quote_with,
    _sentences,
    _year_near,
)

@dataclass(frozen=True)
class ProgrammeConfig:
    category: str
    opportunity_type: str
    source_registry: tuple
    observations_path: str
    verifications_path: str
    needs_confirmation_floor: bool = False
    next_cycle: bool = False  # past-deadline recurring programmes -> upcoming + next_cycle_hint
    # a closing day written without a year, further ahead than this on a page that does not say it is open, was last year's
    yearless_horizon_days: Optional[int] = None
    record_type: str = "programme"  # "hackathon" for the hackathons verification overlay
    listings: tuple = ()  # official listing specs read each run (categories.official_listings)


GENERATED_SEEDS_ENV = "XLAKE_GENERATED_SEEDS_DIR"
REQUIRED_SEED_FIELDS = (
    "source_id", "programme_id", "programme_name", "organizer", "official_url",
    "allowed_path_hints", "check_cadence",
)
# Optional generated-seed fields that reach the collector (region_hint fills a row's region;
# seed_origin records which generator wrote the seed, alternate_for the benchmark primary URL an alternate replaces,
# scope who may apply in terms of institutions: ``core.audience.SCOPES``, absent = open).
PASSTHROUGH_SEED_FIELDS = ("region_hint", "seed_origin", "alternate_for", "scope", strong_facts.FIELD)


def _finder_seeds_kept(stem: str, seeds: list, taken_urls: set) -> list:
    """Finder seeds get the same durable name/URL filters as hub seeds."""
    return [seed for seed in seeds
            if isinstance(seed, dict) and seed.get("official_url") not in taken_urls
            and not _merge_seed_filter_reason(stem, seed.get("programme_name"), seed.get("official_url"))]


def generated_seeds_dir() -> Optional[str]:
    """The generated-seed registry directory (``XLAKE_GENERATED_SEEDS_DIR``), or None when unset.

    One rule for reading and writing: without the setting no generated seed is loaded and none is
    persisted (seed health, ``core.seed_health``), so a local run or a test never rewrites the
    committed registry. The CI workflows always set it."""
    return os.environ.get(GENERATED_SEEDS_ENV, "").strip() or None


REVIEW_REJECTED_FILE = "review_rejected.json"


def review_rejected_urls(generated_dir: str) -> set:
    """Official URLs a human review rejected (``generated_seeds/review_rejected.json``: [{official_url, reason,
    reviewed_at}]). Generators (Common Crawl, award databases, finders) re-judge pages on their own schedule and
    could re-admit one; loading drops them here, the one place every generated seed passes."""
    path = os.path.join(generated_dir, REVIEW_REJECTED_FILE)
    if not os.path.isfile(path):
        return set()
    with open(path, encoding="utf-8") as handle:
        entries = json.load(handle)
    if not isinstance(entries, list):
        raise ValueError("{} must be a JSON array".format(REVIEW_REJECTED_FILE))
    return {entry["official_url"] for entry in entries if isinstance(entry, dict) and entry.get("official_url")}


def load_generated_seeds(stem: str) -> tuple:
    """Load an optional canonical generated-seed registry for a category."""
    generated_dir = generated_seeds_dir()
    if not generated_dir:
        return ()
    seeds = []
    rejected = review_rejected_urls(generated_dir)
    for name in (stem, "finder_" + stem, "benchmark_" + stem, "reu_" + stem, "list_" + stem, "found_" + stem,
                 "uni_" + stem, "cc_" + stem):
        path = os.path.join(generated_dir, "{}.json".format(name))
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
        if not isinstance(loaded, list):
            raise ValueError("generated {} seed registry must be a JSON array".format(name))
        if name == stem:
            # Hub seeds: the name cleaning and the durable name/URL negatives apply on load too, so a rule added
            # after a seed was admitted takes effect at once instead of waiting for the next hub regeneration (merge).
            loaded = [dict(seed, programme_name=serving_quality.clean_title(seed.get("programme_name")))
                      for seed in loaded if isinstance(seed, dict)]
            loaded = [seed for seed in loaded if not _merge_seed_filter_reason(
                stem, seed.get("programme_name"), seed.get("official_url"))]
        elif name in ("finder_" + stem, "uni_" + stem, "cc_" + stem):
            # uni_: university/institute pages open to external applicants (pipeline.university_programmes);
            # cc_: pages found in the Common Crawl URL index and admitted by the shared gate (pipeline.cc_discovery);
            # the finder's durable name/URL filters apply to all of them on load.
            loaded = _finder_seeds_kept(stem, loaded, {s.get("official_url") for s in seeds})
        elif name in ("benchmark_" + stem, "reu_" + stem, "list_" + stem, "found_" + stem):
            # benchmark: curated from the coverage benchmark; reu_: NSF REU leads confirmed on the site's own page
            # (pipeline.reu_leads); list_: official structured lists (pipeline.list_leads);
            # found_: reviewed research hand-overs (pipeline.found_seeds). All are already filtered at the source; only de-duplicated.
            # Curated from the coverage benchmark (pipeline.benchmark_seeds); only de-duplicated.
            taken = {s.get("official_url") for s in seeds}
            loaded = [seed for seed in loaded if isinstance(seed, dict) and seed.get("official_url") not in taken]
        # Every generator's seeds: a placeholder-image/CDN/asset URL is never a programme page.
        loaded = [seed for seed in loaded
                  if not (isinstance(seed, dict) and non_page_host_reason(seed.get("official_url")))]
        # Every generator's seeds: a page a human review rejected stays out even if its generator re-admits it.
        loaded = [seed for seed in loaded if not (isinstance(seed, dict) and seed.get("official_url") in rejected)]
        seeds.extend(loaded)
    if not seeds:
        return ()
    seeds = heal_seed_urls(seeds)
    # The category run's read facts (core.seed_health) win over the legacy values inside hub seed entries.
    health = seed_health.load(seed_health.health_path(generated_dir, stem))
    seeds = [seed_health.overlay(seed, health) for seed in seeds]
    for index, seed in enumerate(seeds):
        optional_fields = {"first_seen", "last_seen", "last_confirmed", "added_at", "generated_at", "needs_page_noun", "dead_strikes", "tech_ok",
                           "source_kind", "discovered_from"} | set(PASSTHROUGH_SEED_FIELDS)
        if (not isinstance(seed, dict)
                or set(seed) - set(REQUIRED_SEED_FIELDS) - optional_fields
                or not set(REQUIRED_SEED_FIELDS) <= set(seed)):
            raise ValueError("generated {} seed {} has an invalid schema".format(stem, index))
    normalized = []
    for seed in seeds:
        value = {field: seed[field] for field in REQUIRED_SEED_FIELDS}
        if seed.get("needs_page_noun"):
            value["needs_page_noun"] = True
        if seed.get("dead_strikes"):
            value["dead_strikes"] = int(seed["dead_strikes"])
        if seed.get("tech_ok") is True:
            value["tech_ok"] = True
        strong_facts.policy_of(seed)  # an unknown fact_policy is an invalid seed
        for field in PASSTHROUGH_SEED_FIELDS:
            if isinstance(seed.get(field), str) and seed[field]:
                value[field] = seed[field]
        normalized.append(value)
    return tuple(normalized)
# Shared title/host quality data for generated programme seeds.  Keep this
# category-neutral so hub discovery and collection enforce the same policy.
PROGRAMME_NOUNS = (
    "fellowship", "fellowships", "scholar", "scholars", "scholarship",
    "scholarships", "program", "programs", "programme", "programmes",
    "award", "awards", "grant", "grants", "fund", "credits", "challenge",
    "season of", "summer of code", "outreachy", "residency", "residencies",
    "prize", "prizes", "summer school", "summer schools", "bootcamp",
    "bootcamps", "research experience", "research experiences",
    "internship programme", "internship program", "mentorship", "mentorships",
    "initiative", "initiatives", "foundation", "academy", "academies",
)
COMMUNITY_SPECIFIC_NOUN_PATTERN = (
    r"(?<![a-z0-9])(?:community|communities|ambassadors?|clubs?|"
    r"champions?|developer\s+groups?|student\s+developers?|"
    r"developer\s+experts?|gdg|mlh|chapters?|heroes?|captains?|"
    r"campus\s+experts?|campus\s+leaders?|superheroes?|builders|mvp)"
    r"(?![a-z0-9])"
)

# Open-source programmes (owner decision 2026-12-17: the site's open-source category lists real
# open-source programmes only): like community, a generated seed's name must say it is one. A
# fellowship or grant found on an open-source list (Millennium Fellowship, PSF Grants) is not.
OPEN_SOURCE_SPECIFIC_NOUN_PATTERN = (
    r"(?<![a-z0-9])(?:open[\s-]?source|foss|floss|oss|outreachy|gsoc|hacktoberfest|codeheat|"
    r"(?:summer|winter|autumn|spring|season)\s+of\s+[a-z0-9]+|mentorships?|mentoring|contributors?)"
    r"(?![a-z0-9])"
)
_OPEN_SOURCE_CATEGORY_KEYS = frozenset(("open-source", "open-source-programmes"))

_CATEGORY_PROGRAMME_NOUNS = {
    "startup-founder": (
        "accelerator", "accelerators", "incubator", "incubators", "startup",
        "startups", "founder", "founders", "launchpad", "activate", "venture",
        "ventures", "demo day", "cohort", "batch", "credits", "studio",
        "pre-accelerator", "for startups", "startup school",
    ),
    "internship": (
        "internship", "internships", "traineeship", "traineeships", "trainee",
        "placement", "summer analyst", "technical student", "young graduate trainee",
    ),
}
# Categories whose official programme pages often live on an organisation's own careers./jobs.
# host (careers.un.org, careers.cern, jobs.ilo.org): the host-prefix rule does not reject them
# there. Real ATS hosts (JOB_BOARD_HOSTS) stay rejected for every category.
_CAREERS_HOST_CATEGORIES = frozenset(("internship", "internships", "internship-programmes"))


def _category_key(category: str) -> str:
    return str(category or "").casefold().replace("_", "-")


def _noun_category(category: str) -> str:
    key = _category_key(category)
    return "internship" if key in _CAREERS_HOST_CATEGORIES else key
JOB_BOARD_HOSTS = (
    "lever", "greenhouse", "workable", "linkedin", "naukri", "indeed", "hanzilla",
    "myworkdayjobs", "myworkdaysite", "icims", "taleo", "smartrecruiters",
    "ashbyhq", "jobvite", "bamboohr", "successfactors", "ultipro", "eightfold",
)
_PROGRAMME_ADVICE_TITLE = re.compile(
    r"^(?:how|preparing|finding|writing|tips|guide|applying|why|what)\b", re.I,
)
_PROGRAMME_ADVICE_PATH_SEGMENTS = frozenset(("blog", "blogs", "advice", "tips", "guide"))
_PROGRAMME_TITLE_YEAR = re.compile(r"\b20\d{2}\b")
_RESEARCH_INTERNSHIP_TITLE = re.compile(
    r"\b(?:research|summer)\s+(?:internship|intern|student|students|programme|program|school)\b"
    r"|\bundergraduate research\b|\bresearch experience\b"
    r"|\bsummer (?:internship|students?)\b|\bglobalink\b"
    r"|\binternship program(?:me)?\b",
    re.IGNORECASE,
)
_RESEARCH_TITLE_SIGNAL = re.compile(
    r"(?<![a-z0-9])(?:research|summer|surf|sure|surge|reu|labs?|"
    r"institutes?|fellowships?|program(?:me)?s?|schools?)(?![a-z0-9])",
    re.IGNORECASE,
)
_RESEARCH_ACADEMIC_SUFFIXES = (
    "mpg.de", "cern.ch", "ist.ac.at", "epfl.ch", "ethz.ch", "oist.jp",
    "kaust.edu.sa", "mitacs.ca", "daad.de", "weizmann.ac.il",
    "studyintaiwan.org", "amgenscholars.com", "iisc.ac.in", "isical.ac.in",
    "iitd.ac.in", "barc.gov.in", "nims.go.jp", "shastriinstitute.org",
)


def _research_academic_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").casefold().rstrip(".")
    except (TypeError, ValueError):
        return False
    if not host:
        return False
    if (host.endswith(".edu") or re.search(r"\.edu\.[a-z]{2}$", host)
            or re.search(r"\.ac\.[a-z]{2}$", host)
            or host.endswith((".ac.in", ".res.in", ".gov", ".nic.in"))
            or re.search(r"\.gov\.[a-z]{2}$", host)):
        return True
    return any(host == suffix or host.endswith("." + suffix)
               for suffix in _RESEARCH_ACADEMIC_SUFFIXES)


def _research_title_or_url_signal(title: str, url: str) -> bool:
    return bool(_RESEARCH_TITLE_SIGNAL.search("{} {}".format(title or "", url or "")))


def should_route_research_seed(seed: Dict, category: str, reason: str) -> bool:
    """Return whether a missing-noun hub seed belongs in research instead."""
    if (category.casefold() not in {"fellowship", "fellowships", "scholarship", "scholarships"}
            or reason != "missing_programme_noun"):
        return False
    title = str(seed.get("programme_name") or "")
    url = str(seed.get("official_url") or "")
    return bool(_RESEARCH_INTERNSHIP_TITLE.search(title)) and (
        _research_academic_host(url) and not _programme_host_is_job_board(url)
    )


def _programme_host_is_job_board(url: str, careers_host_ok: bool = False) -> bool:
    """An ATS / job-board host, or (unless ``careers_host_ok``) any jobs./careers. host."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
    except (TypeError, ValueError):
        return False
    if not host:
        return False
    if host.startswith(("jobs.", "careers.")) and not careers_host_ok:
        return True
    labels = set(host.split("."))
    return any(board in labels for board in JOB_BOARD_HOSTS)


def _programme_has_noun(title: str, category: str = "") -> bool:
    lowered = str(title or "").casefold()
    category_key = _noun_category(category)
    if category_key == "community":
        return re.search(COMMUNITY_SPECIFIC_NOUN_PATTERN, lowered) is not None
    if category_key in _OPEN_SOURCE_CATEGORY_KEYS:
        return re.search(OPEN_SOURCE_SPECIFIC_NOUN_PATTERN, lowered) is not None
    nouns = PROGRAMME_NOUNS + _CATEGORY_PROGRAMME_NOUNS.get(category_key, ())
    has_scholarship_or_fellowship = bool(
        re.search(r"\b(?:fellowships?|scholarships?)\b", lowered)
    )
    for noun in nouns:
        if noun == "foundation" and not (
                category.casefold() in {"scholarship", "scholarships"}
                or has_scholarship_or_fellowship):
            continue
        pattern = r"(?<![a-z0-9]){}(?![a-z0-9])".format(re.escape(noun))
        if re.search(pattern, lowered):
            return True
    return False


def programme_title_ok(title: str, url: str, category: str = "") -> Tuple[bool, str]:
    """Apply one data-driven quality gate to a generated programme title."""
    title_text = str(title or "").strip()
    lowered = title_text.casefold()
    if "|" in title_text or any(mark in title_text for mark in "\u2705\u274c\U0001f7e2\U0001f534"):
        # Markdown-table rows scraped as one cell ("Jan 5, 2026 | | OPEN | Org | Name").
        return False, "malformed_title"
    if re.match(r"^\s*[*`]|^\s*\[!", title_text) or is_junk_title(title_text):
        # Markdown quote / admonition text scraped as a title ("> :warning: ...").
        return False, "malformed_title"
    if (_PROGRAMME_ADVICE_TITLE.search(title_text)
            or "how to" in lowered
            or "tips for" in lowered
            or "guide to" in lowered):
        return False, "advice_page"
    try:
        path = urlparse(url).path or "/"
        path_segments = {segment.casefold() for segment in path.split("/") if segment}
    except (TypeError, ValueError):
        path_segments = set()
    if path_segments & _PROGRAMME_ADVICE_PATH_SEGMENTS:
        return False, "advice_page"
    if _programme_host_is_job_board(url, careers_host_ok=_category_key(category) in _CAREERS_HOST_CATEGORIES):
        return False, "job_board_host"
    category_key = category.casefold()
    if category_key in {"fellowship", "fellowships"} and re.match(r"^internship\b", title_text, re.I):
        return False, "internship_title"
    if category_key in {"research", "researches"} and re.search(r"\bintern(?:ship|ships?|s?)\b", title_text, re.I):
        if not (_research_title_or_url_signal(title_text, url) or _research_academic_host(url)):
            return False, "internship_title"
    current_year = datetime.now(timezone.utc).year
    title_years = [int(item) for item in _PROGRAMME_TITLE_YEAR.findall(title_text)]
    if (any(year < current_year - 1 for year in title_years)
            and not any(year >= current_year - 1 for year in title_years)):
        return False, "stale_year"
    if not _programme_has_noun(title_text, category):
        return False, "missing_programme_noun"
    return True, "ok"


FORMAL_PROGRAMME_TOKENS = (
    "mentorship", "mentoring", "fellowship", "internship", "cohort",
    "stipend", "program", "programme", "scholarship", "grant", "award",
    "prize", "competition", "accelerator", "incubator", "ambassador",
)
APPLY_LINK_TOKENS = ("apply", "application", "applications", "contributor application")


HOP_LINK_TOKENS = (
    "apply", "application", "deadline", "dates", "timeline", "eligib",
    "faq", "admission", "schedule", "calendar", "cycle", "next-round",
    "funding", "stipend", "program details", "programme details",
    "program detail", "programme detail",
)
# Cues that usually lead to the page that actually carries dates; ranked first.
_HOP_STRONG_TOKENS = ("deadline", "dates", "timeline", "apply", "application", "next-round", "cycle")
HOP_LINK_EXTENSIONS = (".pdf", ".doc", ".docx", ".zip", ".png", ".jpg")
HOP_LINK_LIMIT = 3
MAX_HOP_FETCHES = 150
HOP_LIMIT_ENV = "XLAKE_PROGRAMME_HOP_LIMIT"
WORKERS_ENV = "XLAKE_PROGRAMME_WORKERS"
DEFAULT_WORKERS = 8
# Wall-clock budget (seconds) for starting seed reads in one run. A seed not started in time is
# deferred: not read, so no observation, no record and no retirement (it stays a current seed and
# is due again next run). It keeps a 5x jump in seeds from running the job into its timeout,
# which would lose the whole run (the shard is written to S3 only after the collector ends).
SEED_SECONDS_ENV = "XLAKE_PROGRAMME_SECONDS"
DEFAULT_SEED_SECONDS = 1800
DEFERRED = "deferred"
_HOP_LOCK = threading.Lock()


def _programme_workers() -> int:
    """Concurrent seed workers (different hosts overlap; per-host locks/delays still serialise one host)."""
    try:
        return max(1, int(os.environ.get(WORKERS_ENV, DEFAULT_WORKERS)))
    except ValueError:
        return DEFAULT_WORKERS


def _seed_seconds() -> float:
    """Seed-read budget in seconds (env XLAKE_PROGRAMME_SECONDS; 0 or less = no budget)."""
    try:
        return float(os.environ.get(SEED_SECONDS_ENV, DEFAULT_SEED_SECONDS))
    except ValueError:
        return float(DEFAULT_SEED_SECONDS)


def _seed_host(seed: Dict) -> str:
    try:
        return (urlparse(str(seed.get("official_url") or "")).hostname or "").casefold()
    except ValueError:
        return ""


def host_interleaved(seeds: List[Dict]) -> List[int]:
    """Read order (indexes into ``seeds``): round-robin over hosts, each host's seeds in their own order,
    hosts in order of first appearance. Pure.

    Every request to one host waits on that host's lock and delay (adapters.boards._throttle), so
    300 award pages of one university queued together would hold every worker on one host while
    pages on other hosts wait. Interleaved, the workers spread over hosts and one big host only
    sets the tail; per-host politeness is unchanged."""
    by_host: Dict[str, List[int]] = {}
    for index, seed in enumerate(seeds):
        by_host.setdefault(_seed_host(seed), []).append(index)
    queues = list(by_host.values())
    order: List[int] = []
    depth = 0
    while len(order) < len(seeds):
        for queue in queues:
            if depth < len(queue):
                order.append(queue[depth])
        depth += 1
    return order


def _hop_fetch_limit() -> int:
    """Per-run cap on extra sub-page fetches (env XLAKE_PROGRAMME_HOP_LIMIT)."""
    try:
        return max(0, int(os.environ.get(HOP_LIMIT_ENV, MAX_HOP_FETCHES)))
    except ValueError:
        return MAX_HOP_FETCHES


def _hop_haystack(href: str, anchor: str) -> str:
    return re.sub(r"[-_/+]+", " ", "{} {}".format(href, anchor)).casefold()


class _HopLinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: List[Tuple[str, str]] = []
        self._href: Optional[str] = None
        self._text: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a" and self._href is None:
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.links.append((self._href, " ".join(self._text)))
            self._href, self._text = None, []


_HOP_NAME_STOPWORDS = {
    "fellowship", "fellowships", "programme", "program", "scholarship",
    "scholarships", "scholars", "grant", "grants", "award", "awards",
    "the", "and", "for", "of", "in", "at", "to", "international",
    "foundation", "global", "summer", "student", "students", "research",
}


def _hop_page_matches_seed(seed: Dict, hop_url: str, hop_text: str, category: str = "") -> bool:
    """Return whether a same-origin hop is plausibly about the seed programme: its text carries
    most distinctive name words, or its URL is one of the programme's
    (``deadline_followup.same_programme_url``, the one same-programme URL check)."""
    if fact_owner.admissions_page(seed.get("programme_name"), seed.get("official_url"), hop_url):
        return False  # graduate admissions never dates a programme for undergraduates
    if evidence_page.names_other(hop_url, seed.get("official_url", ""), str(seed.get("programme_name") or ""),
                                 str(seed.get("organizer") or ""), category):
        return False  # its address names another programme; the site's menu names this one on every page
    words = re.findall(r"[a-z0-9]{3,}", str(seed.get("programme_name", "")).casefold())
    distinctive = [word for word in words if word not in _HOP_NAME_STOPWORDS]
    if not distinctive:
        distinctive = words
    if not distinctive:
        return False

    page_text = enrich.content_text(hop_text) or pagetext.to_text(hop_text or "")
    matched = sum(
        bool(re.search(r"(?<![a-z0-9]){}(?![a-z0-9])".format(re.escape(token)), page_text, re.I))
        for token in set(distinctive)
    )
    if matched / len(set(distinctive)) >= 0.6:
        return True
    return followup.same_programme_url(hop_url, seed.get("official_url", ""), seed.get("programme_name", ""),
                                       seed.get("organizer", ""), category)


def _hop_links(html: str, base_url: str, limit: int = HOP_LINK_LIMIT) -> List[str]:
    """Return a small, same-origin set of likely programme-information links (never a news,
    blog, press, event or people page: ``deadline_followup.is_news_path``)."""
    parser = _HopLinkParser()
    parser.feed(html or "")
    base = urlparse(base_url)
    if base.scheme.lower() not in ("http", "https") or not base.hostname:
        return []

    def origin(parts):
        try:
            port = parts.port
        except ValueError:
            return None
        if not parts.hostname:
            return None  # "https:///x" or "http:" on a page: no origin, never a hop (was a crash that lost the read)
        default_port = 443 if parts.scheme.lower() == "https" else 80
        return (parts.scheme.lower(), parts.hostname.lower(), port or default_port)

    base_origin = origin(base)
    base_without_fragment = base._replace(fragment="").geturl()
    candidates: List[Tuple[int, int, str]] = []
    seen = set()
    for index, (href, anchor) in enumerate(parser.links):
        href = (href or "").strip()
        if not href or href.startswith("#"):
            continue
        resolved = urljoin(base_url, href)
        target = urlparse(resolved)
        if target.scheme.lower() not in ("http", "https") or origin(target) != base_origin:
            continue
        target_url = target._replace(fragment="").geturl()
        if target_url == base_without_fragment or target_url in seen:
            continue
        if target.path.casefold().endswith(HOP_LINK_EXTENSIONS) or followup.is_news_path(target_url):
            continue
        haystack = "{} {}".format(href, anchor).casefold()
        spaced = _hop_haystack(href, anchor)
        if not any(token in haystack or token in spaced for token in HOP_LINK_TOKENS):
            continue
        seen.add(target_url)
        strong = 0 if any(token in haystack or token in spaced for token in _HOP_STRONG_TOKENS) else 1
        candidates.append((strong, len(target.path or "/"), index, target_url))
    candidates.sort(key=lambda item: item[:3])
    return [item[3] for item in candidates[:max(0, limit)]]


_NON_VISIBLE_TAGS = frozenset((
    "head", "style", "script", "noscript", "template", "svg", "canvas",
    "iframe", "object", "embed",
))
_HTML_VOID_TAGS = frozenset((
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
))


# Inline elements join their text as a browser renders it ("December 15th, <strong>2026</strong>",
# "15<sup>th</sup> December"); every other element (p, div, li, td, h1-h6, br, unknown tags)
# separates sentences.
_INLINE_TAGS = frozenset((
    "a", "abbr", "acronym", "b", "bdi", "bdo", "big", "cite", "code", "data", "del", "dfn", "em",
    "font", "i", "ins", "kbd", "label", "mark", "nobr", "q", "s", "samp", "small", "span", "strike",
    "strong", "sub", "sup", "time", "tt", "u", "var", "wbr", "img",
))


# Inline text with no whitespace between is one word only when it continues the word
# ("15<sup>th</sup>", "<b>A</b>pply", "May<b>,</b>"); otherwise the elements are separate
# words that CSS lays out apart (a "Dec." / "11" date badge, adjacent link buttons).
_GLUE_NEXT = re.compile(r"^(?:[,.;:!?)\]}%\u2019']|(?:st|nd|rd|th)\b|[a-z])")
_ORDINAL_NEXT = re.compile(r"^(?:st|nd|rd|th)\b")


def _glued(previous: str, following: str) -> bool:
    last = previous[-1:]
    if not last or not _GLUE_NEXT.match(following):
        return False
    if _ORDINAL_NEXT.match(following):
        return last.isdigit() or last.isalpha()
    if following[0].isalpha():
        return last.isalpha()
    return True


class _VisibleText(HTMLParser):
    """Visible page text as sentences (``parts``) and links. Text inside one block, split only
    by inline markup, is one part (joined with a space when the source has whitespace there,
    else directly); a block boundary starts a new part."""

    def __init__(self):
        super().__init__()
        self.parts: List[str] = []
        self.links: List[Tuple[str, str]] = []
        self.href: Optional[str] = None
        self.anchor: List[str] = []
        self._hidden_depth = 0
        self._tag_stack: List[Tuple[str, bool]] = []
        self._block_break = True  # the next text starts a new part
        self._space = False  # whitespace (or an image) since the last text
        # Open block elements (tag, id); ``paths[i]`` is the block ids around ``parts[i]``.
        self._blocks: List[Tuple[str, int]] = []
        self._block_ids = 0
        self.paths: List[Tuple[int, ...]] = []

    def _boundary(self, tag: str) -> None:
        if tag in _INLINE_TAGS:
            if tag == "img":
                self._space = True
        else:
            self._block_break = True

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        self._boundary(tag)
        if tag in _HTML_VOID_TAGS:
            return
        if tag == "body":
            # HTML implicitly closes an omitted head end tag here.
            self.handle_endtag("head")
        if tag not in _INLINE_TAGS:
            self._block_ids += 1
            self._blocks.append((tag, self._block_ids))
        attributes = dict(attrs)
        style = (attributes.get("style") or "").replace(" ", "").lower()
        hidden = (
            tag in _NON_VISIBLE_TAGS
            or "hidden" in attributes
            or (attributes.get("aria-hidden") or "").lower() == "true"
            or "display:none" in style
            or "visibility:hidden" in style
        )
        self._tag_stack.append((tag, hidden))
        if hidden:
            self._hidden_depth += 1
        if tag == "a" and not self._hidden_depth:
            self.href = attributes.get("href")
            self.anchor = []

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if self._hidden_depth:
            return
        # A line break in the source is a space, as a browser shows it (not inside <pre>).
        stripped = data.strip()
        if not any(tag == "pre" for tag, _ in self._tag_stack):
            stripped = re.sub(r"[ \t\r\n\f]+", " ", stripped)
        if not stripped:
            self._space = self._space or bool(data)
            return
        if self.parts and not self._block_break:
            spaced = self._space or data[0].isspace() or not _glued(self.parts[-1], stripped)
            self.parts[-1] = self.parts[-1] + (" " if spaced else "") + stripped
        else:
            self.parts.append(stripped)
            self.paths.append(tuple(block_id for _, block_id in self._blocks))
        self._block_break, self._space = False, data[-1].isspace()
        if self.href is not None:
            self.anchor.append(stripped)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag not in _HTML_VOID_TAGS:
            self._boundary(tag)
        if tag not in _INLINE_TAGS and tag not in _HTML_VOID_TAGS:
            for index in range(len(self._blocks) - 1, -1, -1):
                if self._blocks[index][0] == tag:
                    del self._blocks[index:]
                    break
        if tag == "a" and self.href is not None:
            self.links.append((" ".join(self.anchor), self.href))
            self.href, self.anchor = None, []
        for index in range(len(self._tag_stack) - 1, -1, -1):
            stacked_tag, hidden = self._tag_stack[index]
            if stacked_tag == tag:
                removed = self._tag_stack[index:]
                del self._tag_stack[index:]
                self._hidden_depth = max(0, self._hidden_depth - sum(item_hidden for _, item_hidden in removed))
                break

    def handle_comment(self, data):
        return


# A run of alternating date / label cells under one parent pairs only from this many cells
# (two pairs): a lone date heading next to a label line is ambiguous.
CELL_RUN_MIN = 4


def _siblings(a: Tuple[int, ...], b: Tuple[int, ...]) -> bool:
    return bool(a) and len(a) == len(b) and a[:-1] == b[:-1] and a[-1] != b[-1]


def _common_block(a: Tuple[int, ...], b: Tuple[int, ...]) -> Tuple[int, ...]:
    size = 0
    while size < min(len(a), len(b)) and a[size] == b[size]:
        size += 1
    return a[:size]


def _pair_cells(parts: List[str], paths: List[Tuple[int, ...]]) -> List[str]:
    """Keep each date with its own label when the page prints them as two blocks
    (``opportunity_text.cell_kind``): a date cell and a label cell are one sentence, label
    first ("Application Deadline: February 15, 2027"), when

    * they are the only text of their smallest common block (a card, table row, list item); or
    * they sit in a run of at least ``CELL_RUN_MIN`` alternating date / label blocks under one
      parent (date headings each followed by a label line): the run's first cell decides
      whether each date's label comes after it or before it.

    Anything else keeps its order and its own sentence."""
    kinds = [cell_kind(part) for part in parts]
    paired = set()  # index i: parts i and i + 1 are one pair
    i = 0
    while i < len(parts):
        j = i
        while (j + 1 < len(parts) and kinds[j] and kinds[j + 1] and kinds[j] != kinds[j + 1]
               and _siblings(paths[j], paths[j + 1])):
            j += 1
        if j - i + 1 >= CELL_RUN_MIN:
            paired.update(range(i, j, 2))
        i = j + 1
    for i in range(len(parts) - 1):
        if i in paired or i - 1 in paired or i + 1 in paired or {kinds[i], kinds[i + 1]} != {"date", "label"}:
            continue
        block = _common_block(paths[i], paths[i + 1])
        alone = (block and not (i and paths[i - 1][:len(block)] == block)
                 and not (i + 2 < len(parts) and paths[i + 2][:len(block)] == block))
        if alone:
            paired.add(i)
    out: List[str] = []
    i = 0
    while i < len(parts):
        if i in paired:
            date_part, label = (parts[i], parts[i + 1]) if kinds[i] == "date" else (parts[i + 1], parts[i])
            out.append("{}: {}".format(label.rstrip(" .:;"), date_part))
            i += 2
        else:
            out.append(parts[i])
            i += 1
    return out


def _text(html: str) -> Tuple[str, List[Tuple[str, str]]]:
    parser = _VisibleText()
    parser.feed(html)
    return ". ".join(_pair_cells(parser.parts, parser.paths)), parser.links


_PAGE_PROGRAMME_NOUN = re.compile(
    r"\b(?:research|internships?|fellowships?|scholar(?:s|ships?)?|awards?|"
    r"grants?|program(?:me)?s?|summer\s+schools?|residencies?|studentships?|prizes?)\b",
    re.IGNORECASE,
)


def _page_has_programme_noun(html: str) -> bool:
    title, h1 = page_subject.headings(html or "")
    visible, _links = _text(html or "")
    return any(_PAGE_PROGRAMME_NOUN.search(value or "") for value in (title, h1, visible[:3000]))


_MONTH_NUM.update({"jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12})


def _application_url(seed_url: str, href: str, final_url: Optional[str]) -> Optional[str]:
    base_url = final_url or seed_url
    seed = urlparse(seed_url)
    base = urlparse(base_url)
    if base.scheme not in ("http", "https") or not base.netloc:
        base = seed
        base_url = seed_url
    resolved = urljoin(base_url, href or "")
    target = urlparse(resolved)
    trusted = {(seed.scheme, seed.netloc.lower()), (base.scheme, base.netloc.lower())}
    if target.scheme not in ("http", "https") or not target.netloc or (target.scheme, target.netloc.lower()) not in trusted:
        return None
    return resolved


def _observation(seed: Dict, checked: str, state: str, reason: str, evidence: Optional[Dict] = None) -> Dict:
    value = {"source_id": seed["source_id"], "programme_id": seed["programme_id"], "official_url": seed["official_url"], "checked_at": checked, "result": "failed" if state == "failed" else ("actionable" if state == "actionable" else "non_actionable"), "state": state, "reason": reason}
    if evidence:
        value["official_evidence"] = evidence
    return value


def _base(seed: Dict, checked: str, evidence: Dict, config: ProgrammeConfig) -> Dict:
    return {"record_type": "programme", "category": config.category, "opportunity_type": config.opportunity_type, "programme_id": seed["programme_id"], "programme_name": seed["programme_name"], "organizer": seed["organizer"], "official_url": seed["official_url"], "application_url": None, "programme_status": "non_actionable", "opening_date": None, "deadline": None, "location": "not_stated", "remote": None, "international_eligibility": "needs_confirmation", "funding": "not_stated", "eligibility": "needs_confirmation", "official_evidence": evidence, "last_checked_at": checked, "source_confirmation": "official_source", "source_mechanism": "official_html"}


def _eligibility_evidence(facts: Dict, quote: str, url: str) -> Dict:
    """The quote behind an eligibility. A list of conditions (``core.eligibility_list``) is kept as it is: its
    "; "-joined parts are each the page's words, already judged."""
    if facts.get("_eligibility_list"):
        return {"quote": quote, "url": url, "basis": strong_facts.LIST}
    return _evidence(quote, url)


def _apply_enrichment(record: Dict, evidence: Dict, enriched: Dict, seed: Dict,
                      resolved_apply: Optional[str], apply_link, window: Optional[Dict]) -> None:
    """Copy extracted facts into a record, with quotes as evidence where we have them."""
    url = seed["official_url"]
    for key in ("description", "region", "logo_url", "site_name", "organizer_domain", "levels",
                "funding_amount_usd", "start_date", "end_date", "requirements", "duration",
                "covers", "gender", "age_limit", "underrepresented", "funding_currency",
                "funding_amount", "funding_period", "source_kind"):
        if enriched.get(key):
            record[key] = enriched[key]
    if "intl_eligible" in enriched:
        record["intl_eligible"] = enriched["intl_eligible"]
        if enriched["intl_eligible"] is True and record.get("international_eligibility") != "confirmed":
            record["international_eligibility"] = "confirmed"
    if enriched.get("funding"):
        record["funding"] = enriched["funding"]
        quote = enriched.get("_funding_quote")
        if enriched.get("_funding_box"):
            evidence["funding"] = {"quote": quote, "url": url}  # a labelled amount, already judged (core.fact_quotes)
        elif quote and _evidence(quote, url):
            evidence["funding"] = _evidence(quote, url)
    if enriched.get("levels") and enriched.get("_level_quote"):
        evidence["level"] = {"quote": enriched["_level_quote"], "url": url}  # already judged (core.levels)
        if enriched.get("_level_list"):
            evidence["level"]["basis"] = strong_facts.LIST
    if enriched.get("gender") and enriched.get("_gender_quote") and _evidence(enriched["_gender_quote"], url):
        evidence["gender"] = _evidence(enriched["_gender_quote"], url)
    if enriched.get("duration") and enriched.get("_duration_quote"):
        evidence["duration"] = {"quote": enriched["_duration_quote"], "url": url}  # already judged (duration_statement)
    if enriched.get("application_cost"):
        record["application_cost"] = enriched["application_cost"]
        quote = enriched.get("_application_cost_quote")
        if quote and _evidence(quote, url):
            evidence["application_cost"] = _evidence(quote, url)
    if enriched.get("eligibility"):
        record["eligibility"] = enriched["eligibility"]
        quote = enriched.get("_eligibility_quote") or enriched["eligibility"]
        if _eligibility_evidence(enriched, quote, url):
            evidence["eligibility"] = _eligibility_evidence(enriched, quote, url)
    if enriched.get("_applicants_quote"):
        # Who may apply by citizenship or residence, as the page states it (read by core.applicant_countries, which
        # already judged the sentence: a short rule, "Students must be U.S. citizens.", is still the rule).
        evidence["applicants"] = {"quote": enriched["_applicants_quote"], "url": url}
    if enriched.get("_experience_quote"):
        # The page's experienced-only sentence (core.audience; ranked after programmes open to students).
        # Kept as the page writes it: a short list item ("Be full-time journalists, ...") is still the rule.
        evidence["experience"] = {"quote": enriched["_experience_quote"], "url": url}
    if enriched.get("location"):
        record["location"] = enriched["location"]
        if enriched.get("remote"):
            record["remote"] = True
        quote = enriched.get("_location_quote")
        if quote and _evidence(quote, url):
            evidence["location"] = _evidence(quote, url)
    if not record.get("application_url"):
        record["application_url"] = resolved_apply or enriched.get("application_url")
    if record.get("application_url") and "application_url" not in evidence:
        label = apply_link[0] if apply_link else enriched.get("_application_label")
        if label and _evidence(label, record["application_url"]):
            evidence["application_url"] = _evidence(label, record["application_url"])
    if enriched.get("_organizer_name") and org_names.is_hostname(seed.get("organizer")):
        record["organizer_name"] = enriched["_organizer_name"]  # served instead of the seed's bare host
    if record.get("region") and enriched.get("_region_basis"):
        record["region_basis"] = enriched["_region_basis"]
    region, basis = seed_region(record.get("region"), record.get("region_basis"), seed.get("region_hint"))
    if region != record.get("region"):
        record["region"], record["region_basis"] = region, basis
    if not record.get("region"):
        fallback = enrich.fallback_region(record)
        if fallback:
            record["region"], record["region_basis"] = fallback, REGION_FALLBACK
    if seed.get("source_kind"):
        record["source_kind"] = seed["source_kind"]
    if seed.get("tech_ok") is True:
        record["tech_ok"] = True  # its page passed the seed tech gate (core.tech_field: weak evidence only)
    if seed.get("scope") in audience_rules.INSTITUTION_SCOPES:
        record["scope"] = seed["scope"]  # only the host institution's entrants or students may apply
    if window:
        record["deadline_basis"] = window.get("basis") or ("applicant_deadline" if window.get("deadline_cue") else "application_window")
    else:
        record.setdefault("deadline_basis", "unknown")
    summary = enrich.build_summary(record)
    if summary:
        record["summary"] = summary
    record["technical"] = is_stem_programme(record)


# ``region_basis`` of a row's region besides the page's own (``enrich.infer_region_basis``): the seed's
# declared region (``region_hint``) and the last-resort guess (``enrich.fallback_region``).
REGION_SEED = "seed"
REGION_FALLBACK = "fallback"
_NO_COUNTRY_HINTS = ("Global", "Global/Remote")


def seed_region(region: Optional[str], basis: Optional[str], hint: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(region, region_basis) of a programme row whose seed declares ``hint``.

    A seed's own region (set by a person, or by its generator from the organiser's country) beats a region
    guessed from the page (its domain, country words counted in its text or near an eligibility word: "India"
    named on an organiser's page is not by itself this programme's country); only the page's own statement
    (``enrich.STATED_REGION_BASES``) beats it. "Global" is no country, so it never replaces one. A region with
    no recorded basis (a row read before bases were stored) is a guess like any other."""
    if not hint or region == hint:
        return region, basis
    if not region or (basis not in enrich.STATED_REGION_BASES and hint not in _NO_COUNTRY_HINTS):
        return hint, REGION_SEED
    return region, basis


def _stated_restriction(row: Dict) -> bool:
    """The row's own official quote limits applicants to its region's country (``core.applicant_countries``):
    the "restricted" basis ``infer_region_basis`` gives a page that says so ("for Indian citizens")."""
    code = enrich.REGION_COUNTRY.get(row.get("region") or "")
    verdict = applicant_countries.applicant_countries(row)
    return bool(code) and verdict["mode"] == "only" and code in verdict["countries"]


def settle_seed_regions(rows: Iterable[Dict], seeds: Iterable[Dict]) -> int:
    """Apply ``seed_region`` to every stored programme row of a seed (by ``programme_id``), not only to the
    rows read this run: a region guessed under an older rule (site chrome: "SWE Around the World ... India")
    is not served until the page's monthly re-read. A row whose region the page stated is left as it is; a
    hand-verified record's own region is laid over afterwards (``apply_verifications``). Returns the number
    of rows changed."""
    hints = {s.get("programme_id"): s.get("region_hint") for s in seeds if s.get("region_hint")}
    changed = 0
    for row in rows:
        hint = hints.get(row.get("programme_id"))
        if not hint or row.get("record_type") != "programme":
            continue
        if not row.get("region_basis") and _stated_restriction(row):
            row["region_basis"] = "restricted"  # read before bases were stored: its quote says so
        region, basis = seed_region(row.get("region"), row.get("region_basis"), hint)
        if region != row.get("region"):
            row["region"], row["region_basis"] = region, basis
            changed += 1
    return changed


def _last_opening(window: Dict) -> Optional[str]:
    """The applicant opening the page states for a closed cycle's deadline (a window from an
    opening to that deadline: ``opening_paired`` or an application window), else None. History
    for ``core.cycles`` (``last_opening_date``), never the row's served opening."""
    start, end = window.get("start"), window.get("end")
    if not (isinstance(start, date) and isinstance(end, date)) or not start < end or window.get("opening_only"):
        return None
    if not (window.get("opening_paired") or window.get("basis") == "application_window"):
        return None
    return start.isoformat() if (end - start).days <= cycles.MAX_WINDOW_DAYS else None


def _set_last_opening(evidence: Dict, window: Dict, url: str) -> None:
    if _last_opening(window):
        evidence["last_opening_date"] = _evidence(window["quote"], url)


def _vacancy_window(text: str, window: Dict) -> bool:
    """A window whose quote, or the ~160 characters before it, describes a staff vacancy or tender."""
    quote = window.get("quote") or ""
    at = text.find(quote) if quote else -1
    return is_vacancy_text(quote) or (at > 0 and is_vacancy_text(text[max(0, at - 160):at]))


def _listed_evidence(seed: Dict, html: str, text: str, formal: bool, resolved_apply: Optional[str]) -> Optional[Dict]:
    """Evidence that a successful read with no actionable window lists the seed's programme
    (served ``listed``: on the official page, no deadline stated), else None. A page with a
    formal programme word keeps the long-standing rule; any other page needs its own headline
    to name the programme and an application signal (an apply link or an English sentence
    inviting applications): ``core.listed_page``."""
    url = seed["official_url"]
    if formal:
        return {"official_page": _evidence(
            _quote_with(text, FORMAL_PROGRAMME_TOKENS, prefer_relevant=True, name=seed.get("programme_name")), url)}
    headline = listed_page.programme_page(seed.get("programme_name"), *page_subject.headings(html))
    if not headline:
        return None
    signal = listed_page.application_signal(text)
    if not (signal or resolved_apply):
        return None
    evidence = {"official_page": {"quote": headline, "url": url}}
    if signal and _evidence(signal, url):
        evidence["application_signal"] = _evidence(signal, url)
    return evidence


def parse_programme(seed: Dict, html: str, checked_at: Optional[datetime] = None, final_url: Optional[str] = None, *, config: ProgrammeConfig) -> Tuple[Optional[Dict], Dict]:
    """Run the same extraction and actionability pipeline for every seed; a record keeps the
    page's own statement that the programme comes round again (``core.cycles``)."""
    record, observation = _read_programme(seed, html, checked_at, final_url, config=config)
    if record is not None and strong_facts.is_strong(seed):
        page = _text(main_content.of(html))[0]
        if record.get("duration") and enrich.states_several_lengths(page):
            del record["duration"]
            record["official_evidence"].pop("duration", None)
        record = strong_facts.apply(record, page, seed[strong_facts.FIELD], seed.get("seed_origin"))
    if record is not None and config.next_cycle:
        quote = detect_recurrence(_text(main_content.of(html))[0])
        if quote and opening_is_this_programmes(quote, seed):
            record["recurrence"] = {"quote": quote, "url": seed["official_url"]}
    return record, observation


_STATED_YEAR = re.compile(r"(?<!\d)20\d\d(?!\d)")


def _read_programme(seed: Dict, html: str, checked_at: Optional[datetime], final_url: Optional[str],
                    *, config: ProgrammeConfig) -> Tuple[Optional[Dict], Dict]:
    checked_at = checked_at or datetime.now(timezone.utc)
    checked = checked_at.isoformat(timespec="seconds")
    page, html = html, main_content.of(html)  # every fact is read from the page's own content (core.main_content)
    if is_missing_page(page):  # "page not found" served with status 200: a failed read, which closes nothing
        return None, _observation(seed, checked, "failed", "official page says it was not found")
    text, links = _text(html)
    if not text.strip():
        return None, _observation(seed, checked, "failed", "empty or unparsable official response")
    today = checked_at.date()
    # How this page writes "05/04/2027": its own unambiguous dates, else its host's national convention.
    order = numeric_date_order(final_url or seed["official_url"], text)
    structured = enrich.parse_structured(page, final_url or seed["official_url"])
    name, org = seed.get("programme_name"), seed.get("organizer")
    best_apply = enrich.find_application_link(links, seed["official_url"], final_url, name=name, org=org)
    apply_link = best_apply or next(((label, href) for label, href in links if apply_label.is_apply_label(label)
                                     and not is_vacancy_text(label) and not is_vacancy_text(urlparse(href or "").path)
                                     and not apply_label.foreign(label, urljoin(final_url or seed["official_url"], href or ""),
                                                                 final_url or seed["official_url"], name, org)), None)
    resolved_apply = best_apply[1] if best_apply else (_application_url(seed["official_url"], apply_link[1], final_url) if apply_link else None)
    # Whether this is a programme's site at all is asked of the whole page (a menu may be its only English).
    formal = any(token in _text(page)[0].lower() for token in FORMAL_PROGRAMME_TOKENS)
    # A date whose quote is neither evidence nor names an applicant action ("received by
    # May 1.", cut from an institution-partner FAQ) cannot show whose date it is.
    windows = [w for w in detect_applicant_windows(text, today, order=order) if not _vacancy_window(text, w)
               and (is_quality_evidence(w["quote"]) or _APPLY_WORD.search(str(w["quote"])))
               # ... and nor is a date that is another award's, or not the application's (core.fact_owner)
               and not page_sections.other_award_section(html, w["quote"], name, org)
               and not page_sections.other_programme_card(html, w["quote"], name, final_url or seed["official_url"], org)
               and not fact_owner.foreign(name, seed["official_url"], str(w["quote"]), seed["official_url"])
               and not fact_owner.after_applying(str(w["quote"]), w["end"], seed["official_url"], name)
               and not fact_owner.other_programmes_banner(text, str(w["quote"]), name)]
    if config.yearless_horizon_days and not says_open(text, today):
        windows = [last_occurrence(w, today, config.yearless_horizon_days) for w in windows]
    cycle = current_cycle(text, today)
    if cycle:
        windows.insert(0, cycle)
    listed_items = not cycle and deadlines_of_different_items(windows)
    if listed_items:
        windows = [w for w in windows if not w.get("deadline_cue")]
    structured_deadline = structured.get("deadline")
    if structured_deadline:
        sd = date.fromisoformat(structured_deadline)
        windows.insert(0, {
            "start": sd, "end": sd, "exact": True, "token": "structured_data", "deadline_cue": True,
            "basis": "structured_data", "date_quote": structured_deadline,
            "quote": "Application deadline {} {}, {} (page structured data: {})".format(
                MONTHS[sd.month - 1], sd.day, sd.year, structured.get("deadline_field", "deadline")),
        })
    # A page listing several deadlines (priority/general/final): when the first
    # is past but another cued deadline is still ahead, use the earliest future one.
    if windows and windows[0].get("deadline_cue") and windows[0]["end"] < today:
        future = [w for w in windows if w.get("deadline_cue") and w["end"] >= today
                  and _APPLY_WORD.search(str(w.get("quote") or ""))
                  and not _DEGREE_DATE.search(str(w.get("quote") or ""))]
        if future:
            windows.insert(0, min(future, key=lambda w: w["end"]))
    group_window = soonest_of_groups(windows, today)
    if group_window:
        windows.insert(0, group_window)
    # A priority, early or since-extended date never stands for the final one the page gives beside it.
    if windows and windows[0].get("deadline_cue") and not cycle:
        later = final_date(text, windows[0]["end"], seed["official_url"], today)
        if later:
            day, sentence = later
            first = windows[0]
            start = day if first["start"] == first["end"] else min(first["start"], day)  # a lone date is no opening
            windows.insert(0, dict(first, start=start, end=day, quote=sentence,
                                   date_quote=sentence, basis="applicant_deadline"))
    status = classify_status(text, windows, today, formal, resolved_apply)
    lexical_status, lexical_quote = _lexical_status(text, today) if status == "non_actionable" else (None, None)
    if lexical_status == "opening_soon" and not opening_is_this_programmes(lexical_quote or "", seed):
        lexical_status, lexical_quote = None, None  # another programme's or an event's opening
    if lexical_status == "open" and fact_owner.opens_sibling(name, lexical_quote):
        lexical_status, lexical_quote = None, None
    if lexical_status:
        status = lexical_status
    # "Deadline: March 17" on a page that says applications are closed: the year was ours, the closing is theirs.
    if status in ("open", "opening_soon") and windows and not _STATED_YEAR.search(str(windows[0].get("quote") or "")):
        closed_quote = stated_closed(text)
        if closed_quote:
            status, windows, lexical_quote = "closed", [], closed_quote
    # Explicit dated deadlines are still useful closed observations even where
    # a site uses an unusual grammatical form around "applications".
    if status == "non_actionable" and not listed_items:
        deadline_quote = _quote_with(text, APPLICANT_DEADLINE_TOKENS, deadline_cues=True)
        if deadline_quote:
            quote_position = text.casefold().find(deadline_quote.casefold())
            deadline = parse_dates(deadline_quote, _year_near(text, quote_position, today), today, order=order)
            if deadline and deadline[0]["end"] < today:
                status, windows = "closed", [{"start": deadline[0]["start"], "end": deadline[0]["end"], "quote": deadline_quote, "date_quote": deadline[0]["quote"], "exact": True, "token": APPLICANT_DEADLINE_TOKENS[0], "basis": "applicant_deadline"}]
    if (status == "closed" and windows and (today - windows[0]["end"]).days > enrich.STALE_DEADLINE_DAYS
            and not _STATED_YEAR.search(str(windows[0].get("quote") or ""))):
        # Years old, in a sentence that states no year: neither a closing nor a next cycle. Listed, no hint.
        status, windows = "non_actionable", []
    if status == "closed":
        # A past deadline closes a row; an opening date never stands in for it.
        windows = [w for w in windows if not w.get("opening_only")]
    enriched = enrich.enrich_fields(html, text, seed["official_url"], final_url, links, structured,
                                    name=seed.get("programme_name"), org=seed.get("organizer"))
    if status not in ("open", "rolling", "opening_soon"):
        evidence = {}
        if windows and status == "closed":
            window = windows[0]
            evidence = {"programme_status": _evidence(window["quote"], seed["official_url"]), "deadline": _evidence(window["quote"], seed["official_url"])}
            if window["start"] != window["end"]:
                evidence["application_window"] = _evidence(window["quote"], seed["official_url"])
        elif status == "closed" and lexical_quote:
            quote_evidence = _evidence(lexical_quote, seed["official_url"])
            if quote_evidence:
                evidence = {"programme_status": quote_evidence}
        # A successful formal programme page is useful even when its current
        # application state is not machine-readable. Keep it explicitly
        # uncertain: never invent a status/date and never treat it as live.
        # A window that states no year ("Applications are accepted from 20 January - 30 April") is
        # not actionable: the row is listed, the window kept as evidence text only (core.listed_page).
        listed_evidence = _listed_evidence(seed, html, text, formal, resolved_apply) \
            if status == "non_actionable" and config.needs_confirmation_floor else None
        if listed_evidence is not None:
            evidence = dict(listed_evidence, **{
                "programme_name": {"quote": seed["programme_name"], "url": seed["official_url"]},
                "organizer": {"quote": seed["organizer"], "url": seed["official_url"]},
                "official_url": {"quote": seed["official_url"], "url": seed["official_url"]},
            })
            undated = listed_page.undated_windows(windows)
            if undated and _evidence(undated[0]["quote"], seed["official_url"]):
                evidence["application_window_no_year"] = _evidence(undated[0]["quote"], seed["official_url"])
            record = _base(seed, checked, evidence, config)
            record["programme_status"] = None
            record["opening_date"] = None
            record["deadline"] = None
            lifecycle.initial(record, lifecycle.LISTED)
            _apply_enrichment(record, evidence, enriched, seed, resolved_apply, apply_link, None)
            _set_cycle_patterns(record, text, seed["official_url"], today)
            stated = stated_next_opening(text, seed, today) if config.next_cycle else None
            if stated:
                _mark_stated_upcoming(record, evidence, stated, seed["official_url"])
                return record, _observation(seed, checked, "actionable",
                                            "official page states the next opening", evidence)
            if config.next_cycle and seed.get("cycle_hint"):
                # Curated recurring-cycle note: saveable as upcoming, never open.
                record["programme_status"] = "upcoming"
                record["next_cycle_hint"] = str(seed["cycle_hint"])[:200]
                record["deadline_basis"] = "next_cycle"
                lifecycle.initial(record, lifecycle.UPCOMING)
                return record, _observation(seed, checked, "actionable", "recurring programme; curated cycle note", evidence)
            _mark_deadline_varies(record, text, seed["official_url"])
            return record, _observation(seed, checked, "needs_confirmation", "official formal programme page; current status or deadline is not stated", evidence)
        if status == "closed" and not windows and lexical_quote and formal and evidence:
            # "Applications are currently closed": no dated window. Kept as a closed row with
            # the page's own next-cycle statements (core.cycles); a stated future opening of
            # this programme makes it upcoming (observed, quoted), never open.
            record_evidence = dict(evidence, **{
                "programme_name": {"quote": seed["programme_name"], "url": seed["official_url"]},
                "organizer": {"quote": seed["organizer"], "url": seed["official_url"]},
                "official_url": {"quote": seed["official_url"], "url": seed["official_url"]},
            })
            record = _base(seed, checked, record_evidence, config)
            record["programme_status"] = "closed"
            record["application_url"] = resolved_apply
            _set_cycle_patterns(record, text, seed["official_url"], today)
            record["discontinued"] = enrich.is_discontinued(text)
            lifecycle.initial(record, lifecycle.CLOSED)
            _apply_enrichment(record, record_evidence, enriched, seed, resolved_apply, apply_link, None)
            stated = stated_next_opening(text, seed, today) if config.next_cycle else None
            if stated:
                _mark_stated_upcoming(record, record_evidence, stated, seed["official_url"])
                return record, _observation(seed, checked, "actionable",
                                            "applications closed; official page states the next opening",
                                            record_evidence)
            return record, _observation(seed, checked, status, "official page says applications are closed", evidence)
        if status == "closed" and windows and config.next_cycle and formal:
            last_deadline = windows[0]["end"]
            if enrich.is_recurring_programme(text, last_deadline, today,
                                             str(last_deadline.year) in str(windows[0].get("quote") or "")):
                hint = enrich.next_cycle_hint(text, last_deadline, today)
                evidence = {
                    "programme_status": _evidence(windows[0]["quote"], seed["official_url"]),
                    "last_deadline": _evidence(windows[0]["quote"], seed["official_url"]),
                    "programme_name": {"quote": seed["programme_name"], "url": seed["official_url"]},
                    "organizer": {"quote": seed["organizer"], "url": seed["official_url"]},
                    "official_url": {"quote": seed["official_url"], "url": seed["official_url"]},
                }
                _set_last_opening(evidence, windows[0], seed["official_url"])
                record = _base(seed, checked, evidence, config)
                record["programme_status"] = "upcoming"
                record["deadline"] = None
                record["last_deadline"] = last_deadline.isoformat()
                record["last_opening_date"] = _last_opening(windows[0])
                record["next_cycle_hint"] = hint
                record["application_url"] = resolved_apply
                # Next-cycle evidence for core.cycles, as on a closed row.
                record["opens_pattern"] = detect_next_opening(text, seed["official_url"], today)
                record["deadline_pattern"] = detect_deadline_pattern(text, seed["official_url"])
                _apply_enrichment(record, evidence, enriched, seed, resolved_apply, apply_link, None)
                record["deadline_basis"] = "next_cycle"
                return record, _observation(seed, checked, "actionable", "recurring programme; last deadline passed; next cycle expected", evidence)
        if status == "closed" and windows and formal:
            # Keep a real programme whose page shows only a past deadline as a
            # closed (never served) row instead of dropping it from the lake.
            last_deadline = windows[0]["end"]
            record_evidence = {
                "programme_status": _evidence(windows[0]["quote"], seed["official_url"]),
                "last_deadline": _evidence(windows[0]["quote"], seed["official_url"]),
                "programme_name": {"quote": seed["programme_name"], "url": seed["official_url"]},
                "organizer": {"quote": seed["organizer"], "url": seed["official_url"]},
                "official_url": {"quote": seed["official_url"], "url": seed["official_url"]},
            }
            _set_last_opening(record_evidence, windows[0], seed["official_url"])
            record = _base(seed, checked, record_evidence, config)
            record["programme_status"] = "closed"
            record["deadline"] = None
            record["last_deadline"] = last_deadline.isoformat()
            record["last_opening_date"] = _last_opening(windows[0])
            record["application_url"] = resolved_apply
            # Next-cycle evidence for core.cycles: explicit recurring opening and
            # deadline statements (quoted), and whether the page says the programme ended.
            record["opens_pattern"] = detect_next_opening(text, seed["official_url"], today)
            record["deadline_pattern"] = detect_deadline_pattern(text, seed["official_url"])
            record["discontinued"] = enrich.is_discontinued(text)
            lifecycle.initial(record, lifecycle.CLOSED)
            _apply_enrichment(record, record_evidence, enriched, seed, resolved_apply, apply_link, None)
            return record, _observation(seed, checked, status, "official applicant deadline passed", evidence)
        return None, _observation(seed, checked, status, "no actionable applicant window" if status == "non_actionable" else "official applicant deadline passed", evidence)
    # Every surfaced state must retain the registry's official URL. Rolling
    # additionally needs a resolvable same-origin application URL; for open
    # and opening_soon, the exact official date window is sufficient evidence
    # and the official URL remains the action link (application_url may be null).
    if not formal or (status == "rolling" and not resolved_apply):
        return None, _observation(seed, checked, "non_actionable", "formal programme or resolvable application evidence is absent")

    window = windows[0] if windows else None
    if status == "rolling" and window and window["end"] < today:
        window = None  # a day that has passed is never put on a live row
    status_quote = (rolling_quote(text) if status == "rolling" else (window["quote"] if window else lexical_quote))
    evidence = {"programme_name": {}, "organizer": {}, "official_url": {}, "programme_status": _evidence(status_quote, seed["official_url"]), "application": _evidence(apply_link[0] if apply_link else None, resolved_apply or seed["official_url"]), "application_url": _evidence(apply_link[0] if apply_link else None, resolved_apply or seed["official_url"]), "opening_date": {}, "deadline": {}, "funding": {}, "location": {}, "remote": {}, "international_eligibility": {}, "eligibility": {}}
    record = _base(seed, checked, evidence, config)
    record["application_url"] = resolved_apply
    record["programme_status"] = status
    not_open = not_yet_open_statement(text, today) if status == "opening_soon" else None
    if not_open:
        # The page's own "not yet": kept as the status quote, so the served status reads it again.
        evidence["programme_status"] = {"quote": not_open, "url": seed["official_url"]}
    if window:
        record["opening_date"] = window["start"].isoformat()
        record["deadline"] = window["end"].isoformat() if window["end"] != window["start"] else None
        evidence["opening_date"] = _evidence(window["quote"], seed["official_url"])
        evidence["deadline"] = _evidence(window["quote"], seed["official_url"])
        if window.get("deadline_cue"):
            record["deadline"] = window["end"].isoformat()
            # An opening the same block states for this deadline (``opening_paired``) stays.
            record["opening_date"] = window["start"].isoformat() if window.get("opening_paired") else None
        if record.get("deadline") is None and record.get("opening_date") and not window.get("opening_only"):
            deadline_evidence = evidence.get("deadline", {})
            opening_evidence = evidence.get("opening_date", {})
            deadline_quote = str(deadline_evidence.get("quote", ""))
            opening_quote = str(opening_evidence.get("quote", ""))
            if "deadline" in deadline_quote.lower():
                parsed_date = record["opening_date"]
                record["deadline"] = parsed_date
                # One date that the quote calls the deadline is an opening too only when the
                # quote labels it as one ("When do applications open? ... The deadline is 20
                # January 2027" states no opening date).
                if not official_opening_quote(opening_quote, parsed_date, order):
                    record["opening_date"] = None
    # Only a sentence that says who may apply from abroad: the bare word "international" says nothing.
    international = next((_clean_quote(s) for _, _, s in _sentences(text) if enrich._INTL_TRUE.search(s)), None)
    if international:
        record["international_eligibility"], evidence["international_eligibility"] = "confirmed", _evidence(international, seed["official_url"])
    legacy_eligibility = _quote_with(text, ("eligibility", "eligible", "who can apply"), 4)
    if (legacy_eligibility and not enriched.get("eligibility") and fact_quotes.eligibility_ok(legacy_eligibility)
            and not page_sections.section_country(html, legacy_eligibility)):
        enriched["eligibility"], enriched["_eligibility_quote"] = enrich.truncate(legacy_eligibility, 200), legacy_eligibility
    _apply_enrichment(record, evidence, enriched, seed, resolved_apply, apply_link, window)
    pattern = detect_next_opening(text, seed["official_url"], today)
    if pattern:
        record["opens_pattern"] = pattern
    deadline_pattern = detect_deadline_pattern(text, seed["official_url"])
    if deadline_pattern:
        record["deadline_pattern"] = deadline_pattern
    opening = official_opening_quote((evidence.get("opening_date") or {}).get("quote"), record.get("opening_date"), order)
    record["opens_quote_dated"] = bool(opening) and seed.get("programme_id") not in opening_date_holds()
    if opening:
        evidence["opening_date"] = {"quote": opening, "url": seed["official_url"]}
        closing = closing_from_opening_quote(opening, record.get("opening_date"), order)
        if closing and (not record.get("deadline") or str(record["deadline"])[:10] <= str(record["opening_date"])[:10]):
            record["deadline"] = closing
            evidence["deadline"] = {"quote": opening, "url": seed["official_url"]}
    if status == "rolling":
        record["deadline_basis"] = "rolling"
    if status == "open" and window is None:
        # A bare "applications are open" sentence has no date to confirm.
        record["status_dated"] = False
    if status != "rolling":
        _mark_deadline_varies(record, text, seed["official_url"])
    return record, _observation(seed, checked, "actionable", "generic evidence-based applicant window", evidence)


# A stated next opening must be about this programme's applications, not an event's.
_STATED_EVENT = re.compile(r"\b(?:webinars?|info(?:rmation)?\s+sessions?|open\s+(?:days?|house)|workshops?|"
                           r"exhibitions?|events?|conferences?|summits?|registration\s+for\s+the\s+(?:webinar|event))\b",
                           re.I)
# A named programme in a quote: capitalised words, then a programme noun ("the Summer School",
# "the Young Leaders Fellowship"). A bare "fellowship applications" names no other programme.
_NAMED_PROGRAMME = re.compile(r"((?:\b[A-Z][\w\-]*\s+){1,5})(?:Programm?e?s?|Fellowships?|Scholarships?|Awards?|Prizes?|"
                              r"Schools?|Courses?|Internships?|Grants?|Competitions?|Challenges?|Accelerators?|"
                              r"Bootcamps?)\b")
_SENTENCE_START_WORDS = frozenset(("applications", "application", "the", "our", "this", "next", "new", "all"))


def stated_next_opening(text: str, seed: Dict, today: date) -> Optional[Dict]:
    """The page's year-bound statement of this programme's next opening
    (``opportunity_text.detect_stated_opening``: "The application for the class of 2028-2029
    will be open from April 2027") when that opening is still ahead, else None. Never an
    event's or webinar's opening, and never one that names another programme: a quote with a
    programme noun must carry a distinctive word of this programme's name."""
    pattern = detect_stated_opening(text, seed["official_url"], today)
    opening = lifecycle.stated_opening(pattern)
    if not pattern or not opening or opening <= today:
        return None
    return pattern if opening_is_this_programmes(str(pattern.get("quote") or ""), seed) else None


def opening_is_this_programmes(quote: str, seed: Dict) -> bool:
    """An opening statement about this programme's applications: never an event's or a
    webinar's, and a programme the quote names ("the Summer School") must be this one: one of
    its capitalised words is a word of this programme's name or organiser."""
    if _STATED_EVENT.search(quote):
        return False
    own = set(re.findall(r"[a-z0-9]+", "{} {}".format(seed.get("programme_name", ""),
                                                      seed.get("organizer", "")).casefold()))
    for match in _NAMED_PROGRAMME.finditer(quote):
        words = [w.casefold() for w in re.findall(r"[\w\-]+", match.group(1))]
        words = [w for w in words if w not in _SENTENCE_START_WORDS]
        if words and not any(w in own for w in words):
            return False
    return True


def _set_cycle_patterns(record: Dict, text: str, url: str, today: date) -> None:
    """The page's own next-cycle statements (quoted) for ``core.cycles`` and lifecycle."""
    opens = detect_next_opening(text, url, today)
    if opens:
        record["opens_pattern"] = opens
    deadline_pattern = detect_deadline_pattern(text, url)
    if deadline_pattern:
        record["deadline_pattern"] = deadline_pattern


def _mark_stated_upcoming(record: Dict, evidence: Dict, stated: Dict, url: str) -> None:
    """An undated row whose official page states its next opening: upcoming (observed, the
    statement quoted), no deadline and no opening day; lifecycle serves it as upcoming."""
    record["opens_pattern"] = stated
    record["programme_status"] = "upcoming"
    record["deadline"] = None
    record["opening_date"] = None
    record["deadline_basis"] = "next_cycle"
    record["next_cycle_hint"] = "opens {} {}".format(MONTHS[stated["month"] - 1], stated["year"])
    evidence["next_opening"] = {"quote": stated["quote"], "url": url}
    if "programme_status" not in evidence or not evidence.get("programme_status"):
        evidence["programme_status"] = {"quote": stated["quote"], "url": url}
    lifecycle.initial(record, lifecycle.UPCOMING)


def _mark_deadline_varies(record: Dict, text: str, url: str) -> None:
    """A record with no deadline whose page states that deadlines differ by country,
    institution or campus: ``deadline_basis`` "varies", the sentence as evidence."""
    if record.get("deadline"):
        return
    quote = detect_deadline_varies(text)
    evidence = _evidence(quote, url) if quote else {}
    if evidence:
        record["deadline_basis"] = "varies"
        record.setdefault("official_evidence", {})["deadline_varies"] = evidence


def past_deadline_windows(html: str, captured_on: date) -> List[Dict]:
    """Cued applicant deadlines on an archived copy of an official page, read with the
    collector's own window detection as of the capture date: a deadline cue (not an
    event, result or organiser date), an application word, a year on the page (never
    inferred), no vacancy or degree-award wording. For past-cycle history only."""
    text, _links = _text(html or "")
    out = []
    for w in detect_applicant_windows(text, captured_on):
        quote = str(w.get("quote") or "")
        if (w.get("deadline_cue") and w.get("basis") == "applicant_deadline" and w.get("end")
                and _APPLY_WORD.search(quote) and not _DEGREE_DATE.search(quote)
                and not _vacancy_window(text, w)):
            out.append(w)
    return out


def _default_fetch(url: str) -> Tuple[str, str]:
    from core import rendered, webfetch
    cached = rendered.lookup(url)
    if cached:
        return cached
    return webfetch.fetch_html(url)


def _default_pdf_fetch(url: str) -> Tuple[str, str]:
    """(page, final_url) of an official PDF read as text (``core.pdftext.to_html``) through the
    polite fetch (robots, throttle). Raises like ``fetch_html``; a PDF that is too large or
    has no readable text, or a run without ``pdftotext``, raises ``pdf_skip:<reason>``
    (no request is made when the binary is missing)."""
    from core import webfetch
    if not pdftext.available():
        raise RuntimeError(pdftext.SKIP_PREFIX + "no_pdftotext")
    return webfetch.fetch_html(url, read_pdf=True)


def _recheck_fetch_default(url: str):
    """``webfetch.fetch_page`` that reads a PDF evidence page as its text (``read_pdf``)."""
    from core import webfetch
    return webfetch.fetch_page(url, read_pdf=pdftext.available())


def _atomic_json(path: str, value) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".programmes-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _load_json(path: str, default):
    if not os.path.exists(path):
        return default
    with open(path) as handle:
        value = json.load(handle)
    if not isinstance(value, type(default)):
        raise ValueError("invalid JSON shape in {}".format(path))
    return value


HOLDS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "operations", "opening_date_holds.json")
_HOLDS: Optional[Dict[str, str]] = None


def opening_date_holds(path: str = HOLDS_PATH) -> Dict[str, str]:
    """programme_id -> reason, for programmes whose quoted opening date is not the programme's own."""
    global _HOLDS
    if _HOLDS is None:
        _HOLDS = _load_json(path, {})
    return _HOLDS


def load_verifications(path: str) -> List[Dict]:
    """Load manually authored programme verification records."""
    return _load_json(path, [])


def verification_source_urls(verifications: Iterable[Dict]) -> List[str]:
    """official_url of every valid hand verification record (current sources for retire_orphans)."""
    return [rec["official_url"] for rec in verifications or ()
            if isinstance(rec, dict) and rec.get("official_url") and validate_verification(rec)[0]]


def verification_ids(verifications: Iterable[Dict]) -> List[str]:
    """programme_id of every valid hand verification record."""
    return [rec["programme_id"] for rec in verifications or ()
            if isinstance(rec, dict) and validate_verification(rec)[0]]


def validate_verification(rec: Dict) -> Tuple[bool, str]:
    """Require official quote and URL evidence for every asserted status/date."""
    if not isinstance(rec, dict):
        return False, "record must be an object"
    programme_id = rec.get("programme_id")
    if not programme_id:
        return False, "programme_id is required"
    evidence = rec.get("official_evidence")
    if not isinstance(evidence, dict):
        evidence = {}
    evidence_keys = {
        "programme_status": ("status",),
        "opening_date": ("opening_date", "status"),
        "deadline": ("deadline",),
    }
    for field, keys in evidence_keys.items():
        if field not in rec or rec[field] in (None, ""):
            continue
        entry = next((evidence.get(key) for key in keys if evidence.get(key) is not None), None)
        if not isinstance(entry, dict) or not str(entry.get("quote", "")).strip() or not str(entry.get("url", "")).strip():
            return False, "{} requires non-empty quote and url evidence ({})".format(field, ", ".join(keys))
    if rec.get("recheck_after") not in (None, ""):
        if _parse_when(rec.get("recheck_after")) is None:
            return False, "recheck_after must be an ISO date"
        # Hand-verified (expiring) records must quote evidence for every asserted fact.
        for field, key in FACT_EVIDENCE_FIELDS:
            if rec.get(field) in (None, "", [], {}):
                continue
            entry = evidence.get(key)
            if not isinstance(entry, dict) or not str(entry.get("quote", "")).strip() or not str(entry.get("url", "")).strip():
                return False, "{} requires non-empty quote and url evidence ({})".format(field, key)
    return True, ""


# Extra facts of hand-verified records and the evidence key that must back each.
FACT_EVIDENCE_FIELDS = (
    ("funding", "funding"), ("funding_amount", "funding"), ("eligibility", "eligibility"),
    ("levels", "eligibility"), ("citizenship", "eligibility"), ("program_start", "program_dates"),
    ("program_end", "program_dates"),
)
HACKATHON_OVERLAY_FIELDS = (
    "start_date", "end_date", "location", "team_min", "team_max", "prize", "top_prize",
)
EXTENDED_OVERLAY_FIELDS = (
    "summary", "requirements", "region", "mode", "logo_url", "organizer", "levels",
    "intl_eligible", "citizenship", "funding_amount", "funding_currency", "funding_period",
    "program_start", "program_end", "recheck_after", "title",
    "gender", "underrepresented", "age_limit",
)


def _parse_when(value) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def clock_date(now) -> Optional[date]:
    """UTC calendar date of a run clock (datetime or ISO timestamp); None if unparseable."""
    when = _parse_when(_timestamp(now))
    return when.astimezone(timezone.utc).date() if when else None


# A record without recheck_after expires this long after verified_at: the gap almost every
# record states (175 of 200 dated records on 2026-12-09 use verified_at + 45 days).
DEFAULT_RECHECK_DAYS = 45
# lifecycle_reason of a hand-verified row whose record expired unconfirmed (recheck_due).
VERIFICATION_EXPIRED = "verification_expired"
_UNDATED = datetime(1970, 1, 1, tzinfo=timezone.utc)


def verification_due(rec: Dict) -> datetime:
    """When a hand record stops vouching for its facts on its own: its recheck_after, else
    verified_at + DEFAULT_RECHECK_DAYS. A record with neither is due already (nothing says
    when it was true), so only a reconfirmation in the current run can back it."""
    explicit = _parse_when(rec.get("recheck_after"))
    if explicit is not None:
        return explicit
    verified = _parse_when(rec.get("verified_at"))
    return verified + timedelta(days=DEFAULT_RECHECK_DAYS) if verified else _UNDATED


def verification_expired(rec: Dict, now) -> bool:
    """True once a record's due date (``verification_due``) has passed. Every record expires."""
    current = _parse_when(_timestamp(now))
    return bool(current and current > verification_due(rec))


@dataclass(frozen=True)
class RecheckResult:
    """One run's re-check of hand-verified records (never persisted; re-earned each run).

    flags: programme_id -> reason, for definitive bad signals (HTTP 404/410, or a
      recheck_quote record whose quotes all vanished from its official page).
    reconfirmed: programme_id -> check time (ISO), for records whose official page and
      every evidence page read successfully (HTTP 2xx, text) with every evidence quote
      found on the page it cites. A flagged record is never reconfirmed.
    """
    flags: Dict[str, str]
    reconfirmed: Dict[str, str]


NO_RECHECK = RecheckResult(flags={}, reconfirmed={})


def _recheck_body(html: str) -> str:
    """Page text as the recheck compares it: tags dropped, entities decoded, whitespace
    collapsed, lowercase."""
    return " ".join(_html_unescape(re.sub(r"<[^>]+>", " ", html)).split()).lower()


def _recheck_quote(quote: str) -> str:
    return " ".join(str(quote).split()).lower()


def _evidence_entries(rec: Dict) -> List[Dict]:
    evidence = rec.get("official_evidence")
    return [e for e in (evidence.values() if isinstance(evidence, dict) else ()) if isinstance(e, dict)]


def recheck_official_urls(verifications: Iterable[Dict], fetch: Optional[Callable] = None,
                          checked_at=None) -> RecheckResult:
    """Re-fetch each hand-verified record's pages; return flags and reconfirmations.

    Flags (unchanged rules): HTTP 404/410 on official_url, or (only when the record sets
    recheck_quote) none of its evidence quotes found on a successfully read official page.
    Reconfirmed: the official page and every distinct evidence url read with HTTP 2xx and
    text, and every evidence quote is found (same normalisation) on the page it cites.
    Network errors, blocks, robots refusals, partial reads or a missing quote give neither
    (a failed read never changes state). ``fetch(url) -> (status, final, html, err)``;
    each url is fetched once per call. The default fetch reads a PDF evidence url as its
    text (``core.pdftext``), so a quote taken from an official PDF is found the same way.
    """
    # A bot-challenge page is a failed read here too: it neither flags nor reconfirms.
    fetch = bot_challenge.guard_status(fetch or _recheck_fetch_default)
    check_time = _timestamp(checked_at) or datetime.now(timezone.utc).isoformat(timespec="seconds")
    pages: Dict[str, Tuple[Optional[int], str]] = {}

    def read(url: str) -> Tuple[Optional[int], str]:
        if url not in pages:
            try:
                status, _final, html, _err = fetch(url)
            except Exception:
                status, html = None, ""
            pages[url] = (status, html or "")
        return pages[url]

    def read_ok(url: str) -> Optional[str]:
        """Normalised page text for a successful (2xx, non-empty) read, else None."""
        status, html = read(url)
        if status is None or not 200 <= status < 300 or not html.strip():
            return None
        return _recheck_body(html)

    flags: Dict[str, str] = {}
    reconfirmed: Dict[str, str] = {}
    for rec in verifications:
        # Every record is re-checked (every record expires: ``verification_due``).
        if not isinstance(rec, dict) or not rec.get("official_url") or not rec.get("programme_id"):
            continue
        programme_id = rec["programme_id"]
        status, html = read(rec["official_url"])
        entries = _evidence_entries(rec)
        if status in (404, 410):
            flags[programme_id] = "official_url_http_{}".format(status)
            continue
        if rec.get("recheck_quote") and status is not None and status < 400 and html:
            body = _recheck_body(html)
            quotes = [str(e.get("quote", "")) for e in entries]
            if quotes and not any(_recheck_quote(q) in body for q in quotes if q.strip()):
                flags[programme_id] = "official_page_changed"
                continue
        if not entries or read_ok(rec["official_url"]) is None:
            continue
        confirmed = True
        for entry in entries:
            quote, url = _recheck_quote(entry.get("quote", "")), str(entry.get("url") or "").strip()
            body = read_ok(url) if quote and url else None
            if body is None or quote not in body:
                confirmed = False
                break
        if confirmed:
            reconfirmed[programme_id] = check_time
    return RecheckResult(flags=flags, reconfirmed=reconfirmed)


def verification_counts(verifications: Iterable[Dict], now,
                        recheck: Optional[RecheckResult] = None) -> Dict[str, int]:
    """Per-run tally of hand-verified records: total, invalid, valid (fresh), expired
    (``verification_due`` passed), reconfirmed (expired but re-earned this run), still_expired,
    flagged (404/410 or changed page)."""
    recheck = recheck or NO_RECHECK
    counts = {"total": 0, "invalid": 0, "valid": 0, "expired": 0, "reconfirmed": 0,
              "still_expired": 0, "flagged": 0}
    for rec in verifications:
        counts["total"] += 1
        if not validate_verification(rec)[0]:
            counts["invalid"] += 1
            continue
        programme_id = rec["programme_id"]
        if programme_id in recheck.flags:
            counts["flagged"] += 1
        if verification_expired(rec, now):
            counts["expired"] += 1
            if programme_id in recheck.reconfirmed:
                counts["reconfirmed"] += 1
            else:
                counts["still_expired"] += 1
        else:
            counts["valid"] += 1
    return counts


def format_verification_counts(category: str, counts: Dict[str, int]) -> str:
    return "verification_summary category={} ".format(category) + " ".join(
        "{}={}".format(key, counts.get(key, 0))
        for key in ("total", "valid", "expired", "reconfirmed", "still_expired", "flagged", "invalid"))


def recheck_and_report(verifications: List[Dict], category: str, now,
                       fetch: Optional[Callable] = None) -> Tuple[RecheckResult, Dict[str, int]]:
    """Run recheck_official_urls for one category and log its verification_summary line.
    A recheck that raises is a failed read: nothing is reconfirmed or flagged."""
    try:
        rechecked = recheck_official_urls(verifications, fetch=fetch, checked_at=now)
    except Exception as error:
        print("verification recheck failed: {}".format(error), file=sys.stderr)
        rechecked = NO_RECHECK
    counts = verification_counts(verifications, now, rechecked)
    print(format_verification_counts(category, counts), flush=True)
    return rechecked, counts


def _timestamp(value) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    return str(value)


def _later_timestamp(existing, candidate: str) -> str:
    existing_value = _timestamp(existing)
    if not existing_value:
        return candidate
    try:
        left = datetime.fromisoformat(existing_value.replace("Z", "+00:00"))
        right = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
        return existing_value if left >= right else candidate
    except (TypeError, ValueError):
        return candidate


def _row_name_key(row: Dict) -> str:
    return _normalised_programme_name(row.get("programme_name") or row.get("title") or row.get("name"))


def _find_verification_row(rows: List[Dict], verification: Dict, category: str, record_type: str = "programme") -> Optional[Dict]:
    """Match a hand-verified record to an existing row: id, then official URL + title, then title + organiser.

    Distinct schemes can share one official URL (e.g. a portal listing page), so a URL match
    only counts when the normalised titles also agree (or the record carries no title).
    A listing's row is reached only through ``official_listings.linked_row`` (exactly one
    match), never by these looser fallbacks.
    """
    programme_id = verification["programme_id"]
    programmes = [r for r in rows if r.get("record_type") == record_type]
    by_id = next((r for r in programmes if r.get("programme_id") == programme_id
                  or (record_type != "programme" and r.get("hackathon_id") == programme_id)), None)
    if by_id is not None:
        return by_id
    programmes = [r for r in programmes if not r.get("listing_id")]
    name_key = _normalised_programme_name(
        verification.get("programme_name") or verification.get("title") or verification.get("name"))
    wanted = {u for u in (_normalise_programme_url(verification.get("official_url")),
                          _normalise_programme_url(verification.get("application_url"))) if u}
    if wanted:
        for row in programmes:
            if row.get("category") != category:
                continue
            if not wanted & {_normalise_programme_url(row.get("official_url")), _normalise_programme_url(row.get("application_url"))}:
                continue
            if not name_key or _row_name_key(row) == name_key:
                return row
    if name_key:
        org_key = _normalised_programme_name(verification.get("organizer"))
        for row in programmes:
            if row.get("category") != category or _row_name_key(row) != name_key:
                continue
            row_org = _normalised_programme_name(row.get("organizer"))
            if not org_key or not row_org or row_org == "not stated" or org_key == row_org:
                return row
    return None


# Hand-verified programme_status values that settle a row's liveness (see
# _settle_verified_state; upcoming and needs_confirmation are handled there too).
VERIFIED_OPEN_STATUSES = ("live", "open", "opening_soon", "rolling")
VERIFIED_CLOSED_STATUSES = ("closed", "ended")


def apply_verifications(rows: Iterable[Dict], verifications: Iterable[Dict], now, *, config: ProgrammeConfig,
                        recheck: Optional[RecheckResult] = None) -> List[Dict]:
    """Overlay valid manual facts, retaining all unrelated lake rows.

    ``recheck`` is this run's recheck_official_urls result. A record is expired when its
    due date (``verification_due``: recheck_after, else verified_at + DEFAULT_RECHECK_DAYS)
    has passed and it was not reconfirmed in this run; a reconfirmed record
    is served as verified with verification_basis "auto_reconfirmed" (reconfirmed_at = the
    check time). Nothing is carried between runs: without a reconfirmation it expires again.

    A record that describes an official listing's scheme (``official_listings.linked_row``)
    is applied to the listing's row: one row per scheme. The record's own earlier row, if
    any, is withdrawn as ``duplicate_same_category`` (``duplicate_of`` = the listing row);
    the record itself is never touched. The listing keeps the row's name, organiser and
    link; the record adds the facts it backs; dates and status come from the newer evidence
    (``core/date_source``: ``date_source`` listing or hand_record, provenance in
    ``hand_record``). An expired or flagged record leaves a newer listing read's dates and
    state; when the record is the newer evidence the row needs confirmation, as usual.
    """
    recheck = recheck or NO_RECHECK
    now_value = _timestamp(now) or datetime.now(timezone.utc).isoformat(timespec="seconds")
    today = clock_date(now_value)
    result = deepcopy(list(rows))
    source_by_id = {seed["programme_id"]: seed for seed in config.source_registry}
    overlay_fields = (
        "programme_status", "opening_date", "deadline", "eligibility", "funding",
        "remote", "international_eligibility", "official_url", "application_url",
        "opportunity_type", "verification_note",
    ) + EXTENDED_OVERLAY_FIELDS
    for verification in verifications:
        valid, reason = validate_verification(verification)
        if not valid:
            identifier = verification.get("programme_id") if isinstance(verification, dict) else None
            print("Skipping invalid programme verification {}: {}".format(identifier or "<missing id>", reason), file=sys.stderr)
            continue
        programme_id = verification["programme_id"]
        verified_at = _timestamp(verification.get("verified_at")) or now_value
        verified_by = verification.get("verified_by") or "manual-verification"
        reconfirmed_at = recheck.reconfirmed.get(programme_id)
        date_expired = verification_expired(verification, now_value)
        expiry_reason = None
        if programme_id in recheck.flags:
            expiry_reason = recheck.flags[programme_id]
        elif date_expired and not reconfirmed_at:
            expiry_reason = "verification_expired"
        linked = None
        if config.record_type == "programme":
            from categories import official_listings
            linked = official_listings.linked_row(verification, result)
        if linked is not None:
            _supersede_own_row(result, programme_id, linked, now_value)
            row = linked
            date_source.transition(row, date_source.judge(
                official_listings.evidence_at(row), verification.get("verified_at")))
            row["hand_record"] = {"programme_id": programme_id, "verified_at": verified_at}
        else:
            row = _find_verification_row(result, verification, config.category, config.record_type)
        # On a listing's row the listing keeps its identity; dates only from the newer evidence.
        record_dates = linked is None or date_source.record_owns_dates(row)
        skipped = (() if linked is None else date_source.IDENTITY_FIELDS + ("programme_name",)) + (
            () if record_dates else date_source.DATE_FIELDS + date_source.DATE_EVIDENCE_KEYS)
        seed = source_by_id.get(programme_id, {})
        if row is None:
            official_url = seed.get("official_url") or verification.get("official_url")
            row = {
                "record_type": config.record_type,
                "category": config.category,
                "opportunity_type": config.opportunity_type,
                "programme_id": programme_id,
                "programme_name": (seed.get("programme_name") or verification.get("programme_name")
                                   or verification.get("title") or verification.get("name") or programme_id),
                "organizer": seed.get("organizer") or verification.get("organizer") or "not_stated",
                "official_url": official_url,
                "application_url": None,
                "programme_status": "non_actionable",
                "opening_date": None,
                "deadline": None,
                "location": "not_stated",
                "remote": None,
                "international_eligibility": "needs_confirmation",
                "funding": "not_stated",
                "eligibility": "needs_confirmation",
                "official_evidence": {},
                "source_confirmation": "official_source",
                "source_kind": "official",
                "source_mechanism": "manual-verification",
                "first_seen": now_value,
                "last_seen": now_value,
            }
            if config.record_type == "hackathon":
                row["hackathon_id"] = official_url or programme_id
                row["title"] = row["programme_name"]
                row["source"] = "official"
            result.append(row)
        for field in overlay_fields + (HACKATHON_OVERLAY_FIELDS if config.record_type == "hackathon" else ()):
            if field in verification and field not in skipped:
                row[field] = verification[field]
        existing_evidence = row.get("official_evidence")
        merged_evidence = dict(existing_evidence) if isinstance(existing_evidence, dict) else {}
        verification_evidence = verification.get("official_evidence")
        if isinstance(verification_evidence, dict):
            merged_evidence.update({k: v for k, v in strong_facts.of_record(verification_evidence).items()
                                    if k not in skipped})
        row["official_evidence"] = merged_evidence
        if verification.get("title") and not row.get("programme_name"):
            row["programme_name"] = verification["title"]
        row.setdefault("source_kind", "official")
        host = _registrable_host(row.get("official_url"))
        if host and not row.get("organizer_domain"):
            row["organizer_domain"] = host
        if host and not row.get("logo_url"):
            row["logo_url"] = "https://www.google.com/s2/favicons?domain={}&sz=128".format(host)
        if not row.get("region"):
            region = enrich.fallback_region(row)
            if region:
                row["region"] = region
        if row.get("hidden_reason") == "source_removed" and record_dates:
            # A hand-verified record is its own source; never hide it as an orphan (a listing's
            # row only when the record is newer than the good read that dropped it).
            row["hidden_reason"] = None
        if config.record_type == "hackathon":
            row["title"] = row.get("title") or row.get("programme_name")
            row["registration_deadline"] = row.get("deadline")
            row["application_url"] = row.get("application_url") or row.get("official_url")
            row["status"] = {"programme_status": row.get("programme_status")}["programme_status"]
        row["manually_verified"] = True
        row["verified_at"] = verified_at
        row["verified_by"] = verified_by
        row["last_checked_at"] = _later_timestamp(row.get("last_checked_at"), verified_at)
        if linked is None:
            row["source_mechanism"] = "manual-verification"
        status = row.get("programme_status")
        if reconfirmed_at and not expiry_reason:
            row["reconfirmed_at"] = reconfirmed_at
            row["last_checked_at"] = _later_timestamp(row.get("last_checked_at"), reconfirmed_at)
        else:
            row.pop("reconfirmed_at", None)
        if expiry_reason:
            row.pop("verification_basis", None)
        else:
            # What backs the served facts: the human check, or this run's re-read of every quote.
            row["verification_basis"] = "auto_reconfirmed" if date_expired else "manual"
        if expiry_reason:
            if record_dates:
                # Stale or unconfirmable hand-verified facts are never presented as open.
                row["programme_status"] = "needs_confirmation"
                lifecycle.transition(row, lifecycle.NEEDS_CONFIRMATION, now_value, reason=VERIFICATION_EXPIRED)
            # A newer good listing read keeps its own dates and state.
            row["verification_flag"] = expiry_reason
        elif not record_dates:
            # A newer good listing read owns dates and state: the record is superseded for them.
            row.pop("verification_flag", None)
        else:
            row.pop("verification_flag", None)
            status = _dates_from_verified_quote(row, verification, status, today)
            if status in VERIFIED_OPEN_STATUSES:
                _verified_open_dates(row, verification, today or clock_date(now_value))
            # A fresh (or reconfirmed) hand verification is authoritative: it settles
            # the row's state (and clears any earlier "check the source" flag).
            _settle_verified_state(row, status, now_value, today)
        if config.record_type == "hackathon":
            row["status"] = row.get("programme_status")
    _attach_curated_recurrence(result, config.category, today)
    return result


# The official evidence keys that back each hand-verified fact (overlay_verifications).
FACT_EVIDENCE_KEYS = {
    "programme_status": ("status", "programme_status"),
    "opening_date": ("opening_date", "status"),
    "deadline": ("deadline",),
    "eligibility": ("eligibility",),
    "funding": ("funding",),
    "international_eligibility": ("international_eligibility",),
}
_LIVE_STATUSES = ("open", "opening_soon", "rolling", "upcoming")


def _fact_is_backed(verification: Dict, field: str) -> bool:
    """The verification states ``field`` and quotes it (a quote and a URL) from the official page."""
    if verification.get(field) in (None, ""):
        return False
    evidence = verification.get("official_evidence")
    if not isinstance(evidence, dict):
        return False
    return any(
        isinstance(evidence.get(key), dict)
        and str(evidence[key].get("quote", "")).strip()
        and str(evidence[key].get("url", "")).strip()
        for key in FACT_EVIDENCE_KEYS[field]
    )


def overlay_verifications(rows: Iterable[Dict], verifications: Iterable[Dict], source_by_id: Dict[str, Dict],
                          today: Optional[date] = None) -> List[Dict]:
    """Overlay quote-backed manual verification onto parser output (after ``apply_verifications``).

    Parser facts already carry official page quotes as evidence (``parse_programme``), so they
    are kept; a valid verification record only overrides the fields it backs with a quote. Then
    the row's lifecycle follows its status: live statuses (not past the deadline, no pending
    confirmation) are seen open, closed/ended seen closed, anything else needs confirmation.
    Shared by the programme categories whose rows come only from their seed registry."""
    result = deepcopy(list(rows))
    verified = {}
    for verification in verifications:
        programme_id = verification.get("programme_id")
        if programme_id in source_by_id and validate_verification(verification)[0]:
            verified[programme_id] = verification
    for row in result:
        if row.get("record_type") != "programme" or row.get("programme_id") not in source_by_id:
            continue
        verification = verified.get(row["programme_id"])
        if verification:
            quoted = strong_facts.of_record(verification.get("official_evidence") or {})
            evidence = row.get("official_evidence")
            if not isinstance(evidence, dict):
                evidence = {}
                row["official_evidence"] = evidence
            for field in FACT_EVIDENCE_KEYS:
                if _fact_is_backed(verification, field):
                    row[field] = verification[field]
                    for key in FACT_EVIDENCE_KEYS[field]:
                        if key in quoted:
                            evidence[key] = deepcopy(quoted[key])
        status = row.get("programme_status")
        if (status in _LIVE_STATUSES and not lifecycle.pending_confirmation(row)
                and not lifecycle.deadline_passed(row, today=today)):
            lifecycle.transition(row, lifecycle.SEEN_OPEN)
        elif status in ("closed", "ended"):
            lifecycle.transition(row, lifecycle.SEEN_CLOSED)
        elif status not in _LIVE_STATUSES:
            lifecycle.transition(row, lifecycle.NEEDS_CONFIRMATION)
    return result


# verification_basis values apply_verifications writes for a fresh or reconfirmed record.
VERIFIED_BASES = ("manual", "auto_reconfirmed")
VERIFIED_NOT_OPEN_STATUSES = ("upcoming", "opening_soon")


def verified_not_yet_open(row: Dict) -> bool:
    """True when a row's status is settled by a fresh or reconfirmed hand record (no flag, and
    not superseded by a newer listing read) whose programme_status says the programme is not
    open yet (upcoming / opening_soon) and is backed by an official status quote: an honest
    "closed now, next cycle opens later" with no date to show yet."""
    if not row.get("manually_verified") or row.get("verification_basis") not in VERIFIED_BASES:
        return False
    if row.get("verification_flag") or row.get(date_source.FIELD) == date_source.LISTING:
        return False
    if row.get("programme_status") not in VERIFIED_NOT_OPEN_STATUSES:
        return False
    evidence = row.get("official_evidence")
    entry = evidence.get("status") if isinstance(evidence, dict) else None
    return (isinstance(entry, dict) and bool(str(entry.get("quote") or "").strip())
            and bool(str(entry.get("url") or "").strip()))


def _supersede_own_row(rows: List[Dict], programme_id: str, listing_row: Dict, now: str) -> None:
    """A record now applied to a listing's row: its own earlier row (same id, not a listing
    row) is a duplicate of it. Withdrawn, never deleted (the hand record is untouched)."""
    for row in rows:
        if (row is listing_row or row.get("record_type") != "programme" or row.get("listing_id")
                or row.get("programme_id") != programme_id):
            continue
        if (row.get("hidden_reason") == "duplicate_same_category"
                and row.get("duplicate_of") == listing_row.get("programme_id")):
            continue
        lifecycle.transition(row, lifecycle.WITHDRAWN, now, reason="duplicate_same_category")
        row["duplicate_of"] = listing_row.get("programme_id")


def _dates_from_verified_quote(row: Dict, verification: Dict, status: Optional[str],
                               today: Optional[date]) -> Optional[str]:
    """Dates a fresh or reconfirmed record's own status quote states, when the record gives none.

    The quote is re-read on the official page each run (``recheck_official_urls``).

    - A yearly statement in it ("opens annually on 15 August", "deadline ... each year", "once
      a year") becomes the row's ``opens_pattern`` / ``deadline_pattern``: official recurring
      evidence ``core.cycles`` predicts the next cycle from once this one has closed.
      A stated next opening with month and year ("will open in June 2027") becomes the
      ``opens_pattern`` with that ``year``: the row is upcoming until then
      (``lifecycle``) and the opening is its expected_opens (``core.cycles``).
    - Its applicant deadline (the parser's rules: an opening is never a deadline; a yearless
      date or an official recurring rule such as "last Friday in January" is the current
      cycle's; an approximate anchor such as "the Sunday closest to 1 December" is no date)
      becomes the row's deadline with the quote as evidence and the window's
      ``deadline_basis``, unless the row already holds a deadline still ahead (a dated read
      of the next cycle is never replaced by an inferred one).
    - The status then follows from the dates when the quote states both the opening and the
      deadline, or when the deadline has passed; otherwise the record's status stands.

    A closed record is left alone. Returns the status to settle."""
    if today is None or status in VERIFIED_CLOSED_STATUSES:
        return status
    if any(verification.get(field) not in (None, "") for field in ("deadline", "opening_date")):
        return status
    evidence = verification.get("official_evidence") or {}
    entry = next((evidence[key] for key in ("status", "programme_status") if isinstance(evidence.get(key), dict)), {})
    quote, url = str(entry.get("quote") or ""), str(entry.get("url") or "")
    if not (quote and url):
        return status
    for key, pattern in (("opens_pattern", detect_next_opening(quote, url, today)),
                         ("deadline_pattern", detect_deadline_pattern(quote, url))):
        if pattern:
            row[key] = pattern
    current = row.get("deadline")
    if isinstance(current, str) and current[:10] >= today.isoformat():
        return status
    order = numeric_date_order(url, quote)
    window = next((w for w in detect_applicant_windows(quote, today, order=order) if w.get("deadline_cue")), None)
    if window is None:
        return status
    row_evidence = row.setdefault("official_evidence", {})
    if window["end"] < today and lifecycle.state(row) == lifecycle.UPCOMING:
        # A next-cycle row (predicted, or upcoming with last_deadline): the quote restates a
        # cycle that has closed. It is history, never the row's deadline. A predicted row
        # reads it as a closed read (SEEN_CLOSED: kept by PREDICTED_OVERRIDES while it agrees
        # with the prediction; a newer closed cycle ends it and core.cycles re-judges).
        passed = window["end"].isoformat()
        if not (isinstance(row.get("last_deadline"), str) and row["last_deadline"][:10] >= passed):
            row["last_deadline"] = passed
            row_evidence["last_deadline"] = {"quote": quote, "url": url}
        return "closed" if lifecycle.is_predicted(row) else status
    row["deadline"] = window["end"].isoformat()
    row["deadline_basis"] = window.get("basis") or "applicant_deadline"
    row_evidence["deadline"] = {"quote": quote, "url": url}
    if window.get("opening_paired"):
        row["opening_date"] = window["start"].isoformat()
        opening = official_opening_quote(quote, row["opening_date"], order)
        row["opens_quote_dated"] = bool(opening)
        row_evidence["opening_date"] = {"quote": opening or quote, "url": url}
    derived = classify_status(quote, [window], today, True, None)
    if derived == "closed" or (window.get("opening_paired") and derived in ("open", "opening_soon")):
        status = derived
        row["programme_status"] = derived
    return status


def _verified_open_dates(row: Dict, verification: Dict, today: date) -> None:
    """Dates on a row a fresh record verifies open (or rolling, live, opening soon).

    When the record states no deadline, a passed deadline on the row is not one a person
    stated now (an earlier read's, a crawled next-cycle read's, or an earlier version of the
    record): it is the closed cycle's history (``last_deadline``, with its quote), never the
    current deadline and never a reason to close the row. A deadline still ahead stays (a
    dated read of this cycle). A ``deadline_basis`` of ``next_cycle`` (a crawled "last
    deadline passed, next cycle expected" read) never describes a row verified open: it goes."""
    if not verification.get("deadline"):
        moved = row.get("deadline")
        if cycles.next_cycle_history(row, today):
            evidence = row.get("official_evidence")
            if isinstance(evidence, dict) and "deadline" in evidence:
                quote = evidence.pop("deadline")
                if str(row.get("last_deadline") or "")[:10] == str(moved)[:10]:
                    evidence.setdefault("last_deadline", quote)
    if row.get("deadline_basis") == "next_cycle":
        row.pop("deadline_basis")


# Hand-checked statements that a programme comes round again, per programme_id: the exact
# sentence, its official page and the day it was checked (``core.cycles.stated_recurrence``).
# Kept apart from the seed files, so generated seeds and hand records use the same list.
RECURRENCE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "recurrence.json")


def _attach_curated_recurrence(rows: List[Dict], category: str, today: Optional[date]) -> None:
    """Each curated recurrence statement on its row, crawled or hand-verified."""
    statements = _load_json(RECURRENCE_PATH, {})
    for row in rows:
        statement = statements.get(row.get("programme_id"))
        if statement and today and row.get("record_type") == "programme" and row.get("category") == category:
            cycles.attach_recurrence(row, statement)


def _settle_verified_state(row: Dict, status: Optional[str], now: str, today: Optional[date]) -> None:
    """Lifecycle event for a fresh or reconfirmed verification's programme_status.

    open/live/opening_soon/rolling -> SEEN_OPEN (rolling is open); upcoming -> SEEN_OPEN
    (infer reads programme_status=upcoming as live upcoming); closed/ended -> SEEN_CLOSED;
    needs_confirmation -> NEEDS_CONFIRMATION. An open/rolling record whose deadline has
    passed on the run clock is closed (DEADLINE_PASSED; SEEN_CLOSED for an upcoming row), never
    served as open. Any other
    status leaves the row's state to the category's rules.
    """
    if status in VERIFIED_OPEN_STATUSES:
        if lifecycle.deadline_passed(row, today=today):
            # A next-cycle (upcoming) row has no current deadline to pass: a passed date on
            # it is a closed read (SEEN_CLOSED, which a prediction overrides while it agrees).
            if lifecycle.state(row) == lifecycle.UPCOMING:
                lifecycle.transition(row, lifecycle.SEEN_CLOSED, now)
            else:
                lifecycle.transition(row, lifecycle.DEADLINE_PASSED, now)
        else:
            lifecycle.transition(row, lifecycle.SEEN_OPEN, now)
    elif status == "upcoming":
        # The record says the next cycle is ahead: a passed deadline on the row (the record's
        # or an earlier read's) is the closed cycle's, history and never the served deadline.
        cycles.next_cycle_history(row, today or clock_date(now))
        lifecycle.transition(row, lifecycle.SEEN_OPEN, now)
    elif status in VERIFIED_CLOSED_STATUSES:
        lifecycle.transition(row, lifecycle.SEEN_CLOSED, now)
    elif status == "needs_confirmation":
        lifecycle.transition(row, lifecycle.NEEDS_CONFIRMATION, now)
    if cycles.predicted_history(row, today or clock_date(now)):
        # The record restated the closed cycle on a row still predicted (an open record whose
        # deadline passed, or a closed one before the expected opening): history, not the
        # row's deadline, and the stored status is the closed read's.
        row["programme_status"] = "closed"


def _refresh_last_checked_at(row: Dict, checked_at) -> None:
    candidate = _timestamp(checked_at)
    if not candidate:
        return
    try:
        candidate_value = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return
    existing = row.get("last_checked_at")
    if "last_checked_at" not in row:
        row["last_checked_at"] = candidate
        return
    try:
        existing_value = datetime.fromisoformat(str(existing).replace("Z", "+00:00"))
        if candidate_value > existing_value:
            row["last_checked_at"] = candidate
    except (TypeError, ValueError):
        return


def _normalise_programme_url(value: object) -> str:
    """Normalize programme URLs for seed identity comparison."""
    try:
        parsed = urlparse(str(value or "").strip())
        host = (parsed.hostname or "").casefold().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        if not host or parsed.scheme.casefold() not in ("http", "https"):
            return ""
        path = parsed.path.rstrip("/") or "/"
        port = parsed.port
        if port and port not in (80, 443):
            host = "{}:{}".format(host, port)
        return host + path
    except (AttributeError, TypeError, ValueError):
        return ""


def _programme_row_urls(row: Dict) -> List[str]:
    """Return direct and nested URLs recorded for a programme row."""
    urls = []

    def visit(value, key=""):
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                visit(child_value, child_key)
        elif isinstance(value, (list, tuple)):
            for child_value in value:
                visit(child_value, key)
        elif isinstance(value, str) and (key == "url" or key.endswith("_url") or key in {
                "official_url", "final_url", "hop_url", "redirect_url"}):
            urls.append(value)

    visit(row)
    return urls


def _already_closed(row: Dict) -> bool:
    return lifecycle.is_closed(row)


def _undo_withdrawal(row: Dict, now: str) -> None:
    """The seed of a row withdrawn as source_removed is back. WITHDRAWN closed a
    live row and left a listed or recheck_due one as it was, so: a row closed only by
    the withdrawal is live again (its last read said open); a listed or recheck_due
    row stays so; a row a read or its deadline closed since stays closed."""
    if not lifecycle.is_closed(row) or row.get("programme_status") == "closed":
        return
    if lifecycle.reason(row) not in (None, "source_removed"):
        return
    lifecycle.transition(row, lifecycle.SEEN_OPEN, now)


def _superseded_rows(category_rows: List[Dict], current_ids: set) -> Dict[int, str]:
    """``id(row)`` -> programme_id of the entry that took over its official page. Such a row's own programme_id is no
    current source's, and a row of a current source has the same official page. Without this an entry that was renamed
    or rejected would stay served for as long as its page has a current source.

    The other row must be live and visible, so a programme never disappears with nothing in its place; once the old
    row is withdrawn it stays so when the other one closes."""
    live: Dict[str, str] = {}
    known: Dict[str, str] = {}
    for row in category_rows:
        hidden = str(row.get("hidden_reason") or "")
        page = _normalise_programme_url(row.get("official_url"))
        if not page or row.get("programme_id") not in current_ids or hidden.startswith("duplicate"):
            continue
        known.setdefault(page, row["programme_id"])
        if not hidden and not _already_closed(row):
            live.setdefault(page, row["programme_id"])
    found = {}
    for row in category_rows:
        owners = known if row.get("hidden_reason") == "source_removed" else live
        owner = owners.get(_normalise_programme_url(row.get("official_url")))
        if owner and row.get("programme_id") not in current_ids:
            found[id(row)] = owner
    return found


def retire_orphans(category: str, current_seed_urls: Iterable[str], lake_rows: List[Dict], now: str,
                   current_seed_ids: Iterable[str] = (), read_urls: Iterable[str] = (),
                   rejected_urls: Iterable[str] = ()) -> List[Dict]:
    """Hide retained programme rows whose source seed no longer exists.

    A row whose programme_id is a current seed's is never an orphan, even when its stored link differs
    from the seed's (the seed moved to a new page whose read failed this run): a failed read never retires.
    Any other row is kept by its links, unless its page is another current source's (``_superseded_rows``).
    ``current_seed_ids``: programme_ids of the seeds and of the hand-verified records. ``read_urls``: pages this run's
    reads passed through (redirects, hops). They keep a row but never bring a withdrawn one back: a link met while
    reading another programme is no source, and which links are met changes from run to run.
    ``rejected_urls``: pages a human review rejected; a row of one goes, whatever else it links to.
    """
    seed_ids = {str(i) for i in current_seed_ids or () if i}
    current_urls = set()
    for value in current_seed_urls or ():
        if isinstance(value, dict):
            value = value.get("official_url")
        normalized = _normalise_programme_url(value)
        if normalized:
            current_urls.add(normalized)

    category_rows = [
        row for row in lake_rows
        if isinstance(row, dict)
        and row.get("record_type") == "programme"
        and row.get("category") == category
        and not row.get("listing_id")  # official listing rows: categories.official_listings owns them
    ]
    if not current_urls:
        print("retire_orphans {}: skipped guard".format(category), flush=True)
        return lake_rows

    superseded = _superseded_rows(category_rows, seed_ids)
    keeping_urls = current_urls | {url for value in read_urls or () if (url := _normalise_programme_url(value))}
    rejected = {_normalise_programme_url(value) for value in rejected_urls or ()} - {""}

    def is_current(row: Dict) -> bool:
        if row.get("programme_id") in seed_ids:
            return True
        if _normalise_programme_url(row.get("official_url")) in rejected:
            return False
        urls = current_urls if row.get("hidden_reason") == "source_removed" else keeping_urls
        return id(row) not in superseded and any(
            _normalise_programme_url(value) in urls for value in _programme_row_urls(row))

    current = {id(row) for row in category_rows if is_current(row)}
    candidates = [row for row in category_rows if id(row) not in current
                  and row.get("hidden_reason") != "source_removed" and not _already_closed(row)]
    for row in candidates[:60]:
        title = row.get("programme_name") or row.get("title") or row.get("name") or row.get("programme_id") or ""
        url = row.get("official_url") or row.get("url") or ""
        print("retire_orphans {}: candidate {} | {}{}".format(
            category, str(title)[:70], url,
            " | page now of " + superseded[id(row)] if id(row) in superseded else ""), flush=True)

    forced_categories = {
        item.strip().casefold()
        for item in os.environ.get("XLAKE_RETIRE_FORCE", "").split(",")
        if item.strip()
    }
    force_retire = category.casefold() in forced_categories
    if category_rows and len(candidates) / len(category_rows) > 0.4:
        if not force_retire:
            print("retire_orphans {}: skipped guard".format(category), flush=True)
            print("retire_orphans {}: guard category_rows={} retire={}".format(
                category, len(category_rows), len(candidates)), flush=True)
            return lake_rows
        print("retire_orphans {}: guard overridden".format(category), flush=True)

    retired = 0
    for row in category_rows:
        if id(row) in current:
            if row.get("hidden_reason") == "source_removed":
                row["hidden_reason"] = None
                _undo_withdrawal(row, now)
            continue
        if row.get("hidden_reason") == "source_removed" or _already_closed(row):
            continue
        lifecycle.transition(row, lifecycle.WITHDRAWN, now, reason="source_removed")
        retired += 1

    print("retire_orphans {}: retired={} kept={}".format(
        category, retired, len(category_rows) - retired), flush=True)
    return lake_rows


def retire_closed(category: str, lake_rows: List[Dict], today: date, now: str) -> int:
    """Stop serving programmes that are closed with a deadline already past."""
    retired = 0
    for row in lake_rows:
        if (row.get("record_type") != "programme" or row.get("category") != category
                or row.get("programme_status") != "closed"):
            continue
        try:
            deadline = date.fromisoformat(str(row.get("deadline") or ""))
        except ValueError:
            continue
        if deadline < today and lifecycle.servable(row):
            lifecycle.transition(row, lifecycle.HIDDEN, now, reason="closed_deadline_passed")
            retired += 1
    print("retire_closed {}: retired={}".format(category, retired), flush=True)
    return retired


STALE_NEEDS_CONFIRMATION_DAYS = 90
# Primary-category keywords for a programme listed under more than one category.
_PRIMARY_CATEGORY_KEYWORDS = (
    ("fellowship", ("fellowship", "fellows")),
    ("scholarship", ("scholarship", "scholar", "bursary")),
    ("grant", ("grant", "funding program", "fund")),
    ("startup-founder", ("accelerator", "incubator", "founder", "startup")),
    ("research", ("research", "internship", "summer school")),
    # After research, so a tie stays research ("Research Internship"); "internship scheme"
    # gives a government internship scheme its second hit.
    ("internship", ("internship", "internship scheme", "traineeship", "trainee", "summer analyst",
                    "technical student", "placement")),
    ("community", ("ambassador", "community", "campus", "club")),
    ("open-source-programmes", ("open source", "summer of code", "outreachy", "mentorship")),
)
PROGRAMME_CATEGORIES = frozenset(c for c, _ in _PRIMARY_CATEGORY_KEYWORDS)


def _has_quote_evidence(row: Dict) -> bool:
    evidence = row.get("official_evidence")
    return isinstance(evidence, dict) and any(
        isinstance(item, dict) and str(item.get("quote", "")).strip() for item in evidence.values()
    )


def retire_stale_needs_confirmation(category: str, lake_rows: List[Dict], today: date, now: str,
                                    max_age_days: int = STALE_NEEDS_CONFIRMATION_DAYS) -> int:
    """Stop serving needs_confirmation rows older than ``max_age_days`` that never gained evidence."""
    retired = 0
    for row in lake_rows:
        if (row.get("record_type") != "programme" or row.get("category") != category
                or row.get("manually_verified") or row.get("hidden_reason")
                or not (lifecycle.pending_confirmation(row) or row.get("programme_status") == "needs_confirmation")
                or row.get("deadline") or _has_quote_evidence(row)):
            continue
        first_seen = _parse_when(row.get("first_seen"))
        if first_seen is None or (today - first_seen.date()).days <= max_age_days:
            continue
        lifecycle.transition(row, lifecycle.HIDDEN, now, reason="stale_needs_confirmation")
        retired += 1
    print("retire_stale_needs_confirmation {}: retired={}".format(category, retired), flush=True)
    return retired


def _primary_category(row: Dict) -> int:
    """Index of the category whose keywords best match the row's name/summary (ties: its own category)."""
    text = " ".join(str(row.get(k) or "") for k in ("programme_name", "title", "official_url", "summary")).casefold()
    best, best_hits = None, 0
    for index, (_category, words) in enumerate(_PRIMARY_CATEGORY_KEYWORDS):
        hits = sum(1 for word in words if word in text)
        if hits > best_hits:
            best, best_hits = index, hits
    return best if best is not None else -1


def dedupe_across_categories(lake_rows: List[Dict], now: str) -> int:
    """Keep one live row per official URL across programme categories; hide the others."""
    groups: Dict[str, List[Dict]] = {}
    for row in lake_rows:
        if (row.get("record_type") != "programme" or row.get("category") not in PROGRAMME_CATEGORIES
                or row.get("hidden_reason")):
            continue
        key = _normalise_programme_url(row.get("official_url"))
        name = _row_name_key(row)
        # Same URL alone is not enough: distinct schemes may share a listing page.
        if key and name and key.split("/", 1)[1].strip("/"):
            groups.setdefault((key, name), []).append(row)
    order = [c for c, _ in _PRIMARY_CATEGORY_KEYWORDS]
    hidden = 0
    for rows in groups.values():
        if len({r.get("category") for r in rows}) < 2:
            continue
        def rank(row):
            primary = _primary_category(row)
            wins = primary >= 0 and row.get("category") == order[primary]
            return (int(bool(row.get("manually_verified"))), int(wins), int(lifecycle.is_live_state(row)))
        winner = max(rows, key=rank)
        for row in rows:
            if row is winner or row.get("category") == winner.get("category"):
                continue
            lifecycle.transition(row, lifecycle.WITHDRAWN, now, reason="duplicate_category")
            row["duplicate_of"] = winner.get("programme_id")
            hidden += 1
    print("dedupe_across_categories: hidden={}".format(hidden), flush=True)
    return hidden

_NAME_FILLER = re.compile(r"\b(?:the|programs?|programmes?)\b")
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "edu", "gov", "nic"}


def programme_similarity_name(row: Dict) -> str:
    """Name for fuzzy duplicate matching: normalised, without 'the' / 'program(me)'."""
    return re.sub(r"\s+", " ", _NAME_FILLER.sub(" ", _row_name_key(row))).strip()


def registrable_host(url_key: str) -> str:
    """The site a page belongs to: its registrable domain, or, on a hosted platform that serves one organiser per
    tenant (``<tenant>.academicworks.com``), the tenant's full host: two universities' portals are two sites."""
    host = url_key.split("/", 1)[0].split(":")[0]
    if aggregators.is_platform_host(host):
        return host
    labels = host.split(".")
    return ".".join(labels[-3:] if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL else labels[-2:])


def host_label(url_key: str) -> str:
    """Second-level label of the registrable host (mlh.io and mlh.com both give 'mlh')."""
    return registrable_host(url_key).split(".")[0]


_VARIANT_WORDS = {"diploma", "degree", "pre", "post", "ug", "pg", "ugs", "pgs", "matric", "undergraduate",
                  "postgraduate", "graduate", "masters", "master", "phd", "doctoral", "school", "schools", "college"}


def variant_conflict(a: str, b: str) -> bool:
    """True when two near-identical names differ by a level/variant word (Diploma vs Degree, Pre vs Post Matric)."""
    def words(name):
        tokens = set(name.split())
        # "NTS-UG" normalises to "ntsug": still a level suffix.
        return tokens | {t[-2:] for t in tokens if len(t) > 4 and t[-2:] in ("ug", "pg")}
    return bool((words(a) ^ words(b)) & _VARIANT_WORDS)


_NAME_JOINERS = frozenset(("and", "of", "for", "in", "on", "at", "to", "a", "an", "&"))


def names_differ(a: str, b: str) -> bool:
    """True when two similarity names (``programme_similarity_name``) each or either carry a
    word the other lacks, ignoring joiners and plurals: "law and policy" vs "state science
    policy" differ; "early career scholarship" vs "early career scholarships" do not."""
    def words(name):
        return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in name.split()} - _NAME_JOINERS
    return bool(words(a) ^ words(b))


MIN_CORE_WORDS = 2  # a name must say WHICH programme with at least this many words to match on its words alone
# The award nouns a category's names add or drop without naming another programme. Not internship, research,
# summer, winter, student: those tell two programmes of one organiser apart.
_AWARD_NOUNS = frozenset(("scholarship", "scholar", "fellowship", "fellow", "program", "programme", "scheme",
                          "award", "grant", "prize"))


def _core_words(row: Dict) -> frozenset:
    """Name words that say which programme (``name_match.name_words``: "K C" and "K.C." agree, a bracketed
    acronym stands for its spelled-out words, years dropped), without award nouns."""
    return frozenset(w for w in name_match.name_words(row.get("programme_name") or row.get("title"))
                     if w not in _AWARD_NOUNS)


def same_programme_name(a: Dict, b: Dict) -> bool:
    """Two rows name one programme: the same name words once award nouns are dropped ("Amazon Future Engineer
    India" and "Amazon Future Engineer India Scholarship"), at least ``MIN_CORE_WORDS`` of them ("Global
    Scholarship" and "Global Fellowship" never match this way)."""
    ca, cb = _core_words(a), _core_words(b)
    return len(ca) >= MIN_CORE_WORDS and ca == cb


def organiser_key(row: Dict) -> str:
    """The stated organiser as one key (``name_match.name_words``: case, spacing, punctuation and initials
    ignored, "K. C. Mahindra Education Trust" = "K.C. Mahindra Education Trust"); '' when none is stated or it
    is only a host ("hearstfellowships.com"), whose name its own site may state (``organizer_name``)."""
    for value in (row.get("organizer"), (row.get("organizer_name") or {}).get("name")
                  if isinstance(row.get("organizer_name"), dict) else None):
        text = str(value or "").strip()
        if text and not org_names.is_hostname(text) and text.casefold() not in ("not stated", "not_stated"):
            return " ".join(name_match.name_words(text))
    return ""


def same_organiser(a: Dict, b: Dict) -> bool:
    """Both rows state the same organiser (``organiser_key``); a missing one is not the same."""
    oa = organiser_key(a)
    return bool(oa) and oa == organiser_key(b)


# Award kinds a name may state; two names stating different kinds are two programmes ("Georgia HOPE Grant"
# and "HOPE Scholarship (Georgia)"). Award, prize and programme name no kind.
_AWARD_KINDS = {"scholarship": "scholarship", "scholar": "scholarship", "fellowship": "fellowship",
                "fellow": "fellowship", "grant": "grant"}


def _award_kinds(row: Dict) -> frozenset:
    return frozenset(_AWARD_KINDS[w] for w in name_match.name_words(row.get("programme_name") or row.get("title"))
                     if w in _AWARD_KINDS)


def _programme_words(row: Dict) -> Tuple[str, ...]:
    """The words that say which programme of its organiser a row is: ``_core_words`` in name order, without
    the organiser's own name when the name starts with it ("PRS Legislative Research LAMP Fellowship" by PRS
    Legislative Research -> "lamp")."""
    words = [w for w in name_match.name_words(row.get("programme_name") or row.get("title")) if w not in _AWARD_NOUNS]
    org = organiser_key(row).split()
    if org and words[:len(org)] == org and len(words) > len(org):
        words = words[len(org):]
    return tuple(sorted(set(words)))


def same_organiser_programme(a: Dict, b: Dict) -> bool:
    """Two rows on different sites name one programme of one organiser: the same stated organiser
    (``organiser_key``, never empty or a host), the same programme words (``_programme_words``), no
    disagreeing award kinds (``_award_kinds``) or level/variant words, and no two different stated
    deadlines (two cycles or two intakes stay apart). Same-site pairs are judged by the page rules."""
    words = _programme_words(a)
    if not words or words != _programme_words(b) or not same_organiser(a, b):
        return False
    kinds_a, kinds_b = _award_kinds(a), _award_kinds(b)
    if kinds_a and kinds_b and kinds_a != kinds_b:
        return False
    if variant_conflict(programme_similarity_name(a), programme_similarity_name(b)):
        return False
    da, db = a.get("deadline"), b.get("deadline")
    return not (da and db and da != db)


# Words a name adds for one edition or cycle without naming another programme (years are already dropped
# by ``name_match.name_words``); an ordinal ("10th") is one too.
EDITION_WORDS = frozenset(("edition", "cohort", "season", "batch", "intake", "cycle", "annual"))
ORDINAL_WORD = re.compile(r"^\d+(?:st|nd|rd|th)$")
# The award each award noun names, for ``same_named_programme``: two names that do not state the same ones are
# two programmes ("X Discovery Award" and "X Discovery Fellowship"; "Mitacs Accelerate" and "Mitacs Accelerate
# Fellowship"). Program, programme and scheme name none.
_NAMED_AWARD = {"scholarship": "scholarship", "scholar": "scholarship", "fellowship": "fellowship",
                "fellow": "fellowship", "grant": "grant", "award": "award", "prize": "prize"}


def _without_leading_organiser(words: List[str], org: List[str]) -> List[str]:
    """``words`` without the longest leading run that starts the organiser's name ("Broad Summer Research"
    by Broad Institute -> "Summer Research"), when a word is left."""
    k = 0
    while k < len(org) and k < len(words) - 1 and words[k] == org[k]:
        k += 1
    return words[k:]


def programme_name_forms(row: Dict, drop_organiser: bool = True) -> frozenset:
    """The ways a row's name says which programme of its organiser it is, as sorted word tuples: the
    ``name_match.name_words`` of its name with a bracketed acronym standing for its words
    ("Broad Summer Research Program (BSRP)" -> bsrp) and with the acronym dropped (-> broad summer
    research), each without award nouns, edition words or ordinals and (``drop_organiser``) without a
    leading organiser name. A name that says only its organiser's name ("Founder Institute" by Founder
    Institute) has no form."""
    name = row.get("programme_name") or row.get("title")
    org = organiser_key(row).split()
    forms = set()
    for words in (name_match.name_words(name), name_match.spelled_name_words(name)):
        words = [w for w in words if w not in _AWARD_NOUNS and w not in EDITION_WORDS and not ORDINAL_WORD.match(w)]
        if drop_organiser:
            words = _without_leading_organiser(words, org)
        if words and not set(words) <= set(org):
            forms.add(tuple(sorted(set(words))))
    return frozenset(forms)


def _organiser_prefix(oa: str, ob: str) -> bool:
    """One stated organiser's name starts the other's ("broad institute", "broad institute mit harvard")."""
    short, long_ = sorted((oa.split(), ob.split()), key=len)
    return bool(short) and long_[:len(short)] == short


def _spelled_out(row: Dict) -> str:
    """The organiser's key without a bracketed short name ("American Council on Renewable Energy (ACORE)")."""
    return " ".join(name_match.name_words(re.sub(r"\s*\([^)]*\)", "", str(row.get("organizer") or ""))))


def same_named_programme(a: Dict, b: Dict) -> bool:
    """Two rows of one category name one programme of one organiser, on one site or two. The same stated
    organiser (``organiser_key``, never empty or a host) and one name (``programme_name_forms`` share a
    form: a bracketed acronym, years, edition words and a leading organiser name do not count); or, for two
    pages of one site whose organisers differ only by one name extending the other ("Broad Institute" and
    "Broad Institute of MIT and Harvard") or by a bracketed short name, one name word for word (a leading organiser name counts then:
    "NIH Clinical Center Summer Internship" is not "NIH Summer Internship"). Nothing that tells two
    programmes apart may be left: the same named awards (``_NAMED_AWARD``), no two different stated
    deadlines, no different years in two paths of one site, and not two rows of one official listing.
    A word on one side only (a level word, a field such as "in Genomics", a city) leaves the forms apart."""
    if a.get("listing_id") and a.get("listing_id") == b.get("listing_id"):
        return False
    oa, ob = organiser_key(a), organiser_key(b)
    if not (oa and ob):
        return False
    ka, kb = _normalise_programme_url(a.get("official_url")), _normalise_programme_url(b.get("official_url"))
    same_site = bool(ka and kb) and registrable_host(ka) == registrable_host(kb)
    if oa == ob:
        if not programme_name_forms(a) & programme_name_forms(b):
            return False
    elif not (same_site and (_organiser_prefix(oa, ob) or _spelled_out(a) == _spelled_out(b) != "")
              and programme_name_forms(a, drop_organiser=False) & programme_name_forms(b, drop_organiser=False)):
        return False
    awards = [frozenset(_NAMED_AWARD[w] for w in name_match.name_words(r.get("programme_name") or r.get("title"))
                        if w in _NAMED_AWARD) for r in (a, b)]
    if awards[0] != awards[1]:
        return False
    da, db = a.get("deadline"), b.get("deadline")
    if da and db and da != db:
        return False
    return not (same_site and not _same_cycle_path(ka.split("/", 1)[-1] if "/" in ka else "",
                                                   kb.split("/", 1)[-1] if "/" in kb else ""))


def is_generated(row: Dict) -> bool:
    """A row a generator found (hub, benchmark or list lead ids), not a hand-listed seed."""
    pid = str(row.get("programme_id") or "")
    return any(part in pid for part in ("-hub-", "-bench-", "-list-"))


def on_programme_site(row: Dict) -> bool:
    """The row's official page is on a site named after the programme: a programme word (4+ letters, not the
    organiser's) is in its registrable domain's label (amazonfutureengineer.in for "Amazon Future Engineer
    India"; not aboutamazon.in, a news page about it)."""
    label = host_label(_normalise_programme_url(row.get("official_url")))
    return any(len(w) >= 4 and w in label for w in _programme_words(row))


def twin_winner(group: List[Dict]) -> Dict:
    """The row that keeps serving among twins of one programme: a hand-listed row before a generated one
    (``is_generated``), a hand-verified one first; then one on the programme's own site
    (``on_programme_site``, which only tells twins on two sites apart); then the most recently confirmed on its official page
    (``lifecycle.last_confirmed``); then one that states a deadline; then the most evidence quotes; then a
    link without a query string; then the oldest first_seen; then the id."""
    ranked = sorted(group, key=lambda r: str(r.get("programme_id") or ""))
    ranked.sort(key=lambda r: str(r.get("first_seen") or "9999"))
    ranked.sort(key=lambda r: "?" in str(r.get("official_url") or ""))
    ranked.sort(key=_evidence_count, reverse=True)
    ranked.sort(key=lambda r: bool(r.get("deadline")), reverse=True)
    ranked.sort(key=lambda r: lifecycle.last_confirmed(r) or "", reverse=True)
    ranked.sort(key=on_programme_site, reverse=True)
    ranked.sort(key=lambda r: (int(is_generated(r)), -int(bool(r.get("manually_verified")))))
    return ranked[0]


PAGES_MIN_CORE_WORDS = 3


def same_programme_pages(a: Dict, b: Dict, path_a: str, path_b: str) -> bool:
    """Two pages of one site that are not one page family are still one programme when everything that
    identifies a programme and its cycle agrees: the same name words (``same_programme_name``, at least
    ``PAGES_MIN_CORE_WORDS`` of them), the same stated organiser, the same stated deadline, and no different
    year in their paths. City chapters or tracks under one generic name ("Founder Institute" at /s/seattle
    and /s/denver) differ in name length or deadline and stay apart."""
    deadline = a.get("deadline")
    return (same_programme_name(a, b) and len(_core_words(a)) >= PAGES_MIN_CORE_WORDS
            and same_organiser(a, b) and bool(deadline) and deadline == b.get("deadline")
            and _same_cycle_path(path_a, path_b))


_PATH_CYCLE = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")


def _same_cycle_path(path_a: str, path_b: str) -> bool:
    """Two pages of one site do not name different cycles: the years their paths carry agree."""
    return set(_PATH_CYCLE.findall(path_a)) == set(_PATH_CYCLE.findall(path_b))


def _evidence_count(row: Dict) -> int:
    evidence = row.get("official_evidence") or {}
    return sum(1 for v in evidence.values() if isinstance(v, dict) and v.get("quote")) if isinstance(evidence, dict) else 0


_GENERIC_PATH_PARTS = frozenset((
    "", "apply", "application", "applications", "about", "overview", "program", "programme",
    "programs", "programmes", "fellowship", "fellowships", "scholarship", "scholarships", "grant",
    "grants", "eligibility", "faq", "faqs", "how-to-apply", "index.html", "index.php", "en",
    "home", "join", "details", "info", "index.htm", "index.aspx", "index.asp", "index.jsp", "default.aspx",
    "default.asp", "default.htm", "default.html"))


def _same_page_family(path_a: str, path_b: str) -> bool:
    """True when two paths on one site point at the same programme page: equal, or one
    extends the other only with generic parts (/apply, /about, /en ...). Any other extra
    part (a city, cohort, year, track) means a different opportunity."""
    a = [p for p in path_a.lower().split("/") if p]
    b = [p for p in path_b.lower().split("/") if p]
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if long_[:len(short)] != short:
        return False
    return all(p in _GENERIC_PATH_PARTS for p in long_[len(short):])


def release_hub_homepage_twins(lake_rows: List[Dict]) -> int:
    """Un-hide a hand-listed row that an earlier homepage-twin rule hid as the copy of a
    hub-discovered row (``duplicate_of`` a ``-hub-`` id), so the same-category dedupe below
    judges it again. Only rows whose lifecycle the hide did not change (their
    ``lifecycle_reason`` is not the duplicate reason): the row keeps its own state, and
    no lifecycle field is written here. Returns the number released."""
    released = 0
    for row in lake_rows:
        if (row.get("record_type") == "programme" and row.get("hidden_reason") == "duplicate_same_category"
                and not is_hub_discovered(row) and is_hub_discovered({"programme_id": row.get("duplicate_of")})
                and lifecycle.reason(row) != "duplicate_same_category"):
            row["hidden_reason"] = None
            row.pop("duplicate_of", None)
            released += 1
    if released:
        print("dedupe_within_category: released={}".format(released), flush=True)
    return released


def dedupe_within_category(lake_rows: List[Dict], now: str) -> int:
    """Hide the same programme listed twice in one category: same registrable host and name
    similarity >= 0.85, or the same non-bare official URL with loosely agreeing names. Names that
    differ only by award nouns ("... India" vs "... India Scholarship") agree (``same_programme_name``);
    two pages of one site with the same name, organiser and deadline are one programme
    (``same_programme_pages``); one organiser's programme named two ways (with and without its
    bracketed acronym, its year or a leading organiser name) is one (``same_named_programme``).
    Only rows that can be twins are compared (``_page_twin_candidates``, name-form blocks), so the
    time grows about linearly with the rows."""
    release_hub_homepage_twins(lake_rows)
    by_cat: Dict[str, List[Dict]] = {}
    for row in lake_rows:
        if (row.get("record_type") == "programme" and row.get("category") in PROGRAMME_CATEGORIES
                and not row.get("hidden_reason")):
            by_cat.setdefault(row["category"], []).append(row)
    hidden = 0
    for rows in by_cat.values():
        hidden += _hide_homepage_twins(rows, now)
        rows = [r for r in rows if not r.get("hidden_reason")]
        for group in _twin_groups(rows):
            winner = twin_winner(group)
            for row in group:
                if row is winner:
                    continue
                lifecycle.transition(row, lifecycle.HIDDEN, now, reason="duplicate_same_category")
                row["duplicate_of"] = winner.get("programme_id")
                hidden += 1
    print("dedupe_within_category: hidden={}".format(hidden), flush=True)
    return hidden


def _two_calls_on_one_form(a: Dict, b: Dict) -> bool:
    """Official pages on two sites, each stating its own deadline ("CoFonderie" and "CESI", one studio's one form)."""
    hosts = [_normalise_programme_url(r.get("official_url")).split("/", 1)[0] for r in (a, b)]
    return hosts[0] != hosts[1] and bool(a.get("deadline") and b.get("deadline")) and a["deadline"] != b["deadline"]


def _hide_homepage_twins(rows: List[Dict], now: str) -> int:
    """Homepage twin: official link is only the site homepage and another row applies at the same
    (normalised) page: the homepage row is the weaker copy, no name similarity needed. A
    hand-listed row is never the copy of a hub-discovered row (a hub page such as an
    applicant guide shares the apply link of the programme it describes), and two sites that state
    two deadlines are two programmes of one organiser on one form. Rows are judged in
    order; a row hidden here is no twin for a later one. Returns the number hidden."""
    by_target: Dict[str, List[Dict]] = {}  # normalised apply (else official) link -> rows, in order
    for row in rows:
        by_target.setdefault(_normalise_programme_url(row.get("application_url") or row.get("official_url")), []).append(row)
    hidden = 0
    for a in rows:
        ka, aa = _normalise_programme_url(a.get("official_url")), _normalise_programme_url(a.get("application_url"))
        if not ka.endswith("/") or ka.count("/") != 1 or aa.count("/") < 1 or aa.endswith("/") and aa.count("/") == 1:
            continue
        twin = next((b for b in by_target.get(aa, ()) if b is not a and not b.get("hidden_reason")
                     and not (is_hub_discovered(b) and not is_hub_discovered(a))
                     and not _two_calls_on_one_form(a, b)), None)
        if twin is not None:
            lifecycle.transition(a, lifecycle.HIDDEN, now, reason="duplicate_same_category")
            a["duplicate_of"] = twin.get("programme_id")
            hidden += 1
    return hidden


SIMILAR_NAME_RATIO = 0.85  # SequenceMatcher ratio of two similarity names that may be one programme


@dataclass(frozen=True)
class _TwinKeys:
    """What the twin rules read from one row, worked out once per row."""
    key: str  # normalised official link ('' when none)
    name: str  # programme_similarity_name
    apply: str  # normalised application link
    host: str  # registrable host of ``key``
    path: str  # path of ``key``, without trailing slashes
    family: tuple  # ``_page_family`` of ``path``
    core: frozenset  # ``_core_words``
    organiser: str  # ``organiser_key``
    listing: object  # listing_id (falsy when none)
    forms: frozenset  # ``programme_name_forms``
    site_forms: frozenset  # ``programme_name_forms`` keeping a leading organiser name

    @classmethod
    def of(cls, row: Dict) -> "_TwinKeys":
        key = _normalise_programme_url(row.get("official_url"))
        path = key.split("/", 1)[1].rstrip("/") if key else ""
        return cls(key, programme_similarity_name(row), _normalise_programme_url(row.get("application_url")),
                   registrable_host(key) if key else "", path, _page_family(path), _core_words(row),
                   organiser_key(row), row.get("listing_id"), programme_name_forms(row),
                   programme_name_forms(row, drop_organiser=False))


def _page_family(path: str) -> tuple:
    """The path without its generic tail: two paths are one page family (``_same_page_family``)
    only when these agree."""
    parts = [p for p in path.lower().split("/") if p]
    while parts and parts[-1] in _GENERIC_PATH_PARTS:
        parts.pop()
    return tuple(parts)


def _page_twins(a: Dict, b: Dict, ka: _TwinKeys, kb: _TwinKeys) -> bool:
    """The page rule of ``dedupe_within_category`` for rows ``a`` before ``b`` (in row order: the
    name ratio is not symmetric). Rows of one official listing are two schemes by definition."""
    if not (ka.key and kb.key and ka.name and kb.name) or (ka.listing and ka.listing == kb.listing):
        return False
    same_core = len(ka.core) >= MIN_CORE_WORDS and ka.core == kb.core  # same_programme_name
    if ((not same_core and difflib.SequenceMatcher(None, ka.name, kb.name).ratio() < SIMILAR_NAME_RATIO)
            or variant_conflict(ka.name, kb.name)):
        return False
    # Same site alone is not enough: only the same programme AND the same cycle may
    # merge. Paths must be equal, or differ only by a generic tail such as /apply or
    # /about. A distinguishing tail (a city chapter like fi.co/s/seattle, a cohort,
    # a year) is a separate opportunity and never merges.
    paths_agree = _same_page_family(ka.path, kb.path)
    same_site = ka.host == kb.host
    if ka.apply and ka.apply == kb.apply:  # same application page, same name
        # An organiser's site often sends all its programmes to one apply page:
        # two pages of their own there whose names differ by a word of their own
        # are two programmes ("Law and Policy" vs "State Science Policy").
        return not (same_site and not paths_agree and names_differ(ka.name, kb.name))
    # One programme on two pages of its site (Narotam Sekhsaria Foundation Postgraduate
    # Scholarship at /final-call/ and /application-process/): same_programme_pages.
    return same_site and (paths_agree or same_programme_pages(a, b, ka.path, kb.path))


_PATH_NAME_MIN = 6  # letters a path word needs to stand for a programme's own name


def _same_call_page(a: Dict, b: Dict, ka: _TwinKeys, kb: _TwinKeys) -> bool:
    """One official page, one stated deadline, and both names carry the word the page's address ends with: one
    call found on two lists ("NLnet: Restack" and "Restack Open Call (2027-01R)" at nlnet.nl/restack)."""
    if ka.key.rstrip("/") != kb.key.rstrip("/") or not ka.path or (ka.listing and ka.listing == kb.listing):
        return False
    word = ka.path.lower().split("/")[-1]
    if len(word) < _PATH_NAME_MIN or not word.isalpha() or word in _GENERIC_PATH_PARTS:
        return False
    names = [re.findall(r"[a-z]+", str(r.get("programme_name") or r.get("title")).lower()) for r in (a, b)]
    return bool(a.get("deadline")) and a.get("deadline") == b.get("deadline") and all(word in n for n in names)


def _page_twin_candidates(keys: List[_TwinKeys]) -> Iterable[Tuple[int, int]]:
    """Every pair (i, j), i < j, that ``_page_twins`` can join, and fewer others than all pairs.

    A joined pair shares one of these blocks: the same application link; the same registrable host
    and page family (``_page_family``); or, for ``same_programme_pages``, the same host, organiser
    and core name words (3 or more). Inside the first two the names must agree: the same core words
    (2 or more), or a ratio that can reach ``SIMILAR_NAME_RATIO`` (``similar_pairs.ratio_candidates``,
    a proven filter). Rows of one listing are never paired."""
    named: Dict[tuple, List[int]] = {}
    pages: Dict[tuple, List[int]] = {}
    for i, k in enumerate(keys):
        if not (k.key and k.name):
            continue
        if k.apply:
            named.setdefault(("apply", k.apply), []).append(i)
        named.setdefault(("page", k.host, k.family), []).append(i)
        if len(k.core) >= PAGES_MIN_CORE_WORDS and k.organiser:
            pages.setdefault((k.host, k.core, k.organiser), []).append(i)

    seen = set()

    def emit(pairs):
        for i, j in pairs:
            pair = (i, j) if i < j else (j, i)
            if pair not in seen and not (keys[i].listing and keys[i].listing == keys[j].listing):
                seen.add(pair)
                yield pair

    for members in pages.values():
        yield from emit(_cross_listing_pairs(members, keys))
    for members in named.values():
        if len({keys[i].listing or ("row", i) for i in members}) < 2:
            continue  # one row, or rows of one listing only
        by_core: Dict[frozenset, List[int]] = {}
        for i in members:
            if len(keys[i].core) >= MIN_CORE_WORDS:
                by_core.setdefault(keys[i].core, []).append(i)
        for same in by_core.values():
            yield from emit(_cross_listing_pairs(same, keys))
        names = [keys[i].name for i in members]
        yield from emit((members[x], members[y]) for x, y in similar_pairs.ratio_candidates(names, SIMILAR_NAME_RATIO))


def _cross_listing_pairs(members: List[int], keys: List[_TwinKeys]) -> Iterable[Tuple[int, int]]:
    """Pairs of ``members`` that are not two rows of one listing, without visiting those that are."""
    parts: Dict[object, List[int]] = {}
    for i in members:
        parts.setdefault(keys[i].listing or ("row", i), []).append(i)
    groups = list(parts.values())
    for x, left in enumerate(groups):
        for right in groups[x + 1:]:
            for i in left:
                for j in right:
                    yield i, j


def _twin_groups(rows: List[Dict]) -> List[List[Dict]]:
    """Rows of one category that are one programme (``dedupe_within_category``), as groups of two or
    more in row order. Pairs join by the page rule (``_page_twins``, judged only on
    ``_page_twin_candidates``), by one call's page (``_same_call_page``), by one organiser's programme on two sites
    (``same_organiser_programme``) and by one organiser's programme named two ways
    (``same_named_programme``); groups are what the joins connect."""
    parent = list(range(len(rows)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    keys = [_TwinKeys.of(r) for r in rows]
    for i, j in _page_twin_candidates(keys):
        if find(i) != find(j) and _page_twins(rows[i], rows[j], keys[i], keys[j]):
            parent[find(i)] = find(j)
    same_page: Dict[str, List[int]] = {}
    for i, k in enumerate(keys):
        if k.path:
            same_page.setdefault(k.key.rstrip("/"), []).append(i)
    for members in same_page.values():
        for x, i in enumerate(members):
            for j in members[x + 1:]:
                if find(i) != find(j) and _same_call_page(rows[i], rows[j], keys[i], keys[j]):
                    parent[find(i)] = find(j)
    # One programme of one organiser on two sites (PRS LAMP Fellowship at prsindia.org and
    # lampfellowship.org): same organiser and programme words, judged without name similarity.
    buckets: Dict[tuple, List[int]] = {}
    for i, row in enumerate(rows):
        words = _programme_words(row)
        if keys[i].key and keys[i].organiser and words:
            buckets.setdefault((keys[i].organiser, words), []).append(i)
    for members in buckets.values():
        for x, i in enumerate(members):
            for j in members[x + 1:]:
                if (find(i) != find(j) and keys[i].host != keys[j].host
                        and not (keys[i].listing and keys[i].listing == keys[j].listing)
                        and same_organiser_programme(rows[i], rows[j])):
                    parent[find(i)] = find(j)
    # One programme named two ways by one organiser ("Broad Summer Research Program" and "... (BSRP)"):
    # same_named_programme, judged inside blocks of one name form and one organiser, or of one
    # word-for-word name (``site_forms``) and one site.
    named: Dict[tuple, List[int]] = {}
    for i, k in enumerate(keys):
        if k.organiser:
            for form in k.forms:
                named.setdefault(("organiser", k.organiser, form), []).append(i)
            for form in k.site_forms if k.host else ():
                named.setdefault(("site", k.host, form), []).append(i)
    for members in named.values():
        for x, i in enumerate(members):
            for j in members[x + 1:]:
                if find(i) != find(j) and same_named_programme(rows[i], rows[j]):
                    parent[find(i)] = find(j)
    groups: Dict[int, List[Dict]] = {}
    for i, row in enumerate(rows):
        groups.setdefault(find(i), []).append(row)
    return [group for group in groups.values() if len(group) > 1]


_HUB_GENERIC_WORDS = frozenset(("program", "programme", "scheme"))
HUB_DUPLICATE_HIDDEN_OK = frozenset(("duplicate_same_category", "duplicate_category", "duplicate_other_category"))


# "Schwarzman Scholarship" and "Schwarzman Scholars" name one programme.
_HUB_WORD_FORMS = {"scholarship": "scholar", "fellowship": "fellow"}


def _hub_name_words(row: Dict) -> List[str]:
    words = name_match.name_words(row.get("programme_name") or row.get("title"))
    return [_HUB_WORD_FORMS.get(w, w) for w in words if w not in _HUB_GENERIC_WORDS]


def _url_words(url_key: str) -> List[str]:
    words = name_match.tokens(url_key.split("/", 1)[1] if "/" in url_key else "")
    return [_HUB_WORD_FORMS.get(w, w) for w in words]


def _organiser_named_page(hub: Dict, row: Dict, hub_words: List[str], words: List[str], path_words: List[str]) -> bool:
    """The hub page and the curated row state the same organiser (``organiser_key``), the curated name adds only
    that organiser's own words to the hub name, and the hub URL path names the rest without award nouns
    ("Legislative Assistants to Members of Parliament (LAMP) Fellowship" at prsindia.org/lamp/role-of-a-lamp and
    "PRS Legislative Research LAMP Fellowship", both by PRS Legislative Research). A word of the curated name
    that is not the organiser's ("India" in "Microsoft Research India PhD Fellowship" by Microsoft Research)
    keeps the pages apart."""
    org = organiser_key(row)
    hub_org = organiser_key(hub)
    # A hub seed often states no organiser but its host ("prsindia.org"): the page is on the curated row's own
    # site (the caller compares rows of one registrable host only), so only a DIFFERENT stated organiser parts them.
    if not org or (hub_org and hub_org != org):
        return False
    org_words = set(org.split())
    extra = [w for w in words if not any(name_match.same_word(w, h) for h in hub_words)]
    if not extra or any(w not in org_words for w in extra):
        return False
    named = [w for w in words if w not in org_words and w not in ("scholar", "fellow")]
    return name_match.covers(named, path_words)


def hub_curated_twin(hub: Dict, curated_rows: Iterable[Dict]) -> Optional[Dict]:
    """The one hand-listed row ``hub`` (a hub-generated seed's row) duplicates, else None.

    Same registrable host, every word of the hub name is a word (or a one-edit typo of a
    word) of the curated name ("MITACS Gloablink" -> "Mitacs Globalink Research
    Internship"), and the pages agree: the same official URL, the same name both ways,
    or the hub URL path names the curated programme (its name words other than the
    host label; or, for one stated organiser, its words other than the organiser's and award
    nouns, ``_organiser_named_page``; "program"/"programme"/"scheme" are ignored throughout). Names are compared as ``name_match.name_words`` (a bracketed acronym stands
    for its spelled-out words). A level or
    variant word only the curated name has (Graduate, Post Matric) must also be on the
    hub name or URL path. Two or more candidates is ambiguous: no twin (a missed
    duplicate stays served; a wrong merge would hide a real programme)."""
    hub_key = _normalise_programme_url(hub.get("official_url"))
    hub_words = _hub_name_words(hub)
    if not hub_key or len(hub_words) < 2:
        return None
    host = registrable_host(hub_key)
    label = host_label(hub_key)
    path_words = _url_words(hub_key)
    found = []
    for row in curated_rows:
        key = _normalise_programme_url(row.get("official_url"))
        if not key or registrable_host(key) != host:
            continue
        words = _hub_name_words(row)
        if not name_match.covers(hub_words, words):
            continue
        # A level/variant word only the curated name has must be on the hub page's path too.
        if any(w in _VARIANT_WORDS and not any(name_match.same_word(w, h) for h in hub_words + path_words)
               for w in words):
            continue
        distinctive = [w for w in words if not name_match.same_word(w, label)]
        if (key == hub_key or name_match.covers(words, hub_words) or name_match.covers(distinctive, path_words)
                or _organiser_named_page(hub, row, hub_words, words, path_words)):
            found.append(row)
    return found[0] if len(found) == 1 else None


def hub_curated_duplicates(lake_rows: List[Dict]) -> List[Tuple[Dict, Dict]]:
    """(hub row, curated row) pairs within one category (``hub_curated_twin``). Hub rows already
    hidden are skipped. A curated row counts while it is servable (live, listed or recheck_due) and not
    hidden, or when it is only hidden as a duplicate (another row serves the programme): a closed
    curated row never hides a live hub row, so the programme is never left unserved. The one
    exception is a hand-verified row (closed included) against a listed or recheck_due hub copy: the
    checked status is the truth and a dateless copy would contradict it. A hub copy with its own
    open/upcoming evidence is still never hidden by a closed row."""
    by_cat: Dict[str, Tuple[List[Dict], List[Dict]]] = {}
    verified_only: Dict[str, List[Dict]] = {}
    for row in lake_rows:
        if row.get("record_type") != "programme" or row.get("category") not in PROGRAMME_CATEGORIES or row.get("listing_id"):
            continue
        hubs, curated = by_cat.setdefault(row["category"], ([], []))
        if is_hub_discovered(row):
            if not row.get("hidden_reason"):
                hubs.append(row)
        elif ((not row.get("hidden_reason") and lifecycle.servable(row))
              or row.get("hidden_reason") in HUB_DUPLICATE_HIDDEN_OK):
            curated.append(row)
        elif row.get("manually_verified"):
            verified_only.setdefault(row["category"], []).append(row)

    def by_host(rows):  # hub_curated_twin only looks at rows on the hub's registrable host
        out: Dict[str, List[Dict]] = {}
        for row in rows:
            key = _normalise_programme_url(row.get("official_url"))
            if key:
                out.setdefault(registrable_host(key), []).append(row)
        return out
    pairs = []
    for cat, (hubs, curated) in by_cat.items():
        curated_on, verified_on = by_host(curated), by_host(verified_only.get(cat, []))
        for hub in hubs:
            hub_key = _normalise_programme_url(hub.get("official_url"))
            host = registrable_host(hub_key) if hub_key else ""
            pool = curated_on.get(host, []) + (verified_on.get(host, []) if lifecycle.is_pending(hub) else [])
            twin = hub_curated_twin(hub, pool)
            if twin is not None:
                pairs.append((hub, twin))
    return pairs


def hide_hub_duplicates(lake_rows: List[Dict], now: str) -> int:
    """Withhold a hub-generated row that duplicates a hand-listed programme on the same site
    (``hub_curated_duplicates``): hidden as duplicate_same_category with ``duplicate_of``. The
    row stays in the lake; the curated row keeps serving the programme."""
    pairs = hub_curated_duplicates(lake_rows)
    for hub, twin in pairs:
        lifecycle.transition(hub, lifecycle.HIDDEN, now, reason="duplicate_same_category")
        hub["duplicate_of"] = twin.get("programme_id")
    print("hide_hub_duplicates: hidden={}".format(len(pairs)), flush=True)
    return len(pairs)


# Owner rule: one owning category per programme, so per-category shards never serve the same programme twice.
# Fallback order when the name decides nothing: money-for-study (scholarship) before
# fellowship, so ambiguous programmes (e.g. Fulbright) stay findable as scholarships.
OWNER_CATEGORY_PRIORITY = ("scholarship", "fellowship", "grant", "research", "internship", "startup-founder",
                           "community", "open-source-programmes")
# The programme's own name decides first: "Knight-Hennessy Scholars" is a scholarship,
# "GEM Fellowship" a fellowship, wherever else it was also found.
_OWNER_NAME_WORDS = (
    # A name that says it is an open-source programme (Outreachy, GSoC, Season of Docs) is an
    # open-source programme, whatever else it calls itself ("Outreachy Internships").
    ("open-source-programmes", re.compile(
        r"(?<![a-z0-9])(?:open[\s-]?source|foss|floss|outreachy|gsoc|hacktoberfest|"
        r"(?:summer|winter|season)\s+of\s+(?:code|docs|kde))(?![a-z0-9])", re.I)),
    ("scholarship", re.compile(r"\bscholars(?:hips?)?\b", re.I)),
    ("fellowship", re.compile(r"\bfellow(?:s|ships?)\b", re.I)),
    ("grant", re.compile(r"\bgrants?\b", re.I)),
    ("startup-founder", re.compile(r"\b(?:accelerator|incubator)\b", re.I)),
    # A research internship stays research (it is never named an internship scheme here).
    ("internship", re.compile(r"^(?!.*\bresearch\b).*\b(?:internships?|traineeships?|trainees?|"
                              r"summer\s+analysts?|technical\s+students?)\b", re.I)),
)


def _name_says(row: Dict) -> Optional[str]:
    name = row.get("programme_name") or row.get("title") or ""
    for category, rx in _OWNER_NAME_WORDS:
        if rx.search(name):
            return category
    return None
OWNERS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "operations", "programme_owners.json")


def programme_owner_key(row: Dict) -> str:
    return _normalise_programme_url(row.get("official_url"))


def is_hub_discovered(row: Dict) -> bool:
    return "-hub-" in str(row.get("programme_id") or "")


def choose_owner(candidates: Iterable[Dict]) -> str:
    """Owning category among rows of one programme: the category its own name states,
    then hand-listed beats hub-discovered, then category priority."""
    def rank(row):
        category = row.get("category")
        position = OWNER_CATEGORY_PRIORITY.index(category) if category in OWNER_CATEGORY_PRIORITY else len(OWNER_CATEGORY_PRIORITY)
        return (int(_name_says(row) != category), int(is_hub_discovered(row)), position)
    return min(candidates, key=rank).get("category")


def load_owners(path: str = OWNERS_PATH) -> Dict[str, str]:
    data = _load_json(path, {})
    return data if isinstance(data, dict) else {}


def hide_non_owned(rows: List[Dict], category: str, owners: Dict[str, str], now: str) -> int:
    """Hide rows whose listed owner is another category. Unlisted URLs stay with this category."""
    hidden = 0
    for row in rows:
        if row.get("record_type") != "programme" or row.get("category") != category or row.get("hidden_reason"):
            continue
        owner = owners.get(programme_owner_key(row))
        if owner and owner != category:
            lifecycle.transition(row, lifecycle.HIDDEN, now, reason="duplicate_other_category")
            row["duplicate_of_category"] = owner
            hidden += 1
    print("hide_non_owned {}: hidden={}".format(category, hidden), flush=True)
    return hidden


def uncertain_record(record: Dict) -> bool:
    """A parse record that does not confirm the programme's state: it is listed or recheck_due,
    or its open status is not backed by a date (``status_dated`` False). Parse
    confidence, not lifecycle: merge_programmes never lets such a record overturn
    a confirmed lake row."""
    return lifecycle.is_unverified(record) or record.get("status_dated") is False


def merge_programmes(records: Iterable[Dict], observations: Iterable[Dict], lake_path: str = OPPORTUNITIES_PATH, observations_path: str = None, now: Optional[str] = None) -> List[Dict]:
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    lake = shards.read_rows(lake_path)
    programme_rows = {r.get("programme_id"): r for r in lake if r.get("record_type") == "programme" and r.get("programme_id")}
    jobs = [r for r in lake if r.get("record_type") != "programme"]
    records, observed = list(records), list(observations)
    for record in records:
        old = programme_rows.get(record["programme_id"])
        if old and old.get("official_url") != record.get("official_url"):
            # The row moved to a new URL (e.g. a junk-suffixed link healed): the old URL's dead/blocked marks
            # say nothing about the new one.
            old.pop("link_fail_count", None)
            old.pop("read_blocked", None)
        if old and not record.get("levels"):
            _take_level(record, old)  # a read that states no level keeps the stored sentence
        # An uncertain parse is not evidence that an existing live row ended.
        # Keep the prior row untouched; new uncertain seeds are retained but
        # explicitly non-live until a status is confirmed.
        if uncertain_record(record):
            if old:
                if not lifecycle.is_live_state(old) and old.get("programme_status") != "closed":
                    # Still uncertain: refresh facts without changing liveness.
                    first_seen = old.get("first_seen", now)
                    old.update(lifecycle.without_state(record))
                    old.update({"first_seen": first_seen, "last_seen": now})
                    lifecycle.transition(old, lifecycle.NEEDS_CONFIRMATION, now)
                else:
                    # Never overturn a confirmed state; only fill facts we lacked.
                    _take_level(old, record)
                    for key in enrich.ENRICH_KEYS:
                        if key != "levels" and record.get(key) not in (None, "", []) and old.get(key) in (None, "", [], "not_stated", "needs_confirmation"):
                            old[key] = record[key]
                continue
            record = lifecycle.without_state(record)
            record.update({"first_seen": now, "last_seen": now})
            lifecycle.transition(record, lifecycle.NEEDS_CONFIRMATION, now)
            programme_rows[record["programme_id"]] = record
            continue
        if record.get("programme_status") == "closed" and lifecycle.is_closed(record):
            # Closed programmes are kept (name, link, dates) but never served.
            if old:
                first_seen = old.get("first_seen", now)
                old.update(lifecycle.without_state(record))
                old.update({"first_seen": first_seen, "last_seen": now})
                lifecycle.transition(old, lifecycle.SEEN_CLOSED, now)
            else:
                record = lifecycle.without_state(record)
                record.update({"first_seen": now, "last_seen": now})
                lifecycle.transition(record, lifecycle.SEEN_CLOSED, now)
                programme_rows[record["programme_id"]] = record
            continue
        if old:
            had_last_checked_at = "last_checked_at" in old
            prior_last_checked_at = old.get("last_checked_at")
            first_seen = old.get("first_seen", now)
            old.update(lifecycle.without_state(record))
            if had_last_checked_at and "last_checked_at" in record:
                old["last_checked_at"] = prior_last_checked_at
            old.update({"first_seen": first_seen, "last_seen": now})
            lifecycle.transition(old, lifecycle.SEEN_OPEN, now)
        else:
            record = lifecycle.without_state(record)
            record.update({"first_seen": now, "last_seen": now})
            lifecycle.transition(record, lifecycle.SEEN_OPEN, now)
            programme_rows[record["programme_id"]] = record
    successful_states = {"actionable", "non_actionable", "closed", "needs_confirmation"}
    for observation in observed:
        if observation.get("state") in successful_states:
            row = programme_rows.get(observation.get("programme_id"))
            if row is not None:
                _refresh_last_checked_at(row, observation.get("checked_at"))
                row["level_read"] = recheck.LEVEL_READER
                row.pop("read_blocked", None)
                if row.get("link_fail_count"):
                    row["link_fail_count"] = 0
        elif observation.get("state") == "failed" and observation.get("reason") in BLOCKED_READS:
            # Record that the last official read was refused (coverage reports it as "blocked").
            # Only a label: liveness is untouched (READ_FAILED is a no-op; lifecycle owns state).
            row = programme_rows.get(observation.get("programme_id"))
            if row is not None:
                row["read_blocked"] = observation["reason"]
        elif observation.get("state") == "dead" and observation.get("reason") in ("http_404", "dns"):
            # Definitive failure only (never 403/429/5xx/timeouts); linkcheck flags two in a row.
            row = programme_rows.get(observation.get("programme_id"))
            if row is not None:
                row["link_fail_count"] = int(row.get("link_fail_count") or 0) + 1
    successful_sources = {
        o["official_url"]
        for o in observed
        if o.get("result") == "non_actionable"
        and o.get("state", "non_actionable") in ("non_actionable", "closed")
    }
    current_ids = {r.get("programme_id") for r in records}
    # A listing URL hosts many schemes: its rows are owned by the listing (see
    # categories.official_listings), never withdrawn or closed by another row's read of that URL.
    successful_sources -= {o.get("official_url") for o in observed if o.get("listing_id")}
    for row in programme_rows.values():
        if row.get("listing_id"):
            continue
        if row.get("official_url") in successful_sources and row.get("programme_id") not in current_ids and lifecycle.is_live_state(row):
            lifecycle.transition(row, lifecycle.WITHDRAWN, now)
    closed_by_url = {o["official_url"]: o for o in observed if o.get("state") == "closed" and o.get("official_url")}
    for row in programme_rows.values():
        observation = closed_by_url.get(row.get("official_url"))
        if observation is None or row.get("programme_id") in current_ids or row.get("listing_id"):
            continue
        # The official page now says applications are closed: stop serving it.
        row["programme_status"] = "closed"
        lifecycle.transition(row, lifecycle.SEEN_CLOSED, now)
        quote = ((observation.get("official_evidence") or {}).get("deadline") or {}).get("quote")
        parsed = parse_dates(quote or "", None)
        if parsed and not row.get("deadline"):
            row["deadline"] = parsed[-1]["end"].isoformat()
    # A row kept from an earlier read takes its source's fact_policy too.
    policies = {r.get("programme_id"): r.get(strong_facts.FIELD) for r in records}
    merged = jobs + [strong_facts.apply(row, policy=policies.get(key)) for key, row in programme_rows.items()]
    _atomic_json(lake_path, merged)
    programme_reads.record(observations_path, observed)
    return merged


# Fetch-failure buckets that mean the site refused us (bot protection, rate limit, robots).
BLOCKED_READS = read_state.BLOCKED_REASONS  # one definition: core/read_state.py


def _fetch_failure_bucket(reason: str) -> str:
    """Reduce existing fetch/parse failure text to a stable log bucket."""
    lowered = str(reason or "").lower()
    if "request cap" in lowered or "request host cap" in lowered or "per-host cap" in lowered or "per host cap" in lowered:
        return "capped"
    if "robots_disallow" in lowered or "robots_block" in lowered:
        return "robots_blocked"
    if "invalid_seed_url" in lowered:
        return "invalid_seed"
    if bot_challenge.REASON in lowered:
        return bot_challenge.REASON
    status = re.search(r"\b(?:http[_ -]?)?(\d{3})\b", lowered)
    if status:
        code = int(status.group(1))
        if code == 404:
            return "http_404"
        if code == 403:
            return "http_403"
        if code == 429:
            return "http_429"
        if 300 <= code < 400:
            return "http_3xx"
        if 400 <= code < 500:
            return "http_4xx"
        if 500 <= code < 600:
            return "http_5xx"
    if any(token in lowered for token in ("timeout", "timed out")):
        return "timeout"
    if any(token in lowered for token in ("dns", "name or service", "no address associated", "nodename", "getaddrinfo")):
        return "dns"
    if any(token in lowered for token in ("tls", "ssl", "certificate")):
        return "tls"
    return "exception"


_COMMON_MULTI_PART_SUFFIXES = frozenset((
    "ac.uk", "co.in", "co.jp", "co.nz", "co.uk", "com.au", "com.br",
    "com.cn", "com.sg", "edu.au", "edu.cn", "edu.tw", "gov.au", "gov.in", "gov.uk",
    "net.au", "org.au", "org.cn", "org.in", "org.uk",
))


def _registrable_host(url: object) -> str:
    try:
        host = (urlparse(str(url)).hostname or "").casefold().rstrip(".")
    except (TypeError, ValueError):
        return ""
    labels = [label for label in host.split(".") if label]
    if len(labels) <= 2:
        return ".".join(labels)
    suffix = ".".join(labels[-2:])
    return ".".join(labels[-3:]) if suffix in _COMMON_MULTI_PART_SUFFIXES else suffix


def _normalised_programme_name(value: object) -> str:
    name = unicodedata.normalize("NFKC", str(value or "")).casefold()
    name = re.sub(r"^the\s+", "", name)
    name = re.sub(r"['’]s\b", "", name)
    name = re.sub(r"[^\w\s]", "", name, flags=re.UNICODE)
    return re.sub(r"\s+", " ", name).strip()


def _normalised_programme_tokens(value: object) -> set:
    name = unicodedata.normalize("NFKC", str(value or "")).casefold()
    name = re.sub(r"\b20\d{2}\b", " ", name)
    name = re.sub(r"['’]s\b", "", name)
    name = re.sub(r"\bprogram(?:me)?s?\b", " ", name)
    name = re.sub(r"[^\w\s]", " ", name, flags=re.UNICODE)
    return {token for token in re.split(r"\s+", name) if token and token != "the"}


def _programme_titles_match(left: Dict, right: Dict) -> bool:
    left_tokens = _normalised_programme_tokens(left.get("programme_name"))
    right_tokens = _normalised_programme_tokens(right.get("programme_name"))
    if not left_tokens or not right_tokens:
        return False
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens) >= 0.8


def _canonical_url_length(record: Dict) -> int:
    try:
        parsed = urlparse(str(record.get("official_url") or ""))
        canonical = parsed._replace(fragment="").geturl()
    except (TypeError, ValueError):
        canonical = str(record.get("official_url") or "")
    return len(canonical)


def _programme_information_score(record: Dict) -> Tuple[int, int, int, int]:
    status = str(record.get("programme_status") or "").casefold()
    actionable = status in {"open", "rolling", "opening_soon"}
    return (
        int(record.get("deadline") not in (None, "")),
        int(actionable),
        -_canonical_url_length(record),
        len(str(record.get("description") or "")),
    )


def _dedupe_programme_records(records: Iterable[Dict]) -> List[Dict]:
    winners: List[Dict] = []
    for record in records:
        if not isinstance(record, dict) or record.get("record_type") != "programme":
            continue
        domain = _registrable_host(record.get("official_url"))
        if not domain or not _normalised_programme_tokens(record.get("programme_name")):
            continue
        match_index = next(
            (index for index, previous in enumerate(winners)
             if _registrable_host(previous.get("official_url")) == domain
             and _programme_titles_match(previous, record)),
            None,
        )
        if match_index is None:
            winners.append(record)
            continue
        previous = winners[match_index]
        previous_has_information = bool(previous.get("deadline")) or str(previous.get("programme_status") or "").casefold() in {"open", "rolling", "opening_soon"}
        record_has_information = bool(record.get("deadline")) or str(record.get("programme_status") or "").casefold() in {"open", "rolling", "opening_soon"}
        if record_has_information and not previous_has_information:
            winners[match_index] = record
        elif record_has_information == previous_has_information and _programme_information_score(record) > _programme_information_score(previous):
            winners[match_index] = record
        elif not record_has_information and not previous_has_information and _canonical_url_length(record) < _canonical_url_length(previous):
            winners[match_index] = record
    return winners


def _http_404_retry_url(url: str) -> Optional[str]:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        path = parsed.path or "/"
        if parsed.scheme == "http":
            scheme = "https"
            path = path.rstrip("/") or "/"
        elif path.endswith("/") and path != "/":
            scheme = parsed.scheme
            path = path.rstrip("/")
        else:
            return None
        variant = parsed._replace(scheme=scheme, path=path, fragment="").geturl()
        variant_parts = urlparse(variant)
        return variant if variant_parts.hostname.casefold() == parsed.hostname.casefold() else None
    except (AttributeError, TypeError, ValueError):
        return None


def _fetch_with_404_retry(fetch: Callable[[str], str], url: str):
    try:
        return fetch(url)
    except Exception as first_error:
        if _fetch_failure_bucket(str(first_error)) != "http_404":
            raise
        retry_url = _http_404_retry_url(url)
        if not retry_url:
            raise
        return fetch(retry_url)


def _update_seed_health(config: ProgrammeConfig, observations: Iterable[Dict]) -> None:
    """Save this run's read facts about its hub seeds (consecutive 404/DNS strikes, last read that showed the
    programme) to ``seed_health/<stem>.json``, the file this category run owns. The hub seed file itself is
    only read here: hub-seeds is its one writer, and reads these facts back (``hub_seeds.merge_generated_seeds``)."""
    generated_dir = generated_seeds_dir()
    if not generated_dir:
        return
    stem = seed_health.stem_for_category(config.category)
    path = os.path.join(generated_dir, stem + ".json")
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as handle:
            entries = json.load(handle)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return
    if not isinstance(entries, list):
        return
    tracked = [entry for entry in heal_seed_urls([e for e in entries if isinstance(e, dict)])
               if _is_generated_seed(entry)]
    target = seed_health.health_path(generated_dir, stem)
    _atomic_json(target, seed_health.update(seed_health.load(target), tracked, observations))


def _log_fetch_outcome(seed: Dict, final_url: Optional[str], outcome: str, error: Optional[str] = None) -> None:
    line = "programme_fetch seed={} url={} outcome={}".format(
        seed["programme_name"], final_url or seed["official_url"], outcome,
    )
    if error:
        line += " err={}".format(error)
    print(line, flush=True)


def _is_generated_seed(seed: Dict) -> bool:
    """Generated hub overlays use the stable ``hub-`` source-id prefix."""
    return str(seed.get("source_id") or "").startswith("hub-")


def _due_seeds(config: ProgrammeConfig, lake_path: str, now: datetime) -> Tuple[List[Dict], Dict, Dict]:
    """(seeds worth fetching this run, audit reads, audit plan). Cadence: core.recheck. Served
    rows the deadline audit calls wrong are read first, ahead of cadence (pipeline.audit_reread;
    ``audit reads`` maps seed url -> (row key, class)). Skipped seeds stay in
    config.source_registry, so retire_orphans still sees them as current.

    A seed whose own scope the warehouse does not serve (``core.audience.served_scope``: one
    institution's current students; entrance awards are served and scheduled) is never
    scheduled: its rows are not served, so no read is spent on it. Skipped by rule, not failed:
    it stays in the registry like a cadence skip, so its lake row is kept as it is."""
    seeds = [seed for seed in config.source_registry if audience.served_scope(seed)]
    print("seeds {}: skipped_single_institution={}".format(
        config.category, len(config.source_registry) - len(seeds)), flush=True)
    no_plan = {"due": {}, "hand_verified": {}}
    if config.record_type != "programme" or os.environ.get("XLAKE_RECHECK_ALL", "").strip() == "1":
        return seeds, {}, no_plan
    rows = [r for r in shards.read_rows(lake_path) if isinstance(r, dict)
            and r.get("record_type") == "programme" and r.get("category") == config.category]
    by_id = {r.get("programme_id"): r for r in rows if r.get("programme_id")}
    by_url = {}
    for r in rows:
        key = _normalise_programme_url(r.get("official_url"))
        if key:
            by_url.setdefault(key, r)
    due, counts, rereads = [], Counter(), recheck.level_rereads(rows, now)
    for seed in seeds:
        row = by_id.get(seed.get("programme_id")) or by_url.get(_normalise_programme_url(seed.get("official_url")))
        is_due, reason = recheck.programme_due(row, now, rereads)
        if is_due:
            due.append(seed)
        counts[(reason, is_due)] += 1
    fetched = len(due)
    print("recheck {}: fetched={} skipped={} (open_near={} open_far={} upcoming={} closed={} new={} level_unproven={})".format(
        config.category, fetched, len(seeds) - fetched,
        counts[("open_near", False)] + counts[("open_near", True)],
        counts[("open_far", False)] + counts[("open_far", True)],
        counts[("upcoming", False)] + counts[("upcoming", True)],
        counts[("closed", False)] + counts[("closed", True)],
        counts[("new", True)], counts[(recheck.LEVEL_UNPROVEN, True)]), flush=True)
    from pipeline import audit_reread
    audit_plan = audit_reread.plan(rows, now.date())

    def row_key(seed):
        row = by_id.get(seed.get("programme_id")) or by_url.get(_normalise_programme_url(seed.get("official_url")))
        return (row or {}).get("programme_id") or (row or {}).get("official_url")

    due, reads, no_seed = audit_reread.queue(due, seeds, row_key, audit_plan, audit_reread.limit_from_env())
    audit_plan["no_seed"] = no_seed
    return due, reads, audit_plan


def collect(config: ProgrammeConfig, fetch: Callable[[str], str] = _default_fetch, checked_at: Optional[datetime] = None, lake_path: str = OPPORTUNITIES_PATH, observations_path: Optional[str] = None,
            recheck_fetch: Optional[Callable] = None, pdf_fetch: Optional[Callable] = None) -> Dict:
    """recheck_fetch is the status-aware fetch for re-checking hand-verified URLs (see
    recheck_official_urls); None uses the real one. Tests inject it to stay offline.
    pdf_fetch reads a linked official PDF as text for the deadline follow-up
    (``_default_pdf_fetch`` when None; it makes no request without ``pdftotext``).
    The result's "recheck" (a RecheckResult) lets category wrappers re-apply
    verifications with this run's flags and reconfirmations."""
    # One clock for the whole run: parsing, merge, retirement, verification expiry and dedupe.
    checked_at = checked_at or datetime.now(timezone.utc)
    records, observations = [], []
    routed_research = 0
    successes = 0
    failure_counts = Counter()
    exception_counts = Counter()
    stats = {
        "hand_seeds": sum(1 for seed in config.source_registry if not _is_generated_seed(seed)),
        "generated_seeds": sum(1 for seed in config.source_registry if _is_generated_seed(seed)),
        "title_rejected": Counter(),
        "page_noun_accepted": 0,
        "page_noun_dropped": 0,
        "fetched": 0,
        "fetch_errors": 0,
        "robots_blocked": 0,
        "cap_skips": 0,
    }
    hop_budget = [0]
    hop_cache: Dict = {}
    # The read result: a bot-challenge page is a refused read on every path that uses these
    # fetches (seed page, deadline follow-up, info hops, PDFs, listing pages), so it never
    # reaches a parse, a page_subject write, a close or a fact overwrite.
    fetch = bot_challenge.guard(fetch)
    pdf_fetch = bot_challenge.guard(pdf_fetch or _default_pdf_fetch)
    followups = DeadlineFollowups(followups_path(observations_path or config.observations_path))
    rejected_seed_urls = set()

    seed_seconds = _seed_seconds()
    seed_deadline = time.monotonic() + seed_seconds if seed_seconds > 0 else None

    def process(seed: Dict) -> Dict:
        """Fetch/parse one seed. Pure w.r.t. shared run state except hop budget/cache (locked)."""
        out = {"seed": seed, "record": None, "observation": None, "outcome": "exception",
               "final_url": None, "exception_detail": None, "fetch_succeeded": False,
               "delta": Counter(), "title_reason": None, "routed": False, "rejected": False,
               "exception_name": None}
        delta = out["delta"]
        if seed_deadline is not None and time.monotonic() >= seed_deadline:
            # Out of this run's read budget: not read at all (no observation, nothing closed or
            # retired; the seed stays current and is due again next run).
            out["outcome"] = DEFERRED
            return out
        final_url = None
        if _is_generated_seed(seed):
            title_ok, title_reason = programme_title_ok(
                seed.get("programme_name", ""), seed.get("official_url", ""), config.category,
            )
            if not title_ok:
                if (title_reason == "missing_programme_noun"
                        and config.category.casefold() in {"fellowship", "fellowships", "research"}
                        and not should_route_research_seed(seed, config.category, title_reason)):
                    seed = dict(seed)
                    seed["needs_page_noun"] = True
                    out["seed"] = seed
                else:
                    out["title_reason"] = title_reason
                    checked = checked_at.isoformat(timespec="seconds")
                    out["observation"] = _observation(
                        seed, checked, "failed", "generated seed rejected: {}".format(title_reason),
                    )
                    out["rejected"] = True
                    if should_route_research_seed(seed, config.category, title_reason):
                        # A research page: hub-seeds routes it to research.json itself (one writer per
                        # seed file); this run only counts it.
                        out["routed"] = True
                        out["outcome"] = "routed_research"
                    else:
                        out["outcome"] = "rejected_{}".format(title_reason)
                    out["final_url"] = seed.get("official_url")
                    return out
        record = None
        try:
            fetched = _fetch_with_404_retry(fetch, seed["official_url"])
            delta["fetched"] += 1
            html, final_url = fetched if isinstance(fetched, tuple) else (fetched, None)
            out["fetch_succeeded"] = bool(html)
            if seed.get("needs_page_noun") and not _page_has_programme_noun(html or ""):
                checked = checked_at.isoformat(timespec="seconds")
                observation = _observation(
                    seed, checked, "failed", "missing_programme_noun_page",
                )
                record = None
                outcome = "rejected_missing_programme_noun_page"
                delta["page_noun_dropped"] += 1
                # This read is not a programme page (it may be a consent, error or partial
                # page): no record from it, but the seed stays current, so an existing row
                # is never retired by one such read (a failed read never retires anything).
            else:
                if seed.get("needs_page_noun"):
                    delta["page_noun_accepted"] += 1
                if html:
                    # A generic link-text name ("Apply / details") or a bare organisation name ("Cornell")
                    # is replaced by the page's own programme name.
                    named = page_subject.name_for_generic_seed(seed.get("programme_name"), html,
                                                               seed.get("organizer"), seed.get("official_url"))
                    if named != seed.get("programme_name"):
                        seed = dict(seed, programme_name=named)
                record, observation = parse_programme(seed, html, checked_at, final_url, config=config)
                if out["fetch_succeeded"]:
                    first_record = record
                    record, observation = _follow_hops(
                        seed, html, final_url, record, observation, fetch, checked_at, config, hop_budget, hop_cache,
                        followups, pdf_fetch,
                    )
                    if record is not None and first_record is not None and record is not first_record:
                        _take_level(record, first_record)
                        for key in enrich.ENRICH_KEYS:
                            if key != "levels" and first_record.get(key) not in (None, "", []) and record.get(key) in (None, "", [], "not_stated", "needs_confirmation"):
                                record[key] = first_record[key]
                    if record is not None:
                        # What the official page itself is about (core.page_subject): only a good
                        # read of the seed page writes it; the serving gate compares it to the name.
                        # None (no title or h1) replaces an older record on merge.
                        record[page_subject.FIELD] = page_subject.capture(html, final_url, seed.get("official_url"))
                        # Again after the sub-pages' facts: a strong-policy row takes only strongly stated ones.
                        record = strong_facts.apply(record, policy=seed.get(strong_facts.FIELD))
                    if record is None and observation.get("state") == "non_actionable" \
                            and listed_page.thin_page(_text(html or "")[0]):
                        # Too little text to judge, even after its links (a page that loads by
                        # script): a failed read, never a successful one that withdraws a live row.
                        observation = _observation(seed, observation.get("checked_at") or checked_at.isoformat(timespec="seconds"),
                                                   "failed", "empty or unparsable official response: too little page text")
                if observation.get("state") == "failed":
                    outcome = "empty"
                else:
                    outcome = "ok state={}".format(observation.get("state", "unknown"))
        except Exception as exc:
            checked = checked_at.isoformat(timespec="seconds")
            exception_name = type(exc).__name__
            exception_message = str(exc)[:200].replace("\\r", " ").replace("\\n", " ")
            out["exception_detail"] = "{}: {}".format(exception_name, exception_message)
            bucket = _fetch_failure_bucket("{}: {}".format(exception_name, str(exc)))
            dead_link = bucket in {"http_404", "dns"}
            observation = _observation(
                seed, checked, "dead" if dead_link else "failed",
                bucket if bucket != "exception" else "{}: {}".format(exception_name, str(exc)[:160]),
            )
            record = None
            if bucket == "capped":
                outcome = "capped"
                delta["cap_skips"] += 1
            elif bucket == "robots_blocked":
                outcome = bucket
                delta["robots_blocked"] += 1
            else:
                outcome = bucket
                delta["fetch_errors"] += 1
                if bucket == "exception":
                    out["exception_name"] = exception_name
        out.update(record=record, observation=observation, outcome=outcome, final_url=final_url)
        return out

    workers = _programme_workers()
    seeds, audit_reads, audit_plan = _due_seeds(config, lake_path, checked_at)
    order = host_interleaved(seeds)
    if workers > 1 and len(seeds) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            read = list(pool.map(process, [seeds[index] for index in order]))
    else:
        read = [process(seeds[index]) for index in order]
    results = [None] * len(seeds)
    for index, out in zip(order, read):
        results[index] = out  # back in seed order: output stays deterministic
    deferred = sum(1 for out in results if out["outcome"] == DEFERRED)
    print("programme_read {}: due={} read={} deferred={} hosts={} workers={} budget_s={} hops={}/{}".format(
        config.category, len(seeds), len(seeds) - deferred, deferred, len({_seed_host(s) for s in seeds}),
        workers, int(seed_seconds), hop_budget[0], _hop_fetch_limit()), flush=True)
    for out in results:
        if out["outcome"] == DEFERRED:
            continue
        seed, outcome, record, observation = out["seed"], out["outcome"], out["record"], out["observation"]
        for key, value in out["delta"].items():
            stats[key] += value
        if out["title_reason"]:
            stats["title_rejected"][out["title_reason"]] += 1
        if out["rejected"]:
            rejected_seed_urls.add(seed.get("official_url"))
        if out["routed"]:
            routed_research += 1
        if out["exception_name"]:
            exception_counts[out["exception_name"]] += 1
        if record:
            records.append(record)
        if observation is not None:
            observations.append(observation)
        if out["fetch_succeeded"] and outcome.startswith("ok"):
            successes += 1
        if not outcome.startswith("ok"):
            failure_counts[outcome.split()[0]] += 1
        _log_fetch_outcome(seed, out["final_url"], outcome, out["exception_detail"])
    records = _dedupe_programme_records(records)
    listing_run = None
    if config.listings:
        # Official listing pages (one page, many schemes): same fetch, same merge path.
        from categories import official_listings
        listing_run = official_listings.read_listings(
            config.listings, config, fetch, checked_at, shards.read_rows(lake_path))
        for read in listing_run.reads:
            print(official_listings.log_line(config.category, read), flush=True)
        records.extend(listing_run.records)
        observations.extend(listing_run.observations)
    followups.save()
    _update_seed_health(config, observations)
    status_counts = Counter()
    for record in records:
        if uncertain_record(record) or record.get("programme_status") in (None, ""):
            status_counts["needs_confirmation"] += 1
        else:
            status_counts[record.get("programme_status", "needs_confirmation")] += 1
    stats["records_by_status"] = {
        status: status_counts.get(status, 0)
        for status in ("open", "rolling", "opening_soon", "upcoming", "closed", "needs_confirmation")
    }
    stats["records_with_deadline"] = sum(1 for record in records if record.get("deadline"))
    print("hub_seeds {}: routed_research={}".format(config.category, routed_research), flush=True)
    failure_items = ["{}={}".format(kind, failure_counts[kind]) for kind in sorted(failure_counts)]
    failure_items.extend("exception[{}]={}".format(kind, exception_counts[kind]) for kind in sorted(exception_counts))
    failure_summary = ",".join(failure_items) or "none"
    print(
        "programme_fetch_summary total={} successes={} failures={}".format(
            len(config.source_registry), successes, failure_summary,
        ),
        flush=True,
    )
    now = checked_at.isoformat(timespec="seconds")
    merged = merge_programmes(records, observations, lake_path, observations_path or config.observations_path, now)
    print("seed_regions {}: changed={}".format(config.category, settle_seed_regions(merged, config.source_registry)), flush=True)
    if audit_reads or audit_plan["hand_verified"] or audit_plan.get("no_seed"):
        from pipeline import audit_reread
        read_ok = {out["seed"].get("official_url") for out in results
                   if out["fetch_succeeded"] and out["outcome"].startswith("ok")}
        print(audit_reread.log_line(config.category, audit_reread.settle(
            audit_plan, audit_reads, read_ok, merged, checked_at.date()), audit_plan.get("no_seed", 0)), flush=True)
    if listing_run is not None:
        from categories import official_listings
        print("official_listing settle category={} {}".format(config.category, " ".join(
            "{}={}".format(k, v) for k, v in sorted(official_listings.settle(merged, listing_run, now).items()))), flush=True)
    # Seeds that failed the title gate are not current: their rows must retire.
    current_seed_urls = [
        seed.get("official_url") for seed in config.source_registry
        if seed.get("official_url") not in rejected_seed_urls
    ]
    read_urls = [url for item in records + observations if item.get("official_url") not in rejected_seed_urls
                 for url in _programme_row_urls(item)]
    verifications = load_verifications(config.verifications_path)
    if any(current_seed_urls):
        # A hand-verified record is its own source: its row is never an orphan, whatever its
        # state (e.g. a predicted next cycle of a record that has no seed). Only alongside
        # seeds: with no current seed at all retire_orphans keeps its skip guard.
        current_seed_urls.extend(verification_source_urls(verifications))
    current_seed_ids = [
        seed.get("programme_id") for seed in config.source_registry
        if seed.get("official_url") not in rejected_seed_urls
    ] + verification_ids(verifications)
    generated_dir = generated_seeds_dir()
    merged = retire_orphans(config.category, current_seed_urls, merged, now, current_seed_ids, read_urls,
                            review_rejected_urls(generated_dir) if generated_dir else ())
    retire_closed(config.category, merged, checked_at.date(), now)
    _atomic_json(lake_path, merged)
    rechecked, stats["verifications"] = recheck_and_report(verifications, config.category, now, recheck_fetch)
    merged = apply_verifications(merged, verifications, now, config=config, recheck=rechecked)
    retire_stale_needs_confirmation(config.category, merged, checked_at.date(), now)
    dedupe_across_categories(merged, now)
    dedupe_within_category(merged, now)
    hide_hub_duplicates(merged, now)
    hide_non_owned(merged, config.category, load_owners(), now)
    _atomic_json(lake_path, merged)
    return {"records": records, "observations": observations, "merged_count": len(merged),
            "routed_research": routed_research, "stats": stats, "recheck": rechecked}


def _apply_verifications_cli(config: ProgrammeConfig) -> None:
    rows = shards.read_rows(OPPORTUNITIES_PATH)
    verifications = load_verifications(config.verifications_path)
    valid_count = sum(1 for verification in verifications if validate_verification(verification)[0])
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rechecked, _counts = recheck_and_report(verifications, config.category, now)
    updated = apply_verifications(rows, verifications, now, config=config, recheck=rechecked)
    _atomic_json(OPPORTUNITIES_PATH, updated)
    print(json.dumps({"verification_records": len(verifications), "valid_records": valid_count, "programme_rows": sum(1 for row in updated if row.get("record_type") == "programme")}, indent=2))


def run_module_cli(config: ProgrammeConfig, argv=None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if "--apply-verifications" in args:
        _apply_verifications_cli(config)
    else:
        result = collect(config)
        print(json.dumps({"records": len(result["records"]), "observations": len(result["observations"])}, indent=2))


def _rewrite_hop_evidence(evidence: Dict, hop_url: str) -> Dict:
    rewritten = {}
    for key, value in (evidence or {}).items():
        if isinstance(value, dict):
            item = dict(value)
            if item.get("quote"):
                item["url"] = hop_url
            rewritten[key] = item
        else:
            rewritten[key] = value
    return rewritten


def _has_dated_evidence(record: Optional[Dict], observation: Dict) -> bool:
    if record and (record.get("opening_date") or record.get("deadline")):
        return True
    evidence = observation.get("official_evidence") or {}
    for key in ("opening_date", "deadline", "application_window", "programme_status"):
        quote = (evidence.get(key) or {}).get("quote")
        if quote and parse_dates(quote):
            return True
    return False


def _closed_hop_record(seed: Dict, observation: Dict, checked_at: datetime, hop_url: str, config: ProgrammeConfig) -> Optional[Dict]:
    """The followed page says it is closed: a date it states without a year is the last one that passed."""
    today = checked_at.date()
    evidence = observation.get("official_evidence") or {}
    deadline_evidence = evidence.get("deadline") or {}
    deadline_quote = deadline_evidence.get("quote")
    order = numeric_date_order(hop_url, " ".join(str((evidence.get(k) or {}).get("quote") or "")
                                                 for k in ("deadline", "application_window")))
    parsed_deadline = parse_dates(deadline_quote or "", None, today, past_hint=True, order=order)
    if not parsed_deadline:
        return None
    record = _base(seed, checked_at.isoformat(timespec="seconds"), _rewrite_hop_evidence(evidence, hop_url), config)
    record["programme_status"] = "closed"
    record["deadline"] = parsed_deadline[-1]["end"].isoformat()
    window_evidence = evidence.get("application_window") or {}
    parsed_window = parse_dates(window_evidence.get("quote", ""), None, today, past_hint=True, order=order)
    if parsed_window:
        record["opening_date"] = parsed_window[0]["start"].isoformat()
    lifecycle.initial(record, lifecycle.CLOSED)
    return record


_MISSING_FACT = (None, "", [], "not_stated", "needs_confirmation")


def _record_needs_facts(record: Optional[Dict]) -> bool:
    if record is None:
        return False
    return bool(
        record.get("deadline") is None
        or record.get("eligibility") in _MISSING_FACT
        or record.get("funding") in _MISSING_FACT
        or not record.get("application_url")
    )


def _take_level(row: Dict, read: Dict) -> None:
    """A level ``read`` states, with the sentence that states it, onto a ``row`` that keeps no such sentence."""
    quoted = (read.get("official_evidence") or {}).get("level")
    if quoted and read.get("levels") and not (row.get("official_evidence") or {}).get("level"):
        row["levels"] = read["levels"]
        row["official_evidence"] = dict(row.get("official_evidence") or {}, level=quoted)


def _merge_hop_facts(record: Dict, facts: Dict, hop_url: str) -> Dict:
    """Fill still-missing eligibility/funding/experienced-only quote/levels/application_url from a sub-page."""
    evidence = record.setdefault("official_evidence", {})
    if record.get("eligibility") in _MISSING_FACT and facts.get("eligibility"):
        record["eligibility"] = facts["eligibility"]
        quote = _eligibility_evidence(facts, facts.get("_eligibility_quote") or facts["eligibility"], hop_url)
        if quote:
            evidence["eligibility"] = quote
    if record.get("funding") in _MISSING_FACT and facts.get("funding"):
        record["funding"] = facts["funding"]
        if facts.get("funding_amount_usd") and not record.get("funding_amount_usd"):
            record["funding_amount_usd"] = facts["funding_amount_usd"]
        quote = _evidence(facts.get("_funding_quote"), hop_url) if facts.get("_funding_quote") else {}
        if quote:
            evidence["funding"] = quote
    if not evidence.get("experience") and facts.get("_experience_quote"):
        evidence["experience"] = {"quote": facts["_experience_quote"], "url": hop_url}
    if not record.get("levels") and facts.get("levels") and facts.get("_level_quote"):
        record["levels"] = facts["levels"]  # the sentence as the page writes it: a short list item is still the rule
        evidence["level"] = {"quote": facts["_level_quote"], "url": hop_url}
    if not record.get("application_url") and facts.get("application_url"):
        record["application_url"] = facts["application_url"]
        label = _evidence(facts.get("_application_label"), facts["application_url"]) if facts.get("_application_label") else {}
        if label:
            evidence["application_url"] = label
    return record


class DeadlineFollowups:
    """Per-row retry state of the deadline follow-up (``core.deadline_followup``), keyed by
    programme_id and stored next to the category's observations file
    (``<stem>_deadline_followups.json``). Thread-safe; ``save`` writes it atomically."""

    def __init__(self, path: Optional[str] = None):
        self.path = path
        self._lock = threading.Lock()
        loaded = _load_json(path, {}) if path else {}
        self.records: Dict[str, Dict] = loaded if isinstance(loaded, dict) else {}

    def due(self, key: str, today: date) -> bool:
        with self._lock:
            return followup.due(self.records.get(key), today)

    def record(self, key: str, outcome: str, today: date, url: Optional[str] = None) -> None:
        with self._lock:
            self.records[key] = followup.next_record(outcome, today, self.records.get(key), url)

    def save(self) -> None:
        if self.path:
            _atomic_json(self.path, dict(sorted(self.records.items())))


def followups_path(observations_path: Optional[str]) -> Optional[str]:
    """``x_observations.json`` -> ``x_deadline_followups.json`` in the same folder."""
    if not observations_path:
        return None
    folder, name = os.path.split(observations_path)
    stem = name[:-len("_observations.json")] if name.endswith("_observations.json") else os.path.splitext(name)[0]
    return os.path.join(folder, stem + "_deadline_followups.json")


_HOP_CAPPED = object()


def _hop_fetch(hop_url: str, fetch: Callable[[str], str], hop_budget: List[int], cache: Dict,
               key: Optional[str] = None):
    """(html, final_url) of a sub-page through the run's cache (under ``key``, default the
    url) and request cap; ``_HOP_CAPPED`` when the cap is spent. Fetch errors propagate."""
    key = key or hop_url
    if key in cache:
        fetched = cache[key]
    else:
        with _HOP_LOCK:
            over_budget = hop_budget[0] >= _hop_fetch_limit()
            if not over_budget:
                hop_budget[0] += 1
        if over_budget:
            return _HOP_CAPPED
        fetched = fetch(hop_url)
        cache[key] = fetched
    return fetched if isinstance(fetched, tuple) else (fetched, None)


def _promote_hop(seed: Dict, hop_record: Optional[Dict], hop_observation: Dict, hop_url: str,
                 checked_value: datetime, config: ProgrammeConfig) -> Optional[Tuple[Dict, Dict, bool]]:
    """(record, observation, dated) built from a date page's parse, kept on the seed's
    official_url with the page's quotes as evidence; None when the page states nothing
    usable. Open / rolling / opening-soon pages promote (``dated`` when a date backs them);
    a passed applicant deadline promotes a closed record, or the next cycle (upcoming with
    ``last_deadline``) when the category tracks recurring programmes; so does a page that
    states this programme's next opening month and year (``stated_next_opening``), dated or
    not: upcoming, never open."""
    status = hop_record.get("programme_status") if hop_record else None
    dated = _has_dated_evidence(hop_record, hop_observation)
    stated_upcoming = (status == "upcoming" and hop_record.get("deadline_basis") == "next_cycle"
                       and lifecycle.stated_opening(hop_record.get("opens_pattern")) is not None
                       and "next_opening" in (hop_record.get("official_evidence") or {}))
    if status in ("open", "rolling", "opening_soon") or (status == "upcoming" and hop_record.get("last_deadline")) \
            or stated_upcoming:
        promoted = deepcopy(hop_record)
        promoted.update({
            "programme_id": seed["programme_id"],
            "programme_name": seed["programme_name"],
            "organizer": seed["organizer"],
            "official_url": seed["official_url"],
            "official_evidence": _rewrite_hop_evidence(promoted.get("official_evidence", {}), hop_url),
        })
        if status != "upcoming":
            promoted["status_dated"] = dated
        reason = "{}; second-hop evidence from {}".format(hop_observation.get("reason", "actionable"), hop_url)
        observation = _observation(seed, hop_observation["checked_at"], hop_observation["state"], reason, promoted["official_evidence"])
        return promoted, observation, dated or status == "upcoming"
    if hop_observation.get("state") == "closed" and dated:
        promoted = _closed_hop_record(seed, hop_observation, checked_value, hop_url, config)
        if promoted:
            reason = "{}; second-hop evidence from {}".format(hop_observation.get("reason", "closed"), hop_url)
            return promoted, _observation(seed, hop_observation["checked_at"], "closed", reason, promoted["official_evidence"]), True
    return None


def _page_dates(seed: Dict, hop_url: str, hop_html: str, hop_final_url: Optional[str],
                checked_value: datetime, config: ProgrammeConfig) -> Optional[Tuple[Dict, Dict, bool]]:
    """``_promote_hop`` of one fetched sub-page's own parse; None when it states nothing usable."""
    hop_seed = dict(seed, official_url=hop_url)
    try:
        hop_record, hop_observation = parse_programme(hop_seed, hop_html, checked_value, hop_final_url, config=config)
    except Exception:
        return None
    return _promote_hop(seed, hop_record, hop_observation, hop_url, checked_value, config)


# A dated call older than this (its latest stated date) describes an old cycle, not the current one.
PDF_MAX_AGE_DAYS = 400


def _old_cycle(record: Optional[Dict], today: date) -> bool:
    """True when every date a follow-up record states (deadline, last_deadline, opening_date)
    is more than ``PDF_MAX_AGE_DAYS`` before ``today``."""
    dates = []
    for key in ("deadline", "last_deadline", "opening_date"):
        try:
            dates.append(date.fromisoformat(str((record or {}).get(key) or "")[:10]))
        except ValueError:
            continue
    return bool(dates) and (today - max(dates)).days > PDF_MAX_AGE_DAYS


def _date_followup(seed: Dict, html: str, base_url: str, record: Optional[Dict], observation: Dict,
                   fetch: Callable[[str], str], checked_value: datetime, config: ProgrammeConfig,
                   hop_budget: List[int], cache: Dict, followups: Optional[DeadlineFollowups],
                   pdf_fetch: Optional[Callable[[str], Tuple[str, str]]] = None
                   ) -> Tuple[Optional[Dict], Dict, bool]:
    """Deadline follow-up for a page that states no dated status: read at most
    ``followup.DATE_PAGES`` same-site pages linked as dates / deadlines / timeline / how to
    apply / FAQ, then (with ``pdf_fetch``) same-site PDFs linked as a call, notification,
    dates or guidelines (``followup.followup_links``; robots respected, the run's request cap
    and polite fetch), and take the first one about this programme whose own parse states a
    dated status. The parse applies the usual date roles: an opening or event date is never a
    deadline. A PDF counts only when it was read as PDF text, its first pages name the
    programme (``followup.pdf_names_programme``) and its dates give a dated status; a PDF that
    is too large or has no text is skipped. A failed, refused or capped read changes nothing;
    the outcome only sets when the row is due again. Returns (record, observation, dated)."""
    today = checked_value.date()
    key = str(seed.get("programme_id") or seed.get("official_url"))
    if followups is not None and not followups.due(key, today):
        return record, observation, False
    _text_unused, page_links = _text(html)
    result_record, result_observation = record, observation
    outcome, found_url, capped = "not_found", None, False
    if pdf_fetch is None:
        targets = [(url, "page") for url in followup.date_links(page_links, base_url, followup.DATE_PAGES)]
    else:
        targets = followup.followup_links(page_links, base_url, followup.DATE_PAGES)
    for hop_url, kind in targets:
        is_pdf = kind == "pdf"
        try:
            allowed, _why = robots.allowed(hop_url)
        except Exception:
            allowed = False
        if not allowed:
            outcome = "blocked" if outcome == "not_found" else outcome
            continue
        try:
            if is_pdf:
                fetched = _hop_fetch(hop_url, pdf_fetch, hop_budget, cache, key="pdf " + hop_url)
            else:
                fetched = _hop_fetch(hop_url, fetch, hop_budget, cache)
        except Exception as exc:
            if is_pdf and str(exc).startswith(pdftext.SKIP_PREFIX):
                continue  # too large, a scan or no pdftotext: skipped, never a failed read
            bucket = _fetch_failure_bucket("{}: {}".format(type(exc).__name__, exc))
            outcome = "blocked" if bucket in BLOCKED_READS else "fetch_failed"
            continue
        if fetched is _HOP_CAPPED:
            capped = True
            break
        hop_html, hop_final_url = fetched
        if not hop_html:
            outcome = "fetch_failed"
            continue
        if is_pdf:
            if not (pdftext.is_pdf_page(hop_html)
                    and followup.pdf_names_programme(pdftext.page_head(hop_html), seed.get("programme_name", ""),
                                                     seed.get("organizer", ""))):
                continue
        elif not (followup.names_programme(hop_html, hop_url, seed.get("programme_name", ""), seed.get("organizer", ""),
                                           seed.get("official_url", ""), config.category)
                  and _hop_page_matches_seed(seed, hop_url, hop_html, config.category)):
            continue
        promoted = _page_dates(seed, hop_url, hop_html, hop_final_url, checked_value, config)
        if not promoted or (is_pdf and not promoted[2]):
            continue  # an undated PDF (e.g. last year's "applications are invited") never sets a status
        if is_pdf and _old_cycle(promoted[0], today):
            continue  # an old call PDF still linked from the page is not this cycle's evidence
        result_record, result_observation, dated = promoted
        if dated:
            outcome, found_url = "found", hop_url
            break
    if followups is not None and not (capped and outcome == "not_found"):
        followups.record(key, outcome, today, found_url)
    return result_record, result_observation, outcome == "found"


def _follow_hops(seed: Dict, html: str, final_url: Optional[str], record: Optional[Dict], observation: Dict,
                 fetch: Callable[[str], str], checked_at: Optional[datetime], config: ProgrammeConfig,
                 hop_budget: List[int], hop_cache: Optional[Dict] = None,
                 followups: Optional[DeadlineFollowups] = None,
                 pdf_fetch: Optional[Callable[[str], Tuple[str, str]]] = None) -> Tuple[Optional[Dict], Dict]:
    """Same-site sub-pages of an official page, in two steps that share one cache and the
    run's request cap (``XLAKE_PROGRAMME_HOP_LIMIT``):

    1. Dates (``_date_followup``): when the page states no dated status, the deadline
       follow-up reads its date pages, then its call / notification PDFs (``pdf_fetch``);
       due per row (``DeadlineFollowups``).
    2. Facts: up to HOP_LINK_LIMIT same-origin info pages fill still-missing
       eligibility / funding / application_url. While dates are still unresolved, each info
       page's own dates are promoted the same way (first dated page wins).
    official_url always stays the seed page.
    """
    first_page_needs_hop = (
        observation.get("state") == "non_actionable"
        or (
            record is not None
            and uncertain_record(record)
            and record.get("deadline") is None
            and record.get("programme_status") in (None, "open")
        )
    )
    facts_wanted = _record_needs_facts(record)
    if not html or observation.get("state") == "failed" or not (first_page_needs_hop or facts_wanted):
        return record, observation
    base_url = final_url or seed["official_url"]
    checked_value = checked_at or datetime.now(timezone.utc)
    cache = hop_cache if hop_cache is not None else {}
    result_record, result_observation = record, observation
    dated = not first_page_needs_hop
    if first_page_needs_hop:
        result_record, result_observation, dated = _date_followup(
            seed, html, base_url, record, observation, fetch, checked_value, config, hop_budget, cache, followups,
            pdf_fetch)
    pending_facts: List[Tuple[str, Dict]] = []
    for hop_url in _hop_links(html, base_url, HOP_LINK_LIMIT):
        try:
            allowed, _why = robots.allowed(hop_url)
        except Exception:
            continue
        if not allowed:
            continue
        try:
            fetched = _hop_fetch(hop_url, fetch, hop_budget, cache)
            if fetched is _HOP_CAPPED:
                break
            hop_html, hop_final_url = fetched
            if not hop_html or not _hop_page_matches_seed(seed, hop_url, hop_html, config.category):
                continue
            hop_html = main_content.of(hop_html)
            hop_text, hop_links = _text(hop_html)
            pending_facts.append((hop_url, enrich.enrich_fields(hop_html, hop_text, hop_url, hop_final_url, hop_links,
                                                                       name=seed.get("programme_name"),
                                                                       org=seed.get("organizer"))))
        except Exception:
            continue
        if not dated and followup.names_programme(hop_html, hop_url, seed.get("programme_name", ""),
                                                  seed.get("organizer", ""), seed.get("official_url", ""),
                                                  config.category):
            # An info page about this programme read for facts may state the dates too (e.g.
            # an "Application information" page): no extra request, same promotion rules.
            promoted = _page_dates(seed, hop_url, hop_html, hop_final_url, checked_value, config)
            if promoted:
                result_record, result_observation, dated = promoted
    if result_record is not None:
        for hop_url, facts in pending_facts:
            _merge_hop_facts(result_record, facts, hop_url)
    return result_record, result_observation
