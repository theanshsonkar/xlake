"""Whose fact it is (pure): a date or link can be real and still not be this programme's.

The one owner check, used at reading time (``categories.programme_core``), on stored rows
(``core.deadline_proof``) and for apply links (``core.apply_label``). It uses only what a stored
row holds: the programme's name and own page, the quote, and the page the quote or link is on.

``foreign(title, page, quote, url)`` says why the quote's date is not this programme's, else None:

  other_track    the title names a country track, the quote is from another page and never names that country
  job_listing    the quote is from a list of job openings that is not the programme's own page
  admissions     the quote is from a graduate admissions page and the programme is for undergraduates or school students
  letters        the date is the one for reference letters, not for the application
  offer_reply    the date is for answering an offer
  mentor_call    a student programme's page dating a call for proposals (from the people who host students)

``after_applying`` judges one day of a quote that lists several: the day is labelled as the referees', an
offer's, an invited step's or another role's.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Optional
from urllib.parse import urlsplit

from core import roles
from core.opportunity_text import numeric_date_order, parse_dates

OTHER_TRACK, JOB_LISTING, ADMISSIONS = "other_track", "job_listing", "admissions"
LETTERS, OFFER_REPLY, MENTOR_CALL = "letters", "offer_reply", "mentor_call"

_TITLE_TRACK = re.compile(r"\(([^()]+)\)\s*$")
_JOB_LIST_PATH = re.compile(r"/(?:careers|jobs|vacancies|job-openings)$", re.I)
# A programme for people without a degree yet, by its name; a name that also says graduate is not judged.
_BEFORE_DEGREE = re.compile(r"\b(?:undergraduates?|undergrad|reu|surf|urop|srop|summer|high[- ]?school)\b", re.I)
_GRADUATE = re.compile(r"\b(?:graduates?|postgraduates?|masters?|msc|mres|phd|doctoral|doctorate|postdoc\w*|mba)\b", re.I)
_GRADUATE_PATH = re.compile(
    r"(?:^|/)(?:(?:grad(?:uate)?|masters?|postgraduate)[-_/](?:admissions?|apply|how[-_]to[-_]apply|application)|"
    r"apply[-_/](?:grad(?:uate)?|masters?)\b|how[-_]to[-_]apply[-_]grad(?:uate)?|admissions?[-_/](?:msc\w*|masters?|grad(?:uate)?|phd))", re.I)
_LETTERS = r"(?:letters?\s+of\s+(?:recommendation|reference|support)|(?:recommendation|reference)\s+letters?)"
_LETTERS_DATE = re.compile(
    r"\b(?:deadline|due\s+date|closing\s+date|last\s+date)\s+(?:for|to\s+(?:submit|receive))\s+(?:(?:the|your|all)\s+)?" + _LETTERS +
    r"|\b" + _LETTERS + r"\s+(?:deadline|(?:are\s+|is\s+|must\s+be\s+)?(?:due|received|submitted)\b)", re.I)
_APPLICATION_TOO = re.compile(r"\bapplications?\b(?!\s+portal)", re.I)
_OFFER = re.compile(r"\b(?:accept(?:ing)?|declin(?:e|ing)|respond(?:ing)?\s+to)\b(?:\s+or\s+\w+)?\s+(?:(?:your|our|an|the|any)\s+)?offers?\b", re.I)
_PROPOSAL_CALL = re.compile(r"\bcall\s+for\s+(?:(?:project|research)\s+)?proposals?\b|\b(?:standard|beam\s?time)\s+proposals?\b", re.I)
_STUDENT_NAME = re.compile(r"\b(?:undergraduate|reu|surf|summer|interns?(?:hips?)?|students?)\b", re.I)


def _page(url: Optional[str]) -> tuple:
    parts = urlsplit(url or "")
    return parts.netloc.lower().removeprefix("www."), parts.path.rstrip("/")


def admissions_page(title: Optional[str], page: Optional[str], url: Optional[str]) -> bool:
    """``url`` is a graduate admissions page and the programme (``title``, own ``page``) is for people
    before their first degree: a summer research programme never takes graduate applications."""
    name = title or ""
    before = _BEFORE_DEGREE.search(name) or "undergrad" in _page(page)[1].lower()
    if not url or not before or _GRADUATE.search(name) or _page(url) == _page(page):
        return False
    path = _page(url)[1]
    if _BEFORE_DEGREE.search(path) or "undergrad" in path.lower():
        return False  # ".../admissions/graduate-education/summer-undergraduate" is the summer programme's page
    return bool(_GRADUATE_PATH.search(path)) and not _GRADUATE_PATH.search(_page(page)[1])


def foreign(title: Optional[str], page: Optional[str], quote: str, url: Optional[str]) -> Optional[str]:
    """``title``/``page``: the programme's name and own page; ``quote``/``url``: the evidence and where it was read."""
    title = title or ""
    if url and page and _page(url) != _page(page):
        track = _TITLE_TRACK.search(title)
        if track and roles.country_of(track.group(1)) and track.group(1).lower() not in (quote + " " + url).lower():
            return OTHER_TRACK
        if _JOB_LIST_PATH.search(_page(url)[1]):
            return JOB_LISTING
    if admissions_page(title, page, url):
        return ADMISSIONS
    letters = _LETTERS_DATE.search(quote)
    if letters and not _APPLICATION_TOO.search(quote[:letters.start()]):
        return LETTERS
    if _OFFER.search(quote):
        return OFFER_REPLY
    if _STUDENT_NAME.search(title) and _PROPOSAL_CALL.search(quote):
        return MENTOR_CALL
    return None


# The day referees or accepted applicants act by, not the day applications close.
_AFTER_APPLYING = (r"(?:deadline|due\s+date)\s+(?:for|of)\s+(?:the\s+)?(?:(?:two|three|\d)\s+)?"
                   r"(?:letters?\s+of\s+(?:recommendation|reference)|reference\s+letters?|recommendation\s+letters?|"
                   r"references|accepting|declining)")
_AFTER_BEFORE = re.compile(_AFTER_APPLYING + r"\b[^.;:]{0,50}$", re.I)
_AFTER_BEHIND = re.compile(r"^[^.;]{0,20}?:\s*" + _AFTER_APPLYING, re.I)


# A step that binds nobody: not the day applications close.
_NOT_THE_STEP = r"(?:pre-?registration|register(?:ing)?\s+(?:your\s+)?interest|interest\s+form)\s+(?:deadline|closes?(?:\s+on)?|ends?)"
# "you should hear from us before 1st of February": when the answer comes.
_STEP_BEFORE = re.compile(_NOT_THE_STEP + r"\s*:?\s*$|\bhear\s+(?:back\s+)?from\s+(?:us|the\s+\w+)\s+(?:before|by)(?:\s+the)?\s*$", re.I)
# "All grant funds must be spent and documentation submitted before April 23": the end of the money, not of applying.
_SPEND_BEFORE = re.compile(r"\b(?:funds?|funding|money|grants?|awards?)\b[^.;:]{0,40}\b(?:spent|expended|used)\b[^.;:]{0,50}\b"
                           r"(?:before|by|until)(?:\s+the)?\s*$", re.I)
# Somebody else's applications, unless the programme's name is about them. "faculty" only on a student programme's page.
_ROLE = r"(team[\s-]+leaders?|staff|judges?|mentors?|faculty)\s+(?:applications?|components?|openings?|positions?|recruitment)\b"
_ROLE_BEFORE = re.compile(r"\b" + _ROLE + r"[^.;:]{0,40}$", re.I)
_ROLE_BEHIND = re.compile(r"^[^.;:]{0,20}?\b" + _ROLE + r"[^.;:]{0,20}?\b(?:deadline|due)\b", re.I)

# "Jan 21, 2027. Deadline for Phase II": a later phase is for those already in, unless the name is that phase's.
_LATER_PHASE = r"(?:phase|stage)\s+(?:ii|iii|2|3|two|three)\b"
_PHASE_BEFORE = re.compile(r"\b" + _LATER_PHASE + r"[^.;:]{0,30}\b(?:deadline|due|closes?)\b[^.;:]{0,15}:?\s*$", re.I)
_PHASE_BEHIND = re.compile(r"^[\s.,:;\u2013-]*(?:deadline|due|submissions?)\s+for\s+(?:the\s+)?" + _LATER_PHASE, re.I)


def _other_role(match, title: str) -> bool:
    if not match:
        return False
    role = match.group(1).lower()
    if role == "faculty":
        return bool(_STUDENT_NAME.search(title)) and "faculty" not in title.lower()
    return role.split()[-1].split("-")[-1].rstrip("s") not in title.lower()


def _phase(before: str, behind: str) -> str:
    """The later phase that the text right around a date gives that date to, else ''."""
    found = _PHASE_BEFORE.search(before) or _PHASE_BEHIND.search(behind)
    return re.search(_LATER_PHASE, found.group(0), re.I).group(0) if found else ""


def after_applying(quote: str, day: date, url: Optional[str], title: Optional[str] = None) -> bool:
    """Every mention of ``day`` is labelled as another step's or another applicant's date: referees, answering an
    offer, an invited or non-binding step, or (``title``: the programme's name) a role the name is not about."""
    found = [d for d in parse_dates(quote, day.year, order=numeric_date_order(url, quote))
             if (d["start"].month, d["start"].day) == (day.month, day.day)]
    def labelled(d: dict) -> bool:
        before, behind = quote[:d["span"][0]], quote[d["span"][1]:]
        if _AFTER_BEFORE.search(before) or _AFTER_BEHIND.search(behind) or _STEP_BEFORE.search(before) \
                or _SPEND_BEFORE.search(before):
            return True
        if title is not None and not re.search(_LATER_PHASE, title, re.I) and _phase(before, behind):
            return True
        return title is not None and (_other_role(_ROLE_BEFORE.search(before), title)
                                      or _other_role(_ROLE_BEHIND.search(behind), title))

    return bool(found) and all(map(labelled, found))


# "Applications for the Rice MBA are open. Round 2 deadline: January 6.": a site-wide banner above every page.
_BANNER = re.compile(r"\b[Aa]pplications?\s+for\s+(?:the\s+|our\s+)?(?P<name>[A-Z][^.!?:]{2,60}?)\s+(?:are|is)\s+(?:now\s+)?open\s*[.!]*\s*$")


def other_programmes_banner(text: str, quote: str, title: Optional[str]) -> bool:
    """The sentence right before ``quote``, everywhere it stands in ``text``, opens applications for something whose
    name shares no word with ``title``."""
    own = set(re.findall(r"[a-z0-9]{3,}", (title or "").lower()))
    at = [m.start() for m in re.finditer(re.escape(quote.strip()), text)] if quote.strip() else []
    if not own or not at:
        return False
    def banner(i: int) -> bool:
        found = _BANNER.search(text[max(0, i - 140):i])
        words = re.findall(r"[A-Za-z0-9]{3,}", found.group("name")) if found else []
        named = [w for w in words if w[0].isupper()]
        return len(named) >= 2 and not own & {w.lower() for w in named}
    return all(map(banner, at))


# "Applications are open for the second edition of Fit 4 Scale." on the page of Fit 4 Start.
_OPEN_FOR = re.compile(r"\bopen\s+for\s+(?:the\s+)?(?:[\w-]+\s+edition\s+of\s+)?(?P<name>[A-Z][\w'’&-]*(?:\s+[A-Z0-9][\w'’&-]*)+)")


def opens_sibling(title: Optional[str], quote: Optional[str]) -> bool:
    """``quote`` opens a programme whose name is ``title``'s but for its last word (never a number or a year)."""
    found = _OPEN_FOR.search(quote or "")
    own = re.findall(r"\w+", re.sub(r"\([^)]*\)", " ", title or "").lower())
    named = re.findall(r"\w+", found.group("name").lower()) if found else []
    return (len(named) == len(own) >= 2 and named[:-1] == own[:-1] and named[-1] != own[-1]
            and named[-1].isalpha() and own[-1].isalpha())
