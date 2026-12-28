"""What an official page is about, and whether that is the row's programme (pure, no I/O).

A good read of a row's official page records the page's own headline on the row::

    page_subject = {"title": <first <title>>, "h1": <first <h1>>,
                    "final_url": <URL after redirects, only when it differs>}

``capture(html, final_url, official_url)`` builds it (``categories.programme_core``
stores it on every record parsed from the seed page; a failed or blocked read writes
nothing, so the last good read stands).

``mismatch(row)`` is the serving rule: the official page is about a DIFFERENTLY named
programme, so its facts (dates, link, funding, eligibility) are that programme's, not
the row's. Example: the "Atlas Corps" row whose official URL now redirects to Cultural
Vistas' "RFG Global Governance Leadership Lab" page. All of these must hold:

* the row is not hand-verified and not an official-listing row (a listing page names
  many schemes) and it carries a ``page_subject`` with a title or h1;
* no distinctive word of the row's programme name (``name_words``: the name without
  generic programme nouns) appears, exactly or as a one-edit typo, in the title, the
  h1, or the final URL's host label or path; nor does the name's acronym (or an
  acronym in the name) match the initials of the headline;
* the official URL's path does not name the programme (a path named after it, like
  ``/mitchellscholarship`` or ``/finances/holland-scholarship``, means a different
  headline there is a rename: "The US-Ireland Alliance Scholarship", "NL Scholarship");
* the page's headline names another programme (``names_other_programme``): the h1
  when it has a programme noun, else the title's first segment (split at ``|``,
  `` - ``, ``:``; the rest of a title is the site name) has a programme noun
  (fellowship, lab, scholarship ...) right after a word that is neither generic nor
  the organiser's ("Leadership Lab", "Presidential Scholarship"), and no site or
  organisation word (university, office, portal, sign in ...). So "Fellowships &
  Funding", "Scholarship Search", "Montana State University Scholarships" or
  "Welcome!" name nothing.

Precision over recall: a missed mismatch keeps a wrong row served until a person
sees it; a false one hides a good row. Every condition above leans to keeping.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from core import name_match
from core.opportunity_text import _clean_quote
from core.serving_quality import org_name_title, title_gate

REASON = "page_about_other_programme"
FIELD = "page_subject"
_MAX = 200

# Programme nouns: a headline segment with one of these names a programme.
_PROGRAMME_NOUNS = frozenset(name_match.tokens(
    "fellowship fellows scholarship scholars internship interns program programme lab laboratory "
    "award grant prize academy residency studentship bursary initiative challenge competition "
    "bootcamp accelerator incubator camp olympiad hackathon"))
# A headline segment with one of these is a site or organisation name, not a programme
# ("Montana State University Scholarships", "Office of Scholarships & Financial Aid").
_SITE_WORDS = frozenset(name_match.tokens(
    "university college school institute department office ministry consortium system portal "
    "centre center faculty sign login error"))
# Words that never distinguish one programme from another.
_GENERIC = _PROGRAMME_NOUNS | frozenset(name_match.tokens(
    "research summer winter spring undergraduate graduate postgraduate doctoral phd master student "
    "students global international national annual official home homepage welcome about apply "
    "application applications opportunity opportunities overview our your new news program "
    "foundation university institute college centre center trust society council organisation "
    "organization office department scheme funding support career careers join learn more page "
    "site website portal information details faq year training find search browse explore view "
    "all list catalog start youth available result current upcoming featured other"))
_SPLIT = re.compile(r"\s+[|–—-]\s+|\s*\|\s*|:\s+|\s+·\s+")


class Headings(HTMLParser):
    """The first <title> and the first <h1> of a page (text, quote-cleaned)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.h1 = ""
        self._capture = None
        self._buffer: List[str] = []

    def handle_starttag(self, tag, attrs):
        lowered = tag.lower()
        if self._capture is None and ((lowered == "title" and not self.title) or (lowered == "h1" and not self.h1)):
            self._capture = lowered
            self._buffer = []

    def handle_endtag(self, tag):
        if self._capture == tag.lower():
            self.finish()

    def handle_data(self, data):
        if self._capture is not None:
            self._buffer.append(data)

    def finish(self):
        if self._capture:
            setattr(self, self._capture, _clean_quote(" ".join(self._buffer)))
            self._capture = None
            self._buffer = []


def headings(html: str) -> Tuple[str, str]:
    """(title, h1) of ``html``; empty strings when absent or unparsable."""
    parser = Headings()
    try:
        parser.feed(html or "")
        parser.close()
    except (TypeError, ValueError):
        pass
    parser.finish()
    return parser.title, parser.h1


_CALL_TO_ACTION = re.compile(
    r"^(?:apply|become|join|learn|get|why|how|what|about|welcome|meet|explore|browse|search|find|see|view|start|sign|register)\b", re.I)
_NAME_MAX = 80


def name_from_headings(title: str, h1: str) -> Optional[str]:
    """The programme's own name from a page's h1 / <title> segments, or None.

    For a seed whose name is generic ("Apply / details", "Overview": link text from a hub). The h1 is tried first,
    then each <title> segment ("Become a Fellow | Horizon Fellowship" -> "Horizon Fellowship"). A segment counts
    only when it passes the serving title gate, names a programme (a programme noun), is not a site or
    organisation name and is not a call to action. None when no heading does: the generic name then stays and
    the serving gate withholds it, never an invented name.
    """
    for segment in [h1] + _SPLIT.split(title or ""):
        name = re.sub(r"\s+", " ", segment or "").strip(" .:-–—|")
        if not (4 <= len(name) <= _NAME_MAX) or title_gate(name) or _CALL_TO_ACTION.match(name):
            continue
        words = set(name_match.tokens(name))
        if words & _PROGRAMME_NOUNS and not words & _SITE_WORDS:
            return name
    return None


def needs_name(name: object, org: object = None, url: object = None) -> bool:
    """Is ``name`` no programme name at all: generic link text ("Apply / details"), a link's URL or only the
    organisation's name ("Cornell", a hub's link text for cs.cornell.edu)?"""
    return name_is_link_text(name) or org_name_title(name, org, url)


def name_is_link_text(name: object) -> bool:
    """Generic link text ("Apply / details") or a link's URL with a path ("www.training.nih.gov/programs/ugsp")
    taken as the name. A bare domain ("Research.gov", "100X.VC") is a site's own brand, not link text."""
    gate = title_gate(name)
    return gate == "generic_title" or (gate == "title_is_url" and "/" in str(name or "").strip().rstrip("/"))


def name_for_generic_seed(name: object, html: str, org: object = None, url: object = None) -> str:
    """``name`` unchanged unless it names no programme (``needs_name``) and the page's
    headings name the programme; never an invented name."""
    current = str(name or "")
    if not needs_name(current, org, url):
        return current
    return name_from_headings(*headings(html)) or current


def stored_name(row: Dict) -> Optional[str]:
    """The programme's name from the headings a good read of its official page stored
    (``page_subject``), or None. Not from a page reached by a redirect (``final_url``): that
    page may be another programme's."""
    ps = row.get(FIELD)
    if not isinstance(ps, dict) or ps.get("final_url"):
        return None
    return name_from_headings(str(ps.get("title") or ""), str(ps.get("h1") or ""))


def _url_key(url: object) -> str:
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    host = (parts.hostname or "").casefold()
    host = host[4:] if host.startswith("www.") else host
    return host + (parts.path or "/").rstrip("/")


def capture(html: str, final_url: Optional[str], official_url: Optional[str]) -> Optional[Dict]:
    """The ``page_subject`` record of a good read, or None when the page has no title or h1."""
    title, h1 = headings(html)
    if not (title or h1):
        return None
    out = {"title": title[:_MAX], "h1": h1[:_MAX]}
    if final_url and _url_key(final_url) != _url_key(official_url):
        out["final_url"] = str(final_url)
    return out


def name_words(name: object) -> List[str]:
    """Distinctive words of a programme name (generic programme nouns dropped)."""
    return [w for w in name_match.tokens(name) if w not in _GENERIC]


def _acronyms(name: str) -> List[str]:
    """Acronyms the name gives: in brackets or all-caps words ("SURF", "RFG"), and its own initials."""
    found = [w.casefold() for w in re.findall(r"\b[A-Z][A-Z0-9&]{1,7}\b", name)]
    own = name_match.initials(re.sub(r"\([^)]*\)", " ", name))
    if len(own) >= 3:
        found.append(own)
    return [a for a in found if len(a) >= 2]


def _url_words(url: object) -> List[str]:
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return []
    host = (parts.hostname or "").casefold()
    labels = [x for x in host.split(".") if x and x != "www"]
    return name_match.tokens(" ".join(labels[:-1]) + " " + (parts.path or "").replace("-", " ").replace("_", " "))


def _path_names(name: str, url: object) -> bool:
    """The URL's path (not its host) has a distinctive word of the name, or two of its words run together."""
    try:
        path = urlsplit(str(url or "").strip()).path or ""
    except ValueError:
        return False
    words = name_words(name)
    pool = name_match.tokens(path.replace("-", " ").replace("_", " "))
    return bool(words) and (any(_word_match(w, p) for w in words for p in pool)
                            or bool(set(_joined(name_match.tokens(name))) & set(pool)))


_MIN_STEM = 6


def _word_match(w: str, p: str) -> bool:
    """``name_match.same_word``, or a stem: the shorter word (6+ letters) starts the longer one
    ("postdoc" ~ "postdoctoral"). Page checks only; a missed mismatch keeps a row served."""
    if name_match.same_word(w, p):
        return True
    short, long_ = (w, p) if len(w) <= len(p) else (p, w)
    return len(short) >= _MIN_STEM and long_.startswith(short)


def _joined(words: List[str]) -> List[str]:
    return [a + b for a, b in zip(words, words[1:])]


def names_row(name: str, subject: Dict) -> bool:
    """The headline or the final URL names the row's programme (a distinctive word or an acronym)."""
    words = name_words(name)
    head = " ".join(str(subject.get(k) or "") for k in ("title", "h1"))
    pool = name_match.tokens(head) + _url_words(subject.get("final_url"))
    if words and any(_word_match(w, p) for w in words for p in pool):
        return True
    # Run-together forms: "Golden Key" ~ "GoldenKey", "Atlas Corps" ~ "atlascorps".
    if words and (set(_joined(name_match.tokens(name))) & set(pool) or set(words) & set(_joined(pool))):
        return True
    head_words = set(name_match.tokens(head))
    head_initials = " ".join(name_match.initials(seg) for seg in _SPLIT.split(head))
    initials = head_initials.split()
    for acronym in _acronyms(name):
        if acronym in head_words or (len(acronym) >= 3 and acronym in head_initials):
            return True
        if len(acronym) >= 3 and any(w.startswith(acronym) for w in head_words):
            return True  # "IIT" in "IITB Internship"
        if len(acronym) >= 5 and any(name_match.same_word(acronym, i) for i in initials):
            return True  # "YSEALI" ~ "Young Southeast Asian Leaders Initiative"
    # A name made only of generic words ("Summer Research Program") cannot be judged.
    return not words


def _subject_segments(subject: Dict) -> List[str]:
    """The headline that says what the page is about: the h1 when it has a programme noun,
    else the first segment of the title (the rest of a title is usually the site name)."""
    h1 = str(subject.get("h1") or "")
    if any(w in _PROGRAMME_NOUNS for w in name_match.tokens(h1)):
        return [seg for seg in _SPLIT.split(h1) if seg]
    title = [seg for seg in _SPLIT.split(str(subject.get("title") or "")) if seg]
    return title[:1]


def names_other_programme(subject: Dict, organiser: object = "") -> bool:
    """The page's headline (``_subject_segments``) names a programme: a segment with no
    site/organisation word where a programme noun follows a word that is neither generic nor
    the organiser's."""
    org = set(name_match.tokens(organiser))
    for segment in _subject_segments(subject):
        words = name_match.tokens(segment)
        if not any(w in _PROGRAMME_NOUNS for w in words) or any(w in _SITE_WORDS for w in words):
            continue
        # A name stands right before a programme noun: "Presidential Scholarship",
        # "Leadership Lab", "GWI Scholars Program"; not "Scholarship Search" or "Program Catalog".
        if any(w in _PROGRAMME_NOUNS and i and words[i - 1] not in _GENERIC and words[i - 1] not in org
               and not words[i - 1].isdigit() for i, w in enumerate(words)):
            return True
    return False


_ERROR_PAGE = re.compile(r"/(?:error/)?404(?![0-9])|errorpage|page-?not-?found|[?&]code=404\b", re.I)
GONE = "page_gone"


def gone(row: Dict) -> Optional[str]:
    """``GONE`` when the official page's last good read landed on the site's error page: it says
    nothing about the programme. The row is withheld, never closed."""
    subject = row.get(FIELD)
    final = str((subject or {}).get("final_url") or "") if isinstance(subject, dict) else ""
    if row.get("manually_verified") or not _ERROR_PAGE.search(final) or _ERROR_PAGE.search(str(row.get("official_url") or "")):
        return None
    return GONE


# What a lapsed programme domain is most often resold as. Phrases only a gambling site or a domain seller heads its
# page with: "casino" or "betting" alone may be a programme's subject (a gambling-harm research fund).
_TAKEN_OVER = re.compile(
    r"\bonline casinos?\b|\bcasino (?:bonus(?:es)?|games?|sites?|slots?)\b|\bslot (?:gacor|online)\b|\bsitus (?:slot|judi|togel)\b"
    r"|\bjudi online\b|\btogel\b|\b(?:sports )?betting sites?\b|\bfree spins\b"
    r"|\bdomain(?: name)? (?:is )?(?:available )?for sale\b|\bbuy this domain\b", re.I)
TAKEN_OVER = "page_taken_over"


def taken_over(row: Dict) -> Optional[str]:
    """``TAKEN_OVER`` when the official page's last good read is headed as a gambling site or a domain for sale: the
    address lapsed and somebody else has it, so nothing on it is the programme's. Withheld, never closed."""
    subject = row.get(FIELD)
    if not isinstance(subject, dict):
        return None
    head = " | ".join(str(subject.get(k) or "") for k in ("title", "h1"))
    name = str(row.get("programme_name") or row.get("title") or "")
    return TAKEN_OVER if _TAKEN_OVER.search(head) and not _TAKEN_OVER.search(name) else None


def mismatch(row: Dict) -> Optional[str]:
    """``REASON`` when the row's official page is about a differently named programme, else None."""
    subject = row.get(FIELD)
    if not isinstance(subject, dict) or not (subject.get("title") or subject.get("h1")):
        return None
    if row.get("manually_verified") or row.get("verified_by") or row.get("listing_id"):
        return None
    name = str(row.get("programme_name") or row.get("title") or "")
    if not name or names_row(name, subject):
        return None
    # The organiser named the official URL after the programme (/mitchellscholarship,
    # /holland-scholarship): the page there is the programme's, so a different headline
    # is a rename ("The US-Ireland Alliance Scholarship"), not another programme.
    if _path_names(name, row.get("official_url")):
        return None
    if not names_other_programme(subject, row.get("organizer")):
        return None
    return REASON
