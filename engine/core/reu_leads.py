"""NSF REU Site leads: pure logic (no I/O).

NSF's public Award Search API lists the REU Site awards that are active. An award is only a LEAD: it names a
site (title, institution, state, end date) but is not the programme's page, and it has no dates we may serve.
The served page must be the site's own official page, confirmed by ``core.official_link.confirm`` plus an
"REU" check. ``pipeline/reu_leads`` does the fetching and writes the state and seeds; this module only parses,
ranks and judges, so it is unit-tested offline from fixtures.

No personal data is kept: the API returns PI names, emails and phones with every award, and ``parse_awards``
copies only ``award_id, title, institution, state, exp_date`` and public programme URLs found in the abstract.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import official_link as ol

API_URL = "https://api.nsf.gov/services/v1/awards.json"
SEED_ORIGIN = "nsf_reu_lead"
MAX_HINTS = 2
MAX_NAME = 150
# NSF / federal hosts are the funder's, never the programme's own page.
NSF_HOSTS = ("nsf.gov", "research.gov", "grants.gov", "doi.org", "usa.gov")
OFFICIAL_RETRY_DAYS = 30
FETCH_BACKOFF_START_DAYS, FETCH_BACKOFF_MAX_DAYS = 1, 30

_REU_TITLE = re.compile(r"\bREU\s+Sites?\b", re.I)
_REU_PROGRAM = re.compile(r"UNDERGRAD\w*\s+SITES", re.I)
_REU_PAGE = re.compile(r"\bREUs?\b|research\s+experiences?\s+(?:for|in)\s+undergraduates?", re.I)
_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
_TRAIL = ".,;:!?)]}>'\""
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset({"of", "the", "at", "and", "in", "for", "a", "an", "inc", "llc"})
_GENERIC = frozenset({"university", "college", "institute", "school", "state", "technology", "tech", "research",
                      "foundation", "corporation", "system", "campus", "engineering", "experiment", "station",
                      "community", "polytechnic", "science", "sciences"})
_STATE = re.compile(r"^[A-Z]{2}$")


# --------------------------------------------------------------------------- parsing the API response
def _iso(mdy: Any) -> Optional[str]:
    try:
        return datetime.strptime(str(mdy).strip(), "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def clean_institution(name: Any) -> str:
    """'OHIO STATE UNIVERSITY, THE' -> 'The Ohio State University'; all-caps names are title-cased."""
    text = " ".join(str(name or "").split())
    m = re.match(r"^(.*?),\s*the$", text, re.I)
    if m:
        text = "The " + m.group(1)
    if text.removeprefix("The ").isupper():
        text = " ".join(w if w in ("of", "at", "the", "and") else w.capitalize() for w in text.lower().split())
        text = text[:1].upper() + text[1:]
    return text


def site_title(award_title: Any) -> str:
    """The award title without the 'REU Site:' prefix."""
    text = " ".join(str(award_title or "").split())
    text = re.sub(r"^(?:collaborative research\s*:\s*)?REU\s+Sites?\s*[:\-–—]?\s*", "", text, flags=re.I)
    return text.strip()


def is_nsf_host(host: Any) -> bool:
    h = str(host or "").lower()
    return any(h == n or h.endswith("." + n) for n in NSF_HOSTS)


def hint_urls(abstract: Any) -> List[str]:
    """Programme URLs the award abstract names (non-NSF, non-excluded hosts), at most MAX_HINTS. The abstract
    itself is never stored."""
    found: List[str] = []
    for raw in _URL.findall(str(abstract or "")):
        url = ol.clean_url(raw.rstrip(_TRAIL))
        if not url:
            continue
        host = urllib.parse.urlsplit(url).hostname or ""
        if is_nsf_host(host) or ol.is_excluded_host(host) or any(ol.same_url(url, f) for f in found):
            continue
        found.append(url)
        if len(found) >= MAX_HINTS:
            break
    return found


def parse_awards(payload: Any, today: date) -> Tuple[List[Dict[str, Any]], int]:
    """(leads, total_count) from one API response. Raises ValueError on an error or unexpected shape.

    A lead is an award whose title names an 'REU Site' (or whose funding program is the REU sites one) and
    whose end date is on or after ``today``. Only the five lead fields plus hint URLs are kept."""
    response = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(response, dict):
        raise ValueError("unexpected NSF response shape")
    notes = response.get("serviceNotification")
    if notes:
        raise ValueError("NSF API notification: %s" % str(notes)[:200])
    awards = response.get("award")
    if awards is None:
        awards = []
    if not isinstance(awards, list):
        raise ValueError("unexpected NSF award list")
    total = int((response.get("metadata") or {}).get("totalCount") or 0)
    leads: List[Dict[str, Any]] = []
    for award in awards:
        if not isinstance(award, dict):
            continue
        title = " ".join(str(award.get("title") or "").split())
        if not (_REU_TITLE.search(title) or _REU_PROGRAM.search(str(award.get("fundProgramName") or ""))):
            continue
        exp = _iso(award.get("expDate"))
        award_id = str(award.get("id") or "").strip()
        institution = clean_institution(award.get("awardeeName"))
        if not (exp and award_id.isdigit() and institution and site_title(title)) or exp < today.isoformat():
            continue
        state = str(award.get("awardeeStateCode") or "").strip().upper()
        leads.append({"award_id": award_id, "title": title, "institution": institution,
                      "state": state if _STATE.match(state) else "", "exp_date": exp,
                      "hints": hint_urls(award.get("abstractText"))})
    return leads, total


# --------------------------------------------------------------------------- institution -> domain
def _words(text: Any) -> List[str]:
    return _WORD.findall(str(text or "").casefold())


def name_words(institution: Any) -> List[str]:
    return [w for w in _words(institution) if w not in _STOP]


def core_words(institution: Any) -> List[str]:
    """Distinctive institution words (no 'university', 'state', ...); all words when nothing else remains."""
    words = name_words(institution)
    return [w for w in words if w not in _GENERIC] or words


def domain_guesses(institution: Any, limit: int = 5) -> List[str]:
    """Registrable domains an institution's own site may use, most likely first. Guesses only: each is
    verified on its homepage (``homepage_matches``) before use."""
    words = name_words(institution)
    core = core_words(institution)
    if not core:
        return []
    slug = "".join(core)
    names: List[str] = []
    if words and words[0] == "university":
        names.append("u" + slug)
    names.append(slug)
    acronym = "".join(w[0] for w in words)
    if len(acronym) >= 3:
        names.append(acronym)
    if words and words[0] == "university" and len(core) >= 2:
        names.append("u" + "".join(w[0] for w in core))
    if "university" in words or "college" in words:
        names.append(slug + "u")
    out: List[str] = []
    for n in names:
        for tld in ("edu", "org"):
            d = "%s.%s" % (n, tld)
            if d not in out and (tld == "edu" or not ({"university", "college"} & set(words))):
                out.append(d)
    return out[:limit]


def _prefix_hit(token: str, page_words: Iterable[str]) -> bool:
    return any(w == token or (len(token) >= 4 and (w.startswith(token) or token.startswith(w) and len(w) >= 4))
               for w in page_words)


def homepage_matches(institution: Any, page: Any) -> bool:
    """True when a homepage carries every distinctive word of the institution's name."""
    if not isinstance(page, str) or not page.strip():
        return False
    words = set(_words(ol._page_text(page)[:20000]))
    tokens = name_words(institution)  # every word, generic ones too: "University of Rochester" is not RIT
    return bool(tokens) and all(_prefix_hit(t, words) for t in tokens)


def domain_from_hints(hints: Iterable[str], institution: Any) -> Optional[str]:
    """The registrable domain of a hint URL when it is plausibly the institution's own: an .edu name, or a
    name that carries one of the institution's distinctive words."""
    core = core_words(institution)
    for url in hints:
        reg = ol.registrable(url)
        if not reg or is_nsf_host(reg):
            continue
        label = reg.split(".")[0]
        if reg.endswith(".edu") or any(len(t) >= 4 and t in label for t in core):
            return reg
    return None


# --------------------------------------------------------------------------- candidate pages
def _path_tokens(url: str) -> List[str]:
    p = urllib.parse.urlsplit(url)
    return _words(urllib.parse.unquote(p.netloc.split(".")[0] + " " + p.path))


_BAD_PATH = re.compile(r"/(?:news|events?|blog|people|person|profiles?|faculty|staff|calendar|stories|story|"
                       r"press|directory|tag|category|alumni|publications?|wp-content)(?:/|$)", re.I)
# A path segment joining such words ("news-events", "press-releases", "news-and-events") is a story too.
_BAD_SEGMENT = re.compile(r"/(?:[a-z0-9]+-)*(?:news|events?|press|stories|story|blog)(?:-[a-z0-9]+)*(?:/|$)", re.I)
_BAD_EXT = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|jpe?g|png|gif|svg|zip|mp4|xml|json|ics)$", re.I)


def is_bad_path(url: str) -> bool:
    """News, events, people pages and non-HTML files: never a programme's own page."""
    path = urllib.parse.urlsplit(url).path
    return bool(_BAD_EXT.search(url) or _BAD_PATH.search(path) or _BAD_SEGMENT.search(path))


def rank_urls(urls: Iterable[str], title: Any, institution: Any = None, limit: int = 3) -> List[str]:
    """Sitemap URLs most likely to be this site's page: the path must name REU (or 'undergraduate research')
    and carry a distinctive title word; ranked by title-word overlap, then shortest path. Pure, deterministic."""
    tokens = set(ol.title_tokens(site_title(title), institution))
    scored: List[Tuple[int, int, str]] = []
    for url in dict.fromkeys(urls):
        if is_bad_path(url):
            continue
        words = _path_tokens(url)
        if not ({"reu", "reus"} & set(words) or ("undergraduate" in words and "research" in words)):
            continue
        hits = len(tokens & set(words))
        if tokens and hits == 0:
            continue
        scored.append((-hits, len(urllib.parse.urlsplit(url).path), url))
    scored.sort()
    return [u for _, _, u in scored[:limit]]


# --------------------------------------------------------------------------- confirming
def confirm_site(page: Any, lead: Dict[str, Any], url: str, domain: Optional[str] = None,
                 today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Evidence that ``url``'s page is this REU site's own page, else None.

    Needs ``core.official_link.confirm`` on (site title, institution) and the page must itself say REU or
    'Research Experiences for Undergraduates'; the NSF and other funder or aggregator hosts never pass."""
    if is_nsf_host(urllib.parse.urlsplit(str(url)).hostname) or is_bad_path(str(url)):
        return None  # a hint URL from the award abstract can be a news story about the award
    if not isinstance(page, str) or not _REU_PAGE.search(ol._page_text(page)):
        return None
    return ol.confirm(page, site_title(lead.get("title")), lead.get("institution"), url,
                      organiser_domain=domain, today=today)


# --------------------------------------------------------------------------- records and seeds
def next_retry(outcome: str, today: date, previous: Optional[Dict[str, Any]] = None) -> Tuple[str, int]:
    """(retry_after ISO date, fail_count) for a non-confirmed outcome. fetch_failed backs off 1 day doubling
    up to 30; the others retry after 30 days."""
    if outcome != "fetch_failed":
        return (today + timedelta(days=OFFICIAL_RETRY_DAYS)).isoformat(), 0
    fails = int((previous or {}).get("fail_count") or 0) + 1
    days = min(FETCH_BACKOFF_START_DAYS * 2 ** (fails - 1), FETCH_BACKOFF_MAX_DAYS)
    return (today + timedelta(days=days)).isoformat(), fails


def due(record: Optional[Dict[str, Any]], today: date) -> bool:
    """A lead is read when it has no record, or a non-confirmed record whose retry date has come."""
    if not record:
        return True
    if record.get("outcome") == "confirmed":
        return is_bad_path(str(record.get("url") or ""))  # confirmed under an older, looser path rule
    return str(record.get("retry_after") or "") <= today.isoformat()


def seed_for(lead: Dict[str, Any], official: Dict[str, Any]) -> Dict[str, Any]:
    """A finder-style generated seed for a confirmed lead (validates under ``load_generated_seeds``)."""
    url = official["url"]
    p = urllib.parse.urlsplit(url)
    host_slug = re.sub(r"[^a-z0-9]+", "-", (p.hostname or "").lower()).strip("-")[:40]
    name = ("REU Site: " + site_title(lead["title"]))[:MAX_NAME].rstrip()
    return {
        "source_id": "reu-%s" % lead["award_id"],
        "programme_id": "research-reu-%s-%s" % (lead["award_id"], host_slug),
        "programme_name": name,
        "organizer": lead["institution"],
        "official_url": url,
        "allowed_path_hints": [(p.path or "/").strip("/")],
        "check_cadence": "monthly",
        "region_hint": "US",
        "seed_origin": SEED_ORIGIN,
        "source_kind": "official",
        "discovered_from": "nsf_award:%s" % lead["award_id"],
    }


def build_seeds(leads: Iterable[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
    """Seeds for every confirmed lead whose award is still active, one per official URL, sorted. Deterministic."""
    seeds: List[Dict[str, Any]] = []
    seen_urls = set()
    for lead in sorted(leads, key=lambda l: l["award_id"]):
        official = lead.get("official") or {}
        if official.get("outcome") != "confirmed" or not ol.clean_url(official.get("url")) \
                or is_bad_path(official["url"]):
            continue
        if str(lead.get("exp_date") or "") < today.isoformat():
            continue
        parts = urllib.parse.urlsplit(ol.clean_url(official["url"]))
        key = ((parts.hostname or "").removeprefix("www."), parts.path.rstrip("/").lower())
        if key in seen_urls:
            continue
        seen_urls.add(key)
        seeds.append(seed_for(lead, official))
    return sorted(seeds, key=lambda s: s["official_url"])


def drop_is_sharp(previous_active: int, fresh_active: int, ratio: float = 0.5) -> bool:
    """A refresh that returns 0 leads, or fewer than ``ratio`` of the active leads we already hold, is a failure."""
    return fresh_active == 0 or (previous_active >= 10 and fresh_active < previous_active * ratio)
