"""University award databases as scholarship leads: pure logic (no I/O).

Many universities publish a server-rendered award database: a listing (often paged or filtered) that links one
official page per award, and each page says who the award is for ("Awarded to a student entering the Faculty of
Engineering ..."). One reader covers them all, configured by a small registry
(``data/operations/award_databases.json``), never a crawler per site. Per database the registry gives the listing
URL pattern and its pagination, the regex of award links on a listing page, the country and region and the
institution's name (field reference in ``validate_registry``).

Per award page this module takes the award's name (from the page: its h1 or title, or the listing link's text when
the page's own name is generic or inverted) and its eligibility text. Awards in every field are kept (owner decision
2026-12-19); ``tech_evidence`` (engineering, computing, IT, data, maths, physics, cyber, robotics, ...; plain
"science" only together with one of those) is recorded on the verdict as a ranking hint, never a gate. An award is
kept when it is
  (a) for someone the shared audience rule serves (``core.audience``: not a faculty / professor award), and
  (b) open to incoming students (``incoming_verdict``: entering, entrance, commencing, beginning, prospective,
      school leavers, high-school students; applicant cues -- a programme starting on a date, offer holders,
      intending to enrol, having applied to a programme -- when no continuing phrase is named; continuing,
      in-course, returning, second/third/fourth year, currently enrolled, graduating and convocation awards, and
      medals or prizes, are left out).
Every kept award becomes a seed (``seed_origin`` ``award_database``) through the shared ``list_leads.build_seeds``
gate; the scholarship collector reads the page and decides open / closed / unverified from its own words.

Truth rules kept here: the name always comes from the official site (never invented); the seed link is the award's
own page on the institution's site; only the name, the link, the verdict and a short official snippet (emails and
phone numbers removed) are kept; donor or contact blocks are never stored.
"""

from __future__ import annotations

import hashlib
import html as html_module
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from core import audience
from core import list_leads as ll
from core.seed_filters import TECH_RELEVANCE_KEYWORDS

SEED_ORIGIN = "award_database"
CATEGORY = "scholarships"
# Bump when a classifier rule changes: cached verdicts of an older version are read again.
RULES_VERSION = 4  # 2: every field kept (2026-12-19); verdicts of non-tech awards held no name. 3: "entering Part V",
# names ending "Honours". 4: applicant cues (``APPLICANT_CUES``), which can change only a ``no_incoming_signal`` verdict
SNIPPET_MAX = 220
DEFAULT_MAX_PAGES = 20
MAX_INDEX_LISTINGS = 300  # listing pages one index may name (``index_links``)

# --------------------------------------------------------------------------- registry
_REQUIRED = ("id", "institution", "country", "region", "listing", "link")
NAME_SOURCES = ("h1", "title", "link")


def validate_registry(data: Any) -> List[Dict[str, Any]]:
    """The databases of a registry document, each checked; raises ValueError on a bad entry.

    Entry fields: ``id`` (slug), ``institution``, ``country`` (ISO-2), ``region`` (seed ``region_hint``),
    ``listing`` = ``{"urls": [...], "first_page": 0, "max_pages": N}`` (each URL may hold ``{page}``; without it
    the URL is read once; with ``"index": regex`` the ``urls`` are index pages and the links the regex's ``url``
    group matches on them are the listing pages, at most ``max_listings``: awards listed per country or faculty), ``link`` (regex with a named group ``url`` and optionally ``name`` and ``row``),
    optional ``row_skip`` (regex: a link whose ``row`` group matches is not read), ``url_must`` (regex every award
    URL must match), ``name`` (preference order of ``h1`` / ``title`` / ``link``), ``content`` =
    ``{"start": regex, "end": regex}`` (where the award text starts and ends on its page), ``ignore`` (regex of
    text that is no tech evidence on this site, e.g. a faculty named "Engineering and Design") and ``enabled``."""
    if not isinstance(data, dict) or not isinstance(data.get("databases"), list):
        raise ValueError("registry: expected {\"databases\": [...]}")
    seen = set()
    out = []
    for entry in data["databases"]:
        missing = [k for k in _REQUIRED if not entry.get(k)]
        if missing:
            raise ValueError("registry entry {}: missing {}".format(entry.get("id"), missing))
        if entry["id"] in seen or not re.fullmatch(r"[a-z0-9-]+", entry["id"]):
            raise ValueError("registry entry {}: id must be a unique slug".format(entry["id"]))
        seen.add(entry["id"])
        urls = entry["listing"].get("urls")
        if not urls or not all(isinstance(u, str) and u.startswith("https://") for u in urls):
            raise ValueError("registry entry {}: listing.urls must be https URLs".format(entry["id"]))
        if entry["listing"].get("index") and "url" not in re.compile(entry["listing"]["index"]).groupindex:
            raise ValueError("registry entry {}: listing.index needs a (?P<url>...) group".format(entry["id"]))
        link = re.compile(entry["link"], re.S | re.I)
        if "url" not in link.groupindex:
            raise ValueError("registry entry {}: link regex needs a (?P<url>...) group".format(entry["id"]))
        for key in ("row_skip", "url_must", "ignore"):
            if entry.get(key):
                re.compile(entry[key])
        for key in ("start", "end"):
            if (entry.get("content") or {}).get(key):
                re.compile(entry["content"][key])
        if any(src not in NAME_SOURCES for src in entry.get("name") or ()):
            raise ValueError("registry entry {}: name sources are {}".format(entry["id"], NAME_SOURCES))
        out.append(entry)
    return out


def listing_pages(entry: Dict[str, Any], urls: Optional[List[str]] = None) -> List[List[str]]:
    """Per listing URL, the page URLs to read in order (``{page}`` filled from ``first_page``); reading stops early
    at the first page that adds no new award link (``parse_listing``). ``urls`` replaces ``listing.urls`` (the
    listing pages an index named, ``index_links``)."""
    listing = entry["listing"]
    first = int(listing.get("first_page", 0))
    count = int(listing.get("max_pages", DEFAULT_MAX_PAGES))
    pages = []
    for url in listing["urls"] if urls is None else urls:
        pages.append([url.format(page=n) for n in range(first, first + count)] if "{page}" in url else [url])
    return pages


def index_links(html: str, entry: Dict[str, Any], page_url: str) -> List[str]:
    """The listing pages one index page names (``listing.index``: a site that lists its awards per country or
    per faculty, under one index page): the links matching ``listing.index`` (a regex with a ``url`` group), on
    the index page's own host, in page order, each once, at most ``listing.max_listings``."""
    pattern = re.compile(entry["listing"]["index"], re.S | re.I)
    host = ll._host(page_url)
    out: List[str] = []
    for match in pattern.finditer(html or ""):
        url = ll.clean_link(urljoin(page_url, html_module.unescape(match.group("url").strip())))
        if url and ll._host(url) == host and url not in out:
            out.append(url)
    return out[:int(entry["listing"].get("max_listings", MAX_INDEX_LISTINGS))]


def _text(value: Any) -> str:
    return " ".join(html_module.unescape(re.sub(r"<[^>]+>", " ", str(value or ""))).split())


def clean_name(value: Any) -> str:
    """A listing or page name without its database code ("[E1088]") or a lead-in ("Learn more about the", "Funding competition")."""
    name = _text(value)
    name = re.sub(r"\s*\[[A-Z]{0,3}\d{2,6}\]\s*$", "", name)
    name = re.sub(r"^(?:learn more about (?:the )?|view details|read more|funding competition)\s*", "", name, flags=re.I)
    return name.strip(" -|:")[:ll.MAX_NAME]


def parse_listing(html: str, entry: Dict[str, Any], page_url: str) -> List[Dict[str, str]]:
    """Award links of one listing page, in page order: ``{url, name}`` (``name`` is the link's text, may be "").
    A link whose row matches ``row_skip``, that leaves the listing's host or fails ``url_must`` is not kept."""
    link = re.compile(entry["link"], re.S | re.I)
    skip = re.compile(entry["row_skip"], re.S | re.I) if entry.get("row_skip") else None
    must = re.compile(entry["url_must"]) if entry.get("url_must") else None
    host = ll._host(page_url)
    seen, leads = set(), []
    for match in link.finditer(html or ""):
        groups = match.groupdict()
        url = ll.clean_link(urljoin(page_url, html_module.unescape(groups["url"].strip())))
        if not url or ll._host(url) != host or (must and not must.search(url)):
            continue
        if skip and groups.get("row") is not None and skip.search(_text(groups["row"])):
            continue
        key = ll.url_key(url)
        if key in seen:
            continue
        seen.add(key)
        leads.append({"url": url, "name": clean_name(groups.get("name") or "")})
    return leads


# --------------------------------------------------------------------------- one award page
_GENERIC_NAME = re.compile(
    r"^(?:search\b.*|.*\baward search\b.*|awards?|scholarships?(?: and (?:awards|bursaries))?|bursar(?:y|ies)|"
    r"view details|read more|details|award details|scholarship details|find a scholarship|home|page not found|"
    r"undergraduate awards?|graduate awards?|site (?:navigation|search)|404.*)$", re.I)


def is_usable_name(name: str, institution: str = "") -> bool:
    """A name that names one award: not empty, not a generic page heading ("Undergraduate Award Search"), not the
    institution itself and not an inverted catalogue entry ("Grant, Alastair, Jennifer, Scholarship")."""
    name = (name or "").strip()
    if len(name) < 4 or _GENERIC_NAME.match(name):
        return False
    if institution and name.casefold() == institution.casefold():
        return False
    return name.count(",") < 2


def _title_name(html: str, institution: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    title = _text(match.group(1)) if match else ""
    title = re.split(r"\s(?:\||::)\s", title)[0].strip()  # "Name | Site" and "Name :: Site"
    # "Award name – University of X": the last dash segment is dropped only when it names the institution.
    split = re.match(r"(.*)\s[–—-]\s(.*)$", title)
    if split and institution and institution.casefold().split(" ")[-1] in split.group(2).casefold():
        title = split.group(1).strip()
    return clean_name(title)


def _h1_names(html: str) -> List[str]:
    return [clean_name(h) for h in re.findall(r"<h1[^>]*>(.*?)</h1>", html or "", re.S | re.I)]


def award_name(html: str, entry: Dict[str, Any], listing_name: str) -> str:
    """The award's name from the official site, in the registry's preference order (default: h1, title, listing
    link): the first usable one; "" when none is (the award is then not a seed)."""
    institution = entry.get("institution", "")
    for source in entry.get("name") or NAME_SOURCES:
        candidates = {"h1": lambda: _h1_names(html), "title": lambda: [_title_name(html, institution)],
                      "link": lambda: [listing_name]}[source]()
        for name in candidates:
            if is_usable_name(name, institution):
                return name
    return ""


_BLOCK = re.compile(r"<(?:/?(?:p|li|ul|ol|div|h[1-6]|tr|td|th|section|table|dd|dt)|br)\b[^>]*>", re.I)
_DROP = re.compile(r"<(script|style|nav|noscript|svg|form|button|select)\b[^>]*>.*?</\1>", re.S | re.I)
_DEFAULT_END = r"</main>|<footer\b|id=\"footer\""


def award_text(html: str, entry: Dict[str, Any], name: str = "") -> str:
    """The award's own text on its page, one block per line: from the registry's ``content.start`` (default: the
    ``<main>`` element, else the h1 naming the award, else the page) to ``content.end`` (default: the end of
    ``<main>`` or the footer). Scripts, navigation and forms are dropped."""
    html = html or ""
    content = entry.get("content") or {}
    start = 0
    match = re.search(content["start"], html, re.I) if content.get("start") else None
    if match is None:
        match = re.search(r"<main\b", html, re.I)
    if match is None and name:
        match = re.search(r"<h1[^>]*>\s*" + re.escape(html_module.escape(name, quote=False)[:30]), html, re.I)
    if match is not None:
        start = match.start()
    end_match = re.compile(content.get("end") or _DEFAULT_END, re.I).search(html, start + 1)
    segment = html[start:end_match.start() if end_match else len(html)]
    segment = _BLOCK.sub("\n", _DROP.sub(" ", segment))
    lines = [" ".join(html_module.unescape(re.sub(r"<[^>]+>", " ", line)).split()) for line in segment.split("\n")]
    return "\n".join(line for line in lines if line)


# --------------------------------------------------------------------------- the two rules
def _rx(*parts: str) -> "re.Pattern[str]":
    return re.compile("|".join(parts), re.I)


# (a) tech / STEM: the shared page-level list (``seed_filters.TECH_RELEVANCE_KEYWORDS``) without its generic words
# (research, development, digital, security, data, technology, tech, cloud: "Food Technology", an "MBA (Technology
# and Digital Strategy)", "data protection"; "ai" and "stem" count only upper-case, below), plus faculty words.
# Plain "science" counts only when one of these is also named ("Faculty of Science" alone is not enough).
GENERIC_TECH_WORDS = frozenset({"research", "development", "digital", "security", "data", "technology", "tech",
                                "cloud", "compute", "ai", "stem", "developer", "open source", "techmakers"})
FACULTY_WORDS = (
    "computer", "information technology", "data analytics", "cyber", "mechatronics", "electrical", "electronic",
    "electronics", "mechanical", "aerospace", "aeronautical", "chemical engineering", "civil engineering",
    "geomatics", "mathematical", "maths", "math", "actuarial science", "physics", "astrophysics", "geophysics",
    "astronomy", "nanotechnology", "biomedical engineering", "engineering technology", "applied science",
    "computational",
)
TECH_TERMS = tuple(dict.fromkeys(
    tuple(k for k in TECH_RELEVANCE_KEYWORDS if k not in GENERIC_TECH_WORDS) + FACULTY_WORDS))
_TECH = re.compile(r"(?<![a-z0-9])(?:{})(?![a-z0-9])".format(
    "|".join(re.escape(t).replace(r"\ ", r"\s+") for t in sorted(TECH_TERMS, key=len, reverse=True))), re.I)
# Upper-case only, so the Māori word "ai" or a "stem" of a plant never count ("IT" is left out: site menus name
# "IT Services"; "AI" counts only in the award's name: site banners name AI tools).
_TECH_UPPER = re.compile(r"\b(?:ICT|STEM)\b")
_TECH_UPPER_NAME = re.compile(r"\b(?:AI|ICT|STEM)\b")
# Fields outside tech: an award whose text names several of them is a general award that lists tech among others.
NON_TECH_FIELDS = (
    "arts", "business", "commerce", "law", "nursing", "medicine", "health", "education", "design", "architecture",
    "music", "photography", "humanities", "social work", "social sciences", "agriculture", "forestry", "kinesiology",
    "journalism", "communication", "fine arts", "fashion", "economics", "management", "pharmacy", "dentistry",
    "veterinary", "psychology", "languages", "history", "philosophy", "theology", "sport",
)
_NON_TECH = re.compile(r"(?<![a-z0-9])(?:{})(?![a-z0-9])".format(
    "|".join(re.escape(t).replace(r"\ ", r"\s+") for t in NON_TECH_FIELDS)), re.I)
MAX_OTHER_FIELDS = 3
# Names that hold a tech word but say nothing about the award's field.
_NOT_EVIDENCE = _rx(r"\bbureau\s+of\s+statistics\b", r"\bstatistical\s+areas?\b", r"\bstatistics\s+canada\b",
                    r"\binformation\s+technology\s+services\b")
# A tech word in the text is evidence only in a sentence about study ("a student entering the Faculty of
# Engineering"), not in one about a statistics bureau or a contact office.
_STUDY_CONTEXT = _rx(r"\b(?:degrees?|programs?|programmes?|facult(?:y|ies)|schools?|departments?|major(?:s|ing)?|"
                     r"stud(?:y|ying|ies|ents?)|disciplines?|bachelor|master'?s?|ph\.?d|doctoral|enrol\w*|courses?|"
                     r"fields?|areas?\s+of\s+study)\b")
# The award is for any field: a tech word on the page is then one option among many, not the award's subject.
_ANY_FIELD = _rx(r"\b(?:any|all)\s+(?:faculty|faculties|programs?|programmes?|disciplines?|fields?(?:\s+of\s+study)?|"
                 r"areas?\s+of\s+study|majors?|degrees?)\b",
                 r"\bfaculty\s*:\s*(?:any|all|unrestricted)\b", r"\bfield\s*:\s*unrestricted\b",
                 r"\bmost\s+undergraduate\s+degree\s+programs?\b", r"\bopen\s+to\s+all\s+(?:undergraduate\s+)?students\b")


def tech_evidence(name: str, text: str, institution: str = "") -> Tuple[bool, str]:
    """(is tech/STEM, the word that says so or why not). The institution's own name is ignored ("University of
    Technology Sydney"). A tech word in the award's name always counts; one only in the text does not when the
    text opens the award to any field or names ``MAX_OTHER_FIELDS`` or more other fields (``any_field``)."""
    def strip(value: str) -> str:
        value = _NOT_EVIDENCE.sub(" ", value or "")
        return re.sub(re.escape(institution), " ", value, flags=re.I) if institution else value
    name, text = strip(name), strip(text)
    match = _TECH.search(name) or _TECH_UPPER_NAME.search(name)
    if match:
        return True, match.group(0).lower()
    study = "\n".join(line for line in _SENTENCE.split(text) if _STUDY_CONTEXT.search(line))
    match = _TECH.search(study) or _TECH_UPPER.search(study)
    if not match:
        return False, "not_tech"
    others = {m.group(0).casefold() for m in _NON_TECH.finditer(study)}
    if _ANY_FIELD.search(text) or len(others) >= MAX_OTHER_FIELDS:
        return False, "any_field"
    return True, match.group(0).lower()


# (b) open to incoming students.
# Phrases that hold an incoming word but name a later year or a date are removed before the positive rules run.
_NEUTRAL = _rx(
    r"\byear\s+entering\s*:\s*(?!1st\b|first\b)\S+",
    r"\b(?:entering|beginning|commencing|starting)\s+(?:\w+\s+){0,3}?(?:second|third|fourth|fifth|final|senior|upper|"
    r"2nd|3rd|4th|5th)(?:[- ]?(?:year|level))?\b",
    r"\b(?:entering|beginning|commencing|starting)\s+(?:their\s+|the\s+|into\s+)?(?:year|level)\s+[2-5]\b",
    r"\b(?:entering|beginning|commencing|starting)\s+(?:their\s+|an?\s+|the\s+)?(?:[\w-]+\s+)?honou?rs\s+"
    r"(?:year|studies|study|program|programme|degree)\b",
    r"\bcommencing\s+honou?rs\b",
    r"\b(?:entering|beginning|commencing|starting)\s+(?:[\w-]+\s+){0,5}?part\s+(?:ii|iii|iv|v|vi)\b",
    r"\bsince\s+(?:beginning|starting|entering|commencing)\b",
    r"\brecipients?\s+commencing\b", r"\bunless\s+(?:\w+\s+)?commencing\b",
    r"\bcomplet\w*\s+(?:\w+\s+){0,8}?(?:first|1st)[- ]year\b", r"\brequirements\s+for\s+(?:the\s+)?(?:first|1st)[- ]year\b",
    r"\bcurrently\s+enrol\w*\s+in\s+(?:the\s+)?(?:first|1st)[- ]year\b",
    r"\b(?:payments?|instalments?|tenure|appointment)\s+(?:\w+\s+)?commencing\b",
    r"\bbeginning\s+of\s+(?:the|each|their|his|her|a|an)\b",
    r"\b(?:commencing|beginning|starting)\s+(?:in|on|from)\s+(?:the\s+)?(?:fall|winter|spring|summer|autumn|"
    r"january|february|march|april|may|june|july|august|september|october|november|december|\d{4})\b",
    r"\b(?:upon|on|after)\s+(?:the\s+)?complet\w*\s+of\s+(?:their\s+|the\s+)?(?:first|1st)[- ]year\b",
    r"\b(?:complet\w*|finish\w*|end\s+of)\s+(?:their\s+|the\s+|his\s+or\s+her\s+)?(?:first|1st)[- ]year\b",
)
# Each rule has a name so its tests and the stored verdict say which one decided.
STRONG_INCOMING = (
    ("entering", _rx(r"(?<!re-)\bentering\b")),
    ("entrance", _rx(r"\bentrance\b")),
    ("commencing", _rx(r"\bcommencing\b")),
    ("incoming", _rx(r"\bincoming\b")),
    ("prospective", _rx(r"\bprospective\b")),
    ("beginning", _rx(r"\bbeginning\s+(?:their|an?|full[- ]time|first[- ]year|undergraduate|university|"
                      r"post-?secondary|studies|study|a\s+degree)\b")),
    ("starting", _rx(r"\bstarting\s+(?:their\s+|an?\s+)?(?:first[- ]year|undergraduate|university|degree|studies)\b")),
    ("new_students", _rx(r"\bnew(?!\s+(?:brunswick|zealand|south\s+wales|york|jersey|mexico|hampshire|england|"
                         r"caledonia|delhi|territories|guinea)\b)(?:ly[- ]admitted)?\s+(?:[\w'’]+\s+){0,2}?students?\b")),
    ("school_leaver", _rx(r"\bschool[- ]leavers?\b")),
    ("from_high_school", _rx(r"\b(?:directly|straight)\s+from\s+(?:high|secondary)\s+school\b",
                             r"\bgraduating\s+from\s+(?:a\s+)?(?:high|secondary)\s+school\b",
                             r"\b(?:high|secondary)\s+school\s+(?:graduates?|students?|leavers?|seniors?)\b")),
    ("final_school_year", _rx(r"\b(?:grade|year)\s+1[23]\b")),
    ("first_time", _rx(r"\bfirst[- ]time\s+(?:undergraduate|university|full[- ]time|post-?secondary)\b")),
    ("year_entering_first", _rx(r"\byear\s+entering\s*:\s*(?:1st|first)\b")),
    ("first_year_enrolment", _rx(r"\b(?:enrol(?:l?ing|led|s)?|entry)\s+(?:in|into|to)\s+(?:the\s+|their\s+)?(?:first|1st)[- ]year\s+of\b",
                                 r"\bentry[- ]level\s+(?:undergraduate|scholarships?|awards?|students?|degrees?)\b")),
)
WEAK_INCOMING = (
    ("first_year", _rx(r"\b(?:first|1st)[- ]year\s+(?:\w+\s+){0,2}?(?:students?|entrants?|entry)\b",
                       r"\b(?:first|1st)\s+year\s+of\s+(?:an?|the|their)\b")),
)
# Applicant cues (2026-12-19): neutral wording that names someone not yet enrolled without an incoming word -- a
# programme starting on a date ("programmes commencing in October 2027"), an offer of a place ("offer holders",
# "an unconditional offer of admission"), intending to enrol, having applied to a programme. Read on the page's own
# words (the neutral list drops "commencing in September" for payments and tenure, so a study noun must name what
# starts), and weak: an award whose page also names continuing, current, later-year or graduating students stays out.
_WHEN = (r"(?:(?:the\s+)?(?:fall|winter|spring|summer|autumn)\s+(?:term\s+|semester\s+|session\s+)?(?:of\s+)?20\d\d|"
         r"(?:january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|sept?|"
         r"oct|nov|dec)\.?,?\s+20\d\d|(?:the\s+)?20\d\d(?:\s*[/–-]\s*\d{2,4})?|(?:semester|trimester|term)\s+[1-3],?\s+20\d\d)")
APPLICANT_CUES = (
    ("programme_starting", _rx(r"\b(?:programmes?|programs?|courses?|degrees?|stud(?:y|ies)|entry|intake)\s+"
                               r"(?:[\w'’]+\s+){0,2}?(?:commencing|starting|beginning)\s+(?:in\s+|on\s+|from\s+)?" + _WHEN)),
    ("offer_holder", _rx(r"\boffer[- ]holders?\b", r"\b(?:conditional|unconditional|firm|confirmed)\s+offer\b",
                         r"\boffer\s+of\s+(?:a\s+)?(?:place|admission|study)\b", r"\boffer\s+to\s+study\b")),
    ("intending_to_enrol", _rx(r"\bintend(?:s|ing)?\s+to\s+(?:enrol|enroll|study|commence|start|begin|undertake)\b")),
    ("applied_to_programme", _rx(r"\b(?:have|has|having)\s+applied\s+(?:to|for)\s+(?:study\b|admission\b|(?:an?|the)\s+"
                                 r"(?:[\w'’:()-]+\s+){0,7}?(?:programmes?|programs?|courses?|degrees?)\b)")),
)
CONTINUING = (
    ("continuing", _rx(r"\bcontinuing\b")),
    ("in_course", _rx(r"\bin[- ]course\b")),
    ("returning", _rx(r"\breturning\b")),
    ("later_year", _rx(r"\b(?:second|third|fourth|fifth|final|2nd|3rd|4th|5th)[- ]year\b", r"\byear\s+[2-5]\b",
                       r"\bhonou?rs\s+(?:year|studies|study)\b", r"\bpart\s+(?:ii|iii|iv|v|vi)\b",
                       r"\byear\s+entering\s*:\s*(?:2nd|3rd|4th|5th|final|graduating)\b")),
    ("currently_enrolled", _rx(r"\bcurrently\s+(?:enrolled|registered|studying)\b")),
    ("graduating", _rx(r"\bgraduating\b(?!\s+from\s+(?:a\s+)?(?:high|secondary)\s+school)")),
    ("convocation", _rx(r"\bconvocation\b")),
    ("ranking", _rx(r"\bhighest\s+(?:standing|average|gpa|grade|mark|cumulative)\b")),
)
_PRIZE_NAME = _rx(r"\b(?:medal|medallion|prize)s?\b")
# An honours-year award (the final undergraduate year in Australia and New Zealand), named so.
_HONOURS_NAME = _rx(r"\bhonou?rs\s+(?:year\s+)?(?:awards?|scholarships?|year)\b", r"\bhonou?rs\s*$")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])|\n")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"\+?\d[\d ()-]{7,}\d")


def _first(rules: Iterable[Tuple[str, "re.Pattern[str]"]], text: str) -> Optional[Tuple[str, "re.Match[str]"]]:
    for rule, pattern in rules:
        match = pattern.search(text)
        if match:
            return rule, match
    return None


def snippet(text: str, needle: str, neutral: bool = True) -> str:
    """The first sentence of ``text`` that holds ``needle`` outside a neutralised phrase ("recipients commencing"),
    at most ``SNIPPET_MAX`` characters, emails and phones removed. ``neutral=False`` looks in the sentence as written
    (an applicant cue is read on the page's own words)."""
    for sentence in _SENTENCE.split(text or ""):
        if needle and needle.casefold() in (_NEUTRAL.sub(" ", sentence) if neutral else sentence).casefold():
            short = _PHONE.sub("", _EMAIL.sub("", sentence)).strip()
            if len(short) > SNIPPET_MAX:
                at = max(0, short.casefold().find(needle.casefold()) - 60)
                short = ("..." if at else "") + short[at:at + SNIPPET_MAX - 6].rstrip() + "..."
            return " ".join(short.split())
    return ""


def incoming_verdict(name: str, text: str) -> Tuple[bool, str, str]:
    """(open to incoming students, the rule that decided, the official sentence behind it).

    A medal or prize is not an award one applies for (``prize``); an honours-year award is for a final year
    (``honours_year``). Phrases that name a later year or a date
    ("entering third year", "Year entering: 2nd", "beginning of the term") are removed first. Then a strong
    incoming phrase keeps the award even when continuing students are named too ("entering or continuing");
    a weak one ("first-year students") keeps it only when no continuing rule matches; otherwise the first
    continuing rule (or ``no_incoming_signal``) says why it is left out."""
    if _PRIZE_NAME.search(name or ""):
        return False, "prize", ""
    if _HONOURS_NAME.search(name or ""):
        return False, "honours_year", ""
    original = "\n".join(filter(None, (name, text)))
    neutral = _NEUTRAL.sub(" ", original)
    strong = _first(STRONG_INCOMING, neutral)
    if strong:
        return True, strong[0], snippet(original, strong[1].group(0))
    continuing = _first(CONTINUING, original)
    weak = _first(WEAK_INCOMING, neutral)
    cue = None if weak else _first(APPLICANT_CUES, original)
    if weak and not continuing:
        return True, weak[0], snippet(original, weak[1].group(0))
    if cue and not continuing:
        return True, cue[0], snippet(original, cue[1].group(0), neutral=False)
    if continuing:
        return False, continuing[0], snippet(original, continuing[1].group(0))
    return False, "no_incoming_signal", ""


_NOT_FOUND = re.compile(r"\b(?:404|page not found|page cannot be found|no longer available)\b", re.I)


def is_missing_page(html: str) -> bool:
    """A "page not found" page served with status 200 (a soft 404): its title or h1 says so."""
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    heads = [_text(match.group(1)) if match else ""] + _h1_names(html)
    return any(_NOT_FOUND.search(h) for h in heads)


def judge(html: str, entry: Dict[str, Any], listing_name: str) -> Dict[str, Any]:
    """The cached verdict of one award page: ``{name, tech, tech_word, incoming, rule, snippet, rules}``. Only the
    name, the verdict and one short official sentence are kept, never the page's text. A soft 404 has no name and
    the rule ``page_missing``."""
    if is_missing_page(html):
        return {"name": "", "tech": False, "tech_word": "", "incoming": False, "rule": "page_missing",
                "snippet": "", "rules": RULES_VERSION}
    name = award_name(html, entry, listing_name)
    text = award_text(html, entry, name)
    tech_text = re.sub(entry["ignore"], " ", text, flags=re.I) if entry.get("ignore") else text
    tech, tech_word = tech_evidence(name, tech_text, entry.get("institution", ""))
    incoming, rule, quote = incoming_verdict(name, text)
    return {"name": name, "tech": tech, "tech_word": tech_word, "incoming": incoming, "rule": rule,
            "snippet": quote, "rules": RULES_VERSION}


# --------------------------------------------------------------------------- seeds
def name_key(name: str) -> str:
    """A programme name compared without case or punctuation."""
    return re.sub(r"[^a-z0-9]+", " ", (name or "").casefold()).strip()


def award_key(url: str) -> str:
    return hashlib.sha1(ll.url_key(url).encode("utf-8")).hexdigest()[:8]


def url_year(url: str) -> int:
    """The latest year (2000-2099) the URL's path names ("...-20272028.php" -> 2028, "...-2027.html" -> 2027),
    else 0. A run of 4 or 8 digits in a named path segment is read as one or two years; other numbers and
    all-digit segments (database ids such as "/id/2010") are not years."""
    years = []
    named = " ".join(seg for seg in urlsplit(url or "").path.split("/") if not seg.isdigit())
    for run in re.findall(r"\d+", named):
        if len(run) in (4, 8):
            years += [int(run[k:k + 4]) for k in range(0, len(run), 4) if run[k:k + 2] == "20"]
    return max(years, default=0)


def award_seed(entry: Dict[str, Any], url: str, name: str) -> Dict[str, Any]:
    sid = "{}-list-award-{}-{}-{}".format(CATEGORY, entry["id"], ll.slug(name, 40), award_key(url))
    return {
        "source_id": sid, "programme_id": sid, "programme_name": name[:ll.MAX_NAME],
        "organizer": entry["institution"][:ll.MAX_NAME], "official_url": url,
        "allowed_path_hints": [urlsplit(url).path.strip("/")], "check_cadence": "monthly",
        "region_hint": entry["region"], "seed_origin": SEED_ORIGIN, "source_kind": "official",
        "discovered_from": "award_database:{}".format(entry["id"]),
        # kept awards are open to incoming students of this one institution (``incoming_verdict``)
        "scope": audience.SCOPE_INSTITUTION_ENTRANTS,
    }


# A page named without an award noun is a hub ("International and EU students"), not one award.
AWARD_NOUN = re.compile(r"\b(?:scholarships?|awards?|bursar(?:y|ies)|studentships?|grants?|fellowships?|funds?|"
                        r"prizes?|exhibitions?|stipends?|scholars?|programmes?|programs?)\b", re.I)


def route(lead: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """(category, reason) of one award lead from its cached verdict."""
    verdict = lead.get("verdict")
    if not verdict:
        return None, "page_unread"
    if verdict.get("rule") == "page_missing":
        return None, "page_missing"
    if not verdict.get("incoming"):
        return None, "not_incoming:" + verdict.get("rule", "")
    if not verdict.get("name"):
        return None, "no_name"
    who = audience.classify(verdict["name"], verdict.get("snippet"), None, CATEGORY)
    if who.hidden:
        return None, "audience_" + who.kind
    if not AWARD_NOUN.search(verdict["name"]):
        return None, "not_an_award"
    return CATEGORY, "ok"


def still_fresh(record: Dict[str, Any]) -> bool:
    """A verdict cached under an older rules version that the current rules cannot change, so it is not read again
    before its age runs out: version 4 only added applicant cues, which can turn only a version-3
    ``no_incoming_signal`` verdict into a kept award."""
    return record.get("rules") == 3 and record.get("rule") not in (None, "no_incoming_signal")


def stored_verdict(verdict: Dict[str, Any]) -> Dict[str, Any]:
    """What the run state keeps of a verdict: all of it for a kept award, only the decision for one left out (the
    state stays small; a left-out award needs no name or quote)."""
    if verdict.get("incoming"):
        return dict(verdict)
    return {k: verdict[k] for k in ("tech", "tech_word", "incoming", "rule", "rules") if k in verdict}


def seeds_for(leads: Iterable[Dict[str, Any]], entries: Dict[str, Dict[str, Any]]
              ) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """Seeds and skip reasons for award leads ``{id, db, url, verdict}`` through the shared gate (``build_seeds``).
    A name another kept award of the same institution already carries is left out (``same_name``)."""
    names = set()
    # Of two pages with one name (a database that keeps last year's page next to this year's), the page of the
    # latest academic year named in its URL is the seed.
    leads = [dict(lead, id=str(n)) for n, lead in enumerate(sorted(
        leads, key=lambda lead: (-url_year(lead.get("url", "")), int(lead["id"]))))]

    def resolve(lead: Dict[str, Any], category: str) -> Tuple[Optional[Dict[str, Any]], str]:
        entry = entries[lead["db"]]
        key = (lead["db"], lead["verdict"]["name"].casefold())
        if key in names:
            return None, "same_name"
        names.add(key)
        return award_seed(entry, lead["url"], lead["verdict"]["name"]), "ok"
    return ll.build_seeds(leads, route, resolve)
