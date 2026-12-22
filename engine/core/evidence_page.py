"""Whether a page a fact was read from is about the row's programme (pure, no I/O).

A fact (dates, level, eligibility, funding) may come from another page of the same site: the
programme's "how to apply" or FAQ. A site's menu also links pages of OTHER programmes, and those
state facts too: the deadline of "Proof of Concept" is not the deadline of "ERC Plus Grant".

``names_other(url, ...)`` reads the URL alone. It is True when the page's address names something
that is neither the programme, its organiser nor an information page. The page's address is
compared below the folder it shares with the official page:

* a page of the programme by its URL (``deadline_followup.same_programme_url``) is never another's;
* words of the programme's name, its organiser or its official address are its own;
* information words (apply, faq, eligibility, dates, funding ...) name no programme;
* anything else names something else: "/apply-grant/proof-concept", "/graduate/admissions" for an
  undergraduate programme, "/careers".

``foreign(row, field)`` is the rule for a stored fact: such a page, and a quote that does not name the
programme itself. Hand-verified rows and rows built from an official list are never judged (the
list page is their source by design), nor is a page that states its address by number only.
"""
from __future__ import annotations

import re
from typing import Dict, List, Set
from urllib.parse import urlsplit

from core import deadline_followup, name_match

JUDGED_MECHANISMS = ("official_html",)

# Words of an address that name an information page, not a programme.
_INFORMATION = frozenset(name_match.tokens(
    "apply applying application applications applicant applicants how when who what why can i we you do is it be are your my "
    "howtoapply upcoming faq faqs frequently asked question questions eligibility eligible requirement requirements criteria "
    "criterion important key date dates deadline deadlines timeline schedule calendar call calls guideline "
    "guidelines guide instruction instructions rule rules regulation regulations term terms condition conditions "
    "detail details information info about overview general process procedure step steps selection submit "
    "submission funding fund funds award awards benefit benefits stipend stipends cost costs support "
    "opportunity opportunities programme program programs programmes scheme schemes scholarship scholarships "
    "fellowship fellowships fellow fellows scholar scholars grant grants prize prizes internship internships intern "
    "interns research student students prospective future current candidate candidates "
    "nomination nominations nominate nominee nominees recommendation recommendations reference references "
    "resource resources help page pages index home default main content en eng english www web site node view "
    "html htm php aspx asp cfm jsp pdf document documents download file files upload uploads default sites "
    "become join need know before after start started get getting open opening closing close next new now "
    "online portal form forms register registration tip tips writing winning learn more all list our the us "
    "round cycle annual year summer spring fall autumn winter competition competitions update updates news announcement"))
_WORD_SPLIT = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z])(?=[A-Z])")


def _segments(url: str) -> List[str]:
    return [s for s in (urlsplit(url or "").path or "").split("/") if s]


def _words(text: str) -> Set[str]:
    return set(name_match.tokens(" ".join(w for w in _WORD_SPLIT.split(text or "") if w)))


def _host_words(url: str) -> Set[str]:
    return _words((urlsplit(url or "").hostname or "").replace(".", " "))


def _own(word: str, own: Set[str], joined: str) -> bool:
    """The word is the programme's: equal or one typo apart, or run together in an address
    ("pickeringfellowship")."""
    return any(name_match.same_word(word, o) for o in own) or (len(word) >= 4 and word in joined)


_SLUG_MIN = 10  # letters an address needs to be told apart by itself
_NAMED_SHARE = 0.6  # of the name's distinctive words in an address: the address names the programme


def _names_it(address: Set[str], name: str, organiser: str, slug: str) -> bool:
    """The address carries the programme's acronym, most distinctive words of its name, or the
    official page's own slug ("/funding/initiatives/grfp")."""
    acronym, distinctive = name_match.initials(name), set(deadline_followup.name_tokens(name, organiser))
    if len(acronym) >= 3 and acronym in address:
        return True
    if distinctive and len(distinctive & address) >= _NAMED_SHARE * len(distinctive):
        return True
    own_slug = _words(re.sub(r"\.(?:html?|php|aspx?|cfm)$", "", slug)) - _INFORMATION
    return bool(own_slug) and own_slug <= address


def names_other(url: str, official_url: str, name: str, organiser: str = "", category: str = "") -> bool:
    """The page's address names something that is not this programme (see the module docstring)."""
    if not url or not official_url or deadline_followup.same_programme_url(url, official_url, name, organiser, category):
        return False
    page, official = _segments(url), _segments(official_url)
    if not official:  # the official page is the site itself: any page of it may be the programme's
        return False
    shared = 0
    while shared < min(len(page), len(official)) and page[shared].casefold() == official[shared].casefold():
        shared += 1
    slug = re.sub(r"[^a-z0-9]", "", official[-1].casefold().rsplit(".", 1)[0])
    if len(slug) >= _SLUG_MIN and slug in re.sub(r"[^a-z0-9]", "", "".join(page).casefold()):
        return False  # "/summerresearch" and "/meetings/2027/SummerResearch2027/dates.html"
    if _names_it(set(_words(" ".join(page))), name, organiser, official[-1]):
        return False
    own = _words(name) | _words(organiser) | _words(" ".join(official)) | _host_words(official_url)
    joined = "".join(sorted(own, key=len)) + "".join(re.sub(r"[^a-z0-9]", "", s.casefold()) for s in official + [name])
    acronym = name_match.initials(name)
    for word in _words(" ".join(page[shared:])) - _INFORMATION:
        if word.isdigit() or len(word) < 3 or re.fullmatch(r"(?:call|cycle|round|[a-z])?\d+[a-z]?", word):
            continue
        if word == acronym or _own(word, own, joined):
            continue
        return True
    return False


def names_programme(text: str, name: str, organiser: str = "") -> bool:
    """``text`` carries a distinctive word of the programme's name, its acronym, or the whole name."""
    words, whole = set(name_match.tokens(text)), set(name_match.tokens(name))
    if len(whole) >= 2 and whole <= words:
        return True
    distinctive = set(deadline_followup.name_tokens(name, organiser))
    acronym = name_match.initials(name)
    return bool(words & distinctive) or (len(acronym) >= 3 and acronym in words)


def foreign(row: Dict, field: str, category: str = "") -> bool:
    """The stored evidence of ``field`` comes from a page about something else."""
    if row.get("source_mechanism") not in JUDGED_MECHANISMS:
        return False
    evidence = row.get("official_evidence")
    item = evidence.get(field) if isinstance(evidence, dict) else None
    if not isinstance(item, dict) or not item.get("url"):
        return False
    name, organiser = str(row.get("programme_name") or ""), str(row.get("organizer") or "")
    return (names_other(str(item["url"]), str(row.get("official_url") or ""), name, organiser, category)
            and not names_programme(str(item.get("quote") or ""), name, organiser))
