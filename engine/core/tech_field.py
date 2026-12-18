"""Is a programme row tech? One deterministic rule for every programme category (pure, stdlib only).

The serving default order (owner decision 2026-12-16: "tech first everywhere; within that, the visitor's own
country first, then USA, then global, then India") needs one boolean per programme row. This module is that
boolean's only source: ``export_d1.to_record`` projects it into the ``opportunities.tech`` column and
``reference_doc.index_entry`` into the reference index the site reads. Readers (the API's search and list tools,
the site's Browse and listing pages) own the ordering; ``DEFAULT_REGION_ORDER`` below documents the spec they
mirror. It is an ordering only: nothing is hidden by it.

Evidence, strongest first (``tech_evidence`` returns the verdict and the word that decided it):

1. The category: hackathons and open-source programmes are tech by nature.
2. The programme's name: a specific tech word (``TECH_TERMS``: the shared ``seed_filters.TECH_RELEVANCE_KEYWORDS``
   without its generic words, plus engineering and computing faculty words, as in the award-database reader), an
   upper-case AI / ICT / STEM, or a name-only word (``NAME_TERMS``: tech, technology, developer, open source, ...).
   A generic STEM programme counts as tech.
3. The organiser's name: a known tech organiser (``TECH_ORGS``, also when the programme's name carries it), or a
   specific tech word when the organiser names no non-tech field (an "Institute of Technology" or "of Science"
   alone is not evidence, nor "Academies of Sciences, Engineering, and Medicine").
4. The row's text (summary, eligibility, the official page's description, themes and tracks): a specific tech
   word or upper-case STEM, unless the text opens the programme to any field or names ``MAX_OTHER_FIELDS`` or
   more non-tech fields (a general award that lists engineering among others).
5. The seed's ``tech_ok`` flag (its page passed the tech relevance gate at admission) only together with a weak
   tech word in the name (data, digital, cloud, ...): alone it is not evidence, since that gate also accepts
   generic words such as "research".

The humanities' study of technology ("Science, Technology, and Society", "Science and Technology Studies",
"history of technology") is removed from name, organiser and text before any word is looked for
(``NOT_TECH_PHRASES``).

Plain "science" is never evidence alone ("Faculty of Science", "Science Fellowship"); it counts only through a
technical word next to it ("Computer Science", "Data Science", "Science and Engineering").
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, Optional, Tuple

from core.seed_filters import TECH_RELEVANCE_KEYWORDS

# The serving default order, mirrored by its readers (xlake-frontend mcp/src/order.ts and worker/lib/order.ts):
# tech rows first; then the caller's or visitor's own country when known; then these region tiers (None = no
# country stated, i.e. global or international); then every other country; then the reader's existing order
# (deadline, or relevance with a text query, where tech and region only break ties). An explicit sort or filter
# chosen by the user always wins.
DEFAULT_REGION_ORDER: Tuple[Optional[str], ...] = ("US", None, "IN")

# Words of the shared list that say nothing about the field on their own ("Food Technology", "data protection",
# "national security", "research programme"), as in the award-database reader (core.award_db.GENERIC_TECH_WORDS).
GENERIC_TECH_WORDS = frozenset({"research", "development", "digital", "security", "data", "technology", "tech",
                                "cloud", "compute", "ai", "stem", "developer", "open source", "techmakers"})
FACULTY_WORDS = (
    "computer", "computers", "information technology", "data analytics", "cyber", "mechatronics", "electrical",
    "electronic", "electronics", "mechanical", "aerospace", "aeronautical", "chemical engineering",
    "civil engineering", "geomatics", "mathematical", "maths", "math", "actuarial science", "physics",
    "astrophysics", "geophysics", "astronomy", "nanotechnology", "biomedical engineering", "engineering technology",
    "applied science", "computational", "engineers", "programmers", "semiconductor", "semiconductors",
    "data engineering", "big data", "information security", "network security", "hackathon", "hackathons",
)
TECH_TERMS = tuple(dict.fromkeys(
    tuple(k for k in TECH_RELEVANCE_KEYWORDS if k not in GENERIC_TECH_WORDS) + FACULTY_WORDS))
# In a programme's own name these generic words do name its field ("Women in Tech Scholarship", "Developer
# Student Clubs", "Google Cloud Credits"); in an organiser's name or in page text they do not.
NAME_TERMS = ("tech", "technology", "technologies", "developer", "developers", "open source", "open-source",
              "techmakers", "deep tech", "cloud computing")
# Weak words a seed's tech_ok flag may confirm (never "research" or "development": the admission gate takes those).
TECH_OK_WORDS = ("data", "digital", "cloud", "compute", "security", "ai")
# Organisers whose programmes are tech whatever their name says ("Generation Google Scholarship").
TECH_ORGS = (
    "google", "microsoft", "nvidia", "ibm", "intel", "qualcomm", "github", "mozilla", "linux foundation",
    "major league hacking", "mlh", "openai", "anthropic", "adobe", "cisco", "salesforce", "atlassian",
    "python software foundation", "apache software foundation", "ieee", "acm", "association for computing machinery",
    "numfocus",
)
# Fields outside tech (core.award_db.NON_TECH_FIELDS): text naming several of them describes a general award.
NON_TECH_FIELDS = (
    "arts", "business", "commerce", "law", "nursing", "medicine", "health", "education", "design", "architecture",
    "music", "photography", "humanities", "social work", "social sciences", "agriculture", "forestry", "kinesiology",
    "journalism", "communication", "fine arts", "fashion", "economics", "management", "pharmacy", "dentistry",
    "veterinary", "psychology", "languages", "history", "philosophy", "theology", "sport",
)
MAX_OTHER_FIELDS = 3
# Row categories that are tech by nature (export_d1 / record types: hackathon rows, open-source programmes).
TECH_CATEGORIES = frozenset({"hackathon", "hackathons", "open_source", "open-source"})


def _words(terms: Iterable[str]) -> "re.Pattern[str]":
    alts = "|".join(re.escape(t).replace(r"\ ", r"[\s-]+").replace(r"\-", r"[\s-]+")
                    for t in sorted(set(terms), key=len, reverse=True))
    return re.compile(r"(?<![a-z0-9])(?:{})(?![a-z0-9])".format(alts), re.I)


_TECH = _words(TECH_TERMS)
_NAME = _words(NAME_TERMS)
_TECH_OK = _words(TECH_OK_WORDS)
_ORG = _words(TECH_ORGS)
_NON_TECH = _words(NON_TECH_FIELDS)
# Upper case only, so the Maori word "ai" or a plant's "stem" never count.
_UPPER_NAME = re.compile(r"\b(?:AI|ML|ICT|STEM)\b")
_UPPER_TEXT = re.compile(r"\b(?:ICT|STEM)\b")
_ANY_FIELD = re.compile(
    r"\b(?:any|all)\s+(?:faculty|faculties|programs?|programmes?|disciplines?|fields?(?:\s+of\s+study)?|"
    r"areas?\s+of\s+study|majors?|degrees?|subjects?)\b|\bfield\s*:\s*unrestricted\b|"
    r"\bopen\s+to\s+all\s+(?:undergraduate\s+|graduate\s+)?students\b|\bregardless\s+of\s+(?:major|field|discipline)\b",
    re.I)


# Fields named with tech words that are not tech: the humanities' study of technology.
NOT_TECH_PHRASES = re.compile(r"\b(?:science,?\s+technology,?\s+(?:and|&)\s+society|technology\s+(?:and|&)\s+society|"
                              r"science\s+(?:and|&)\s+technology\s+studies|history\s+of\s+(?:science|technology))\b",
                              re.I)


def _found(rx: "re.Pattern[str]", text: str) -> str:
    m = rx.search(text or "")
    return m.group(0).lower() if m else ""


def tech_evidence(name: str, org: str = "", text: str = "", category: str = "",
                  tech_ok: bool = False) -> Tuple[bool, str]:
    """(is tech, why): the rule in the module docstring. ``why`` is ``category``, ``name:<word>``,
    ``org:<word>``, ``text:<word>``, ``tech_ok:<word>``, or the reason it is not (``none``,
    ``text_any_field``, ``text_general``)."""
    name, org, text = (NOT_TECH_PHRASES.sub(" ", v or "") for v in (name, org, text))
    if (category or "").strip().lower() in TECH_CATEGORIES:
        return True, "category"
    word = _found(_TECH, name) or _found(_NAME, name) or _found(_UPPER_NAME, name) or _found(_ORG, name)
    if word:
        return True, "name:" + word
    # An organiser that also names a field outside tech ("National Academies of Sciences, Engineering, and
    # Medicine") says nothing about this programme's field.
    word = _found(_ORG, org) or ("" if _NON_TECH.search(org) else _found(_TECH, org))
    if word:
        return True, "org:" + word
    word = _found(_TECH, text) or _found(_UPPER_TEXT, text)
    if word:
        if _ANY_FIELD.search(text):
            return False, "text_any_field"
        if len({m.group(0).lower() for m in _NON_TECH.finditer(text)}) >= MAX_OTHER_FIELDS:
            return False, "text_general"
        return True, "text:" + word
    word = _found(_TECH_OK, name) if tech_ok else ""
    if word:
        return True, "tech_ok:" + word
    return False, "none"


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(_text_of(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(_text_of(v) for v in value)
    return ""


# Row fields that hold text about the programme (the summary, the official page's description and eligibility
# as read, stated themes and tracks, the subject words export_d1 indexes).
TEXT_FIELDS = ("summary", "description", "eligibility", "requirements", "themes", "tracks", "topics")


def row_tech(row: Dict[str, Any], std: Optional[Dict[str, Any]] = None) -> bool:
    """``tech_evidence`` for one lake row. ``std`` is its standard row (``rowshape.to_standard``) when the caller
    already has it: its cleaned title, organiser and type are used; else the raw fields."""
    std = std or {}
    name = " ".join(str(v) for v in (std.get("title"), row.get("title"), row.get("programme_name")) if v)
    org = " ".join(str(v) for v in (std.get("org"), row.get("organizer"), row.get("organiser")) if v)
    category = std.get("type") or row.get("record_type") or row.get("category") or ""
    if str(row.get("category") or "").lower() in TECH_CATEGORIES:
        category = row["category"]
    text = " ".join(_text_of(row.get(k)) for k in TEXT_FIELDS)
    return tech_evidence(name, org, text, str(category), row.get("tech_ok") is True)[0]
