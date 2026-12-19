"""Turn category hub discoveries into deterministic programme seed records."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib import parse as urlparse

# Existing category modules use ``categories``/``core`` as top-level imports.
# Make that package layout available both from the repository root and from
# the engine directory, without changing those established modules.
ENGINE_ROOT = Path(__file__).resolve().parents[1]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))
from categories.research import harvest as research_harvest
from categories.open_source import harvest as open_source_harvest
from categories.startup_founder import harvest as startup_harvest
from core import audience, org_names, seed_health
from core import university_programmes as university
from core import cc_discovery as programme_words
from core import list_leads as list_leads_core

try:
    from categories.fellowships import fellowships as fellowships_category
    from categories.scholarships import scholarships as scholarships_category
    from categories.grants import grants as grants_category
    from categories.research import research as research_category
    from categories.open_source import programmes as open_source_category
    from categories.community import programmes as community_category
    from categories.startup_founder import programmes as startup_founder_category
except ImportError:  # pragma: no cover - supports package-root imports
    from engine.categories.fellowships import fellowships as fellowships_category
    from engine.categories.scholarships import scholarships as scholarships_category
    from engine.categories.grants import grants as grants_category
    from engine.categories.research import research as research_category
    from engine.categories.open_source import programmes as open_source_category
    from engine.categories.community import programmes as community_category
    from engine.categories.startup_founder import programmes as startup_founder_category

DIRECTORY_CATEGORIES = frozenset(("fellowships", "scholarships", "grants"))
# Categories fed by official multi-programme list pages: a university fellowship office's list of external awards,
# a graduate school's fellowship database, an undergraduate research office's list of summer programmes. Such a page
# names hundreds of programmes, each linked to its funder's own page, so these categories read every link of a hub
# and keep every seed of a run (2026-12-19; before, 25 links per hub and 300 seeds per run made the first 25 links
# of each list, the same every day, the whole yield). Each seed's own page still decides at read time.
WIDE_LIST_CATEGORIES = frozenset(("fellowships", "scholarships", "grants", "research"))
WIDE_LIST_LINKS_PER_HUB = 400
WIDE_LIST_SEEDS_PER_RUN = 1500


def run_limits(category: str, per_hub_cap: int = 25) -> Tuple[int, int]:
    """(links read per hub, seeds kept per run) of one category's hub run."""
    if category in WIDE_LIST_CATEGORIES:
        return WIDE_LIST_LINKS_PER_HUB, WIDE_LIST_SEEDS_PER_RUN
    return per_hub_cap, 200


# A fellowship office's list names scholarships and summer research programmes too, and a scholarship list names
# fellowships: a seed of these lists takes the kind its own name names (``core.cc_discovery.route_words``, the one
# programme-word rule the programme hubs use), else the list's category. Research lists keep their seeds ("Summer
# Research Fellowship" is a research programme). An internship programme ("Summer Internship Program") goes to
# ``internship_programmes.json`` only when its name names no other programme kind ("Scholarship for study or
# internship abroad" stays a scholarship).
ROUTED_FROM = frozenset(("fellowships", "scholarships", "grants"))
ROUTE_TARGETS = frozenset(("research", "fellowships", "scholarships", "internship_programmes"))
SOLE_KIND_TARGETS = frozenset(("internship_programmes",))


def kind_of(category: str, name: str) -> str:
    """The category a directory seed named ``name`` belongs to when found on a ``category`` list."""
    if category not in ROUTED_FROM:
        return category
    slug = list_leads_core.slug(name or "", 400)
    named = programme_words.route_words(slug)
    if named not in ROUTE_TARGETS:
        return category
    if named in SOLE_KIND_TARGETS and len(programme_words.named_routes(slug)) != 1:
        return category
    return named


def recategorised(seed: Dict, source: str, target: str) -> Dict:
    """The seed with ids of ``target`` (``hub-<category>-...`` / ``<category>-hub-...``)."""
    moved = dict(seed)
    for field, old, new in (("source_id", "hub-{}-".format(source), "hub-{}-".format(target)),
                            ("programme_id", "{}-hub-".format(source), "{}-hub-".format(target))):
        value = str(moved.get(field) or "")
        if value.startswith(old):
            moved[field] = new + value[len(old):]
    return moved


def split_by_kind(category: str, seeds: Iterable[Dict]) -> Dict[str, List[Dict]]:
    """A run's seeds per category (``kind_of``), the run's own category first."""
    out: Dict[str, List[Dict]] = {category: []}
    for seed in seeds:
        target = kind_of(category, str(seed.get("programme_name") or ""))
        out.setdefault(target, []).append(seed if target == category else recategorised(seed, category, target))
    return out


def carried_kind_of(category: str, name: str) -> str:
    """``kind_of`` for a seed carried over in the category's file from an earlier run (one this run may not have
    found again): it moves only when its own name names exactly one programme kind (``cc_discovery.named_routes``),
    so "Presidential Scholarship" on a fellowship list moves to scholarships while "Summer Research Fellowship" or
    "Fellowship and Scholarship Program" stays where it was found."""
    target = kind_of(category, name)
    if target == category or len(programme_words.named_routes(list_leads_core.slug(name or "", 400))) != 1:
        return category
    return target


def carried_moves(category: str, carried: Iterable[Dict], keep_keys: Iterable[Optional[str]] = (),
                  health: Optional[Dict[str, Dict]] = None) -> Dict[str, List[Dict]]:
    """Seeds of the category's own file (earlier runs) that belong to another category (``carried_kind_of``),
    recategorised, per target category. Skipped: seeds whose page is in ``keep_keys`` (this run's own seeds, which
    ``split_by_kind`` already placed) and seeds the category's seed health suppresses (a dead page is dropped
    where it is, never revived elsewhere)."""
    keep = {key for key in keep_keys if key}
    out: Dict[str, List[Dict]] = {}
    for seed in carried:
        if not isinstance(seed, dict) or _seed_key(seed) in keep:
            continue
        if health is not None and seed_health.facts(seed, health)[0] >= seed_health.SUPPRESS_AT:
            continue
        target = carried_kind_of(category, str(seed.get("programme_name") or ""))
        if target != category:
            out.setdefault(target, []).append(recategorised(seed, category, target))
    return out


def _read_seed_file(path: Path) -> List[Dict]:
    """A generated seed file's entries (URLs healed as ``merge_generated_seeds`` heals them, so their keys match),
    or [] when it is missing or unreadable (``merge_generated_seeds`` keeps the backup of a broken file)."""
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError, TypeError):
        return []
    return heal_seed_urls([item for item in loaded if isinstance(item, dict)]) if isinstance(loaded, list) else []
DIRECTORY_TERMS = re.compile(
    r"(?:research|reu|fellowship|internship|undergraduate[\\s_-]*research|"
    r"scholarship|grant|award|program(?:me)?s?)",
    re.IGNORECASE,
)
try:
    from categories.programme_core import COMMUNITY_SPECIFIC_NOUN_PATTERN
except ImportError:  # pragma: no cover - supports package-root imports
    from engine.categories.programme_core import COMMUNITY_SPECIFIC_NOUN_PATTERN

COMMUNITY_TERMS = re.compile(COMMUNITY_SPECIFIC_NOUN_PATTERN, re.IGNORECASE)

REPO_ROOT = Path(__file__).resolve().parents[2]
GENERATED_SEEDS_ENV = "XLAKE_GENERATED_SEEDS_DIR"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "engine" / "data" / "operations" / "generated_seeds"
GENERATED_SEEDS_ENV = "XLAKE_GENERATED_SEEDS_DIR"
GENERIC_NAMES = frozenset({
    "apply", "apply now", "learn more", "read more", "more", "website",
    "click here", "here", "link", "home", "visit", "visit site", "details",
    "info", "register", "sign up",
})
from core import pagetext
from core.url_clean import clean_url
from core.serving_quality import is_job_posting_url
from core.seed_filters import (  # noqa: F401 - re-exported for existing callers
    TECH_RELEVANCE_KEYWORDS,
    heal_seed_urls,
    _ADMISSION_STALE_MARKER,
    _ADMISSION_YEAR,
    _GRANT_GENERIC_NAME_PREFIXES,
    _GRANT_LIST_NAME_TERMS,
    _GRANT_NEWS_TITLE_KEYWORDS,
    _NEWS_STYLE_NAME_PREFIXES,
    _TABLE_DEADLINE_TAIL,
    _TABLE_STATUS,
    _admission_contains_keywords,
    _admission_is_stale_year,
    _clean_seed_name,
    _collapsed,
    _is_github_list_url,
    _is_news_style_name,
    _ADMISSION_AMBASSADOR,
    _merge_seed_filter_reason,
    link_trust_reason,
    non_page_host_reason,
    _table_row_name,
)
try:
    from categories.programme_core import programme_title_ok, should_route_research_seed
except ImportError:  # pragma: no cover - supports package-root imports
    from engine.categories.programme_core import programme_title_ok, should_route_research_seed


_ADMISSION_PATH_SEGMENTS = frozenset({
    "blog", "blogs", "news", "newsroom", "newsfeed", "press", "article",
    "articles", "post", "posts", "story", "stories", "jobs", "job",
    "careers", "career", "alumni", "alums", "alumnus", "past-interns",
    "archive", "tag", "tags", "category", "author", "wp-content", "wiki",
    "podcast", "video", "videos", "events-archive",
})
_ADMISSION_HOSTS = frozenset({
    "medium.com", "substack.com", "freecodecamp.org", "dev.to", "wikipedia.org",
    "news.ycombinator.com", "paulgraham.com", "greenhouse.io", "lever.co",
    "workday.com", "myworkdayjobs.com", "ashbyhq.com", "smartrecruiters.com",
    "bamboohr.com",
})
_GRANT_NAME_TECH_KEYWORDS = tuple(dict.fromkeys(
    tuple(
        keyword for keyword in TECH_RELEVANCE_KEYWORDS
        if keyword not in {"data", "research", "stem", "mathematics", "statistics", "bioinformatics"}
    ) + (
        "open source", "software", "developer", "developers", "code", "ai",
        "artificial intelligence", "machine learning", "compute", "gpu", "cloud",
        "blockchain", "web3", "crypto", "protocol", "internet", "security",
        "data science", "research credits", "computing", "engineering", "technology",
    )
))


def _grant_name_passes(name: str) -> bool:
    """Keep grants to named technical opportunities, not generic lists."""
    cleaned = _collapsed(name)
    return bool(cleaned) and not _GRANT_GENERIC_NAME_PREFIXES.match(cleaned) and _admission_contains_keywords(
        cleaned, _GRANT_NAME_TECH_KEYWORDS,
    )


_ADMISSION_FORM_HOSTS = frozenset({
    "tally.so", "forms.gle", "typeform.com", "airtable.com", "jotform.com",
    "surveymonkey.com", "linktr.ee",
})
_ADMISSION_PROGRAMME_WORDS = (
    "fellowship", "fellowships", "scholarship", "scholarships", "program", "programs", "programme", "programmes", "grant", "grants", "internship",
    "residency", "residencies", "award", "awards", "prize", "prizes", "mentorship", "scheme", "accelerator",
    "challenge", "bursary", "stipend", "studentship",
)
_ADMISSION_DIRECTORY_TERMS = re.compile(
    r"\b(?:finder|directory|database|list\s+of|top\s+(?:10|20)|best|compare)\b",
    re.IGNORECASE,
)
# WorldQuant BRAIN is the programme's branded name, while its page prose
# identifies it as a programme. Keep this exception tied to both the exact
# brand and page-text evidence instead of broadening the title vocabulary.
_ADMISSION_PAGE_EVIDENCE_NAMES = frozenset({"worldquant brain"})
_ADMISSION_US_STATES = frozenset({
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire",
    "new jersey", "new mexico", "new york", "north carolina", "north dakota",
    "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia",
})
_ADMISSION_GENERIC_NAMES = frozenset({
    "home", "research", "blog", "news", "about", "about us", "programs",
    "programmes", "apply", "learn more", "read more", "details and link to apply",
    "past interns", "overview", "welcome", "details", "more", "website",
    "click here", "here", "link", "visit", "visit site", "info", "register",
    "sign up", "apply now", "acerca de", "sobre", "contact", "contact us",
    "faq", "faqs", "home page", "homepage", "login", "log in", "menu", "search",
    "skip to content",
})
_ADMISSION_PROGRAMME_NOUNS = _ADMISSION_PROGRAMME_WORDS
_ADMISSION_APPLICATION_SIGNALS = (
    "apply", "application", "eligib", "deadline", "admission", "nominat", "enrol",
    "cohort", "join us",
)
_ADMISSION_DATE_PATH = re.compile(r"/(?:20\d{2}/\d{2}/|20\d{2}-\d{2}-\d{2}(?:/|$))", re.I)
_ADMISSION_SUFFIX = re.compile(r"\s+(?:\||-|–|—|::)\s+.*$")


class _AdmissionHTMLParser(HTMLParser):
    """Small, forgiving extractor for the fields needed before parsing a seed."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h1 = ""
        self.title = ""
        self.meta_description = ""
        self.og_type = ""
        self.published = False  # article:published_time: a dated post, not a standing page
        self.og_site_name = ""
        self.og_title = ""
        self.json_ld: List[str] = []
        self._capture: Optional[str] = None
        self._buffer: List[str] = []
        self._h1_seen = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        lowered = tag.lower()
        values = {str(key).lower(): value or "" for key, value in attrs}
        if lowered == "meta":
            prop = (values.get("property") or values.get("name") or "").casefold()
            if prop == "description" and not self.meta_description:
                self.meta_description = values.get("content", "")
            elif prop == "og:type" and not self.og_type:
                self.og_type = values.get("content", "")
            elif prop in ("article:published_time", "og:article:published_time"):
                self.published = True
            elif prop == "og:site_name" and not self.og_site_name:
                self.og_site_name = values.get("content", "")
            elif prop == "og:title" and not self.og_title:
                self.og_title = values.get("content", "")
        elif lowered == "h1" and not self._h1_seen:
            self._h1_seen = True
            self._capture = "h1"
            self._buffer = []
        elif lowered == "title" and not self.title and self._capture is None:
            self._capture = "title"
            self._buffer = []
        elif lowered == "script" and values.get("type", "").casefold() == "application/ld+json":
            self._capture = "jsonld"
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        expected = "script" if self._capture == "jsonld" else self._capture
        if self._capture is None or tag.casefold() != expected:
            return
        value = _collapsed(" ".join(self._buffer))
        if self._capture == "h1":
            self.h1 = value
        elif self._capture == "title":
            self.title = value
        else:
            self.json_ld.append(value)
        self._capture = None
        self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buffer.append(data)

    def finish(self) -> None:
        if self._capture is not None:
            self.handle_endtag("script" if self._capture == "jsonld" else self._capture)


def _admission_page_fields(html: str) -> _AdmissionHTMLParser:
    parser = _AdmissionHTMLParser()
    try:
        parser.feed(html or "")
        parser.close()
    except (TypeError, ValueError):
        pass
    parser.finish()
    return parser


def _admission_blocked_form_host(url: str) -> bool:
    try:
        parsed = urlparse.urlsplit(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
        path = (parsed.path or "/").casefold()
    except (TypeError, ValueError):
        return False
    if host == "docs.google.com":
        return path == "/forms" or path.startswith("/forms/")
    if host in _ADMISSION_FORM_HOSTS or any(
            host.endswith("." + blocked) for blocked in _ADMISSION_FORM_HOSTS):
        return True
    return False




def _admission_contains_keyword(value: str) -> bool:
    return _admission_contains_keywords(value, TECH_RELEVANCE_KEYWORDS)


def _admission_geography_locked(value: str) -> bool:
    lowered = (value or "").casefold()
    state_pattern = r"(?:{})".format("|".join(
        re.escape(state) for state in sorted(_ADMISSION_US_STATES, key=len, reverse=True)
    ))
    if not re.search(r"\b{}\b".format(state_pattern), lowered):
        return False
    # State names in a university or organizer name are not by themselves a
    # lock. These terms identify state-resident/student-only aid pages.
    if re.search(r"\b(?:resident|residents|student|students|aid|tuition|scholarship|award)\b", lowered):
        return True
    return bool(re.search(r"\b(?:only|exclusive|eligib)\w*\b", lowered))










def _seed_name_key(value: object) -> str:
    """Return a case-insensitive key with punctuation and spacing removed."""
    return re.sub(r"[^\w]+", "", _collapsed(value).casefold(), flags=re.UNICODE)


def _seed_url_key(value: object) -> Optional[str]:
    """Return a URL identity independent of scheme, www, query, and slash."""
    normalized = _normalise_url(value)
    if normalized is None:
        return None
    parsed = urlparse.urlsplit(normalized)
    host = (parsed.hostname or "").casefold().removeprefix("www.")
    try:
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if parsed.scheme.casefold() == "https" else 80
    netloc = host if port in {None, default_port} else "{}:{}".format(host, port)
    path = (parsed.path or "/").rstrip("/") or "/"
    return "{}{}".format(netloc, path)


def _seed_filter_reason(category: str, name: object, url: object) -> Optional[str]:
    if non_page_host_reason(url):
        return "asset_host"
    trust = link_trust_reason(url)
    if trust:
        return trust
    if is_job_posting_url(url):
        return "job_posting"
    if _is_github_list_url(url):
        return "list_page"
    cleaned = _clean_seed_name(name)
    if cleaned.casefold().startswith("awesome "):
        return "list_page"
    if _is_news_style_name(cleaned):
        return "news_page"
    return None




def _admission_is_ambassador(title: str, h1: str, name: str, *urls: str) -> bool:
    value = " ".join((title or "", h1 or "", name or "", *urls))
    return bool(_ADMISSION_AMBASSADOR.search(value))


def _admission_url_pattern(url: str) -> bool:
    try:
        parsed = urlparse.urlsplit(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
    except (TypeError, ValueError):
        return True
    if parsed.scheme.casefold() not in {"http", "https"} or not host:
        return True
    segments = {part.casefold() for part in (parsed.path or "/").split("/") if part}
    if segments & _ADMISSION_PATH_SEGMENTS or _ADMISSION_DATE_PATH.search(parsed.path or ""):
        return True
    if (host in _ADMISSION_HOSTS or
            any(host.endswith("." + blocked) for blocked in _ADMISSION_HOSTS) or
            host.startswith(("blog.", "careers.", "jobs.", "news.")) or
            host.endswith(".jobs")):
        return True
    return False


def _admission_types(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "@type":
                if isinstance(child, str):
                    yield child
                elif isinstance(child, list):
                    yield from (item for item in child if isinstance(item, str))
            else:
                yield from _admission_types(child)
    elif isinstance(value, list):
        for child in value:
            yield from _admission_types(child)


def _has_admission_programme_signal(value: str) -> bool:
    for noun in _ADMISSION_PROGRAMME_NOUNS:
        if re.search(r"(?<![A-Za-z0-9]){}(?![A-Za-z0-9])".format(re.escape(noun)), value, re.I):
            return True
    return False


def _has_admission_programme_signal_for_category(value: str, category: str) -> bool:
    if category == "community":
        return COMMUNITY_TERMS.search(value or "") is not None
    return _has_admission_programme_signal(value)


def _admission_is_directory_page(*values: str) -> bool:
    return bool(_ADMISSION_DIRECTORY_TERMS.search(" ".join(value or "" for value in values)))


def _admission_has_page_programme_evidence(name: str, visible: str) -> bool:
    return (
        name.casefold() in _ADMISSION_PAGE_EVIDENCE_NAMES
        and _has_admission_programme_signal(visible)
    )


_ADMISSION_TITLE_SPLITTER = re.compile(r" \| | - | – | — | :: | : | · ")
_ADMISSION_EDGE_CHARS = " \t\r\n\"'“”‘’‹›«»"
_ADMISSION_SLOGAN_PREFIX = re.compile(
    r"^(?:we|our|learn|join|welcome|discover|build|get|become|two|one|your)(?:\b|$)"
    r"|^the best(?:\b|$)|^why(?:\b|$)",
    re.I,
)


def _admission_name(value: str) -> str:
    """Normalise page text without composing a name from separate fields."""
    name = _collapsed(value)
    name = name.strip(_ADMISSION_EDGE_CHARS)
    name = re.sub(r"[^\w\s]+$", "", name).strip()
    return name


def _admission_name_candidates(page: _AdmissionHTMLParser, anchor: str) -> List[Tuple[str, str]]:
    raw_values: List[str] = []
    raw_values.extend(_ADMISSION_TITLE_SPLITTER.split(page.title) if page.title else [])
    if page.og_site_name:
        raw_values.append(page.og_site_name)
    raw_values.extend(_ADMISSION_TITLE_SPLITTER.split(page.og_title) if page.og_title else [])
    if page.h1:
        raw_values.append(page.h1)
    if anchor:
        raw_values.append(anchor)
    return [(raw, _admission_name(raw)) for raw in raw_values if _admission_name(raw)]


def _admission_name_passes(raw: str, name: str, require_noun: bool = True) -> bool:
    raw_end = _collapsed(raw).rstrip(_ADMISSION_EDGE_CHARS)
    if raw_end.endswith((".", "!", "?")):
        return False
    if not (4 <= len(name) <= 80):
        return False
    words = re.findall(r"\b[\w]+(?:['’][\w]+)?\b", name, re.UNICODE)
    if not (1 <= len(words) <= 8):
        return False
    lowered = name.casefold()
    if lowered in _ADMISSION_GENERIC_NAMES or any(char in raw or char in name for char in "€$£%"):
        return False
    if _ADMISSION_SLOGAN_PREFIX.search(name):
        return False
    return not require_noun or _has_admission_programme_signal(name)


def _admission_host_label(url: str) -> str:
    try:
        host = (urlparse.urlsplit(url).hostname or "").casefold().rstrip(".")
    except (TypeError, ValueError):
        return ""
    registered = research_harvest.registered_domain(host)
    return registered.split(".", 1)[0]


def _admission_host_overlap(name: str, url: str) -> bool:
    label = re.sub(r"[^a-z0-9]", "", _admission_host_label(url))
    if not label:
        return False
    words = re.findall(r"[a-z0-9]+", name.casefold())
    compact = "".join(words)
    return compact == label or any(len(word) >= 3 and (word in label or label in word)
                                   for word in words)


def admit_candidate(
    html: str,
    url: str,
    category: str,
    anchor: str = "",
    effective_url: str = "",
) -> Tuple[bool, str, str]:
    """Pure page-level gate for turning a discovered link into a programme seed."""
    category_is_directory = category in DIRECTORY_CATEGORIES
    checked_urls = tuple(item for item in (url, effective_url) if item)
    if any(_is_github_list_url(item) for item in checked_urls):
        return False, "list_page", ""
    if any(_admission_blocked_form_host(item) for item in checked_urls):
        return False, "blocked_form_host", ""
    if _admission_url_pattern(url):
        return False, "url_pattern", ""
    page = _admission_page_fields(html)
    stale_title = " ".join(filter(None, (page.title, anchor)))
    if _admission_is_stale_year(stale_title, page.h1, *checked_urls):
        return False, "stale_year", ""
    if category != "community" and _admission_is_ambassador(page.title, page.h1, anchor, *checked_urls):
        return False, "ambassador", ""
    for script in page.json_ld:
        try:
            payload = json.loads(script)
        except (TypeError, ValueError):
            continue
        if any(item.casefold() in {"article", "newsarticle", "blogposting", "jobposting"}
               for item in _admission_types(payload)):
            return False, "article_or_job", ""
    # og:type "article" is many CMSs' default for every page (Drupal, WordPress pages): it marks a news or blog
    # post only with a publication time (2026-12-16, measured on Common Crawl university pages).
    if page.og_type.strip().casefold() == "article" and page.published:
        return False, "article_or_job", ""
    if _admission_is_directory_page(
        page.title, page.h1, page.og_title, page.og_site_name, anchor, url,
    ):
        return False, "directory_page", ""

    candidates = _admission_name_candidates(page, anchor)
    # A host-labelled first segment is a useful brand name even when a later
    # title segment is marketing copy containing a programme noun.
    for raw, name in candidates:
        if (not category_is_directory and
                _admission_name_passes(raw, name, require_noun=False) and
                not _has_admission_programme_signal_for_category(name, category) and
                _admission_host_overlap(name, url)):
            return_name = name
            break
    else:
        return_name = ""
    if not return_name:
        for raw, name in candidates:
            if (_admission_name_passes(raw, name)
                    or (category == "community"
                        and _admission_name_passes(raw, name, require_noun=False)
                        and _has_admission_programme_signal_for_category(name, category))):
                return_name = name
                break
    if not return_name:
        for raw, name in candidates:
            if (_admission_name_passes(raw, name, require_noun=False) and
                    (_has_admission_programme_signal_for_category(name, category) or
                     name.casefold() in _ADMISSION_PAGE_EVIDENCE_NAMES) and
                    ((not category_is_directory and _admission_host_overlap(name, url)) or
                     name.casefold() in _ADMISSION_PAGE_EVIDENCE_NAMES)):
                return_name = name
                break
    if not return_name:
        try:
            path_text = urlparse.urlsplit(url).path or ""
        except (TypeError, ValueError):
            path_text = ""
        if _has_admission_programme_signal_for_category(path_text, category):
            for raw, name in candidates:
                if _admission_name_passes(raw, name, require_noun=False):
                    return_name = name
                    break
    if not return_name:
        return False, "no_name", ""
    generic_reason = _seed_filter_reason(category, return_name, url)
    if generic_reason in {"list_page", "news_page"}:
        return False, generic_reason, ""
    if category == "grants":
        if (_GRANT_GENERIC_NAME_PREFIXES.match(return_name)
                or _GRANT_LIST_NAME_TERMS.search(return_name)):
            return False, "directory_page", ""
        if _admission_contains_keywords(page.title, _GRANT_NEWS_TITLE_KEYWORDS):
            return False, "news_page", ""

    visible = pagetext.to_text(html or "")[:5000]
    header_text = " ".join((page.title, page.og_title, page.h1))
    try:
        path_text = urlparse.urlsplit(url).path or ""
    except (TypeError, ValueError):
        path_text = ""
    page_evidence = _admission_has_page_programme_evidence(return_name, visible)
    if (not _has_admission_programme_signal_for_category(header_text, category)
            and not _has_admission_programme_signal_for_category(path_text, category)
            and not page_evidence):
        return False, "no_programme_signal", ""
    if (category != "community"
            and _admission_is_ambassador(page.title, page.h1, " ".join((return_name, anchor)), *checked_urls)):
        return False, "ambassador", ""
    if _admission_is_stale_year(stale_title, page.h1, *checked_urls):
        return False, "stale_year", ""
    # Programmes in every field are admitted (owner decision 2026-12-19); tech is a ranking signal only
    # (``page_tech_signal`` sets the seed's ``tech_ok``). Who the programme is for is the shared audience rule:
    # faculty / professor schemes and grants for organisations are left out here as in serving.
    verdict = audience.classify(return_name, None, visible, category)
    if verdict.hidden:
        return False, "audience_" + verdict.kind, ""
    if not any(signal in visible.casefold() for signal in _ADMISSION_APPLICATION_SIGNALS):
        return False, "no_application_signal", ""
    return True, "admitted", return_name


def university_scope(html: str, url: str, category: str) -> Tuple[str, str]:
    """(reason, scope) for a directory seed on a university host (``university.is_academic``). A list of external
    awards that links another university's page mostly links that university's own funding: the shared university
    scope rule (the programme hubs', the university crawler's and the Common Crawl discovery's) reads the page. For
    ``university.AUDIENCE_CATEGORIES`` it must show who outside the university may apply (scholarships and
    fellowships: open, or the university's own entrants; community: open), never an internal or members cue, and a
    scholarship or fellowship page must be one award, not a list of the unit's awards. ``reason`` is "" when kept;
    ``scope`` is the seed's (``core.audience.SCOPES``)."""
    if not university.is_academic(url) or category not in university.AUDIENCE_CATEGORIES:
        return "", audience.SCOPE_OPEN
    host = (urlparse.urlsplit(url).hostname or "").lower()
    page = university.parse_page(html or "")
    name = university.programme_name(page["title"], page["h1"], host) or page["h1"] or page["title"]
    kind, _quote = university.scope(page["main"], host, host, name)
    if university.audience_vetoes(kind, category):
        return "audience_" + kind, ""
    if category in ("scholarships", "fellowships"):
        why = university.list_reason(name, page["main"], host)
        if why:
            return why, ""
    return "", (audience.SCOPE_INSTITUTION_ENTRANTS if kind == audience.SCOPE_INSTITUTION_ENTRANTS
                else audience.SCOPE_OPEN)


def university_audience_reason(html: str, url: str, category: str) -> str:
    """Why a directory seed on a university host is not served, or "" (``university_scope``)."""
    return university_scope(html, url, category)[0]


def university_audience_gate(category: str, seeds: List[Dict], fetcher) -> Tuple[List[Dict], Dict[str, int]]:
    """The seeds a directory run keeps after ``university_scope``: a seed on a university host is read once (the
    hub fetcher: robots, caps, per-host pacing) and kept only when its page shows who outside the university may
    apply; a kept one carries ``scope: institution_entrants`` when only the university's own entrants may. A failed
    or blocked read keeps nothing this run and decides nothing (an earlier seed stays in the registry)."""
    kept: List[Dict] = []
    reasons: Dict[str, int] = {}
    for seed in seeds:
        url = str(seed.get("official_url") or "")
        if not university.is_academic(url) or category not in university.AUDIENCE_CATEGORIES:
            kept.append(seed)
            continue
        result = fetcher.fetch(url, {"Accept": "text/html"})
        status, _final, body, _error = _fetch_parts(result)
        if getattr(result, "state", "live") != "live" or status != 200 or not body:
            why, scope = "university_page_unread", ""
        else:
            why, scope = university_scope(body, url, category)
        if why:
            reasons[why] = reasons.get(why, 0) + 1
            continue
        kept.append(dict(seed, scope=scope) if scope == audience.SCOPE_INSTITUTION_ENTRANTS else seed)
    return kept, reasons


def page_tech_signal(html: str, category: str, name: str) -> bool:
    """The admission page's tech signal (a ranking hint, never a gate): a tech word in the page's title, headings,
    meta description or visible text (grants: a technical programme name or grant tech word)."""
    page = _admission_page_fields(html)
    text = " ".join(filter(None, (page.title, page.meta_description, page.og_title, page.h1,
                                  pagetext.to_text(html or "")[:5000])))
    if category == "grants":
        return _grant_name_passes(name) or _admission_contains_keywords(text, _GRANT_NAME_TECH_KEYWORDS)
    return _admission_contains_keyword(text)


def _fetch_parts(result: Any) -> Tuple[Optional[int], str, str, str]:
    """Normalize resolver tuples and research FetchResult objects."""
    if isinstance(result, tuple):
        if len(result) >= 4:
            return result[0], str(result[1] or ""), str(result[2] or ""), str(result[3] or "")
        if len(result) == 2:
            return 200, str(result[1] or ""), str(result[0] or ""), ""
    status = getattr(result, "status", None)
    state = str(getattr(result, "state", ""))
    body = str(getattr(result, "body", "") or "")
    final_url = str(getattr(result, "final_url", "") or getattr(result, "url", "") or "")
    reason = str(getattr(result, "reason", "") or "")
    if status is None and state == "live":
        status = 200
    return status, final_url, body, reason


def admit_seeds(
    category: str,
    seeds: Iterable[Dict],
    fetch: Callable,
    robots_allowed: Callable,
    max_fetch: int = 120,
) -> Tuple[List[Dict], List[Dict[str, str]]]:
    """Fetch candidate pages politely and return only page-admitted seed records."""
    global LAST_ADMISSION_STATS
    admitted: List[Dict] = []
    rejected: List[Dict[str, str]] = []
    host_last: Dict[str, float] = {}
    rate_limited_hosts = set()
    page_fetches = 0
    fetched_results: Dict[str, Tuple[Optional[int], str, str, str]] = {}
    fetch_call = fetch.fetch if hasattr(fetch, "fetch") else fetch
    for seed in seeds:
        if not isinstance(seed, dict):
            rejected.append({"url": "", "reason": "invalid_seed"})
            continue
        url = str(seed.get("official_url") or "")
        if _admission_blocked_form_host(url):
            rejected.append({"url": url, "reason": "blocked_form_host"})
            continue
        if _admission_url_pattern(url):
            rejected.append({"url": url, "reason": "url_pattern"})
            continue
        parsed = urlparse.urlsplit(url)
        host = (parsed.hostname or "").casefold()
        if host in rate_limited_hosts:
            rejected.append({"url": url, "reason": "rate_limited"})
            continue
        try:
            allowed_result = robots_allowed(url)
            allowed = allowed_result[0] if isinstance(allowed_result, tuple) else allowed_result
        except Exception:
            rejected.append({"url": url, "reason": "robots_error"})
            continue
        if not allowed:
            rejected.append({"url": url, "reason": "robots_disallowed"})
            continue
        if url in fetched_results:
            status, final_url, html, error = fetched_results[url]
        else:
            if page_fetches >= max_fetch:
                rejected.append({"url": url, "reason": "fetch_cap"})
                continue
            previous = host_last.get(host)
            if previous is not None:
                wait_for = 1.0 - (time.monotonic() - previous)
                if wait_for > 0:
                    time.sleep(wait_for)
            host_last[host] = time.monotonic()
            page_fetches += 1
            try:
                fetched_results[url] = _fetch_parts(fetch_call(url))
            except Exception:
                fetched_results[url] = (None, "", "", "fetch_exception")
            status, final_url, html, error = fetched_results[url]
        if status == 429:
            rate_limited_hosts.add(host)
            rejected.append({"url": url, "reason": "rate_limited"})
            continue
        if error or status is None or status >= 400 or not html:
            rejected.append({"url": url, "reason": "fetch_error"})
            continue
        evidence = seed.get("official_evidence")
        anchor = evidence.get("anchor_text", "") if isinstance(evidence, dict) else ""
        ok, reason, name = admit_candidate(
            html, url, category, str(anchor or ""), effective_url=final_url,
        )
        if not ok:
            rejected.append({"url": url, "reason": reason})
            continue
        admitted_seed = dict(seed)
        admitted_seed["programme_name"] = name
        if org_names.is_hostname(admitted_seed.get("organizer")):
            # The organiser's name as the admitted page states it about its own site, never just its host.
            stated = org_names.page_name(html, final_url or url, name)
            if stated:
                admitted_seed["organizer"] = stated[0]
        if page_tech_signal(html, category, name):
            admitted_seed["tech_ok"] = True  # its page passed the tech signal (core.tech_field: weak evidence only)
        admitted.append(admitted_seed)
    LAST_ADMISSION_STATS = {
        key: sum(1 for item in rejected if item.get("reason") == reason)
        for reason, key in _FILTER_COUNTERS.items()
    }
    return admitted, rejected

EXTRA_EXCLUDED_DOMAINS = frozenset({
    "twitter.com", "x.com", "linkedin.com", "facebook.com", "instagram.com",
    "youtube.com", "reddit.com", "t.me", "discord.gg", "medium.com", "github.com",
})
REQUIRED_SEED_FIELDS = (
    "source_id", "programme_id", "programme_name", "organizer", "official_url",
    "allowed_path_hints", "check_cadence",
)
LAST_GENERATE_STATS: Dict[str, object] = {}
LAST_ADMISSION_STATS: Dict[str, int] = {}
LAST_SEED_GATE_REJECTIONS: Dict[str, int] = {}
LAST_ROUTED_RESEARCH_SEEDS: List[Dict] = []


_FILTER_COUNTERS = {
    "blocked_form_host": "rejected_form_host",
    "audience_faculty": "rejected_faculty",
    "audience_organisation": "rejected_organisation",
    "stale_year": "rejected_stale_year",
    "ambassador": "rejected_ambassador",
    "directory_page": "rejected_directory",
    "no_programme_signal": "rejected_programme_signal",
    "no_name": "rejected_no_name",
    "url_pattern": "rejected_url_pattern",
    "article_or_job": "rejected_article_or_job",
    "fetch_error": "rejected_fetch_error",
    "no_application_signal": "rejected_application_signal",
    "robots_disallowed": "rejected_robots",
    "robots_error": "rejected_robots_error",
    "rate_limited": "rejected_rate_limited",
    "fetch_cap": "rejected_fetch_cap",
    "invalid_seed": "rejected_invalid_seed",
    "list_page": "rejected_list_page",
    "news_page": "rejected_news_page",
}




def _normalise_url(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    parsed = research_harvest.parse_http_url(clean_url(value))
    if parsed is None:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")
        port = parsed.port
    except (UnicodeError, ValueError):
        return None
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    netloc = host if port in {None, default_port} else "{}:{}".format(host, port)
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    tracking = re.compile(r"^(?:utm_.+|fbclid|gclid)$", re.IGNORECASE)
    pairs = [pair for pair in urlparse.parse_qsl(parsed.query, keep_blank_values=True)
             if not tracking.match(pair[0])]
    pairs.sort()
    query = urlparse.urlencode(pairs, doseq=True)
    return urlparse.urlunsplit((parsed.scheme.lower(), netloc, path, query, ""))


def _host_path(value: object) -> Optional[Tuple[str, str]]:
    normalized = _normalise_url(value)
    if normalized is None:
        return None
    parsed = urlparse.urlsplit(normalized)
    return (parsed.netloc.lower(), parsed.path or "/")


def _excluded_host(host: str) -> bool:
    lowered = host.lower().rstrip(".")
    excluded = set(getattr(research_harvest, "EXCLUDED_REGISTERED_DOMAINS", ()))
    excluded.update(EXTRA_EXCLUDED_DOMAINS)
    if lowered in excluded or any(lowered.endswith("." + domain) for domain in excluded):
        return True
    return research_harvest.registered_domain(lowered) in excluded


def _slug_prefix(normalized_url: str) -> str:
    parsed = urlparse.urlsplit(normalized_url)
    pieces = [parsed.hostname or ""]
    pieces.extend([part for part in parsed.path.split("/") if part][:2])
    value = re.sub(r"[^a-z0-9]+", "-", "-".join(pieces).lower()).strip("-")
    return value[:60].rstrip("-") or "site"


def _source_count(candidate: Dict) -> int:
    evidence = candidate.get("official_evidence")
    if not isinstance(evidence, dict):
        return 0
    value = evidence.get("source_count", 0)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        corroborating = evidence.get("corroborating_hubs")
        return len(corroborating) if isinstance(corroborating, list) else 0








def _candidate_name(candidate: Dict) -> str:
    evidence = candidate.get("official_evidence")
    anchor = evidence.get("anchor_text") if isinstance(evidence, dict) else None
    return _clean_seed_name(anchor or candidate.get("programme_name"))


def _seed_record(category: str, normalized: str, candidate: Dict) -> Dict:
    parsed = urlparse.urlsplit(normalized)
    host = (parsed.hostname or "").lower()
    name = _candidate_name(candidate)[:120]
    prefix = _slug_prefix(normalized)
    digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:6]
    slug = prefix + "-" + digest
    path = (parsed.path or "/").strip("/")
    record = {
        "source_id": "hub-{}-{}".format(category, slug),
        "programme_id": "{}-hub-{}".format(category, slug),
        "programme_name": name,
        "organizer": host[4:] if host.startswith("www.") else host,
        "official_url": normalized,
        "allowed_path_hints": [path] if path else [""],
        "check_cadence": "monthly",
    }
    if candidate.get("_needs_page_noun"):
        record["needs_page_noun"] = True
    return record


def candidates_to_seeds(
    category: str,
    candidates: Iterable[Dict],
    existing_seeds: Iterable[Dict],
    max_per_host: int = 5,
    max_total: int = 200,
) -> List[Dict]:
    """Convert harvester candidates, routing academic internships to research."""
    global LAST_SEED_GATE_REJECTIONS, LAST_ROUTED_RESEARCH_SEEDS
    LAST_SEED_GATE_REJECTIONS = {}
    LAST_ROUTED_RESEARCH_SEEDS = []
    if max_per_host <= 0 or max_total <= 0:
        return []
    existing_list = [seed for seed in existing_seeds if isinstance(seed, dict)]
    existing_urls = {_seed_url_key(seed.get("official_url")) for seed in existing_list}
    existing_urls.discard(None)
    existing_names = {_seed_name_key(_clean_seed_name(seed.get("programme_name")))
                      for seed in existing_list}
    existing_names.discard("")
    chosen: Dict[str, Tuple[int, Tuple[str, str], str, Dict]] = {}
    routed: Dict[str, Tuple[int, Tuple[str, str], str, Dict]] = {}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        name = _candidate_name(candidate)
        if not name or len(name) < 4 or name.casefold() in GENERIC_NAMES:
            continue
        normalized = _normalise_url(candidate.get("official_url"))
        if normalized is None:
            continue
        filter_reason = _seed_filter_reason(category, name, normalized)
        if filter_reason in {"list_page", "news_page"}:
            LAST_SEED_GATE_REJECTIONS[filter_reason] = LAST_SEED_GATE_REJECTIONS.get(filter_reason, 0) + 1
            continue
        name_key = _seed_name_key(name)
        url_key = _seed_url_key(normalized)
        if not url_key or url_key in existing_urls or name_key in existing_names:
            continue
        if category in DIRECTORY_CATEGORIES:
            title_ok, title_reason = programme_title_ok(name, normalized, category)
            if not title_ok:
                route_seed = {"programme_name": name, "official_url": normalized}
                if should_route_research_seed(route_seed, category, title_reason):
                    count = _source_count(candidate)
                    tie_key = (name.casefold(), normalized)
                    previous = routed.get(url_key)
                    if previous is None or (count, tie_key) > (previous[0], previous[1]):
                        routed[url_key] = (count, tie_key, normalized, candidate)
                    continue
                if (title_reason == "missing_programme_noun"
                        and category in {"fellowships", "fellowship"}):
                    candidate = dict(candidate)
                    candidate["_needs_page_noun"] = True
                else:
                    LAST_SEED_GATE_REJECTIONS[title_reason] = LAST_SEED_GATE_REJECTIONS.get(title_reason, 0) + 1
                    continue
        parsed = urlparse.urlsplit(normalized)
        host = (parsed.hostname or "").lower()
        if not host or _excluded_host(host):
            continue
        count = _source_count(candidate)
        tie_key = (name.casefold(), normalized)
        previous = chosen.get(url_key)
        if previous is None or (count, tie_key) > (previous[0], previous[1]):
            chosen[url_key] = (count, tie_key, normalized, candidate)

    def build_seed_list(entries: Dict[str, Tuple[int, Tuple[str, str], str, Dict]], category_name: str) -> List[Dict]:
        ordered = sorted(entries.items(), key=lambda item: (-item[1][0], item[1][1]))
        result: List[Dict] = []
        host_counts: Dict[str, int] = {}
        seen_names: Set[str] = set(existing_names if category_name == category else ())
        for _, (_, _, normalized, candidate) in ordered:
            parsed = urlparse.urlsplit(normalized)
            host = (parsed.hostname or "").lower()
            name_key = _seed_name_key(_candidate_name(candidate))
            if not name_key or name_key in seen_names:
                continue
            if host_counts.get(host, 0) >= max_per_host:
                continue
            result.append(_seed_record(category_name, normalized, candidate))
            seen_names.add(name_key)
            host_counts[host] = host_counts.get(host, 0) + 1
            if len(result) >= max_total:
                break
        return result

    result = build_seed_list(chosen, category)
    LAST_ROUTED_RESEARCH_SEEDS = build_seed_list(routed, "research")
    if LAST_ROUTED_RESEARCH_SEEDS:
        LAST_SEED_GATE_REJECTIONS["routed_research"] = len(LAST_ROUTED_RESEARCH_SEEDS)
    return result


def _load_category_hubs(category: str, hubs_path: Path) -> List[Dict[str, object]]:
    if category == "startup_founder":
        return startup_harvest.load_hubs(hubs_path)
    if category == "open_source":
        return open_source_harvest.load_hubs(hubs_path)
    return research_harvest.load_hubs(
        hubs_path, category=category, exact_count=None, min_hubs=1,
        max_hubs=200, allow_authoritative=True,
    )


def _policy(category: str):
    if category == "open_source":
        return open_source_harvest.OPEN_SOURCE_TERMS, True
    if category == "startup_founder":
        return startup_harvest.CANDIDATE_TERMS, False
    if category == "community":
        return COMMUNITY_TERMS, False
    if category in DIRECTORY_CATEGORIES:
        return DIRECTORY_TERMS, False
    return research_harvest.CANDIDATE_TERMS, False


def _static_seeds(category: str) -> Tuple[Dict, ...]:
    modules = {
        "fellowships": fellowships_category,
        "scholarships": scholarships_category,
        "grants": grants_category,
        "research": research_category,
        "open_source": open_source_category,
        "community": community_category,
        "startup_founder": startup_founder_category,
    }
    module = modules.get(category)
    if module is None:
        return ()
    static = getattr(module, "STATIC_SOURCE_REGISTRY", None)
    if static is not None:
        return tuple(static)
    loader = getattr(module, "_load_seed_registry", None)
    if loader is None:
        return tuple(getattr(module, "SOURCE_REGISTRY", ()))
    previous = os.environ.pop(GENERATED_SEEDS_ENV, None)
    try:
        return tuple(loader())
    finally:
        if previous is not None:
            os.environ[GENERATED_SEEDS_ENV] = previous


def _capped_candidates(candidates, hubs, cap: int, github_cap: Optional[int] = None):
    if cap <= 0:
        return []
    hub_caps = {}
    for hub in hubs:
        try:
            host = (urlparse.urlsplit(str(hub["url"])).hostname or "").casefold().rstrip(".")
        except (TypeError, ValueError):
            host = ""
        hub_caps[str(hub["hub_id"])] = (
            github_cap if github_cap is not None else 150
        ) if host == "github.com" else cap
    positions: Dict[str, Dict[str, int]] = {str(hub["hub_id"]): {} for hub in hubs}
    for candidate in candidates:
        for hub_id in candidate.memberships:
            positions.setdefault(str(hub_id), {})[candidate.url] = len(positions[str(hub_id)])
    allowed = set()
    for candidate in candidates:
        if any(positions.get(str(hub_id), {}).get(candidate.url, cap) <
               hub_caps.get(str(hub_id), cap) for hub_id in candidate.memberships):
            allowed.add(candidate.url)
    return [candidate for candidate in candidates if candidate.url in allowed]


def _candidate_dicts(candidates, hubs) -> List[Dict]:
    converted = []
    for candidate in candidates:
        memberships = dict(candidate.memberships)
        corroborating = research_harvest.build_corroborating_hubs(
            research_harvest.Candidate(candidate.url, memberships), hubs
        )
        if not corroborating:
            continue
        first = corroborating[0]
        converted.append({
            "programme_name": first.get("anchor_text", ""),
            "official_url": candidate.url,
            "official_evidence": {
                "source_hub": first.get("hub_url", ""),
                "anchor_text": first.get("anchor_text", ""),
                "corroborating_hubs": corroborating,
                "source_count": len(corroborating),
            },
        })
    return converted


def _run_timestamp(value: Optional[object] = None) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if value is not None:
        return str(value)
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _seed_first_seen(entry: Dict) -> Optional[datetime]:
    for field in ("first_seen", "added_at", "generated_at"):
        parsed = _parse_timestamp(entry.get(field))
        if parsed is not None:
            return parsed
    return None


def _dedupe_seed_entries(
    category: str,
    entries: Iterable[Dict],
    drop_counts: Optional[Dict[str, int]] = None,
    *,
    merge_filter: bool = False,
) -> List[Dict]:
    """Clean, filter, and collapse entries sharing a name or URL identity."""
    winners: List[Dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        url_key = _seed_key(entry)
        if url_key is None:
            continue
        current = dict(entry)
        current["programme_name"] = _clean_seed_name(current.get("programme_name"))
        reason = (_merge_seed_filter_reason if merge_filter else _seed_filter_reason)(
            category, current["programme_name"], current.get("official_url"),
        )
        if reason:
            if drop_counts is not None:
                drop_counts[reason] = drop_counts.get(reason, 0) + 1
            continue
        name_key = _seed_name_key(current["programme_name"])
        if not name_key:
            continue
        conflicts = [index for index, previous in enumerate(winners)
                     if _seed_key(previous) == url_key
                     or (_seed_name_key(previous.get("programme_name")) == name_key
                         and (_seed_first_seen(previous) is not None
                              or _seed_first_seen(current) is not None))]
        if not conflicts:
            winners.append(current)
            continue
        winner_index = conflicts[0]
        previous = winners[winner_index]
        previous_seen = _seed_first_seen(previous) or datetime.max.replace(tzinfo=timezone.utc)
        current_seen = _seed_first_seen(current) or datetime.max.replace(tzinfo=timezone.utc)
        if current_seen < previous_seen:
            winners[winner_index] = current
        # Collapse transitive name/URL collisions as well.
        for index in reversed(conflicts[1:]):
            winners.pop(index)
    return winners


def _seed_key(seed: Dict) -> Optional[str]:
    value = seed.get("official_url") or seed.get("url")
    return _seed_url_key(value) or (_collapsed(value) or None)


def merge_generated_seeds(
    category: str,
    produced: Iterable[Dict],
    destination: Path,
    *,
    raw_links: int = 0,
    admitted: Optional[int] = None,
    successful_fetches: int = 1,
    now: Optional[object] = None,
    moved_out: Optional[Set[str]] = None,
    carried: Iterable[Dict] = (),
) -> Tuple[List[Dict], Dict[str, object]]:
    """Merge this run's seeds into the category's durable generated registry. ``moved_out``: seed keys this run
    found as another category's programme (``split_by_kind``, ``carried_moves``); an older seed of this category on
    such a page is dropped, so one page is never a seed of two categories. ``carried``: earlier-run seeds of
    another category's file that belong here (``carried_moves``): they join this file's own older seeds with their
    own first/last seen (not seen by this run), and collapse with a seed already here for the same page or name.

    Read facts (``dead_strikes``, ``last_confirmed``) come from the category run's ``seed_health/<stem>.json``
    (read only; ``core.seed_health``), falling back to the legacy values inside the seed entry, which are
    carried through unchanged."""
    run_at = _run_timestamp(now)
    destination = Path(destination)
    health = seed_health.load(seed_health.health_path(str(destination.parent), destination.stem))
    existing: List[Dict] = []
    if destination.exists():
        try:
            with destination.open("r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if not isinstance(loaded, list) or not all(isinstance(item, dict) for item in loaded):
                raise ValueError("generated seeds must be a list of objects")
            existing = heal_seed_urls(loaded)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            backup = destination.with_name(destination.stem + ".bak" + destination.suffix)
            shutil.copyfile(destination, backup)
            existing = []
    carried = list(carried)
    if carried:
        existing = existing + heal_seed_urls(carried)

    merge_drop_reasons: Dict[str, int] = {}
    existing_entries = _dedupe_seed_entries(
        category, existing, merge_drop_reasons, merge_filter=True,
    )
    produced_entries = _dedupe_seed_entries(
        category, produced, merge_drop_reasons, merge_filter=True,
    )
    moved_out = {key for key in (moved_out or ()) if key}
    moved_count = sum(1 for entry in existing_entries if _seed_key(entry) in moved_out)
    existing_entries = [entry for entry in existing_entries if _seed_key(entry) not in moved_out]
    existing_by_url = {_seed_key(entry): entry for entry in existing_entries}
    merged: Dict[str, Dict] = {}
    matched_existing: Set[str] = set()
    suppressed: Set[str] = set()
    new_count = 0
    refreshed_count = 0

    for entry in produced_entries:
        url_key = _seed_key(entry)
        name_key = _seed_name_key(entry.get("programme_name"))
        old_key = next((key for key, old in existing_by_url.items()
                        if key == url_key
                        or (_seed_name_key(old.get("programme_name")) == name_key
                            and (_seed_first_seen(old) is not None
                                 or _seed_first_seen(entry) is not None))), None)
        old = existing_by_url.get(old_key) if old_key is not None else None
        if old is not None:
            matched_existing.add(old_key)
            if seed_health.facts(old, health)[0] >= seed_health.SUPPRESS_AT:
                suppressed.add(old_key)
                continue
            if old_key == url_key:
                current = dict(entry)
                # The id stays with the first row for this URL (a healed junk-URL seed keeps its id).
                for id_field in ("programme_id", "source_id"):
                    if old.get(id_field):
                        current[id_field] = old[id_field]
                current["first_seen"] = old.get("first_seen") or old.get("added_at") or run_at
                current["last_seen"] = run_at
                if old.get("dead_strikes"):
                    current["dead_strikes"] = int(old["dead_strikes"])
                for field in ("added_at", "generated_at", "last_confirmed"):
                    if field in old:
                        current[field] = old[field]
            else:
                current = dict(old)
                current["last_seen"] = run_at
                if entry.get("tech_ok") is True:
                    current["tech_ok"] = True
                if entry.get("scope"):
                    current["scope"] = entry["scope"]  # the page's latest scope reading
            refreshed_count += 1
        else:
            current = dict(entry)
            current["first_seen"] = run_at
            current["last_seen"] = run_at
            new_count += 1
        merged[_seed_key(current)] = current

    cutoff = datetime.fromisoformat(run_at.replace("Z", "+00:00")) - timedelta(days=56)
    kept_count = 0
    expired_count = 0
    for key, old in existing_by_url.items():
        if key in matched_existing:
            continue
        if seed_health.facts(old, health)[0] >= seed_health.SUPPRESS_AT:
            suppressed.add(key)
            continue
        current = dict(old)
        if not current.get("last_seen"):
            current["last_seen"] = current.get("generated_at") or current.get("added_at") or run_at
        last_seen = _parse_timestamp(current.get("last_seen"))
        confirmed = _parse_timestamp(seed_health.facts(old, health)[1])
        if confirmed is not None and (last_seen is None or confirmed > last_seen):
            # The seed's own page still shows the programme: a hub that stopped listing it is no
            # evidence the programme ended (the category run records last_confirmed after each read).
            last_seen = confirmed
        if successful_fetches > 0 and last_seen is not None and last_seen < cutoff:
            expired_count += 1
            continue
        merged[key] = current
        kept_count += 1

    ordered = [merged[key] for key in sorted(merged)]
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8") as handle:
        json.dump(ordered, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    counters = {
        "raw_links": int(raw_links),
        "admitted": int(admitted if admitted is not None else len(produced_entries)),
        "new": new_count,
        "refreshed": refreshed_count,
        "kept": kept_count,
        "expired": expired_count,
        "dead_skipped": len(suppressed),
        "moved_out": moved_count,
        "merge_dropped": sum(merge_drop_reasons.values()),
        "merge_drop_reasons": merge_drop_reasons,
        "total": len(ordered),
    }
    print(
        "hub_seeds {}: raw_links={} admitted={} new={} refreshed={} kept={} expired={} merge_dropped={} total={}".format(
            category, counters["raw_links"], counters["admitted"], counters["new"],
            counters["refreshed"], counters["kept"], counters["expired"],
            counters["merge_dropped"], counters["total"],
        )
    )
    return ordered, counters


def generate(
    category: str,
    hubs_path: Path,
    existing_seeds: Iterable[Dict],
    fetcher=None,
    out_path: Optional[Path] = None,
    per_hub_cap: int = 25,
) -> List[Dict]:
    """Discover category hub links and optionally persist generated seeds."""
    global LAST_GENERATE_STATS
    hubs_path = Path(hubs_path)
    try:
        hubs = _load_category_hubs(category, hubs_path)
    except (OSError, ValueError, TypeError) as exc:
        print("hub seed generation: skipping {}: {}".format(category, exc), file=sys.stderr)
        LAST_GENERATE_STATS = {"category": category, "hubs_loaded": 0, "candidates_found": 0, "seeds_generated": 0, "error": str(exc)}
        return []
    client = fetcher or research_harvest.Fetcher(
        request_cap=400 if category == "fellowships" else None,
        request_host_cap=40 if category == "fellowships" else None,
    )
    terms, authoritative = _policy(category)
    discovered, states, reasons, counts, failures, blocks = research_harvest.discover_candidates(
        hubs, client, candidate_terms=terms, authoritative_same_origin=authoritative
    )
    links_per_hub, max_total = run_limits(category, per_hub_cap)
    capped = _capped_candidates(
        discovered, hubs, links_per_hub,
        github_cap=links_per_hub if category in WIDE_LIST_CATEGORIES else None,
    )
    candidate_dicts = _candidate_dicts(capped, hubs)
    seeds = candidates_to_seeds(
        category, candidate_dicts, existing_seeds,
        max_total=max_total,
    )
    by_kind = split_by_kind(category, seeds)
    for kind in list(by_kind):
        by_kind[kind], university_reasons = university_audience_gate(kind, by_kind[kind], client)
        for reason, count in university_reasons.items():
            LAST_SEED_GATE_REJECTIONS[reason] = LAST_SEED_GATE_REJECTIONS.get(reason, 0) + count
    seeds = by_kind.pop(category)
    moved = {kind: items for kind, items in by_kind.items() if items}
    for kind, items in moved.items():
        LAST_SEED_GATE_REJECTIONS["routed_" + kind] = LAST_SEED_GATE_REJECTIONS.get("routed_" + kind, 0) + len(items)
    seed_urls = {seed.get("official_url") for seed in seeds}
    seed_urls.update(seed.get("official_url") for items in moved.values() for seed in items)
    hub_seed_counts = {str(hub["hub_id"]): 0 for hub in hubs}
    for candidate in candidate_dicts:
        if candidate.get("official_url") not in seed_urls:
            continue
        evidence = candidate.get("official_evidence") or {}
        for corroborating in evidence.get("corroborating_hubs", ()):
            hub_id = str(corroborating.get("hub_id"))
            if hub_id in hub_seed_counts:
                hub_seed_counts[hub_id] += 1
    hub_stats = [
        {
            "hub_url": str(hub["url"]),
            "links_found": int(counts.get(str(hub["hub_id"]) or "", 0) or 0),
            "seeds_produced": hub_seed_counts.get(str(hub["hub_id"]), 0),
        }
        for hub in hubs
    ]
    routed_research = list(LAST_ROUTED_RESEARCH_SEEDS)
    rejection_counts = dict(LAST_SEED_GATE_REJECTIONS)
    LAST_GENERATE_STATS = {
        "category": category,
        "hubs_loaded": len(hubs),
        "raw_candidates_found": len(discovered),
        "candidates_found": len(capped),
        "cap_skipped": max(0, len(discovered) - len(capped)),
        "seeds_generated": len(seeds),
        "admitted_titles": [seed.get("programme_name", "") for seed in seeds],
        "hub_states": states,
        "hub_reasons": reasons,
        "hub_candidate_counts": counts,
        "hub_failures": failures,
        "hub_blocks": blocks,
        "http_requests": getattr(client, "total_requests", None),
        "rejections_by_reason": rejection_counts,
        "routed_research": len(routed_research),
        "hub_stats": hub_stats,
    }
    destination = Path(out_path) if out_path is not None else DEFAULT_OUTPUT_DIR / (category + ".json")
    resolved = destination.expanduser().resolve()
    lake = (REPO_ROOT / "engine" / "data" / "lake").resolve()
    try:
        resolved.relative_to(lake)
    except ValueError:
        pass
    else:
        raise ValueError("out_path must not be under engine/data/lake")
    destination.parent.mkdir(parents=True, exist_ok=True)
    successful_pages = sum(1 for state in states.values() if state == "processed")
    # Seeds kept from earlier runs follow the same kind rule (a seed found before ``split_by_kind`` existed, or on a
    # list this run did not read, is otherwise never re-routed).
    carried = carried_moves(
        category, _read_seed_file(destination),
        keep_keys=[_seed_key(seed) for seed in seeds] + [_seed_key(seed) for items in moved.values() for seed in items],
        health=seed_health.load(seed_health.health_path(str(destination.parent), destination.stem)),
    )
    LAST_GENERATE_STATS["carried_moved"] = {kind: len(items) for kind, items in sorted(carried.items())}
    merged, merge_stats = merge_generated_seeds(
        category,
        seeds,
        destination,
        raw_links=len(discovered),
        admitted=len(seeds),
        successful_fetches=successful_pages,
        moved_out={_seed_key(seed) for items in list(moved.values()) + list(carried.values()) for seed in items},
    )
    LAST_GENERATE_STATS.update(merge_stats)
    for kind in sorted(set(moved) | set(carried)):
        items = moved.get(kind, [])
        merge_generated_seeds(
            kind, items, destination.with_name(kind + ".json"),
            raw_links=len(items), admitted=len(items), successful_fetches=0, carried=carried.get(kind, ()),
        )
    if routed_research:
        merge_generated_seeds(
            "research", routed_research, destination.with_name("research.json"),
            raw_links=len(routed_research), admitted=len(routed_research), successful_fetches=0,
        )
    if category in {"fellowships", "research"}:
        print("HUB_STATS")
        for item in hub_stats:
            print("hub_url={} links_found={} seeds_produced={}".format(
                item["hub_url"], item["links_found"], item["seeds_produced"],
            ))
    print("hub_seeds {}: routed_research={}".format(category, len(routed_research)))
    LAST_GENERATE_STATS["successful_pages"] = successful_pages
    return merged


def _default_hubs_path(category: str) -> Path:
    filenames = {
        "fellowships": "fellowship_directories.json",
        "scholarships": "scholarship_directories.json",
        "grants": "grant_directories.json",
        "research": "research_directories.json",
        "open_source": "open_source_directories.json",
        "startup_founder": "startup_founder_hubs.json",
        "community": "community_hubs.json",
    }
    if category in filenames:
        return Path(__file__).parent / category / filenames[category]
    return Path(__file__).with_name(category + "_hubs.json")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generate programme seeds from category hubs")
    parser.add_argument(
        "--category", required=True,
        choices=("research", "startup_founder", "open_source", "community", "fellowships", "scholarships", "grants"),
    )
    parser.add_argument("--out", help="JSON output path")
    args = parser.parse_args(argv)
    seeds = generate(
        args.category,
        _default_hubs_path(args.category),
        _static_seeds(args.category),
        out_path=Path(args.out) if args.out else None,
    )
    print(json.dumps({
        "category": args.category,
        "seeds_generated": len(seeds),
        "rejections_by_reason": LAST_GENERATE_STATS.get("rejections_by_reason", {}),
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
