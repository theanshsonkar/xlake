"""Durable name/URL filters for generated programme seeds (stdlib only).

Shared by categories/hub_seeds.py and categories/programme_core.py so neither imports the other.
Moved verbatim out of hub_seeds; hub_seeds re-exports every name."""
from __future__ import annotations

import re
from datetime import date
from typing import List, Optional, Sequence
from urllib import parse as urlparse

from core.aggregators import is_aggregator_url, is_platform_url
from core.url_clean import clean_url
from core.serving_quality import is_auth_url, is_job_posting_url

def link_trust_reason(url: object) -> Optional[str]:
    """Why a seed URL can never be a programme's official page (``core.aggregators`` rules), else None.
    A seed on one would only produce a withheld row (aggregator_only / platform_only / link_login)."""
    if is_aggregator_url(url):
        return "aggregator"  # a directory of other organisers' programmes: discovery only, never a seed
    if is_platform_url(url):
        return "platform"  # an application portal (AcademicWorks, Submittable ...): apply link only
    if is_auth_url(url):
        return "login"
    return None


_GRANT_GENERIC_NAME_PREFIXES = re.compile(
    r"^\s*(?:funding schemes|list of|opportunities for)\b", re.IGNORECASE,
)

_GRANT_LIST_NAME_TERMS = re.compile(r"\b(?:database\s+of|funding\s+schemes)\b", re.IGNORECASE)

_GRANT_NON_TECH_NEGATIVE_KEYWORDS = (
    "cancer", "autism", "biomedical", "clinical", "disease", "patient", "podcast", "podcasts",
)

_GRANT_NEWS_TITLE_KEYWORDS = ("announces", "recipients")

def _admission_today() -> date:
    """The admission clock (current year, ended seasons and months); tests patch this."""
    return date.today()


_ADMISSION_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")

_ADMISSION_STALE_MARKER = re.compile(r"\b(?:previous|outdated|archived|archive)\b", re.IGNORECASE)

# Keep this list in one place: it is the allow signal for the page-level
# relevance gate (categories.hub_seeds) and the base of the award-database tech
# rule (core.award_db), rather than a category-specific collection policy.
TECH_RELEVANCE_KEYWORDS = (
    "computer science", "software", "engineering", "engineer", "artificial intelligence",
    "ai", "machine learning", "deep learning", "data", "research", "stem",
    "cybersecurity", "cyber security", "open source", "developer", "development",
    "coding", "programming", "technology", "tech", "computing", "robotics",
    "cloud", "compute", "gpu", "web3", "security", "data science", "quantum",
    "mathematics", "statistics", "informatics", "digital", "algorithm", "blockchain",
    "bioinformatics", "techmakers",
)


def _admission_contains_keywords(value: str, keywords: Sequence[str]) -> bool:
    lowered = (value or "").casefold()
    for keyword in keywords:
        escaped = re.escape(keyword.casefold()).replace(r"\ ", r"\s+")
        if re.search(r"(?<![a-z0-9]){}(?![a-z0-9])".format(escaped), lowered):
            return True
    return False

# "Est. 2008", "established in 1995", "est-2008", "since 1990", "founded 1975": a founding year is not a cycle year.
_FOUNDING_YEAR = re.compile(r"\b(?:est(?:ablished)?|since|founded)(?:\s+in)?[\s.\-]*(?:19|20)\d{2}\b", re.IGNORECASE)


def _without_founding_years(text: str) -> str:
    return _FOUNDING_YEAR.sub(" ", text or "")


# Season -> (last month, years after the named year in which it ends). Winter runs into February of the next year.
_SEASON_END = {"spring": (5, 0), "summer": (8, 0), "fall": (11, 0), "autumn": (11, 0), "winter": (2, 1)}
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december")
_SEASON_RE = "|".join(_SEASON_END)
_SEASON_YEAR = re.compile(
    r"(?<![a-z0-9])(?:({s})[\s_\-/]*((?:19|20)\d{{2}})|((?:19|20)\d{{2}})[\s_\-/]*({s}))(?![a-z0-9])".format(s=_SEASON_RE),
    re.IGNORECASE,
)
_MONTH_RE = "|".join(_MONTHS)
# "March 2026 intake/cohort/deadline" in titles and headings.
_MONTH_YEAR_TEXT = re.compile(
    r"(?<![a-z0-9])({m})\s+((?:19|20)\d{{2}})\s+(?:intake|cohort|deadline)(?![a-z0-9])".format(m=_MONTH_RE), re.IGNORECASE)
# "march-2026" as a URL slug segment.
_MONTH_YEAR_SLUG = re.compile(
    r"(?<![a-z0-9])({m})[\-_]((?:19|20)\d{{2}})(?![a-z0-9])".format(m=_MONTH_RE), re.IGNORECASE)


def _has_ended_period(text: str, is_url: bool, today: date) -> bool:
    """True when the text names a season or month of the current year that is already over."""
    if any(int(y) > today.year for y in _ADMISSION_YEAR.findall(text)):
        return False  # a future cycle named alongside it keeps the page
    for m in _SEASON_YEAR.finditer(text):
        season = (m.group(1) or m.group(4)).casefold()
        year = int(m.group(2) or m.group(3))
        end_month, add = _SEASON_END[season]
        if year == today.year and (today.year, today.month) > (year + add, end_month):
            return True
    pattern = _MONTH_YEAR_SLUG if is_url else _MONTH_YEAR_TEXT
    for m in pattern.finditer(text):
        year = int(m.group(2))
        if year == today.year and today.month > _MONTHS.index(m.group(1).casefold()) + 1:
            return True
    return False


def _admission_is_stale_year(title: str, h1: str, *urls: str) -> bool:
    # H1 years are source evidence too; only a current/future title year can
    # establish that an otherwise stale page is the current cycle.
    title_text = _without_founding_years(title)
    title_years = [int(item) for item in _ADMISSION_YEAR.findall(title_text)]
    source_years = title_years + [
        int(item) for item in _ADMISSION_YEAR.findall(_without_founding_years(h1))
    ]
    paths = []
    for url in urls:
        try:
            path = _without_founding_years(urlparse.urlsplit(url).path or "")
        except (TypeError, ValueError):
            continue
        paths.append(path)
        source_years.extend(int(item) for item in _ADMISSION_YEAR.findall(path))
    today = _admission_today()
    has_past_source_year = any(year <= today.year - 1 for year in source_years)
    has_current_title_year = any(
        int(item) >= today.year
        for item in _ADMISSION_YEAR.findall(title_text)
    )
    if (has_past_source_year and not has_current_title_year) or _ADMISSION_STALE_MARKER.search(title_text):
        return True
    # Title, h1, name and URL path only (never body text): a season or month of this year that is over.
    texts = [(title_text, False), (_without_founding_years(h1), False)] + [(p, True) for p in paths]
    return any(_has_ended_period(text, is_url, today) for text, is_url in texts if text)

def _is_github_list_url(url: object) -> bool:
    """Reject GitHub repositories/README pages and obvious awesome lists."""
    try:
        parsed = urlparse.urlsplit(str(url or ""))
        host = (parsed.hostname or "").casefold().rstrip(".")
        path = (parsed.path or "").casefold()
    except (TypeError, ValueError):
        return False
    if host == "github.com" or host.endswith(".github.com"):
        return len([part for part in path.split("/") if part]) >= 2
    return bool(re.search(r"(?:^|[-_/])awesome[-_]list(?:[-_/]|$)", path))

_NEWS_STYLE_NAME_PREFIXES = ("first recipients", "announcing", "introducing")

def _is_news_style_name(name: object) -> bool:
    lowered = _collapsed(name).casefold()
    return lowered.startswith(_NEWS_STYLE_NAME_PREFIXES) or " have been " in lowered or " announced" in lowered

# Hosts that serve placeholder images, CDN assets or other non-pages: never an official programme page.
_ASSET_HOSTS = frozenset({
    "placehold.it", "placehold.co", "placeholder.com", "via.placeholder.com", "dummyimage.com",
    "picsum.photos", "fakeimg.pl", "lorempixel.com", "placekitten.com", "placeimg.com",
    "imgur.com", "i.imgur.com", "gravatar.com", "shields.io", "img.shields.io",
    "cloudfront.net", "fbcdn.net", "twimg.com", "ytimg.com", "gstatic.com", "googleusercontent.com",
    "githubusercontent.com", "fonts.googleapis.com", "akamaihd.net", "staticflickr.com", "wp.com", "unsplash.com",
    "images.unsplash.com", "pexels.com", "images.pexels.com", "cdn.jsdelivr.net", "unpkg.com",
})
_ASSET_LABELS = frozenset({"cdn", "img", "image", "images", "static", "assets", "placeholder", "placeholders"})
_ASSET_PATH = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|ico|bmp|css|js|woff2?|ttf|mp4|mp3)$", re.IGNORECASE)


def non_page_host_reason(url: object) -> Optional[str]:
    """``asset_host`` when ``url`` is a placeholder-image/CDN/static-asset host or points at an asset
    file; ``None`` otherwise. Generic: host lists and label words, never one site."""
    try:
        parts = urlparse.urlsplit(str(url or "").strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return None
    if any(host == d or host.endswith("." + d) for d in _ASSET_HOSTS):
        return "asset_host"
    if _ASSET_LABELS & set(host.split(".")[:-2]):
        return "asset_host"
    if _ASSET_PATH.search(parts.path or ""):
        return "asset_host"
    return None


# Ambassador / campus-rep programmes belong to the community category only (hub admission and merge).
_ADMISSION_AMBASSADOR = re.compile(
    r"\b(?:ambassadors?|representatives?|campus[\s_-]*(?:reps?|representatives?|leaders?))\b",
    re.IGNORECASE,
)


def _merge_seed_filter_reason(category: str, name: object, url: object) -> Optional[str]:
    """Apply only durable name/URL negatives when re-filtering stored seeds.

    Page admission may establish technical relevance from body text, so the
    positive category-name gate must never be reapplied during a merge.
    """
    if non_page_host_reason(url):
        return "asset_host"
    trust = link_trust_reason(url)
    if trust:
        return trust
    if is_job_posting_url(url):
        return "job_posting"  # one vacancy, not a programme (the board sweep collects jobs)
    if _is_github_list_url(url):
        return "list_page"
    cleaned = _clean_seed_name(name)
    lowered = cleaned.casefold()
    if lowered.startswith("awesome "):
        return "list_page"
    if _is_news_style_name(cleaned):
        return "news_page"
    if category != "community" and _ADMISSION_AMBASSADOR.search(" ".join((cleaned, str(url or "")))):
        return "ambassador"  # admitted before the admission rule existed; community only
    if category == "grants":
        if (_GRANT_GENERIC_NAME_PREFIXES.match(cleaned)
                or _GRANT_LIST_NAME_TERMS.search(cleaned)):
            return "list_page"
        if _admission_contains_keywords(cleaned, _GRANT_NEWS_TITLE_KEYWORDS):
            return "news_page"
        if _admission_contains_keywords(cleaned, _GRANT_NON_TECH_NEGATIVE_KEYWORDS):
            return "non_tech_signal"
    if _admission_is_stale_year(cleaned, "", str(url or "")):
        return "stale_year"
    return None

def _collapsed(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()

_TABLE_STATUS = re.compile(r"\u2705|\U0001f525|\u23f3|\[(?:OPEN|CLOSING SOON|OPENS SOON|CLOSED)\]", re.I)

_TABLE_DEADLINE_TAIL = re.compile(r"\s+[\u2014\u2013-]+\s+deadline\b.*$", re.I)

def _table_row_name(cells: List[str]) -> str:
    """Programme name from a markdown-table row scraped as one string.

    The hub tables are ``[date] | status | organiser/state | NAME [- Deadline: x]
    | amount | eligibility``, so the name is the cell two after the status cell
    (the one holding the OPEN / CLOSING SOON marker). Returns "" when the row
    does not follow that shape (the caller then keeps the raw text, which the
    title gates reject).
    """
    for i, cell in enumerate(cells):
        if _TABLE_STATUS.search(cell) and i + 3 < len(cells):  # name must not be the last (possibly clipped) cell
            name = _TABLE_DEADLINE_TAIL.sub("", cells[i + 2].replace("**", "")).strip(" -\u2013\u2014:")
            if 4 <= len(name) <= 120 and not re.match(r"^(?:\$|up to\b|\d)", name, re.I):
                return name
            return ""
    return ""

def _clean_seed_name(value: object) -> str:
    """Turn a discovered markdown label into an official programme name."""
    name = _collapsed(value)
    if "|" in name:
        cells = [cell.strip() for cell in name.split("|") if cell.strip()]
        linked = [
            cell for cell in cells
            if re.search(r"(?:\[[^\]]*\]\([^)]*\)|https?://)", cell, re.IGNORECASE)
        ]
        if linked:
            name = linked[0]
        else:
            name = _table_row_name(cells) or name
    name = re.sub(r"!\[[^\]]*\]\([^)]*(?:\)|$)", "", name)
    name = re.sub(r"\[([^\]]+)\]\([^)]*(?:\)|$)", r"\1", name)
    name = re.sub(r"\]\([^)]*(?:\)|$)", "", name)
    name = re.sub(r"https?://\S+", "", name, flags=re.IGNORECASE)
    name = re.sub(r"`", "", name)
    name = name.replace("**", "").replace("__", "")
    emphasis = re.search(r"(?<!\w)([_*])([^_*]+)\1", name)
    if emphasis:
        name = name[:emphasis.start()]
    name = re.sub(r"[*_]", "", name)
    name = re.sub(r"^\s*\d+[.)]?\s+", "", name)
    name = re.sub(r"^\s*#{1,6}\s+", "", name)
    name = re.sub(r"\s+", " ", name).strip(" -–—:;,.)|[")
    name = re.sub(r"\s+\b(?:URL|Link|Website)\s*$", "", name, flags=re.IGNORECASE)
    if name.count("(") > name.count(")"):
        name = name[:name.rfind("(")].rstrip(" -–—:;,.)|[")
    return name


def heal_seed_urls(seeds: Sequence[dict]) -> List[dict]:
    """Seeds whose ``official_url`` carries markdown/punctuation junk, repaired in place of the junk.

    The seed keeps its ``programme_id``/``source_id`` (the id is the row's identity; the clean URL claims it, so
    the old junk row is never served next to a new one). ``dead_strikes`` earned by the junk URL is dropped: a
    clean URL gets a fresh read. When the clean URL already belongs to another seed, the junk seed is dropped.
    """
    healed: List[dict] = []
    for seed in seeds:
        url = seed.get("official_url") if isinstance(seed, dict) else None
        cleaned = clean_url(url) if isinstance(url, str) else url
        if cleaned and cleaned != url:
            seed = dict(seed)
            seed["official_url"] = cleaned
            seed.pop("dead_strikes", None)
            if isinstance(seed.get("allowed_path_hints"), list):
                seed["allowed_path_hints"] = [clean_url(h) if isinstance(h, str) and h else h
                                              for h in seed["allowed_path_hints"]]
        healed.append(seed)
    claimed = {s["official_url"] for s, o in zip(healed, seeds)
               if isinstance(s, dict) and s is o and isinstance(s.get("official_url"), str)}
    out: List[dict] = []
    for seed, original in zip(healed, seeds):
        if seed is not original and seed["official_url"] in claimed:
            continue  # the clean URL is already another seed's
        if seed is not original:
            claimed.add(seed["official_url"])
        out.append(seed)
    return out


# Programme-page URL path rules, shared by pipeline.find_programmes (which re-exports them) and
# core.university_programmes. Moved verbatim from find_programmes.
HACKATHON = re.compile(r"hackathon")
EXCLUDED_SEGMENTS = frozenset({
    "news", "newsroom", "blog", "blogs", "event", "events", "people", "person", "profile", "profiles",
    "staff", "faculty", "team", "login", "signin", "sign-in", "search", "tag", "tags", "category",
    "categories", "feed", "rss", "press", "story", "stories", "article", "articles", "archive",
    "archives", "alumni", "directory", "calendar", "wp-content", "wp-json", "author", "podcast",
    "videos", "video", "drafts", "draft", "resources", "insights", "updates", "media", "publications",
    "newsletter", "newsletters", "stories", "testimonials", "jobs", "careers", "past", "winners", "recipients", "announcements",
    "product-page", "shop", "store", "merch", "post", "posts", "legal", "terms", "privacy", "dashboards", "gala", "venue",
    "registration", "faculty-awards", "roll-of-honour", "rankings", "leads", "experiences", "admin", "template", "templates",
    "handbook", "after-your-award", "reviewer", "reviewers", "collection", "collections", "board", "gifted-blog",
})
NOISE_SUBSTR = re.compile(r"product-page|faculty-awards|roll-of-honou?r|meet-the|after-your-award|gifted-blog|/fellows/")
EXCLUDED_EXT = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|jpe?g|png|gif|svg|webp|zip|mp4|mp3|xml|json|rss|atom|ics)$", re.I)
DATE_PATH = re.compile(r"/(?:19|20)\d{2}/\d{1,2}(?:/|$)|/(?:19|20)\d{2}-\d{2}-\d{2}")
LAST_SEGMENT_NOISE = re.compile(r"^(?:faqs?|fellows|alumni|contact|get-in-touch|about|eligibility|overview|apply)$|blog|reflection|focus|-old$|winners?|recipients?|announce|awarded|congratulat|results?|^page-?\d+$|^\d+$", re.I)
