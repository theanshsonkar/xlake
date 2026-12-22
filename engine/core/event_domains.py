"""Event-domain guesses: a second candidate source for the official-link finder (pure, no I/O).

An aggregator listing is the first candidate source (``core/official_link.extract_candidates``),
but some listings can never be read (Devpost answers a bot check, and bot protection is never
bypassed). Many hackathons run their own site on a domain that is their name run together:
"nwHacks 2027" -> nwhacks.io, "HackTU 8.0" -> hacktu.in. This module derives those hosts
deterministically and decides whether a guessed page is the event's page.

  * ``event_labels(title, organiser, listing_url)``: domain labels from the title before any
    ``:``/``|``/``(`` separator, with years, edition numbers (``8.0``, ``v4``, ``12``, ``2k27``)
    and roman numerals dropped, words joined; the same for an organiser name that carries an
    event word (``Hoya Hacks``); and the aggregator listing's own slug (``khe-2027.devpost.com``
    -> ``khe``). Labels are 4-24 letters/digits and never a generic word alone (``makeathon``).
  * ``candidate_hosts(...)``: ``<label>.<tld>`` over a small fixed TLD list, plus
    ``<label>.<organiser domain>`` when the organiser's domain is declared; at most ``MAX_HOSTS``.
    The pipeline resolves each in DNS first and fetches only hosts that exist.
  * ``confirm_event(page, row facts, url)``: the test for a linked (not guessed) hackathon page:
    ``official_link.confirm`` plus a hackathon cue and this edition's year or dates.
  * ``confirm_guess(page, row facts, url)``: ``official_link.confirm`` (title tokens AND organiser,
    quote) plus guards a guess needs because its domain was built from the title: the title must
    be named on the page outside mentions of the host itself (a parked "nwhacks.io is for sale"
    page names the host, not the event), the page must not be parked or for sale
    (``official_link.is_parked``), it must carry one of the row's event years or state one of the
    row's own dates (start, end or deadline as "January 16" / "16 Jan"; an undated page of a past
    edition fails); without a row date its title, og:title or h1 must name the event with a
    hackathon cue; it must read as an event page (a hackathon cue: hack, -thon, devfest,
    codefest, techfest, CTF), and the organiser basis must not be the domain alone: the organiser is named
    on the page with a token that is not part of the event name, or the page states one of the
    row's dates, or the host is on the organiser's declared domain.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence

from core import aggregators
from core import official_link as ol

TLDS = ("com", "io", "org", "dev", "xyz", "tech", "co", "in")
MAX_HOSTS = 20           # DNS lookups per row
MAX_LABELS = 3
MIN_LABEL, MAX_LABEL = 4, 24

_SEPARATORS = re.compile(r"\s[:|—–(\[]|[:|—(\[]|\s-\s")
_ROMAN = re.compile(r"^(?=[ivxlc]+$)c{0,3}(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$")
_EDITION = re.compile(r"^(v\d+|\d+(\.\d+)?|\d+k\d+|(19|20)?\d\d|'\d\d|\d+(st|nd|rd|th))$")
_YEAR_SUFFIX = re.compile(r"^([a-z][a-z0-9]{2,}?[a-z])(?:(?:19|20)\d\d|\d\d|2k\d\d)$")
_EVENT_WORDS = ("hack", "hacks", "hackathon", "fest", "thon", "con", "summit", "jam", "sprint", "buildathon",
                "makeathon", "ideathon", "codefest", "devfest", "week")
_EVENT_CUE = re.compile(r"hack|[a-z]thon\b|\b(?:devfest|codefest|techfest|ctf)\b")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september",
           "october", "november", "december")


def _norm_words(text: Any) -> List[str]:
    """Lower-case words; apostrophes and dots inside a word are dropped (Hack'A'Day, .devHacks)."""
    text = re.sub(r"(?<=\w)['’.](?=\w)", "", str(text or "").casefold())
    return re.findall(r"[a-z0-9]+", text)


def _core_words(text: Any) -> List[str]:
    """Words of a name before its first separator, minus years, editions and roman numerals."""
    head = _SEPARATORS.split(str(text or ""), maxsplit=1)[0]
    words = [_YEAR_SUFFIX.sub(r"\1", w) for w in _norm_words(head)]
    out = [w for w in words if not _EDITION.match(w)]
    while len(out) > 1 and _ROMAN.match(out[-1]):
        out.pop()
    return out


def _generic(label: str) -> bool:
    return label in ol.TITLE_STOP_WORDS or label in ol.GENERIC_ORG_WORDS or label in _EVENT_WORDS


def _label(words: Sequence[str]) -> Optional[str]:
    if not words or len(words) > 4:
        return None
    label = "".join(words)
    if not (MIN_LABEL <= len(label) <= MAX_LABEL) or _generic(label) or label.isdigit():
        return None
    return label


def _slug_words(listing_url: Any) -> List[str]:
    """The listing's own event slug: the aggregator subdomain (``khe-2027.devpost.com``) or the
    last path segment (``unstop.com/hackathons/hackaday-iit-jodhpur-1234`` is not used: Unstop
    slugs append the organiser and an id)."""
    host = aggregators.host_of(str(listing_url or ""))
    reg = ol.registrable(host)
    if not host or not reg or host == reg or host.startswith("www."):
        return []
    return _core_words(host[: -len(reg) - 1].replace("-", " "))


def applies(row: Any) -> bool:
    """Guessing an event's own domain is for hackathon rows (events with their own sites), not
    for jobs, internships or programmes listed on an aggregator."""
    return isinstance(row, dict) and row.get("record_type") == "hackathon"


def event_labels(title: Any, organiser: Any = None, listing_url: Any = None) -> List[str]:
    """Distinct domain labels for the event, best first (title, slug, organiser), at most 3."""
    out: List[str] = []
    candidates = [_core_words(title), _slug_words(listing_url)]
    org_words = _core_words(organiser)
    if org_words and any(w.endswith(_EVENT_WORDS) for w in org_words) and not aggregators.is_aggregator_name(organiser):
        candidates.append(org_words)
    for words in candidates:
        label = _label(words)
        if label and label not in out:
            out.append(label)
    return out[:MAX_LABELS]


def candidate_hosts(title: Any, organiser: Any = None, organiser_domain: Any = None,
                    listing_url: Any = None, tlds: Iterable[str] = TLDS) -> List[str]:
    """Hosts to try, best first: each label on the organiser's declared domain, then on each TLD."""
    labels = event_labels(title, organiser, listing_url)
    declared = ol._declared(organiser_domain)
    hosts: List[str] = []
    for label in labels:
        if declared:
            hosts.append("%s.%s" % (label, declared))
    for label in labels:
        hosts.extend("%s.%s" % (label, tld) for tld in tlds)
    out = [h for h in dict.fromkeys(hosts) if not ol.is_excluded_host(h)]
    return out[:MAX_HOSTS]


# --------------------------------------------------------------------------- guards
def _without_host_mentions(text: str, url: str) -> str:
    """Page text with every mention of the candidate's host (``nwhacks.io``, ``www.nwhacks.io``)
    removed, so the title must be named by the page, not by its own address."""
    host = aggregators.host_of(url)
    names = {host, host[4:] if host.startswith("www.") else host, ol.registrable(url)}
    for name in sorted((n for n in names if n), key=len, reverse=True):
        text = re.sub(re.escape(name), " ", text, flags=re.I)
    return text


_H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1\s*>", re.I | re.S)


def _heads(page: str) -> List[str]:
    """The page's own headings: title, h1 and og:title."""
    heads = list(ol._TITLE_TAG.findall(page)) + _H1.findall(page)
    for tag in ol._META.findall(page):
        attrs = {k.lower(): v for k, v in ol._ATTR.findall(tag)}
        if (attrs.get("property") or attrs.get("name") or "").lower() == "og:title":
            heads.append(attrs.get("content", ""))
    return [ol.pagetext.to_text(h) if "<" in h else h for h in heads]


def _head_names_event(page: str, title: Any, organiser: Any, url: str) -> bool:
    """The page's title, og:title or h1 carries a hackathon cue and the event's title tokens
    (an organiser's homepage that merely mentions the event elsewhere does not)."""
    for head in _heads(page):
        text = _without_host_mentions(head, url)
        if _EVENT_CUE.search(text.casefold()) and ol.names_title(text, title, organiser):
            return True
    return False


def _row_dates(dates: Iterable[Any]) -> List[date]:
    out = []
    for value in dates:
        try:
            out.append(date.fromisoformat(str(value)[:10]))
        except (TypeError, ValueError):
            continue
    return out


def states_row_date(text: str, dates: Iterable[Any]) -> bool:
    """The page states one of the row's dates as month and day ("January 16", "16 Jan", "Jan. 16th")."""
    low = " ".join(text.casefold().split())
    for d in _row_dates(dates):
        month = _MONTHS[d.month - 1]
        mon = "(?:%s|%s\\.?)" % (month, month[:3])
        day = "0?%d(?:st|nd|rd|th)?" % d.day
        if re.search(r"\b%s\s+%s\b|\b%s\s+(?:of\s+)?%s\b" % (mon, day, day, mon), low):
            return True
    return False


_TITLE_YEAR = re.compile(r"(?<![0-9])(?:20(\d\d)|2k(\d\d))(?![0-9])", re.I)
_COPYRIGHT = re.compile(r"(?:\u00a9|&copy;|\(c\)|copyright)\s*(?:\d{4}\s*[-\u2013]\s*)?\d{4}", re.I)


def _edition_years(title: Any, dates: List[Any]) -> set:
    """The year in the title, else the years of the row's end and deadline."""
    return {"20%s" % (a or b) for a, b in _TITLE_YEAR.findall(str(title or ""))} \
        or {str(d.year) for d in _row_dates(dates[1:])}


def _headed_another_year(page: str, title: Any, dates: List[Any]) -> bool:
    """The page's own title, og:title or h1 names only other years: a past (or other) edition."""
    stated = {"20%s" % (a or b) for head in _heads(page) for a, b in _TITLE_YEAR.findall(head)}
    return bool(stated) and not stated & _edition_years(title, dates)


def states_edition(text: str, title: Any, dates: Iterable[Any]) -> bool:
    """The page is about this edition: it states the edition's year (the year in the title, else of the
    row's end or deadline; ``dates`` are start, end, deadline) or one of the row's dates. A copyright
    line's year is not an edition."""
    dates = list(dates)
    years = _edition_years(title, dates)
    words = set(ol._words(_COPYRIGHT.sub(" ", text)))
    if any(y in words or "2k%s" % y[2:] in words for y in years):
        return True
    return states_row_date(text, dates)


def confirm_event(page: Any, title: Any, organiser: Any, url: Any, dates: Iterable[Any] = (),
                  organiser_domain: Any = None, today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Evidence that a linked page is this hackathon's own page, else None: ``official_link.confirm``
    (name and organiser or the event's own domain, sub-domain or academic path), and the page reads as an
    event page (hackathon cue) and states this edition (``states_edition``). An organiser's home or
    product page that does not mention the event fails."""
    dates = list(dates)
    evidence = ol.confirm(page, title, organiser, url, organiser_domain, today, event_labels(title, organiser))
    if not evidence:
        return None
    text = _without_host_mentions(ol._page_text(page), evidence["url"])
    if not _EVENT_CUE.search(text.casefold()) or not states_edition(text, title, dates) \
            or _headed_another_year(page, title, dates):
        return None
    return evidence


def confirm_guess(page: Any, title: Any, organiser: Any, url: Any, dates: Iterable[Any] = (),
                  organiser_domain: Any = None, today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Evidence that a guessed host's page is this event's page, else None (see module doc).
    ``dates`` are the row's ISO dates (start, end, deadline); their years are the event years."""
    url = ol.clean_url(url)
    if not url or not isinstance(page, str) or not page.strip() or ol.is_parked(page):
        return None
    text = _without_host_mentions(ol._page_text(page), url)
    evidence = ol.confirm(text, title, organiser, url, organiser_domain, today)
    if not evidence:
        return None
    words = set(ol._words(text))
    if not _EVENT_CUE.search(text.casefold()):
        return None
    dated = states_row_date(text, dates)
    years = {y for d in _row_dates(dates) for y in (str(d.year), "2k%02d" % (d.year % 100))}
    if years and not years & words and not dated:
        return None
    own = set(ol.title_tokens(title, organiser)) | set(event_labels(title, organiser)) | {"".join(_core_words(title))}
    org_named = any(t in words and t not in own for t in ol.organiser_tokens(organiser))
    if not dated and not _head_names_event(page, title, organiser, url):
        return None  # without a row date the page's own heading must name the event
    if not (org_named or dated or evidence["organiser_basis"] == "organiser_domain"):
        return None
    evidence["candidate_source"] = "event_domain_guess"
    evidence["guess_basis"] = "+".join(b for b, ok in (("organiser_named", org_named), ("row_date", dated)) if ok) \
        or "organiser_domain"
    return evidence
