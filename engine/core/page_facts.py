"""Official quotes for the facts a hackathon row already states (pure, no I/O).

A reference page shows a fact only with a quote from the official page (``pipeline/reference_doc``).
Hackathon rows take their dates, prize, place and deadline from a discovery listing (MLH, Devpost,
Unstop, Devfolio); this module reads the event's own official page and finds, for each of those
values, the page text that states it. It never extracts a new value from the page except one:
the eligibility statement (``core.fact_quotes``), which is the official text itself.

``quote_facts(page, row, url, today)`` returns ``{key: {quote, url}}`` with the keys
``pipeline/reference_doc`` reads for a hackathon:

  event_dates  a line that writes the row's start date out (as an event date, never as a deadline
               or opening), preferring one that writes the end date out too
  deadline     the applicant deadline the page states next to deadline words (the same window
               reader the programme parser uses), only when it is the row's deadline
  prizes       a line with a prize word or a currency that states every amount of the row's prize
  location     a line that names the row's place (an online event has no place to quote)
  eligibility  the page's statement of who can take part (``fact_quotes.eligibility_quote``)
  level        the sentence naming the participants' study level (``core.levels.statement``)

Every quote is an exact substring of one normalised page line (``fact_quotes.normalise``), at most
``QUOTE_MAX`` characters: the sentence that holds the match, else a window around it.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Dict, List, Optional

from core import fact_quotes, levels, pagetext
from core.opportunity_text import date_roles, detect_applicant_windows

QUOTE_MAX = 300
_PRIZE_WORD = re.compile(r"\b(?:prizes?|awards?|cash|bounty|bounties|reward|rewards|win|worth|pool)\b|[$₹€£¥]", re.I)
_NO_PLACE = re.compile(r"^(?:online|virtual|remote|digital|tbd|tba|hybrid|global|worldwide|anywhere|n/?a)\b", re.I)
_NOT_EVENT_ROLES = ("deadline", "opening")


def _iso(value: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(value).strip()[:10]) if value else None
    except ValueError:
        return None


def lines(page: Any) -> List[str]:
    """The page's text lines (HTML flattened by ``core.pagetext``), each normalised."""
    text = str(page or "")
    flat = pagetext.to_text(text) if "<" in text else text
    return [n for n in (fact_quotes.normalise(ln) for ln in flat.split("\n")) if n]


def clip(line: str, at: int = 0) -> str:
    """``line`` when short enough, else the sentence holding position ``at``, else a window."""
    if len(line) <= QUOTE_MAX:
        return line
    pos = 0
    for sentence in fact_quotes.sentences(line):
        start = line.find(sentence, pos)
        if start <= at < start + len(sentence) and len(sentence) <= QUOTE_MAX:
            return sentence
        pos = max(pos, start)
    start = max(0, min(at - 60, len(line) - QUOTE_MAX))
    return line[start:start + QUOTE_MAX].strip()


def pieces(page_lines: List[str]) -> List[str]:
    """Quotable pieces of the page: each short line whole, a long line's short sentences."""
    out: List[str] = []
    for line in page_lines:
        if len(line) <= QUOTE_MAX:
            out.append(line)
        else:
            out.extend(s for s in fact_quotes.sentences(line) if len(s) <= QUOTE_MAX)
    return out


def states_date(quote: Any, iso: Any, event: bool = False) -> bool:
    """The quote writes this date out (``date_roles``, the parser's date reader). ``event``: and
    not as a deadline or an opening."""
    want = _iso(iso)
    if not quote or not want:
        return False
    try:
        roles = date_roles(str(quote), want.year)
    except (ValueError, KeyError, TypeError):
        return False
    return any(want in (r.get("start"), r.get("end")) and not (event and r.get("role") in _NOT_EVENT_ROLES)
               for r in roles)


def _event_dates(page_lines: List[str], start: Any, end: Any) -> Optional[str]:
    if not _iso(start):
        return None
    found = None
    for quote in pieces(page_lines):
        if not states_date(quote, start, event=True):
            continue
        if not _iso(end) or _iso(end) == _iso(start) or states_date(quote, end, event=True):
            return quote
        found = found or quote
    return found


def _deadline(page_lines: List[str], deadline: Any, today: Optional[date]) -> Optional[str]:
    want = _iso(deadline)
    if not want:
        return None
    for window in detect_applicant_windows("\n".join(page_lines), today):
        if window.get("deadline_cue") and window.get("end") == want:
            quote = fact_quotes.normalise(window.get("quote"))
            if quote and len(quote) <= QUOTE_MAX:
                return quote
    return None


def amounts(text: Any) -> List[str]:
    """The numbers in a text, thousands separators dropped (how a prize is compared to its quote)."""
    return re.findall(r"\d+(?:\.\d+)?", str(text or "").replace(",", ""))


def _prizes(page_lines: List[str], prize: Any) -> Optional[str]:
    want = set(amounts(prize))
    if not want:
        return None
    for line in page_lines:
        match = _PRIZE_WORD.search(line)
        if match and want <= set(amounts(line)):
            quote = clip(line, match.start())
            if want <= set(amounts(quote)):
                return quote
    return None


def place_quote(page_lines: List[str], place: Any) -> Optional[str]:
    """The first line (clipped) that names ``place``; never for a placeholder or an online event."""
    place = fact_quotes.normalise(place)
    if len(place) < 3 or _NO_PLACE.match(place):
        return None
    want = place.casefold()
    for line in page_lines:
        at = line.casefold().find(want)
        if at >= 0:
            quote = clip(line, at)
            if want in quote.casefold():
                return quote
    return None


def quote_facts(page: Any, row: Dict, url: str, today: Optional[date] = None) -> Dict[str, Dict[str, str]]:
    """{key: {quote, url}} for the facts ``row`` states that the official ``page`` at ``url`` states too."""
    page_lines = lines(page)
    if not page_lines or not url:
        return {}
    found = {
        "event_dates": _event_dates(page_lines, row.get("start_date"), row.get("end_date")),
        "deadline": _deadline(page_lines, row.get("deadline") or row.get("registration_deadline"), today),
        "prizes": _prizes(page_lines, row.get("prize") or row.get("top_prize")),
        "location": None if row.get("is_online") else place_quote(page_lines, row.get("location")),
        "eligibility": fact_quotes.eligibility_quote(" ".join(page_lines)),
        "level": levels.statement(" ".join(page_lines))[1],
    }
    return {key: {"quote": quote, "url": url} for key, quote in found.items() if quote}
