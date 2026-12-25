"""Official quotes that say applications have closed (pure).

``writes_past_close``: a sentence speaks of the close in the past ("the deadline was Dec 2", "applications closed
on ..."). ``says_closed_now``: a sentence says the call is closed. ``shows_closed``: all of a row's quotes together
say the call has closed and none of them says it still takes applications. A sentence about one part of a call (a
round, a track, a priority date) closes nothing.

``not_yet_open``: a sentence says applications will open and no day it names has come. ``range_opening``: the
opening of a labelled "Month D - Month D" application window that ends on the deadline. Which status follows is
decided by ``core.lifecycle.served``.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Iterable, Optional

from core import opportunity_text as text_rules

_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")

_PAST = re.compile(
    r"\bdeadline\b[^.;:]{0,50}?\bwas\b(?!\s+(?:extended|moved|changed|postponed|pushed|revised))"
    r"|\bdeadline\b[^.;:]{0,50}?\b(?:has|have)\s+(?:now\s+)?passed\b"
    r"|\b(?:applications?|nominations?|submissions?|call|competition|window|period)\b[^.;:]{0,60}?"
    r"(?<!\bbe )(?<!\bare )(?<!\bis )\b(?:closed\s+on\b(?!\s*:)|(?:was|were)\s+due\b)", re.I)

# A part of a call, or another kind of applicant: its close says nothing about the rest.
_PART = re.compile(
    r"\b(?:priority|early[\s-]+(?:decision|action|bird|admission|deadline)|full\s+consideration|rounds?|track|"
    r"phase|stream|category|judges?|mentors?|volunteers?|sponsors?|reviewers?)\b", re.I)
# A rule about later, not a statement about now.
_CONDITIONAL = re.compile(r"\b(?:once|after|when|whenever|if|until|before|unless)\b", re.I)
# "Applications closed: Feb 26" / "... closed on 2 May" label a date; the date itself is judged.
_LABEL_AFTER = re.compile(r"\s*(?::|(?:on|at|by)\b)", re.I)
# "The application period is closed, it will open in February": closed now, whatever comes next.
_PERIOD_CLOSED = re.compile(
    r"\b(?:application|nomination|submission)s?\s+(?:period|window|portal|cycle)\b[^.;:]{0,60}?"
    r"\b(?:is|has)\s+(?:now\s+|officially\s+|currently\s+)?closed\b", re.I)


def _sentences(quote: str) -> list:
    return [s for s in _SENTENCE.split(quote or "") if s.strip()]


def writes_past_close(sentence: str) -> bool:
    return bool(_PAST.search(sentence)) and not _PART.search(sentence)


def says_closed_now(sentence: str) -> bool:
    if _PART.search(sentence) or _CONDITIONAL.search(sentence):
        return False
    for pattern in (*text_rules._CLOSED_PATTERNS, _PERIOD_CLOSED):
        match = pattern.search(sentence)
        if match and not _LABEL_AFTER.match(sentence, match.end()):
            return True
    return False


def quote_says_closed(quote: str) -> bool:
    return any(says_closed_now(s) for s in _sentences(quote))


_WILL_OPEN = re.compile(
    r"\b(?:applications?|call|portal|application\s+(?:process|period|window|phase))\b[^.;:]{0,90}?"
    r"\bwill\s+(?:(?:re-?)?open|(?:begin|start)\s+(?:being\s+)?accept\w+)\b", re.I)
# "Registration opening soon", "applications open soon".
_OPENS_SOON = re.compile(r"\b(?:applications?|registrations?)\s+(?:(?:is|are|will\s+be)\s+)?open(?:ing|s)?\s+(?:very\s+)?soon\b", re.I)
# A period with its year, by the month it begins in: "in early 2027", "in Spring 2027", "in March 2027".
_PERIOD_STARTS = {"early": 1, "mid": 6, "late": 9, "spring": 3, "summer": 6, "autumn": 9, "fall": 9, "winter": 12}
_PERIOD = re.compile(r"\b(early|mid|late|spring|summer|autumn|fall|winter|" + text_rules.MONTH_PATTERN
                     + r")\.?(?:\s+of)?[\s-]+(20\d\d)\b", re.I)


def _period_ahead(words: str, today: date) -> bool:
    """A period these words name, with its year, has not begun."""
    for name, year in _PERIOD.findall(words):
        month = _PERIOD_STARTS.get(name.lower()) or text_rules._month_number(name)
        if date(int(year), month, 1) > today:
            return True
    return False


_DATE_WORDS = re.compile(r"\b(?:soon|shortly|later|spring|summer|autumn|fall|winter|early|mid|late|" + text_rules.MONTH_PATTERN
                         + r")\b|\b20\d\d\b|\d{1,2}[./]\d{1,2}", re.I)


def not_yet_open(quotes: Iterable[str], url: Optional[str], today: date) -> Optional[tuple]:
    """``(day, later)`` when the quotes say applications will open: the day they name when it is ahead, else
    ``None`` (no day: "soon", "in winter", a month); ``later``: they name a period of a year that has not begun
    ("Spring 2027"). ``None`` alone: no such statement, a named day that has come, a round or other part of the
    call, or a quote that says applications are open now."""
    quotes = [q for q in quotes if q]
    if any(text_rules._open_now(q) or text_rules.states_rolling(q) for q in quotes):
        return None
    undated = later = False
    for quote in quotes:
        order = text_rules.numeric_date_order(url, quote)
        for sentence in _sentences(re.sub(r"(?<=\d)\s*[ap]\.\s?m\.", "", quote)):
            said = _WILL_OPEN.search(sentence) or _OPENS_SOON.search(sentence)
            if not said or _PART.search(sentence) or text_rules._OTHER_ROLE.search(sentence):
                continue
            tail = sentence[said.end():said.end() + 80]
            days = [d for d in text_rules.parse_dates(tail, None, today, order=order) if d["exact"]]
            if days:
                if days[0]["start"] > today:
                    return (days[0]["start"], False)
                return None  # the day it named has come
            undated = undated or bool(_DATE_WORDS.search(tail)) or bool(_OPENS_SOON.search(sentence))
            later = later or _period_ahead(tail, today)
    return (None, later) if undated else None


_RANGE_LABEL = re.compile(
    r"\b(?:application\s+(?:deadlines?|period|window)|applications?|deadline)\s*:?\s+"
    r"((?:" + text_rules.MONTH_PATTERN + r")\.?\s+\d{1,2})(?:st|nd|rd|th)?\s*(?:-|\u2013|\u2014|\bto\b)\s*"
    r"((?:" + text_rules.MONTH_PATTERN + r")\.?\s+\d{1,2})", re.I)


def range_opening(quote: str, deadline: date) -> Optional[date]:
    """"Application deadline: February 15 - April 30" with ``deadline`` on April 30: February 15 before it."""
    for match in _RANGE_LABEL.finditer(quote or ""):
        ends = [text_rules.parse_dates(part, deadline.year, order=text_rules.MONTH_FIRST) for part in match.groups()]
        if not all(ends):
            continue
        start, end = ends[0][0]["start"], ends[1][0]["start"]
        if (end.month, end.day) != (deadline.month, deadline.day):
            continue
        try:
            opening = start.replace(year=deadline.year - ((start.month, start.day) > (end.month, end.day)))
        except ValueError:
            continue
        return opening
    return None


def closed_before(day: date, sentences: Iterable[str], quote: str) -> bool:
    """``day`` has no year in ``sentences`` (the ones writing it) and the quote says the call closed: the
    year was inferred, and a close already stated cannot date a later cycle."""
    sentences = list(sentences)
    if any(str(day.year) in s for s in sentences):
        return False
    return any(map(writes_past_close, sentences)) or quote_says_closed(quote)


def _cued_closes(quote: str, url: Optional[str], today: date) -> Iterable[tuple]:
    """``(day, sentence)`` of every dated applicant deadline the quote states."""
    order = text_rules.numeric_date_order(url, quote)
    for window in text_rules.detect_applicant_windows(quote, today, order=order):
        if window.get("deadline_cue") and window.get("exact") and not window.get("opening_only"):
            yield window["end"], window["quote"], quote


def shows_closed(quotes: Iterable[str], url: Optional[str], today: date,
                 opened: Optional[date] = None) -> bool:
    """The quotes say the call has closed (a closed sentence, or a stated deadline that has passed) and nothing
    in them says it still takes applications: no rolling intake, no deadline from today on. ``opened``: the
    row's quote-dated opening; one after the passed deadline and not ahead starts a newer cycle."""
    quotes = [q for q in quotes if q]
    if any(text_rules.states_rolling(q) or re.search(r"\brolling\s+applications?\b", q, re.I) for q in quotes):
        return False
    closes = [close for q in quotes for close in _cued_closes(q, url, today)]
    if any(day >= today and not closed_before(day, _sentences(sentence), quote) for day, sentence, quote in closes):
        return False
    passed = [day for day, sentence, _ in closes if day < today and not _PART.search(sentence)]
    if passed and not (opened and max(passed) < opened <= today):
        return True
    return any(quote_says_closed(q) for q in quotes)
