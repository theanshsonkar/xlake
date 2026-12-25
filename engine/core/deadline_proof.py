"""A served deadline is proven by its own quote (pure).

``judge`` says what one quote does for one date, ``choose`` picks the first quote that proves it. States:

  PROVEN         the quote writes the date and nothing shows it is another kind of date
  UNSHOWN        the quote does not write the date (or writes it with another year)
  EVENT_DATE     the date is one of the event's own days and the quote states no close
  OTHER_SUBJECT  a date about something else: a term or programme period, results, an opening
  QUESTION       the quote asks instead of stating
  PAST_CLOSE     the quote says applications have closed and writes no year for this day, which is still ahead
  NOT_OWN        the date is not this programme's (``core.fact_owner``)

Only PROVEN serves a date. Nothing is guessed and the stored row is not changed: the event keeps its own dates.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Iterable, Optional, Tuple

from core import fact_owner, stated_close
from core.opportunity_text import numeric_date_order, parse_dates, quote_has_date, unbacked_deadline

PROVEN, UNSHOWN, EVENT_DATE, OTHER_SUBJECT, QUESTION, PAST_CLOSE, NOT_OWN = (
    "proven", "unshown", "event_date", "other_subject", "question", "past_close", "not_own")

# Month words of the languages official pages are read in, by month number (first letters are enough).
_MONTH_WORDS = (
    ("january", "jan", "januar", "januari", "janvier", "enero", "janeiro", "gennaio"),
    ("february", "feb", "februar", "februari", "février", "fevrier", "febrero", "fevereiro", "febbraio"),
    ("march", "mar", "märz", "maerz", "maart", "mars", "marzo", "março"),
    ("april", "apr", "avril", "abril", "aprile"),
    ("may", "mai", "mei", "mayo", "maio", "maggio"),
    ("june", "jun", "juni", "juin", "junio", "junho", "giugno"),
    ("july", "jul", "juli", "juillet", "julio", "julho", "luglio"),
    ("august", "aug", "augustus", "août", "aout", "agosto"),
    ("september", "sep", "sept", "septembre", "septiembre", "setembro", "settembre"),
    ("october", "oct", "oktober", "octobre", "octubre", "outubro", "ottobre"),
    ("november", "nov", "novembre", "noviembre", "novembro"),
    ("december", "dec", "dezember", "décembre", "decembre", "diciembre", "dezembro", "dicembre"),
)
_ORDINAL = r"(?:st|nd|rd|th|er|\.|º)?"
# The year right after a written day and month (it may run into the next word: "31 January 2026Results").
_YEAR_AFTER = re.compile(r"(?:\s*,|\s+de|\s+of)?\s*(20\d\d)(?!\d)", re.I)
_ISO = re.compile(r"(?<!\d)(20\d\d)-(\d\d)-(\d\d)(?!\d)")
_DOTTED = re.compile(r"(?<![\d.])(\d{1,2})\.\s?(\d{1,2})\.\s?(20\d\d)(?!\d)")


def _spoken(quote: str, day: date) -> Optional[bool]:
    """The day written with a month word ("31 maart 2027", "March 08"): True in the date's year or in none,
    False only in another year, None when the quote has no such mention."""
    words = "|".join(sorted(map(re.escape, _MONTH_WORDS[day.month - 1]), key=len, reverse=True))
    number = r"(?<![\d.:])0?{}{}(?!\d)".format(day.day, _ORDINAL)
    month = r"(?<![^\W\d_])(?:{})(?![^\W\d_])\.?".format(words)
    said = None
    for pattern in (number + r"(?:\s+de|\s+of)?\s*" + month, month + r"\s*(?:the\s+)?" + number):
        for match in re.finditer(pattern, quote, re.I):
            year = _YEAR_AFTER.match(quote, match.end())
            if not year or int(year.group(1)) == day.year:
                return True
            said = False
    return said


def writes(quote: str, day: date, url: Optional[str] = None) -> bool:
    """Whether the quote itself writes ``day``; a date written with another year is not this day."""
    iso = day.isoformat()
    if any(found.group(0) == iso for found in _ISO.finditer(quote)):
        return True
    if any((int(d), int(m), int(y)) == (day.day, day.month, day.year) for d, m, y in _DOTTED.findall(quote)):
        return True
    spoken = _spoken(quote, day)
    return quote_has_date(quote, iso, numeric_date_order(url, quote)) if spoken is None else spoken


# Words that say the date closes something a person sends in.
_CLOSE_CUE = re.compile(
    r"appl[iy]|deadline|submi|clos|\bdue\b|regist|regn|nominat|\buntil\b|\btill\b|\bby\b|entr(?:y|ies)|receiv|"
    r"last date|cut[- ]?off|sign[- ]?up|proposal|expression of|anmeld|bewerb|bewerb|frist|aanmeld|inschrijv|"
    r"inscri|candidat|postul|solicit", re.I)
# A period or a later step of the programme, not the day applications close.
_SUBJECT = re.compile(
    r"\b(?:term|mentorship|internship|programme?|project|cohort|fellowship|residency)\s+(?:ends?|end date|period|"
    r"runs|starts?|begins?|dates?)\b|\bend of (?:the )?(?:term|program(?:me)?|internship|mentorship)\b|"
    r"\b(?:results?|decisions?|notifications?|interviews?|awardees?|winners?)\b[^.;]{0,40}\b(?:announc|notif|"
    r"releas|sent|made|on|by)", re.I)


# "May 30 - July 24" beside an apply button is when the programme runs, unless a word says it closes.
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
_DAY_RANGE = re.compile(r"\b" + _MONTH + r"\s+\d{1,2}(?:st|nd|rd|th)?\s*(?:-|\u2013|\u2014|\bto\b)\s*(?:" + _MONTH + r"\s*)?\d{1,2}", re.I)
_BUTTON = re.compile(r"\bapply\s+(?:now|today|here|online)\b", re.I)
_WINDOW_WORD = re.compile(r"\b(?:applications?|accept\w*|opens?|period|window|timeline)\b", re.I)


# "Spring Term: March 1st - May 31st": a labelled period, whatever other sentences of the quote speak of.
_PERIOD_LABEL = re.compile(r"\b(?:term|semester|session|cohort|programme?|project|internship|mentorship)\s*:\s*" + _MONTH, re.I)


# The day referees or accepted applicants act by, not the day applications close.
_AFTER_APPLYING = (r"(?:deadline|due\s+date)\s+(?:for|of)\s+(?:the\s+)?(?:(?:two|three|\d)\s+)?"
                   r"(?:letters?\s+of\s+(?:recommendation|reference)|reference\s+letters?|recommendation\s+letters?|"
                   r"references|accepting|declining)")
_AFTER_BEFORE = re.compile(_AFTER_APPLYING + r"\b[^.;:]{0,50}$", re.I)
_AFTER_BEHIND = re.compile(r"^[^.;]{0,20}?:\s*" + _AFTER_APPLYING, re.I)


def _after_applying(quote: str, day: date, url: Optional[str]) -> bool:
    """Every mention of ``day`` is labelled as the deadline for referees or for answering an offer."""
    found = [d for d in parse_dates(quote, day.year, order=numeric_date_order(url, quote))
             if (d["start"].month, d["start"].day) == (day.month, day.day)]
    return bool(found) and all(_AFTER_BEFORE.search(quote[:d["span"][0]]) or _AFTER_BEHIND.search(quote[d["span"][1]:])
                               for d in found)


def _own_sentences(quote: str, day: date, url: Optional[str]) -> list:
    """The sentences of ``quote`` that write ``day`` themselves."""
    return [s for s in re.split(r"(?<=[.!?;])\s+", quote) if writes(s, day, url)]


def _names_a_period(sentence: str) -> bool:
    """The sentence gives a term or programme period and says nothing about closing."""
    return bool(_SUBJECT.search(sentence) or _PERIOD_LABEL.search(sentence)) and not _CLOSE_CUE.search(sentence)


def excerpt(day, quote: str, url: Optional[str], limit: int) -> str:
    """``quote`` cut to ``limit`` characters, keeping the sentence that writes ``day`` when one does."""
    if len(quote) <= limit:
        return quote
    for sentence in re.split(r"(?<=[.!?])\s+", quote):
        if not writes(sentence, day, url):
            continue
        for start in range(0, max(1, len(sentence) - limit + 100), 100):  # a sentence with no stop: a window of it
            window = sentence[start:start + limit].strip()
            if writes(window, day, url):
                return window
    return quote[:limit].rstrip()


def judge(day: date, quote: str, url: Optional[str] = None,
          event: Optional[Tuple[date, date]] = None, today: Optional[date] = None,
          owner: Optional[Tuple[str, str]] = None) -> str:
    """The state of one ``quote`` for the served date ``day``; ``event``: the event's own first and last day;
    ``today``: the day the date is served; ``owner``: the programme's (title, own page)."""
    quote = quote.strip()
    if not writes(quote, day, url):
        return UNSHOWN
    if quote.endswith("?"):
        return QUESTION
    if today and day >= today and stated_close.closed_before(day, _own_sentences(quote, day, url) or [quote], quote):
        return PAST_CLOSE
    if owner and fact_owner.foreign(owner[0], owner[1], quote, url):
        return NOT_OWN
    closes = _CLOSE_CUE.search(quote)
    if event and event[0] <= day <= event[1] and not closes:
        return EVENT_DATE
    own = _own_sentences(quote, day, url) or [quote]
    if all(_names_a_period(sentence) for sentence in own):  # another sentence's "applications" is no closing of this date
        return OTHER_SUBJECT
    if _after_applying(quote, day, url):
        return OTHER_SUBJECT
    said = _BUTTON.sub(" ", quote)
    if not event and _DAY_RANGE.search(said) and not (_CLOSE_CUE.search(said) or _WINDOW_WORD.search(said)):
        return OTHER_SUBJECT
    why = unbacked_deadline(quote, day, order=numeric_date_order(url, quote))
    if why and not why.startswith("label:open"):  # "open from 15 January to 28 February" does close then
        return OTHER_SUBJECT
    return PROVEN


def choose(day: date, items: Iterable[dict], event: Optional[Tuple[date, date]] = None,
           today: Optional[date] = None, owner: Optional[Tuple[str, str]] = None) -> Tuple[Optional[dict], str]:
    """``(item, PROVEN)`` for the first of ``items`` ({"quote", "url"}) that proves ``day``, else
    ``(None, state)`` with the most telling state among them."""
    seen = []
    for item in items:
        state = judge(day, item["quote"], item.get("url"), event, today, owner)
        if state == PROVEN:
            return item, state
        seen.append(state)
    for state in (PAST_CLOSE, NOT_OWN, EVENT_DATE, OTHER_SUBJECT, QUESTION):
        if state in seen:
            return None, state
    return None, UNSHOWN
