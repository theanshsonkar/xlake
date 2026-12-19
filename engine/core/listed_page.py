"""Evidence that an official page lists one programme when no deadline can be stated (pure, no I/O).

Owner rules (2026-12-18/19): a programme on its official page with no deadline we can state is served as
``listed`` ("Listed on the official page · no deadline stated · checked <date>"), never ``open`` and never with a
guessed year. ``categories.programme_core`` has always made such a row when the page text holds a formal programme
word (fellowship, scholarship, program ...). This module covers the pages that name the programme without one of
those words ("Canada/USA Mathcamp", "Probabilistic AI School", "DebConf Bursaries") and the ones that only give a
window without a year ("Applications are accepted from 20 January - 30 April").

``programme_page(seed_name, title, h1)``: the page's own headline (``<title>`` or ``<h1>``) names the row's
programme. One headline segment holds a distinctive word of the seed's name (``page_subject.name_words``) and a
programme noun (``LISTED_NOUN``; "school" only when the seed's name says school). Returns that segment (the
``official_page`` quote) or None. A hijacked or parked domain ("SURGA11 | Daftar ...") names nothing.

``application_signal(text)``: the first English sentence of the page that invites an application ("Applications
will open on January 11!", "Who can apply?", "Submit your application by ...") and is not a staff vacancy, or None.
Status words are read in English only, so a page in another language never becomes ``listed`` this way: its
"lukket" (closed) would go unread.

``undated_windows(windows)``: the applicant windows whose dates state no year (``exact`` false). Their quote may be
kept as evidence text (``application_window_no_year``), never as a deadline or an opening.

``thin_page(text)``: too little visible text to judge (a page that loads its content by script). A read of such a
page that gives no row is a failed read (``core.read_state`` "unreadable"), never a successful one that could
withdraw a live row.
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional

from core import name_match, page_subject
from categories.stem import is_vacancy_text

THIN_PAGE_CHARS = 300
_SEGMENT_SPLIT = re.compile(r"\s+[|–—-]\s+|\s*\|\s*|:\s+|\s+·\s+|\s+::\s+")
LISTED_NOUN = re.compile(
    r"\b(?:fellowships?|fellows|scholarships?|scholars|internships?|programs?|programmes?|grants?|awards?|prizes?|"
    r"competitions?|challenges?|accelerators?|incubators?|bursar(?:y|ies)|studentships?|residenc(?:y|ies)|"
    r"academy|olympiads?|cohorts?|initiatives?|(?:summer|winter|spring|research|doctoral|graduate)\s+schools?|"
    r"centres?\s+for\s+doctoral\s+training|cdt|solicitations?)\b|camps?\b", re.I)
_SCHOOL = re.compile(r"\bschools?\b", re.I)
# An invitation to apply, in English. "apply" alone is too loose ("terms apply", "develop and apply methods").
APPLICATION_SIGNAL = re.compile(
    r"\b(?:how\s+to|who\s+(?:can|may|should)|eligible\s+to|(?:you|students?|applicants?|candidates?)\s+"
    r"(?:can|may|must|should)|invited\s+to|ready\s+to|want\s+to)\s+apply\b|"
    r"\bapply\s+(?:now|today|here|online|via|through|by|before|for\s+(?:the|this|our|a|an)\b)|"
    r"\bapplications?\s+(?:will\s+)?(?:open|opens|close|closes|are\s+(?:now\s+)?(?:open|accepted|due|invited|"
    r"welcome|reviewed|considered)|is\s+(?:now\s+)?open|period|process|portal|form|cycle|round)\b|"
    r"\bapplication\s+(?:deadline|form|process|portal|window|guidelines|instructions|requirements)\b|"
    r"\bsubmit\s+(?:an?|your)\s+(?:\w+\s+)?application\b|\bcall\s+for\s+applications\b|"
    r"\baccepting\s+applications\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def _segments(title: str, h1: str) -> List[str]:
    out = []
    for value in (h1, *_SEGMENT_SPLIT.split(title or "")):
        seg = re.sub(r"\s+", " ", value or "").strip(" .:-–—|")
        if 3 <= len(seg) <= 160:
            out.append(seg)
    return out


def programme_page(seed_name: object, title: str, h1: str) -> Optional[str]:
    """The headline segment that names the seed's programme with a programme noun, else None."""
    words = set(page_subject.name_words(seed_name))
    if not words:
        return None
    school_ok = bool(_SCHOOL.search(str(seed_name or "")))
    for seg in _segments(title, h1):
        if not words & set(name_match.tokens(seg)):
            continue
        if LISTED_NOUN.search(seg) or (school_ok and _SCHOOL.search(seg)):
            return seg
    return None


def application_signal(text: str) -> Optional[str]:
    """The first sentence inviting an application (English), not a staff vacancy; at most 300 characters."""
    for sentence in _SENTENCE.split(text or ""):
        s = re.sub(r"([.!?])\.+$", r"\1", re.sub(r"\s+", " ", sentence).strip())
        if 8 <= len(s) <= 400 and APPLICATION_SIGNAL.search(s) and not is_vacancy_text(s):
            return s[:300]
    return None


def undated_windows(windows: Iterable[Dict]) -> List[Dict]:
    """Applicant windows whose dates state no year: evidence text only, never a date."""
    return [w for w in windows or () if not w.get("exact") and not w.get("opening_only")]


def thin_page(text: str) -> bool:
    return len((text or "").strip()) < THIN_PAGE_CHARS
