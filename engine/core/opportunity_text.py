"""Generic date, status and quote logic for opportunity pages (stdlib only).

Pure functions on page text: no seeds, no category config, no lake/S3 access.
Moved verbatim out of categories/programme_core.py; that module re-exports every name."""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Dict, Iterable, List, Optional, Tuple, Union

from core import name_match

MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)

MONTH_PATTERN = "|".join(MONTHS) + "|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec"

APPLICANT_ACTION_TOKENS = (
    "applications open", "apply now", "apply by", "application deadline",
    "applications close", "applications are accepted", "applications accepted",
    "intern applications", "contributor applications", "application period",
    "rolling basis", "applications are rolling", "processed on a rolling basis",
)

# These are deliberately data, not source adapters.  Each cue is checked
# against a nearby date before it can create an applicant window.
APPLICANT_DEADLINE_TOKENS = (
    "deadline for the contributors applications",
    "application deadline", "applicant deadline", "applicant deadlines",
    "applications are due", "applications due", "application is due", "application due",
    "nominations due", "nomination deadline", "hard deadline",
    "cutoff date", "cut-off date", "application close on",
    "applications close on", "application closes on", "applications closes on",
    "application close at", "applications close at", "application closes at",
    "applications closes at", "application closed at", "applications closed at",
    "submission deadline", "deadline to apply", "apply by", "apply here by", "apply online by", "apply now by",
    "applications close", "application close", "applications closed", "application closed",
    "closes on", "close on", "closing date", "last date", "last day to apply",
    "last day for applications", "due date", "due by", "due on", "submit by",
    "submitted by", "received by", "submitted no later than", "received no later than", "apply no later than",
    "apply until", "applications until",
    "open until", "accepted until", "accepting applications until", "available until",
    "open through", "open thru", "accepted through", "accepting applications through",
    "closing of online registration", "closing of registration", "closing of applications",
    "closing of application", "close of applications", "close of application",
    "is due", "are due", "deadline",
    "registration deadline", "registrations close", "registration closes", "registrations closes",
    "registration ends", "registrations end", "registration close", "last date to register",
    "register by", "registrations until", "registration until", "apply before", "applications end",
    "applications will close", "applications will be accepted until",
    "window will close", "window closes", "portal will close", "portal closes",
    # "Applications: Due February 3." (a label, then the due date)
    "applications: due", "application: due",
    # "Submit before 13:00 CET on 8 January 2027"
    "submit before", "submitted before",
)

_DEADLINE_EXCLUSION_TOKENS = (
    "recommend", "reference", "referee", "letter", "mentor", "mentoring",
    "sign-up", "sign up", "host organi", "organisation sign", "organization sign",
    "notif", "announce", "decision", "interview", "webinar", "info session",
    "information session", "orientation", "refund", "payment", "tuition due",
    # Third parties and current holders, not applicants: a supervisor's confirmation, a
    # scholarship holder's change / extension request.
    "supervisor", "the requests", "change request", "extension request",
    # After a decision, not an application: "All appeals must be submitted before April 9".
    "appeal", "objection", "complaint", "grievance",
    # A selected applicant's answer: "Deadline to accept/decline travel grants".
    "accept/decline", "accept or decline",
)

# "All application materials (including letters of recommendation) are due", "applications and recommendation
# letters are due", "Applications (including reference letters) should be submitted": letters named beside the
# application do not make it a letters' deadline. The application comes first; a letters-only date stays out.
_A_LETTER = (r"(?:(?:the|all|any|your|two|three|\d)\s+)?(?:(?:of\s+)?letters?\s+of\s+(?:recommendation|reference|support)"
             r"|(?:recommendation|reference)\s+letters?|recommendations?(?:\s+letters?)?|references?)")
_LETTERS_BESIDE = re.compile(
    r"\bapplications?(?:\s+(?:materials?|forms?|packages?|packets?|documents?))?"
    r"(?:\s*\(\s*(?:including|and|with|plus)\s[^()]{0,60}\)"
    r"|,?\s+(?:including|and|with|plus|as\s+well\s+as|along\s+with)\s+" + _A_LETTER + r"(?:\s+and\s+" + _A_LETTER + r")?)", re.I)

ORGANIZER_WINDOW_TOKENS = (
    "mentor sign up", "mentors sign up", "mentoring organization",
    "mentoring organisation", "accepting proposals", "project submission",
    "mentor applications", "organization registration", "organisation registration",
    "call for mentors", "call for projects",
    "mentor and organization applications", "mentor and organisation applications",
    "mentors and organizations", "mentors and organisations",
    # Host organisations offering placements (students apply later).
    "submit an offer", "submit offers", "submit internship offers",
)

# Applications made by institutions ("considers applications once a year from colleges
# interested in becoming a participating institution"): their dates are not an applicant's,
# unless the deadline's own sentence names an individual applicant.
_INSTITUTION_APPLICANTS = re.compile(
    r"\bapplications?\b[^.]{0,40}\bfrom\s+(?:colleges|universities|institutions|schools|departments)\b"
    r"|\bparticipating\s+(?:institutions?|colleges|universities|schools)\b", re.I)
_INDIVIDUAL_APPLICANT = re.compile(r"\b(?:students?|applicants?|candidates?|you|nominees?|fellows?|scholars?|individuals?)\b", re.I)


def _institution_dates(sentence: str, previous: str) -> bool:
    """The deadline in ``sentence`` is for institutions applying (its own or the previous
    sentence says so) and the sentence names no individual applicant."""
    return bool((_INSTITUTION_APPLICANTS.search(sentence) or _INSTITUTION_APPLICANTS.search(previous))
                and not _INDIVIDUAL_APPLICANT.search(sentence))


# "Applications are open from October 21st to February 7th", "The applications for next
# academic year are open from November 1st to February 15th 2027": an applicant window
# stated as the period applications are open. The application must be the subject (at most
# 60 characters before "open", no clause break), and "open" must be followed by
# from/between, so the dates that follow are the window's own.
_OPEN_FROM = re.compile(
    r"\bapplic\w*\b[^.;:]{0,60}?\b(?:are|is|will\s+be|remain)\s+(?:now\s+)?open\s+(?:from|between)\b", re.I)

ROLLING_TOKENS = (
    "rolling basis", "applications are rolling", "rolling application", "processed on a rolling basis",
    "rolling admission", "accepted year-round", "accepted year round", "apply year-round",
    "accepting applications year", "applications year-round", "no deadline", "apply anytime", "apply any time",
)

# Always-open wording a token list cannot hold safely: the applications (proposals,
# nominations) themselves are accepted all year, or fall due on a day of every month
# ("Elevate proposals are now accepted all year round", "The nominations for the SERB Power
# Fellowship are accepted throughout the year", "Applications are due on the 1st of each
# month"). Present tense only, the verb right after the subject: "were accepted", "are no
# longer accepted" and "donations are accepted all year" never match.
_ROLLING_STATEMENT = re.compile(
    r"\b(?:applications?|proposals?|nominations?)\s+(?:[\w\-]+\s+){0,6}?(?:are|is|will\s+be)\s+(?:now\s+)?"
    r"(?:accepted|received|considered|reviewed\s+and\s+accepted)\s+(?:all\s+year(?:\s+round)?|year[- ]round|throughout\s+the\s+year)\b"
    r"|\bapply\s+(?:now\s+)?(?:all\s+year(?:\s+round)?|year[- ]round|throughout\s+the\s+year)\b"
    r"|\b(?:applications?|proposals?)\s+(?:are|is)\s+due\s+(?:on\s+)?the\s+\d{1,2}(?:st|nd|rd|th)\s+(?:day\s+)?of\s+(?:each|every)\s+month\b",
    re.I)


# "All other students can apply throughout the year": one group's opening, not the programme's.
_NOTIFIED_ROLLING = re.compile(r"\b(?:notified|notifications?\s+(?:are|is|will\s+be)\s+(?:(?:made|sent)\s+)?)\s*on\s+a\s+rolling\s+basis\b", re.I)
_ONE_GROUPS_OPENING = re.compile(r"(?:^|(?<=[.!?]\s))(?:all\s+)?other\s+(?:students|applicants)\s+(?:can|may)\s+apply\b[^.!?]*[.!?]?", re.I)


def states_rolling(text: str) -> bool:
    """The page states applications are always open (``ROLLING_TOKENS`` or ``_ROLLING_STATEMENT``)."""
    text = _NOTIFIED_ROLLING.sub(" ", _ONE_GROUPS_OPENING.sub(" ", text or ""))
    return any(token in text.lower() for token in ROLLING_TOKENS) or bool(_ROLLING_STATEMENT.search(text))


# "Apply anytime now until October 31st": always open only up to the day it names.
_ROLLING_UNTIL = re.compile(r"\b(?:any\s?time|rolling\s+basis)(?:\s+now)?\s+(?:until|till|through)\s+", re.I)


def rolling_over(text: str, today: date) -> bool:
    """The rolling statement names its own last day and that day has passed."""
    for match in _ROLLING_UNTIL.finditer(text or ""):
        days = parse_dates(text[match.end():match.end() + 30], None, today)
        if days and days[0]["span"][0] == 0 and days[0]["end"] < today:
            return True
    return False


def rolling_quote(text: str) -> Optional[str]:
    """The sentence that states applications are always open, else None."""
    text = _NOTIFIED_ROLLING.sub(" ", _ONE_GROUPS_OPENING.sub(" ", text or ""))
    quote = _quote_with(text, ROLLING_TOKENS)
    if quote:
        return quote
    for _, _, sentence in _sentences(text or ""):
        if _ROLLING_STATEMENT.search(sentence):
            cleaned = _clean_quote(sentence)
            if is_quality_evidence(cleaned) and len(cleaned) <= 300:
                return cleaned
    return None


_LEXICAL_RELEVANCE_TOKENS = ("application", "apply", "admission", "enrollment", "enrolment", "registration", "deadline", "eligibility", "cohort", "fellowship", "fellows", "programme", "program")

_CLOSED_PATTERNS = (
    re.compile(r"\bapplications?\s+(?:are\s+)?now\s+closed\b", re.I),
    re.compile(r"\bapplications?\s+(?:are\s+)?closed\b", re.I),
    # "Applications are currently closed", "Applications for the 2027 Loran Award are
    # closed": the subject is the
    # applications (or nominations), at most a short "for ..." phrase between.
    re.compile(r"\b(?:applications?|nominations)\s+(?:for\s+[^.;:,]{1,60}?\s+)?(?:are|is)\s+"
               r"(?:now\s+|currently\s+)?closed\b", re.I),
    re.compile(r"\bno\s+longer\s+accepting\s+(?:new\s+)?applications?\b", re.I),
    re.compile(r"\bclosed\s+to\s+new\s+(?:applicants|applications|entrants)\b", re.I),
    # "Applications for 2027 Fellowships have now closed" (never "once applications have closed").
    re.compile(r"^(?:(?!\b(?:once|after|when|whenever|if|until|before|unless)\b).)*?\bapplications?\s+"
               r"(?:for\s+[^.;:,]{1,60}?\s+)?(?:have|has)\s+(?:now\s+)?closed\b", re.I),
    # "NASA is not accepting NPP applications at this time" (not late, incomplete or paper ones).
    re.compile(r"\bnot\s+accepting\s+(?:(?!late\b|incomplete\b|paper\b|international\b|e-?mail)[\w-]+\s+){0,2}"
               r"applications?\s+(?:at\s+this\s+time|at\s+present|at\s+the\s+moment)\b", re.I),
    re.compile(r"\bnot\s+(?:currently\s+)?(?:open\s+for|accepting)\s+(?:new\s+)?applications?\b", re.I),
    re.compile(r"\bclosed\s+for\s+(?:20\d{2}(?:\s*/\s*20\d{2})?|the\s+20\d{2}\s+(?:cohort|cycle))\b", re.I),
    # "The application portal for 2026/2027 has closed for this cycle", "the application period ... is closed";
    # never a rule about later ("once the application window has closed, we review").
    re.compile(r"^(?:(?!\b(?:once|after|when|whenever|if|until|before|unless)\b).)*?\b(?:application|nomination|submission)s?\s+"
               r"(?:period|window|portal|round|cycle)\b[^.;:]{0,60}?\b(?:is|has)\s+(?:now\s+|officially\s+|currently\s+)?closed\b"
               r"(?![^.]*\b(?:will|to)\s+(?:re-?)?open\b)", re.I),
    re.compile(r"^(?:(?!\b(?:once|after|when|whenever|if|until|before|unless)\b).)*?\bapplication\s+deadline\s+"
               r"(?:for\s+[^.;:,]{1,60}?\s+)?has\s+(?:now\s+)?passed\b", re.I),
    re.compile(r"\bwill\s+not\s+(?:re-?)?open\s+for\s+the\s+20\d{2}\s+(?:call|round|cycle|competition)\b", re.I),
)

# This round is not run: "We will not be running the REU in summer 2027", "We will not be offering our REU
# program in 2027", "This REU Program will not be taking applications for 2027", "We are not accepting
# applications this year". The subject is the programme's own voice; the year or "this year" names the round.
_ROUND_NAMED = (r"(?:(?:in|for|during)\s+)?(?:(?:the\s+)?summer\s+(?:of\s+)?)?(?P<year>20\d\d)\b|"
                r"(?P<this>this\s+(?:year|summer))\b")
_NOT_RUNNING = re.compile(
    r"\b(?:we|(?:this|the|our)\s+(?:[\w-]+\s+){0,4}?(?:program(?:me)?|REU|site))\s+"
    r"(?:will\s+not|won['\u2019]t|are\s+not|is\s+not|are\s+(?:currently|unfortunately)\s+not)\s+(?:be\s+)?"
    r"(?:(?:running|offering|hosting|holding|conducting)\s+(?:(?:the|our|a|an|this)\s+)?(?:[\w-]+\s+){0,3}?"
    r"(?:REU|program(?:me)?|site)(?:\s+(?:site|program(?:me)?))?"
    r"|(?:offered|held|run|hosted)"
    r"|(?:taking|accepting|receiving)\s+(?:new\s+)?applications?)"
    r"\s+(?:" + _ROUND_NAMED + r")(?!\s+from\b)", re.I)
_CONDITIONAL = re.compile(r"\b(?:if|unless|when|whenever|once|after|until|before|in\s+case|may|might)\b", re.I)
# The page's own status line, whole: "(Applications closed)".
_CLOSED_LINE = re.compile(r"^(?:\(\s*applications?\s+(?:(?:are|is)\s+)?(?:(?:now|currently)\s+)?closed\s*\)"
                          r"|applications?\s+(?:(?:now|currently)\s+)?closed)\s*[.!]?$", re.I)


def not_running_quote(text: str, today: date) -> Optional[str]:
    """The sentence saying the coming round is not run, or a whole line saying applications are closed, else
    None. Never from a conditional ("If we are not running ...") or a rule about one kind of applicant."""
    for _, _, sentence in _sentences(text or ""):
        if _CLOSED_LINE.match(sentence):
            return _clean_quote(sentence.rstrip(".!"))
        found = _NOT_RUNNING.search(sentence)
        # "... not accepting applications for 2027 yet / until January" is a "not yet", no closing.
        if not found or _CONDITIONAL.search(sentence[:found.end()]) or _OTHER_ROLE.search(sentence) \
                or re.search(r"\b(?:yet|until)\b", sentence[found.end():], re.I):
            continue
        year = found.group("year")
        # This year's summer is over by September: a note about it says nothing of the next round.
        if year and (int(year) < today.year or int(year) == today.year and today.month > 8):
            continue
        return _clean_quote(sentence)
    return None


# The programme itself is over ("The final call of X closed on October 1st 2024", "No more new applications are
# sought for this fund"). A date elsewhere on such a page (a site-wide "Next deadline" banner) is another programme's.
_ENDED_PATTERN = re.compile(
    r"\b(?:program(?:me)?|fund|award|fellowship|grant|scholarship)s?\s+(?:is|are|remains?)\s+(?:currently\s+|now\s+)?on\s+(?:an?\s+)?(?:indefinite\s+)?hiatus\b"
    r"|\bis\s+now\s+closed\s+and\s+has\s+been\s+(?:integrated|replaced|merged|discontinued|succeeded)\b"
    r"|\bfinal\s+(?:open\s+)?call\b[^.]{0,60}?\b(?:has\s+)?closed\b"
    r"|\bno\s+(?:more\s+)?(?:new\s+)?app?lications\s+are\s+(?:being\s+)?(?:sought|accepted)\s+for\s+this\b"
    # the whole sentence, about this very programme; it beats a placeholder such as "TBD (Rolling Applications)"
    r"|^we\s+are\s+not\s+currently\s+accepting\s+applications\s+for\s+this\s+(?:program(?:me)?|fellowship|grant|accelerator|cohort)\s*[.!]*$"
    r"|\bno\s+longer\s+possible\s+to\s+submit\s+new\s+(?:projects|proposals|applications)\b"
    r"|\bno\s+(?:further|more|future|new)\s+(?:open\s+)?(?:calls?|rounds?)\b[^.;]{0,50}?\b(?:planned|scheduled|foreseen|expected)\b"
    # "Not offered for 2027 commencing students", "further programs will not be offered", "There will not be a call in 2023"
    r"|\bnot\s+(?:being\s+)?offered\s+(?:for|in)\s+(?:the\s+)?20\d{2}\b"
    r"|\b(?:further|future|new)\s+(?:program(?:me)?s?|scholarships?|awards?|calls?|rounds?)\s+will\s+not\s+be\s+(?:offered|held|awarded)\b"
    r"|\bthere\s+will\s+(?:not\s+be|be\s+no)\s+(?:a\s+|an\s+|further\s+|new\s+)?(?:open\s+)?calls?\s+(?:in|for)\s+20\d{2}\b", re.I)


def ended_quote(text: str) -> Optional[str]:
    """The sentence saying the programme takes no applications any more, else None."""
    return next((_clean_quote(s) for _, _, s in _sentences(text or "") if _ENDED_PATTERN.search(s)), None)


# The programme's own status line, whole: "This scholarship is closed.", "The call is closed."
_STATUS_CLOSED = re.compile(r"^(?:this|the)\s+(?:(?:[A-Z][\w'\u2019-]*|of|for|the|and|&)\s+){0,8}(?:scholarship|fellowship|award|grant|call|competition|program(?:me)?|bursary|prize|round)\s+"
                            r"is\s+(?:now\s+|currently\s+)?closed\s*[.!]?$", re.I)

_GENERIC_CLOSED_PATTERN = re.compile(r"\bnow\s+closed\b", re.I)

_CLOSED_CONTEXT_PATTERN = re.compile(r"\b(?:applications?|admissions?|enro(?:l|ll)ments?|registrations?)\b", re.I)

_OPENING_PATTERNS = (
    re.compile(r"\bapplications?\s+open\s+in\s+(?:20\d{2}|(?:January|February|March|April|May|June|July|August|September|October|November|December)\b)", re.I),
    re.compile(r"\bopens?\s+(?:on\s+)?(?:20\d{2}|(?:January|February|March|April|May|June|July|August|September|October|November|December)\b)", re.I),
    re.compile(r"\bcheck\s+back\b", re.I),
    re.compile(r"\bwill\s+open\b", re.I),
)

def _month_number(name: str) -> int:
    prefix = name.capitalize()[:3]
    for index, month in enumerate(MONTHS):
        if month.startswith(prefix):
            return index + 1
    raise ValueError(name)

_ORD = r"(?:st|nd|rd|th)?"

_PAST_HINT = re.compile(r"\b(?:closed|ended|passed|expired|concluded|was|were)\b", re.I)

# A yearless date that passed at most this many days ago is the cycle that just
# closed, never next year's: the page has not stated the next cycle yet.
RECENT_PAST_DAYS = 120


def _infer_occurrence(at, today: date, past_hint: bool = False) -> date:
    """The occurrence ``at(year)`` a page read on ``today`` means (see ``infer_year``)."""
    if past_hint:
        candidate = at(today.year)
        return candidate if candidate <= today else at(today.year - 1)
    for year in (today.year + 1, today.year, today.year - 1):
        try:
            candidate = at(year)
        except ValueError:
            continue
        if candidate <= today and (today - candidate).days <= RECENT_PAST_DAYS:
            return candidate  # the most recent past occurrence, still within reach
    candidate = at(today.year)
    return candidate if candidate >= today else at(today.year + 1)


def infer_year(month: int, day: int, today: date, past_hint: bool = False) -> date:
    """The occurrence of a yearless month/day that a page read on ``today`` means.

    The current cycle, never pushed forward to look live: a date that passed at
    most ``RECENT_PAST_DAYS`` ago is that past date (across a new year too: "20
    December" read on 5 January is last December); an earlier passed date is next
    year's ("15 January" read in November); otherwise this year's coming date.
    Past-tense text (``past_hint``) always means the last occurrence. Raises
    ValueError for an impossible date (29 February in a common year)."""
    return _infer_occurrence(lambda year: date(year, month, day), today, past_hint)


# Official recurring rules: "first Tuesday in September", "last Friday of January".
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_NTH = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "last": -1}
_RULE_RE = re.compile(
    r"\b(?P<nth>first|second|third|fourth|last|1st|2nd|3rd|4th)\s+(?P<wd>" + "|".join(_WEEKDAYS) + r")s?"
    r"\s+(?:in|of)\s+(?P<month>" + MONTH_PATTERN + r")\b(?:,?\s+(?P<year>20\d{2})\b)?", re.I)


def rule_date(rule: Dict, year: int) -> date:
    """The day a weekday rule ({nth, weekday, month}) names in ``year`` ("last Friday in
    January 2027" -> 2027-01-29). Raises ValueError when the month has no such day."""
    month, weekday, nth = rule["month"], rule["weekday"], rule["nth"]
    if nth < 0:
        last = date(year + (month == 12), month % 12 + 1, 1).toordinal() - 1
        last_day = date.fromordinal(last)
        return date.fromordinal(last - (last_day.weekday() - weekday) % 7)
    first = date(year, month, 1)
    return date(year, month, 1 + (weekday - first.weekday()) % 7 + 7 * (nth - 1))


def infer_rule(rule: Dict, today: date, past_hint: bool = False) -> date:
    """The current-cycle day of a yearless weekday rule, placed like ``infer_year``."""
    return _infer_occurrence(lambda year: rule_date(rule, year), today, past_hint)


def occurrence_before(item: Dict, end: date) -> date:
    """The latest occurrence of a yearless parsed date (month/day or weekday rule) that
    does not fall after ``end`` (an opening placed in the cycle its deadline closes)."""
    rule = item.get("rule")
    for year in (end.year, end.year - 1):
        try:
            candidate = rule_date(rule, year) if rule else date(year, item["start"].month, item["start"].day)
        except ValueError:
            continue
        if candidate <= end:
            return candidate
    return item["start"]


# A year the page states near a date: one year, or a two-year span (``_year_near``).
NearbyYear = Union[int, Tuple[int, int], None]


def _span_occurrence(at, span: Tuple[int, int], today: Optional[date], past_hint: bool) -> date:
    """The occurrence ``at(year)`` of a yearless date near a stated academic-year span
    ("2026-2027", "AY 2026-27"): the span names two years, so it does not pin one. The
    yearless rule at ``today`` places the date (``_infer_occurrence``), kept inside the
    span's two years: a placement past the span is the span's last year, one before it
    the first year. Without ``today``, the span's first year."""
    first, last = span
    if today is None:
        return at(first)
    candidate = _infer_occurrence(at, today, past_hint)
    if candidate.year > last:
        return at(last)
    if candidate.year < first:
        return at(first)
    return candidate


def _infer_date(month: str, day: str, year: Optional[str], nearby_year: NearbyYear,
                today: Optional[date], past_hint: bool) -> Tuple[Optional[date], bool]:
    """Build a date; a missing year comes from ``nearby_year`` (the page states it),
    else ``infer_year`` (when ``today`` is given)."""
    month_no = _month_number(month) if not str(month).isdigit() else int(month)
    try:
        if year:
            return date(int(year), month_no, int(day)), False
        if isinstance(nearby_year, tuple):
            return _span_occurrence(lambda y: date(y, month_no, int(day)), nearby_year, today, past_hint), True
        if isinstance(nearby_year, _SummerRound) and month_no >= 9:
            return date(nearby_year - 1, month_no, int(day)), False
        if nearby_year is not None:
            return date(nearby_year, month_no, int(day)), False
        if today is None:
            return None, False
        return infer_year(month_no, int(day), today, past_hint), True
    except ValueError:
        return None, False

def _range_start(start: date, end: date) -> date:
    """``start``'s month/day in the latest year that does not put it after ``end``."""
    for year in (end.year, end.year - 1):
        try:
            candidate = date(year, start.month, start.day)
        except ValueError:  # 29 February
            candidate = date(year, start.month, 28)
        if candidate <= end:
            return candidate
    return start


# --------------------------------------------------------------------------- #
# Numeric date order: is "05/04/2027" 5 April (day first) or May 4 (month first)?
# --------------------------------------------------------------------------- #
DAY_FIRST, MONTH_FIRST, ORDER_UNKNOWN = "dmy", "mdy", "unknown"
# Top-level domains whose sites write numeric dates day first (the national convention).
DAY_FIRST_TLDS = frozenset((
    "uk", "ie", "au", "nz", "in", "pk", "bd", "lk", "np", "sg", "my", "hk", "za", "ng", "ke", "gh", "ug", "tz",
    "de", "fr", "es", "it", "nl", "be", "ch", "at", "pt", "se", "no", "dk", "fi", "is", "pl", "cz", "sk", "hu",
    "ro", "bg", "gr", "hr", "si", "rs", "lt", "lv", "ee", "lu", "ru", "ua", "tr", "il", "eg", "ae", "sa", "qa",
    "br", "ar", "cl", "co", "pe", "mx", "id", "vn", "th", "eu",
))
# Top-level domains of the United States, where numeric dates are written month first.
MONTH_FIRST_TLDS = frozenset(("edu", "gov", "mil", "us"))
_SLASH_DATE = re.compile(r"(?<![\d/.-])(\d{1,2})/(\d{1,2})/(?:20\d{2}|\d{2})(?![\d/-])")


def text_date_order(text: Optional[str]) -> Optional[str]:
    """The order the text's own slash dates prove: ``DAY_FIRST`` when one writes a first part above 12
    ("22/02/2027") and none a second part above 12, ``MONTH_FIRST`` the other way round, else None."""
    first = second = False
    for m in _SLASH_DATE.finditer(text or ""):
        first |= int(m.group(1)) > 12
        second |= int(m.group(2)) > 12
    return DAY_FIRST if first and not second else MONTH_FIRST if second and not first else None


def numeric_date_order(url: Optional[str], text: Optional[str] = None) -> str:
    """How an ambiguous slash date (both parts 12 or less) on this page is read, by evidence: the page's own
    unambiguous slash dates (``text_date_order``), else its host's national convention (``DAY_FIRST_TLDS``:
    .uk, .ac.uk, .au, .in, ...; ``MONTH_FIRST_TLDS``: .edu, .gov, .us), else ``ORDER_UNKNOWN`` (a .com,
    .org or .ca page that proves nothing: the date is not read, as a wrong deadline is worse than none)."""
    by_text = text_date_order(text)
    if by_text:
        return by_text
    host = str(url or "").strip().lower()
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", host).split("/")[0].split("?")[0].split("#")[0].split(":")[0]
    tld = host.rstrip(".").rsplit(".", 1)[-1] if "." in host else ""
    return DAY_FIRST if tld in DAY_FIRST_TLDS else MONTH_FIRST if tld in MONTH_FIRST_TLDS else ORDER_UNKNOWN


# "home-banner-25-Sep-2026.jpg" printed on a page: the day a picture was made.
_PICTURE_FILE = re.compile(r"\S+\.(?:jpe?g|png|webp|gif|svg|avif)\b(?:\?\S*)?", re.I)


def parse_dates(text: str, nearby_year: NearbyYear = None, today: Optional[date] = None,
                past_hint: Optional[bool] = None, order: str = MONTH_FIRST) -> List[Dict]:
    """Parse supported dates/ranges into ``start``, ``end`` and exactness.

    Handles ``Jan 15, 2027``, ``15 January 2027``, ``January 15th``, ISO and
    numeric dates (``15.01.2027`` and ``15-01-2027`` day-first; a slash date with a part
    above 12 or two equal parts is unambiguous; any other slash date is read in ``order``:
    the page's ``numeric_date_order``, ``MONTH_FIRST`` by default; with ``ORDER_UNKNOWN``
    the text's own slash dates decide, else the date is not read).
    A missing year is taken from ``nearby_year``, else (when ``today`` is given)
    inferred as the next occurrence, or the last one for past-tense text.
    """
    results: List[Dict] = []
    text = _PICTURE_FILE.sub(lambda m: " " * len(m.group(0)), text or "")  # same length: spans stay true
    if past_hint is None:
        past_hint = bool(_PAST_HINT.search(text or ""))
    if order == ORDER_UNKNOWN:
        order = text_date_order(text) or ORDER_UNKNOWN
    range_re = re.compile(
        rf"\b(?P<sm>{MONTH_PATTERN})\s+(?P<sd>\d{{1,2}}){_ORD}\s*(?:[–—-]|\bto\b)\s*"
        rf"(?P<em>{MONTH_PATTERN})?\s*(?P<ed>\d{{1,2}})(?!:\d{{2}}){_ORD}(?:,?\s*(?P<year>20\d{{2}}))?\b", re.I)  # "March 15 - 18:00 UTC" is a day and a time
    consumed: List[Tuple[int, int]] = []

    def add(match, value, exact, inferred=False):
        item = {"start": value[0], "end": value[1], "quote": match.group(0), "exact": exact, "span": match.span()}
        if inferred:
            item["inferred"] = True
        results.append(item)
        consumed.append(match.span())

    def free(match) -> bool:
        return not any(a <= match.start() < b for a, b in consumed)

    for match in range_re.finditer(text):
        start, inf1 = _infer_date(match.group("sm"), match.group("sd"), match.group("year"), nearby_year, today, past_hint)
        end, inf2 = _infer_date(match.group("em") or match.group("sm"), match.group("ed"), match.group("year"), nearby_year, today, past_hint)
        if start and end:
            if (inf1 and inf2) or (match.group("year") and start > end):
                # A yearless range is placed by its end ("November 1 - February 10":
                # the end is the inferred occurrence, the range began before it). A
                # year stated only after the end ("November 1st to February 15th 2027")
                # is the end's year: a start after the end began the year before.
                start = _range_start(start, end)
            add(match, (start, end), True, inf1 or inf2)
    # ISO, or the Korean "2027. 1. 5." (always year first)
    iso_re = re.compile(r"\b(?P<year>20\d{2})(?:-(?P<month>\d{2})-(?P<day>\d{2})\b|\.\s(?P<m2>\d{1,2})\.\s(?P<d2>\d{1,2})\.)")
    for match in iso_re.finditer(text):
        try:
            value = date(int(match.group("year")), int(match.group("month") or match.group("m2")),
                         int(match.group("day") or match.group("d2")))
        except ValueError:
            continue
        add(match, (value, value), True)
    numeric_re = re.compile(r"(?<![\d/.-])(?P<a>\d{1,2})(?P<sep>[/.-])(?P<b>\d{1,2})(?P=sep)(?P<y>20\d{2}|\d{2})(?![\d/-])")
    for match in numeric_re.finditer(text):
        if not free(match):
            continue
        if match.group("sep") == "-" and len(match.group("y")) != 4:
            continue  # "30-11-26" is too ambiguous; only dash dates with a 4-digit year
        a, b = int(match.group("a")), int(match.group("b"))
        year = int(match.group("y"))
        year += 2000 if year < 100 else 0
        if match.group("sep") in ".-" or a > 12:
            month, day = b, a
        elif b > 12 or a == b or order == MONTH_FIRST:
            month, day = a, b
        elif order == DAY_FIRST:
            month, day = b, a
        else:
            continue  # "05/04/2027" with no evidence of the page's order: not read
        try:
            value = date(year, month, day)
        except ValueError:
            continue
        add(match, (value, value), True)
    for match in _RULE_RE.finditer(text):
        if not free(match):
            continue
        rule = {"nth": _NTH[match.group("nth").lower()], "weekday": _WEEKDAYS.index(match.group("wd").lower()),
                "month": _month_number(match.group("month"))}
        year = int(match.group("year")) if match.group("year") else nearby_year
        try:
            if isinstance(year, tuple):
                value, inferred = _span_occurrence(lambda y: rule_date(rule, y), year, today, past_hint), True
            elif year is not None:
                value, inferred = rule_date(rule, year), False
            elif today is not None:
                value, inferred = infer_rule(rule, today, past_hint), True
            else:
                continue
        except ValueError:
            continue
        add(match, (value, value), bool(match.group("year")), inferred)
        results[-1]["rule"] = rule
    day_first_re = re.compile(
        rf"\b(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)?\s*"
        rf"(?P<day>\d{{1,2}}){_ORD}(?:\s+(?:of\s+)?|-)(?P<month>{MONTH_PATTERN})(?:(?:,?\s+|-)(?P<year>20\d{{2}}))?\b", re.I)
    for match in day_first_re.finditer(text):
        if not free(match):
            continue
        value, inferred = _infer_date(match.group("month"), match.group("day"), match.group("year"), nearby_year, today, past_hint)
        if value:
            add(match, (value, value), bool(match.group("year")), inferred)
    full_re = re.compile(rf"\b(?P<month>{MONTH_PATTERN})\s+(?P<day>\d{{1,2}}){_ORD},?\s+(?P<year>20\d{{2}})\b", re.I)
    for match in full_re.finditer(text):
        if not free(match):
            continue
        value, _ = _infer_date(match.group("month"), match.group("day"), match.group("year"), None, None, False)
        if value:
            add(match, (value, value), True)
    short_re = re.compile(rf"\b(?P<month>{MONTH_PATTERN})\s+(?P<day>\d{{1,2}}){_ORD}\b", re.I)
    for match in short_re.finditer(text):
        if not free(match):
            continue
        value, inferred = _infer_date(match.group("month"), match.group("day"), None, nearby_year, today, past_hint)
        if value:
            results.append({"start": value, "end": value, "quote": match.group(0), "exact": False, "span": match.span(),
                            **({"inferred": True} if inferred else {})})
    results = [item for item in results if not _APPROX_BEFORE.search(text[max(0, item["span"][0] - 40):item["span"][0]])]
    for item in results:
        _match_weekday(text, item)
    return sorted(results, key=lambda item: item["span"][0])


_WEEKDAY_BEFORE = re.compile(r"\b(" + "|".join(_WEEKDAYS) + r")\b,?\s*$", re.I)
_WEEKDAY_START = re.compile(r"^\s*(" + "|".join(_WEEKDAYS) + r")\b", re.I)


def _match_weekday(text: str, item: Dict) -> None:
    """A yearless single date with its weekday ("Wednesday, August 12th", "Friday,
    December 11") placed in a year where that day is another weekday moves one year
    back when that year has the weekday: the stated weekday is closer evidence than a
    year taken from a nearby line ("Spring 2027 Application Deadline. Friday, December
    11" is 2026-12-11). Never forward: a weekday that fits only a later year is an old
    page's ("Saturday, August 7" read in 2026 is 2021's, not 2027's)."""
    if item["start"] != item["end"] or item.get("rule") or re.search(r"\b20\d{2}\b", item["quote"]):
        return
    named = _WEEKDAY_START.match(item["quote"]) or _WEEKDAY_BEFORE.search(text[max(0, item["span"][0] - 12):item["span"][0]])
    if not named:
        return
    weekday = _WEEKDAYS.index(named.group(1).lower())
    value = item["start"]
    if value.weekday() == weekday:
        return
    try:
        earlier = value.replace(year=value.year - 1)
    except ValueError:  # 29 February
        return
    if earlier.weekday() == weekday:
        item["start"] = item["end"] = earlier
        item["inferred"] = True

# "the Sunday closest to 1 December", "around 15 March": an anchor, not the date itself.
# parse_dates drops it; a yearly statement keeps only its month (detect_*_pattern).
_APPROX_BEFORE = re.compile(r"\b(?:(?:closest|nearest)\s+to|around|approximately|roughly|circa)(?:\s+the)?\s*$", re.I)

# "open through 31 January" is a deadline; "accepted throughout the year" is not.
_WHOLE_WORD_TOKEN_ENDS = ("through", "thru")


# A deadline for a step that is not applying: a selector sending in the people it chose ("for all states to
# submit their delegate selections"), or a document applicants get elsewhere ("to obtain a visa").
_NOT_APPLYING = re.compile(
    r"\bdeadline\b[^.;]{0,40}?\bfor\s+(?!(?:[\w-]+\s+){0,3}(?:students?|applicants?|candidates?|you)\b)(?:[\w-]+\s+){1,4}?"
    r"to\s+(?:submit|send|forward|report|certify)\s+(?:[\w-]+\s+){0,3}?(?:selections?|nominees|winners|finalists|delegates)\b"
    r"|\bdeadline\b[^.;]{0,40}?\bto\s+(?:obtain|secure|get|acquire)\s+(?:[\w-]+\s+){0,3}?(?:visa|passport|(?:test\s+)?scores?|admission)\b", re.I)
# "Complete both steps by 11:59 p.m. on March 31": a clock time to act by names the deadline.
_BY_TIME_ON = r"\bby\s+\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?(?:\s+[A-Z]{2,4})?\s+on\b"
_ACT_BY_TIME = re.compile(r"\b(?:complete|submit|send|return|apply|upload)\b[^.;!?]{0,60}?(?P<cue>" + _BY_TIME_ON + ")"
                          r"(?!\s+(?:\d{1,2}\s+[A-Za-z]+|[A-Za-z]+\s+\d{1,2})\s+or\b)", re.I)  # "30 September or 30 April": neither alone


# "Applications must be completed by April 1", "Submit your application by Friday, February 5", "Applications
# will be accepted at <site> through Feb. 19": the applications are the subject and a day follows the word.
_DAY_AHEAD = (r"(?=\s*(?:the\s+)?(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+)?"
              r"(?:(?:" + MONTH_PATTERN + r")\b|\d{1,2}(?:st|nd|rd|th)?[\s/.-]))")
_APPLICATION_BY = re.compile(
    r"(?:\bapplications?\b[^.;!?]{0,30}?\b(?:must|should)\s+be\s+(?:completed|submitted)(?:\s+(?:online|electronically))?"
    r"|\b(?:submit|complete)\s+(?:your|the|an?|their)\s+(?:(?:completed|online)\s+)?applications?\b"
    r"(?:(?!\bopen)[^.;!?]){0,30}?)"  # "to submit your application is expected to open by Jan 1": an opening
    r"\s+(?P<cue>by|before|no\s+later\s+than)\b" + _DAY_AHEAD, re.I)
_ACCEPTED_TO = re.compile(
    r"\b(?:applications?\b[^;!?]{0,40}?\b(?:are|is|will\s+be)\s+(?:being\s+)?accepted|accepting\s+(?:\w+\s+){0,2}applications?)\b"
    # No day between: "accepted January 18 through March 15" is a range, read whole.
    r"(?:(?!\b(?:(?:" + MONTH_PATTERN + r")\.?\s*\d|\d{1,2}/\d{1,2}/|\d{1,2}(?:st|nd|rd|th)?\s+(?:" + MONTH_PATTERN + r")\b))[^;!?]){0,120}?"
    r"\b(?P<cue>through|until|till)\b" + _DAY_AHEAD, re.I)


def _deadline_cue_matches(sentence: str) -> List[Tuple[int, int, str]]:
    lowered = sentence.casefold()
    matches = []
    for token in APPLICANT_DEADLINE_TOKENS:
        value = token.casefold()
        whole_word = value.endswith(_WHOLE_WORD_TOKEN_ENDS)
        start = lowered.find(value)
        while start >= 0:
            end = start + len(value)
            if not (whole_word and end < len(lowered) and lowered[end].isalnum()):
                matches.append((start, end, token))
            start = lowered.find(value, start + 1)
    matches.extend((m.start("cue"), m.end("cue"), "by time on") for m in _ACT_BY_TIME.finditer(sentence))
    matches.extend((m.start("cue"), m.end("cue"), "application by") for m in _APPLICATION_BY.finditer(sentence))
    matches.extend((m.start("cue"), m.end("cue"), "accepted through") for m in _ACCEPTED_TO.finditer(sentence))
    others = [m.span() for m in _NOT_APPLYING.finditer(sentence)]
    return sorted({m for m in matches if not any(a <= m[0] < b for a, b in others)},
                  key=lambda item: (item[0], -(item[1] - item[0])))

def _closed_not_ahead(parsed: Dict, token: str, nearby_year: NearbyYear, today: Optional[date],
                      order: str = MONTH_FIRST) -> Dict:
    """"Applications closed on 2 December" read on 8 December: a deadline the cue itself
    says has closed is never after the read, even when the page names a later year
    nearby (a programme year: "Applications for the 2027 programme have closed").
    The yearless date is then placed as past-tense text (its last occurrence)."""
    if (today is None or nearby_year is None or "closed" not in token.casefold()
            or parsed["end"] <= today or re.search(r"\b20\d{2}\b", parsed["quote"])):
        return parsed
    redo = parse_dates(parsed["quote"], None, today, True, order)
    if len(redo) != 1:
        return parsed
    return dict(parsed, start=redo[0]["start"], end=redo[0]["end"], inferred=True)


def _same_day_with_year(parsed: Dict, sentence: str, today: Optional[date], order: str) -> Dict:
    """"February 19, 2027: applications close at 23:59 on February 19th": a yearless day takes the year the same
    sentence states for that very day, before any year near it."""
    if re.search(r"\b20\d{2}\b", parsed["quote"]) or parsed["start"] != parsed["end"]:
        return parsed
    day = parsed["start"]
    for other in parse_dates(sentence, None, today, order=order):
        value = other["start"]
        if value == other["end"] and (value.month, value.day) == (day.month, day.day) \
                and str(value.year) in other["quote"]:
            return dict(parsed, start=value, end=value)
    return parsed


def _deadline_candidate(sentence: str, nearby_year: NearbyYear = None, today: Optional[date] = None,
                        order: str = MONTH_FIRST) -> Optional[Dict]:
    """Return the first non-excluded deadline cue with a nearby date."""
    for cue_start, cue_end, token in _deadline_cue_matches(sentence):
        tail = sentence[cue_end:min(len(sentence), cue_end + 100)]
        past = bool(_PAST_HINT.search(sentence[max(0, cue_start - 30):cue_end] + " " + tail))
        for parsed in parse_dates(tail, nearby_year, today, past, order):
            parsed = _same_day_with_year(_closed_not_ahead(parsed, token, nearby_year, today, order), sentence, today, order)
            date_start = cue_end + parsed["span"][0]
            before_date = _LETTERS_BESIDE.sub("application",
                                              sentence[max(0, date_start - 160):date_start])[-60:].casefold()
            if any(exclusion in before_date for exclusion in _DEADLINE_EXCLUSION_TOKENS):
                continue
            return {"token": token, "parsed": parsed, "cue_start": cue_start, "cue_end": cue_end}
    return None

def parse_date(text: str, nearby_year: NearbyYear = None, order: str = MONTH_FIRST) -> Optional[Dict]:
    """Return the first supported date or range, useful to offline callers."""
    values = parse_dates(text, nearby_year, order=order)
    return values[0] if values else None

# "2026-2027", "2026–27", "2026/27", "AY 2026-27": an academic or programme year that
# names two consecutive years.
_YEAR_SPAN = re.compile(r"\b(20\d{2})\s*[-\u2013\u2014/]\s*(20\d{2}|\d{2})\b(?!\s*[-/]\s*\d)")


# A year more than this many years after the read is never the year of a deadline the
# page states for its current cycle: it is a publication, programme-end or history year
# ("published by Princeton University Press in 2029").
FAR_YEAR_AHEAD = 1


# "Last modified March 9, 2026", "(c) 2026": when the page was touched, not the year of a date beside it.
_PAGE_STAMP = re.compile(r"(?:\blast\s+(?:modified|updated|reviewed)\b|\b(?:modified|updated)\s+on\b|\u00a9|\bcopyright\b)[^.;|]{0,30}$", re.I)


def _recent_stamp_year(today: date) -> int:
    """The oldest year of a page stamp that still says the page is kept up: this year, and last year until June."""
    return today.year - (1 if today.month <= 6 else 0)


def _year_near(text: str, position: int, today: Optional[date] = None):
    """The year a page states near ``position`` (the nearest before it, else the nearest
    after it): an int, or (first, last) when that year is part of a two-year span
    ("2026-2027"), which does not pin one year (see ``_span_occurrence``). None when no
    year is near. With ``today`` (the read date), a year more than ``FAR_YEAR_AHEAD``
    after the read's year is not a candidate, nor is the year of a recent page stamp (an old
    stamp still dates the page)."""
    window = text[max(0, position - 320):position + 320]
    years = [m for m in re.finditer(r"\b(20\d{2})\b", window)
             if today is None or int(m.group(1)) <= today.year + FAR_YEAR_AHEAD
             and not (int(m.group(1)) >= _recent_stamp_year(today) and _PAGE_STAMP.search(window[max(0, m.start() - 45):m.start()]))]
    if not years:
        return None
    before = [match for match in years if match.start() <= min(320, position)]
    chosen = before[-1] if before else years[0]
    for span in _YEAR_SPAN.finditer(window):
        first, second = int(span.group(1)), span.group(2)
        last = int(second) if len(second) == 4 else first // 100 * 100 + int(second)
        if last == first + 1 and span.start() <= chosen.start() < span.end():
            return first, last
    return int(chosen.group(1))

def _sentences(text: str) -> Iterable[Tuple[int, int, str]]:
    for match in re.finditer(r"(?:[^.!?\n]|(?<=\d)\.(?=\d)|(?<=\w)\.(?=(?:[a-z0-9-]+\.)*(?:gov|edu|org|com|net)\b|(?:php|html?|aspx|pdf)\b)|(?<=\b[ap])\.(?=m\.)|(?<=\b[ap]\.m)\.(?=[ \t]+[a-z]))+(?:[.!?]|$)", text, re.M):
        yield match.start(), match.end(), match.group(0).strip()

_ABBREV_DOT = re.compile(r"\b(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\.(?=\s*\d)")

# "PhD must be received by <date>": a degree-date eligibility rule, not an application deadline.
_APPLY_WORD = re.compile(r"\b(?:applic\w*|apply|nominat\w*|submi\w*|deadline)", re.I)

_DEGREE_DATE = re.compile(r"\b(?:ph\.?d|doctora(?:te|l)|degree|cannot be received before)\b", re.I)

_NOT_A_DEADLINE = ("opening", "event")


def _role_of(text: str, value: date, nearby_year: NearbyYear, today: Optional[date],
             order: str = MONTH_FIRST) -> Optional[Dict]:
    """The ``date_roles`` entry of ``text`` whose start or end is ``value``."""
    return next((d for d in date_roles(text, nearby_year, today, order) if value in (d["start"], d["end"])), None)


def _not_a_deadline(entry: Optional[Dict]) -> bool:
    """The date is labelled as an opening or an event and does not end a range."""
    if not entry or entry["role"] not in _NOT_A_DEADLINE:
        return False
    return not (entry["role"] == "opening" and entry["range"] in ("range", "end"))


def _cued_deadline(text: str, nearby_year: NearbyYear, today: Optional[date],
                   order: str = MONTH_FIRST) -> Optional[Dict]:
    """The first single date in ``text`` whose own label is a deadline cue."""
    return next((d for d in date_roles(text, nearby_year, today, order)
                 if d["role"] == "deadline" and d["range"] is None), None)


_CLOCK = re.compile(r"\b\d{1,2}:\d{2}\b")


def _bare_date(sentence: str, order: str = MONTH_FIRST) -> bool:
    """A short sentence that is only a date, with or without a time ("15th February 2026.", "March 30 - 18:00 UTC")."""
    dates = parse_dates(sentence, 2000, order=order)
    return (len(sentence) <= 40 and len(dates) == 1
            and not re.sub(r"\b\d{1,2}:\d{2}\b|\b(?:UTC|GMT|AoE|[ECMP][SD]?T|CES?T|IST)\b|[\s.,:;()\-\u2013\u2014]|\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*", "",
                           sentence.replace(dates[0]["quote"], "")))


# An opening paired with a deadline is read from the deadline's own sentence plus at most
# this many short sentences (table cells, label lines) right before it.
PAIR_CONTEXT_SENTENCES = 3
PAIR_CONTEXT_CHARS = 90
_OPENING_SUBJECT = re.compile(r"\b(?:applic\w*|apply|nominat\w*|registration|submissions?|call)\b"
                              r"|\b(?:round|intake|window)\s+(?:\d+\s+)?(?:will\s+)?opens?\b", re.I)
# One line of a fact box: "Opens: 01.02.2027", "Call opens: 1 February 2027".
_FACT_OPENS = re.compile(r"^(?:(?:call|applications?)\s+)?opens?\s*:\s*(?=\S)", re.I)


def _paired_opening(context: str, deadline: date, nearby_year: NearbyYear,
                    today: Optional[date], order: str = MONTH_FIRST) -> Optional[Tuple[date, int]]:
    """(opening, offset of the sentence that labels it) for the applicant opening ``context``
    states before the deadline ``deadline``, else None.

    The date's own label must be an opening cue (``date_roles``) for an application,
    nomination, registration or submission; a yearless opening is placed in the cycle the
    deadline closes (``occurrence_before``); it must fall before the deadline and at most
    a year before it."""
    best = None
    for item in date_roles(context, nearby_year, today, order):
        if item["role"] == "deadline" and deadline in (item["start"], item["end"]):
            break
        if item["role"] != "opening" or item["range"] is not None:
            continue
        # "16 Nov 2026 Registration opens. 15 Jan 2027 Level 0 opens.": in such a list the label follows its date.
        label = re.split(r"[.!?]\s", context[item["span"][1]:item["span"][1] + 60])[0] if item["label_after"] \
            else context[max(0, item["span"][0] - 60):item["span"][0]]
        if not _OPENING_SUBJECT.search(label):
            continue
        opening = occurrence_before(item, deadline) if item.get("inferred") else item["start"]
        if opening < deadline and (deadline - opening).days <= 366:
            cue_at = context.rfind(item["cue"] or "", 0, item["span"][0])
            stop = context.rfind(". ", 0, cue_at) if cue_at > 0 else -1
            best = (opening, stop + 2 if stop >= 0 else 0)
    return best


# A fact box that labels both ends: "Opening date: 01-12-2026. Closing date: 15-03-2027.",
# "Opening date of this fellowship: 8 May 2026. Closing date of this fellowship: 20 June 2026".
_BOX = re.compile(
    r"\b(?:applications?\s+)?open(?:ing|s)?\s+date(?:\s+(?:of|for)\s+(?:this|the)\s+\w+)?\s*[:.]+\s*(?P<open>[^:]{6,40}?)[.;,]?\s+"
    r"(?:applications?\s+)?clos(?:ing|es?)\s+date(?:\s+(?:of|for)\s+(?:this|the)\s+\w+)?\s*[:.]+\s*(?P<close>[^:]{6,40}?)(?=[.;]\s|[.;]?$)", re.I)


def _box_windows(text: str, today: Optional[date], order: str) -> List[Dict]:
    """The windows of fact boxes that label an opening and a closing date, each one full date with its year."""
    out = []
    for box in _BOX.finditer(text):
        ends = [parse_dates(box.group(k), None, today, order=order) for k in ("open", "close")]
        if any(len(d) != 1 or d[0].get("inferred") or not d[0]["exact"] or d[0]["start"] != d[0]["end"] for d in ends):
            continue
        start, end = ends[0][0]["start"], ends[1][0]["start"]
        if start < end and (end - start).days <= 366:
            out.append({"start": start, "end": end, "quote": box.group(0).strip().rstrip(".") + ".",
                        "date_quote": "{} / {}".format(ends[0][0]["quote"], ends[1][0]["quote"]), "exact": True,
                        "token": "closing date", "deadline_cue": True, "opening_paired": True, "basis": "applicant_deadline"})
    return out


def _opening_below(lines: List[str], deadline: date, nearby_year: NearbyYear, today: Optional[date],
                   order: str = MONTH_FIRST) -> Optional[Tuple[date, int]]:
    """(opening, how many lines down) when a fact box states it under the deadline ("Deadline. 01.04.2027.
    Frequency. Yearly. Opens: 01.02.2027."): a labelled line with only that date, a dated year, short lines
    between, before the deadline by at most a year. Else None."""
    for count, line in enumerate(lines[:PAIR_CONTEXT_SENTENCES], 1):
        if len(line) > PAIR_CONTEXT_CHARS:
            return None
        label = _FACT_OPENS.match(line)
        if label and _bare_date(line[label.end():], order):
            item = parse_dates(line[label.end():], nearby_year, today, order=order)[0]
            if not item.get("inferred") and item["start"] < deadline and (deadline - item["start"]).days <= 366:
                return item["start"], count
            return None
    return None


# A stated range of about a whole year ("April 1 to March 31", "1 July - 30 June") or one
# labelled as a fiscal, financial or academic year is a year, not an applicant window.
def _span_quote(text: str, lo: int, hi: int, cut_left: bool, limit: int = 300) -> Optional[str]:
    """The whole sentences of ``text`` that cover ``text[lo:hi]``, at most ``limit``
    chars, else None. A date that opens its sentence ("Deadline:. 15th November 2026")
    keeps the short label sentence before it. ``cut_left``: ``text`` starts mid-text (a
    context window), so with no boundary before ``lo`` the quote starts at a whole word."""
    stop = text.rfind(". ", 0, lo)
    if stop >= 0 and not text[stop + 2:lo].strip():
        label_stop = text.rfind(". ", 0, stop)
        if stop - (label_stop + 2) <= 60 and (label_stop >= 0 or not cut_left):
            stop = label_stop
    if stop >= 0:
        begin = stop + 2
    elif cut_left:
        space = text.find(" ")
        begin = space + 1 if 0 <= space < lo else 0
    else:
        begin = 0
    close = text.find(". ", hi)
    if close >= 0 and not text[hi:close].strip():
        # The date ends its sentence ("January 14, 2027. Application Due."): its label may
        # be the short sentence after it.
        label_close = text.find(". ", close + 2)
        label_end = label_close if label_close >= 0 else len(text)
        if label_end - (close + 2) <= 60:
            close = label_close
    finish = close + 1 if close >= 0 else len(text)
    quote = text[begin:finish].strip()
    return quote if quote and len(quote) <= limit else None


def _sentences_quote(text: str, first: str, last: str, cut_left: bool, limit: int = 300) -> Optional[str]:
    """The whole sentences of ``text`` from the one holding ``first`` through the one
    holding ``last`` (verbatim date quotes, ``last`` at or after ``first``), else None."""
    at = text.find(first) if first else -1
    end_at = text.find(last, at) if at >= 0 and last else -1
    if at < 0 or end_at < 0:
        return None
    return _span_quote(text, at, end_at + len(last), cut_left, limit)


WHOLE_YEAR_DAYS = 330
_YEAR_FOR = re.compile(r"\bapplic\w*\s+for\s+(?:the\s+)?(?:next|upcoming|coming|\d{4}(?:\s*[-\u2013/]\s*\d{2,4})?)\s*$", re.I)
_YEAR_PERIOD_LABEL = re.compile(r"\b(?:fiscal|financial|academic|school|budget)\s+years?\b|\bFY\b", re.I)


def _year_period(window: Dict) -> bool:
    """A window that is one stated range (not an opening paired with a separate
    deadline) spanning about a whole year, or labelled as a fiscal/academic year."""
    if window["start"] == window["end"] or window.get("opening_paired") or " / " in str(window.get("date_quote") or ""):
        return False
    days = (window["end"] - window["start"]).days
    if (days if days >= 0 else days + 366) >= WHOLE_YEAR_DAYS:  # "July 1 - June 30, 2027" wraps
        return True
    quote, date_quote = str(window.get("quote") or ""), str(window.get("date_quote") or "")
    at = quote.find(date_quote) if date_quote else -1
    if at < 0:
        return False
    before = quote[max(0, at - _ROLE_REACH):at]
    label = list(_YEAR_PERIOD_LABEL.finditer(before))
    # The year label is the date's own ("Fiscal year: April 1 - March 31"), not the
    # subject of an applicant label nearer the date ("Academic year applications: ..."),
    # nor the year an applicant window is for ("applications for next academic year are
    # open from November 1st to February 15th 2027").
    if label and _YEAR_FOR.search(before[:label[-1].start()]) and _OPEN_FROM.search(before + date_quote):
        return False
    return bool(label) and not _OPENING_SUBJECT.search(before[label[-1].end():])


# A window the page labels without the words "applications open": "Application Window: December 7, 2026-February 1,
# 2027", "Submit Applications through the portal from 16 November until 31 January", "Application Opens: Jan. 1".
_WINDOW_LABEL = re.compile(r"\bapplications?\s+window\b(?:\s+for\s+[^.:;]{0,40}?)?\s*:"
                           r"|\bsubmit\s+(?:\w+\s+){0,2}?applications?\b[^;!?]{0,120}?\bfrom\s+(?=\d{1,2}\s|(?:" + MONTH_PATTERN + r")\b)", re.I)
_OPENS_LABEL = re.compile(r"\bapplications?\s+opens\s*:", re.I)
_OPENS_LABEL_TOKEN = "application opens"


def _impossible_window(dates: List[Dict]) -> bool:
    """Two dates with their years that cannot be one application window: out of order, or over a year apart."""
    full = [d for d in dates if re.search(r"\d{4}|/\d\d$", d["quote"])]
    if len(full) < 2:
        return False
    return not 0 <= (full[1]["end"] - full[0]["start"]).days <= 366


# "... Summer 2027 ... will close on December 1": the round's own autumn is the year before its summer.
class _SummerRound(int):
    """The year of a named summer: a yearless autumn date beside it is in the year before."""


def _summer_round(year: NearbyYear, text: str) -> NearbyYear:
    if type(year) is int and re.search(rf"\bsummer\s+(?:of\s+)?{year}\b|\b{year}\s+summer\b", text, re.I):
        return _SummerRound(year)
    return year


_CLOSE_ACTION = re.compile(r"\b(?:clos(?:e|es|ed|ing)|submi\w+|appl(?:y|ications?\s+form)|received)\b(?:(?!\bopen)[^.!?]){0,90}$", re.I)


# "Applications for the 2027 programme are accepted ... from 1 November 2026 to 10 February 2027", "now accepting
# applications ... until January 14, 2027", "must submit an online application by 5:00 pm on February 1".
_ACCEPTED = re.compile(r"\bapplications?\b[^.;]{0,60}\b(?:are|will\s+be)\s+accepted\b|\baccepting\s+(?:\w+\s+)?applications?\b[^.;]*\b(?:until|through|from)\b|"
                       r"\bsubmit\s+(?:\w+\s+){0,3}applications?\b[^.;]{0,30}\bby\b|\bapplications?\b[^.;]{0,60}\bopen\b[^.;]{0,40}\band\s+closes?\b", re.I)


def _labels_a_close(cue: Optional[str], before: str) -> bool:
    """A deadline label that says applications end. A bare "by" says it only beside an applicant
    action ("submit your form by"), not "if paid by" (a fee) or "completed by" (an award notice)."""
    return (cue or "").strip().casefold() != "by" or bool(_CLOSE_ACTION.search(before))


def _in_order(window: Dict) -> Dict:
    """A window that would open after it closes ("November 16 - January 13. 2027 Program Dates"): the yearless
    opening is the year before."""
    start, end = window["start"], window["end"]
    if start > end and (start - end).days < 366 and (start.month, start.day) != (2, 29):
        return dict(window, start=start.replace(year=start.year - 1))
    return window


def _stated_year_wins(windows: List[Dict]) -> List[Dict]:
    """Without the windows whose year is only guessed from nearby text when the page states the same day
    with another year ("2027 Cohort Deadline: November 6." above "November 6, 2026: Application deadline")."""
    stated = {}
    for w in windows:
        if re.search(r"\b20\d{2}\b", str(w.get("date_quote") or "")):
            stated.setdefault((w["end"].month, w["end"].day), set()).add(w["end"].year)
    return [w for w in windows if re.search(r"\b20\d{2}\b", str(w.get("date_quote") or ""))
            or w["end"].year in stated.get((w["end"].month, w["end"].day), {w["end"].year})]


# "Deadlines: For students under 24 ...", "Deadline: For students enrolling in a Ph.D. ...": each group has
# its own day, so none of them is the programme's.
_GROUP_DEADLINE = re.compile(r"\bdeadlines?\s*:[\s.]*for\s+(?:students|applicants)\b", re.I)


# The application's window as the page labels it, in two parts or two times a year.
_A_DAY = r"(?:[A-Z][a-z]{2,8}\.?\s+\d{1,2}(?:,?\s+20\d\d)?|\d{1,2}\s+[A-Z][a-z]{2,8}(?:\s+20\d\d)?)"
_AT_TIME = r"(?:\d{1,2}:\d{2}\s*(?:[A-Z]{2,4})?,?\s*)?"
# "Application Period: ... From: 13:00 JST, October 1, 2026. To: 13:00 JST, October 31, 2026"
_FROM_TO_FIELDS = re.compile(r"\bapplication\s+period\s*:[^:]{0,150}?\bFrom\s*:\s*" + _AT_TIME + "(?P<a>" + _A_DAY
                             + r")[.\s]*\bTo\s*:\s*" + _AT_TIME + "(?P<b>" + _A_DAY + ")", re.I)
# "Application Windows: April 1 - June 30 and October 1 - December 31"
_TWO_WINDOWS = re.compile(r"\bapplication\s+(?:windows|periods)\s*:\s*(?P<a>" + _A_DAY + r")\s*[-\u2013\u2014]\s*(?P<b>"
                          + _A_DAY + r")\s+(?:and|&)\s+(?P<c>" + _A_DAY + r")\s*[-\u2013\u2014]\s*(?P<d>" + _A_DAY + ")", re.I)


def _labelled_window(text: str, today: date) -> Optional[Dict]:
    """The one window the page's own application field states: "From: A To: B", or of two windows a year the
    one today is in, else the next; None without such a field."""
    def day(value: str) -> Optional[date]:
        found = parse_dates(value, today.year)
        return found[0]["start"] if found else None

    spans, found = [], _FROM_TO_FIELDS.search(text)
    if found:
        spans = [(day(found.group("a")), day(found.group("b")), found.group("b"))]
    else:
        found = _TWO_WINDOWS.search(text)
        if found:
            spans = [(day(found.group(a)), day(found.group(b)), found.group(b)) for a, b in (("a", "b"), ("c", "d"))]
    spans = sorted((s for s in spans if s[0] and s[1] and s[0] <= s[1]), key=lambda s: s[1])
    if not spans:
        return None
    start, end, written = next((s for s in spans if s[1] >= today), spans[-1])
    return {"start": start, "end": end, "quote": _clean_quote(found.group(0)), "date_quote": written, "exact": True,
            "token": "application period", "deadline_cue": True, "opening_paired": True, "basis": "applicant_deadline"}


# "The call will be open in January 2027"; "The 2027 process is in review, check back in late January".
_OPENS_IN_MONTH = re.compile(r"\b(?:call|applications?)\s+will\s+(?:be\s+)?opens?\s+in\s+(?P<month>[A-Z][a-z]+)\s+"
                             r"(?P<year>20\d\d)\b", re.I)
_BETWEEN_CYCLES = re.compile(r"\b(?:process|program(?:me)?|scholarship)\s+is\s+(?:currently\s+)?(?:in|under)\s+review\W+"
                             r"(?:please\s+)?check\s+back\b", re.I)

# "Applications open in early April and close June 1": every year, no day for the opening.
_OPENS_MONTH_CLOSES = re.compile(
    r"\bapplications?\s+opens?\s+in\s+(?:(?:early|mid|late)[\s-]+)?(?P<month>[A-Z][a-z]+)\s+and\s+closes?\s+"
    r"(?:on\s+|in\s+)?(?P<close>[A-Z][a-z]+\.?\s+\d{1,2})\b", re.I)


# "Apply Starting January 15" (a button), "completed online beginning mid-January".
_STARTING = re.compile(
    rf"\bapply\s+(?:online\s+)?(?:starting|beginning)\s+(?:on\s+)?(?P<day>(?:{MONTH_PATTERN})\.?\s+\d{{1,2}})\b(?!,?\s*20\d\d)|"
    rf"\b(?:applications?|apply|submitted|completed)\b[^.;]{{0,40}}?\bbeginning\s+(?:in\s+)?(?:early|mid|late)[\s-]+(?P<month>{MONTH_PATTERN})\b",
    re.I)
_STARTS_WITHIN = 180  # days: later than this, the start named is the one of the cycle now open


def _starts_later(sentence: str, today: date) -> bool:
    """A yearly start with no year, less than half a year ahead."""
    found = _STARTING.search(sentence)
    if not found:
        return False
    if found.group("day"):
        days = parse_dates(found.group("day"), None, today)
        start = days[0]["start"].replace(year=today.year) if days else None
    else:
        start = date(today.year, _month_number(found.group("month")), 10)  # early, mid or late: about then
    if start is None:
        return False
    if start < today:
        start = start.replace(year=today.year + 1)
    return 0 < (start - today).days <= _STARTS_WITHIN


def _opens_month_ahead(sentence: str, today: date) -> bool:
    """A yearly window whose opening month, the one before its next closing day, has not come yet."""
    found = _OPENS_MONTH_CLOSES.search(sentence)
    if not found or found.group("month").lower() not in _MONTH_NUM:
        return False
    closes = parse_dates(found.group("close"), None, today)
    if not closes or closes[0]["start"] < today:
        return False
    month, close = _MONTH_NUM[found.group("month").lower()], closes[0]["start"]
    return date(close.year - (month > close.month), month, 1) > today


def not_yet_open_statement(text: str, today: date) -> Optional[str]:
    """The sentence that says applications are not open yet (they open in a later month, or the programme is
    under review until it says more), else None."""
    for _, _, sentence in _sentences(text or ""):
        if _BETWEEN_CYCLES.search(sentence) or _opens_month_ahead(sentence, today) \
                or _starts_later(sentence, today):
            return _clean_quote(sentence)
        for found in _OPENS_IN_MONTH.finditer(sentence):
            named = parse_dates("1 {} {}".format(found.group("month"), found.group("year")), today.year)
            if named and named[0]["start"] > today:
                return _clean_quote(sentence)
    return None


_OPEN_LABEL = re.compile(r"^\W*applications?\s+open\W*$", re.I)


def says_open(text: str, today: date) -> bool:
    """A sentence says applications are open now; the bare label "Applications open" of a dates table does not."""
    return _open_now("\n".join(s for _, _, s in _sentences(text) if not _OPEN_LABEL.match(s)), today)


def last_occurrence(window: Dict, today: date, horizon_days: int) -> Dict:
    """A window whose quote states no year and which ends more than ``horizon_days`` ahead, put back to the year before."""
    if (window["end"] - today).days <= horizon_days or re.search(r"\b20\d\d\b", str(window.get("quote"))):
        return window
    def back(day: date) -> date:
        return day.replace(year=day.year - 1, day=min(day.day, 28) if day.month == 2 else day.day)
    return dict(window, start=back(window["start"]), end=back(window["end"]))


# Words that make a few days in a row days to apply on, not days of an event.
_APPLYING = re.compile(r"\b(?:appl(?:y|ying|ications?)|submi(?:t|ssions?)|nominat\w+|regist(?:er|ration)|entries|proposals?|call|window|portal)\b", re.I)


def _event_days(window: Dict) -> bool:
    """A few days in a row are an event's: "Collegiate Awards Deadline: October 24-27, 2027" (a deadline is one day; a
    label ran into the next line's dates), "Immersive one. April 1st-3rd 2027", "April 12-16, 2027, online" beside an
    "Apply now" button. They say nothing about when applications close, unless the words right around them do."""
    if window["start"] == window["end"] or window.get("opening_paired") or (window["end"] - window["start"]).days > 6:
        return False
    before, _, behind = str(window["quote"]).partition(str(window.get("date_quote")).strip())
    if re.search(r"\bdeadline\s*:?\s*$", before, re.I):
        return True
    return not (_APPLYING.search(before[-60:]) or _APPLYING.search(behind[:60]))


def detect_applicant_windows(text: str, today: Optional[date] = None,
                             page_year: Optional[int] = None, order: str = MONTH_FIRST) -> List[Dict]:
    """Find dated applicant windows while rejecting organizer/mentor dates.

    ``page_year``: when ``text`` is a quote cut from a page, a year that page stated
    near it; used where ``text`` itself states no year (as ``nearby_year``).
    ``order``: how the page writes ambiguous slash dates (``numeric_date_order``); with
    ``ORDER_UNKNOWN`` the whole text's own slash dates decide first.

    Every date keeps the role of its own label (``date_roles``): a date labelled as
    an opening ("Applications open 7 January") or an event (results, interviews,
    programme start) never becomes a deadline. A single date labelled only as an
    opening becomes an ``opening_only`` window (an opening date, never a close),
    listed after every window that has a close."""
    if len(_GROUP_DEADLINE.findall(text or "")) > 1:
        return []
    if ended_quote(text):
        return []
    labelled = _labelled_window(text or "", today or date.today())
    if labelled:
        return [labelled]
    candidates: List[Dict] = []
    normalized = _ABBREV_DOT.sub(r"\1", text.replace("\xa0", " "))
    if order == ORDER_UNKNOWN:
        order = text_date_order(normalized) or ORDER_UNKNOWN
    candidates.extend(_box_windows(normalized, today, order))
    boxed = {w["end"] for w in candidates}
    sentence_list = list(_sentences(normalized))
    for index, (start, end, sentence) in enumerate(sentence_list):
        lowered = sentence.lower()
        # Deadline cues are stricter than the older action vocabulary: a date
        # must follow the cue in this sentence, and organizer language near it
        # must not turn a recommendation/mentor date into an applicant date.
        organizer_positions = [lowered.find(token) for token in ORGANIZER_WINDOW_TOKENS if token in lowered]
        candidate_sentence = sentence[:min(organizer_positions)] if organizer_positions else sentence
        deadline_cues = _deadline_cue_matches(candidate_sentence)
        if deadline_cues and _institution_dates(candidate_sentence, sentence_list[index - 1][2] if index else ""):
            continue
        if deadline_cues:
            nearby_year = _summer_round(_year_near(normalized, start, today) or page_year, candidate_sentence)
            candidate = _deadline_candidate(candidate_sentence, nearby_year, today, order)
            consumed = 1
            if not candidate:
                # "March 30 - 18:00 UTC contributor application deadline": the sentence's own date, before its cue.
                own = _cued_deadline(candidate_sentence, nearby_year, today, order)
                if own and own["label_after"]:
                    candidate = {"token": deadline_cues[0][2], "parsed": own}
            if not candidate and not organizer_positions and index + 1 < len(sentence_list):
                # "Application deadline" / "January 15, 2027" rendered as two table cells.
                following = sentence_list[index + 1][2]
                if index and _CLOCK.search(following) and _CLOCK.search(sentence_list[index - 1][2]) \
                        and _bare_date(following, order) and _bare_date(sentence_list[index - 1][2], order):
                    continue  # a dated-and-timed line on both sides: which one the label names is not stated
                if (len(following) <= 90 and len(candidate_sentence) <= 60
                        and not any(token in following.lower() for token in ORGANIZER_WINDOW_TOKENS)):
                    combined = candidate_sentence.rstrip(".") + ": " + following
                    candidate = _deadline_candidate(combined, nearby_year, today, order)
                    if candidate:
                        candidate_sentence = combined
                        consumed = 2
            if candidate and not organizer_positions and index and _bare_date(sentence_list[index - 1][2], order):
                # "30 November 2026. Application last date. 10 December 2026. Screening
                # Test.": a date-first timeline, one line per cell. The whole block (the
                # date cell before, the label cell after) decides which date the cue labels.
                block = [sentence_list[index - 1][2], candidate_sentence]
                if index >= 2 and len(sentence_list[index - 2][2]) <= 60 \
                        and not parse_dates(sentence_list[index - 2][2], 2000, order=order):
                    block.insert(0, sentence_list[index - 2][2])  # the first date's own label cell
                after = index + consumed
                if after < len(sentence_list) and len(sentence_list[after][2]) <= 60 \
                        and not parse_dates(sentence_list[after][2], 2000, order=order):
                    block.append(sentence_list[after][2])
                block_text = " ".join(block)
                if _not_a_deadline(_role_of(block_text, candidate["parsed"]["start"], nearby_year, today, order)):
                    candidate_sentence = block_text
            if candidate and _not_a_deadline(_role_of(candidate_sentence, candidate["parsed"]["start"], nearby_year, today, order)):
                # "Application last date: 10 December: Screening Test" in a date-first
                # timeline, or "Deadlines: ... Starts 25 January": the date after the cue
                # labels something else. Use the date the cue labels, if any.
                cued = _cued_deadline(candidate_sentence, nearby_year, today, order)
                candidate = dict(candidate, parsed=cued) if cued else None
            if not candidate:
                # "31 Dec 2026 Registrations close": the date before its cue.
                cued = _cued_deadline(candidate_sentence, nearby_year, today, order)
                if cued and cued["label_after"]:
                    candidate = {"token": deadline_cues[0][2], "parsed": cued}
            if not candidate and not organizer_positions and index and len(candidate_sentence) <= 60:
                # "15th February 2026." / "Deadline for applications.": a date-first
                # timeline rendered as one line per cell. The cells before it decide
                # the layout: in "Applications open:. 9 February 2026. Application
                # deadline." the date belongs to the opening label.
                previous = sentence_list[index - 1][2]
                if _bare_date(previous, order):
                    context = " ".join(item[2] for item in sentence_list[max(0, index - 3):index]) + " " + candidate_sentence
                    bare = parse_dates(previous, nearby_year, today, order=order)[0]["start"]
                    cued = _role_of(context, bare, nearby_year, today, order)
                    if cued and cued["role"] == "deadline" and cued["range"] is None:
                        candidate = {"token": deadline_cues[0][2], "parsed": cued}
                        candidate_sentence = previous + " " + candidate_sentence
            if not candidate:
                continue
            parsed = candidate["parsed"]
            window = {
                "start": parsed["start"], "end": parsed["end"],
                "quote": candidate_sentence.strip() if candidate_sentence else parsed["quote"],
                "date_quote": parsed["quote"],
                "exact": parsed["exact"] or nearby_year is not None or bool(parsed.get("inferred")),
                "token": candidate["token"], "deadline_cue": True,
                "basis": ("official_recurring_rule" if parsed.get("rule") else
                          "applicant_deadline_inferred_year" if parsed.get("inferred") else "applicant_deadline"),
            }
            if parsed["start"] == parsed["end"]:
                # "Application opens. First Tuesday in September. Nomination deadline.
                # Last Friday in January.": the opening the same block states for this
                # deadline makes one window (open between the two dates).
                first = index - 1 if candidate_sentence.startswith(sentence_list[index - 1][2]) and index else index
                previous = []
                for item in reversed(sentence_list[max(0, first - PAIR_CONTEXT_SENTENCES):first]):
                    if len(item[2]) > PAIR_CONTEXT_CHARS:
                        break
                    previous.insert(0, item[2])
                context = " ".join(previous + [window["quote"]])
                paired = _paired_opening(context, parsed["end"], nearby_year, today, order)
                if paired:
                    window.update(start=paired[0], quote=context[paired[1]:][:300].strip(), opening_paired=True)
                else:
                    below = [item[2] for item in sentence_list[index + consumed:index + consumed + PAIR_CONTEXT_SENTENCES]]
                    stated = _opening_below(below, parsed["end"], nearby_year, today, order)
                    if stated:
                        window.update(start=stated[0], opening_paired=True,
                                      quote=" ".join([window["quote"]] + below[:stated[1]])[:300].strip())
            candidates.append(window)
            continue
        positive = [token for token in APPLICANT_ACTION_TOKENS if token in lowered]
        labelled_range = bool(_WINDOW_LABEL.search(candidate_sentence))
        if not positive and labelled_range:
            positive = ["application window"]
        if not positive and _OPENS_LABEL.search(candidate_sentence):
            positive = [_OPENS_LABEL_TOKEN]
        if not positive and _OPEN_FROM.search(candidate_sentence):
            positive = ["applications are open from"]
        if not positive and _ACCEPTED.search(candidate_sentence):
            positive = ["applications are accepted"]
        if not positive:
            continue
        # A page may put an applicant event and an organizer event in one
        # rendered block. Only the text attached to the applicant token is a
        # candidate; an organizer-only block never reaches this point.
        nearby_year = _year_near(normalized, start, today) or page_year
        dated_text = candidate_sentence
        dates = parse_dates(candidate_sentence, nearby_year, today, order=order)
        if not dates:
            # Dates can sit on an adjacent line or heading, but remain close.
            left, right = max(0, start - 120), min(len(normalized), end + 120)
            context = normalized[left:right]
            if any(token in context.lower() for token in ORGANIZER_WINDOW_TOKENS):
                continue
            dates = parse_dates(context, nearby_year, today, order=order)
            dated_text = context
            from_context = True
        else:
            from_context = False
        if labelled_range and _impossible_window(dates):
            continue  # the page's own slip: not read
        roles = {(d["start"], d["end"], d["span"]): d for d in date_roles(dated_text, nearby_year, today, order)}
        sentence_windows: List[Dict] = []
        for parsed in dates:
            role = roles.get((parsed["start"], parsed["end"], parsed["span"]))
            if role and role["role"] == "event":
                continue  # a results, interview or programme date is not an applicant window
            opening_only = bool(role and role["role"] == "opening" and role["range"] in (None, "start"))
            quote = candidate_sentence.strip() if candidate_sentence else parsed["quote"]
            if from_context:
                # The sentence is only a heading ("General Application Period."):
                # quote the line that holds the date, with the heading as its label.
                # The context is a raw window: quote the whole sentences from the heading
                # to the date (verbatim) when they fit, else the line with the heading as label.
                label_at = context.find(sentence, max(0, start - left)) if sentence else -1
                date_at = context.find(parsed["quote"]) if parsed["quote"] else -1
                span = None
                if date_at >= 0 and label_at >= 0:
                    span = _span_quote(context, min(label_at, date_at),
                                       max(label_at + len(sentence), date_at + len(parsed["quote"])), cut_left=left > 0)
                if span:
                    quote = span
                else:
                    line = next((ln.strip() for ln in context.split("\n") if parsed["quote"] in ln), parsed["quote"])
                    label = quote.rstrip(".:; ")
                    quote = line if parsed["quote"] and label and label.lower() in line.lower() else (label + ": " + line if label else line)
                    quote = quote[:200]
            window = {"start": parsed["start"], "end": parsed["end"], "quote": quote, "date_quote": parsed["quote"], "exact": parsed["exact"], "token": positive[0], "basis": "application_window"}
            if opening_only:
                window.update(opening_only=True, basis="application_opens")
            elif role and role["role"] == "deadline" and parsed["start"] == parsed["end"] \
                    and _labels_a_close(role["cue"], dated_text[:parsed["span"][0]]):
                # "Applications are now open and will close on 25 January 2027": one day the
                # page labels as the close is the deadline, never the day applications open.
                window.update(deadline_cue=True, basis="applicant_deadline")
            if role and role["range"] == "end" and sentence_windows and parsed["start"] == parsed["end"] \
                    and sentence_windows[-1]["start"] == sentence_windows[-1]["end"] < parsed["start"] \
                    and sentence_windows[-1]["date_quote"] in dated_text:
                # "December 1, 2026 - February 1, 2027": two full dates joined into one window.
                first = sentence_windows[-1]
                first.pop("opening_only", None)
                first.update(end=parsed["end"], basis="application_window", exact=first["exact"] or parsed["exact"],
                             date_quote=first["date_quote"] + " / " + parsed["quote"])
                continue
            opened = sentence_windows[-1] if sentence_windows and sentence_windows[-1].get("opening_only") else None
            if opened and not opening_only and parsed["start"] == parsed["end"] and parsed["start"] > opened["start"]:
                # "The application period starts 2 November and ends on 24 January":
                # the opening and the close of one window.
                # The quote must state the close too: the sentences from the opening to the close.
                both = None if parsed["quote"] in opened["quote"] else _sentences_quote(
                    dated_text, opened["date_quote"], parsed["quote"], cut_left=from_context and left > 0)
                opened.update(end=parsed["end"], basis="application_window", date_quote=opened["date_quote"] + " / " + parsed["quote"])
                if both:
                    opened["quote"] = both
                opened.pop("opening_only")
                continue
            sentence_windows.append(window)
        candidates.extend(sentence_windows)
    # Preserve order and avoid a duplicated date discovered through adjacent context.
    unique = {}
    for candidate in candidates:
        unique[(candidate["start"], candidate["end"], candidate["quote"])] = candidate
    windows = [w for w in unique.values() if not _year_period(w)
               and (w["end"] not in boxed or " / " in str(w.get("date_quote")))]  # the box states both its dates
    windows = _stated_year_wins(windows)
    # "Application Opens: <day>" beside the deadline that already holds that day as its opening is no second window.
    paired = {(w["start"].month, w["start"].day) for w in windows if not w.get("opening_only") and w["start"] != w["end"]}
    windows = [w for w in windows if not (w["token"] == _OPENS_LABEL_TOKEN and w.get("opening_only")
                                          and (w["start"].month, w["start"].day) in paired)]
    if page_year is None:  # a caller trying out a page's year (core.date_rejudge) must see that year fail
        windows = [_in_order(w) for w in windows]
    windows = [w for w in windows if not _event_days(w)]
    # An opening date is never a close: windows that have one come first.
    return [w for w in windows if not w.get("opening_only")] + [w for w in windows if w.get("opening_only")]

# A date that replaces an earlier one: the final or regular date beside a priority one, or an extension.
_EARLY_DATE = re.compile(r"\bpriority\b|\bearly[\s-]+(?:bird|admission|decision|deadline|application)\b|\bfull\s+consideration\b", re.I)
_LAST_DATE = re.compile(
    r"\b(?:final(?:\s+application)?(?:\s+deadline)?|regular(?:\s+(?:application\s+)?deadline)?|"
    r"(?:stay|remain)s?\s+open\s+(?:until|till)|extended\s+(?:to|until|till)|deadline\s+extended(?=\s*:))\b"
    r"\s*(?:is\b|on\b|:|-|\u2013|\u2014)?\s*(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day,?\s+)?", re.I)
_EXTENDED_LABEL = re.compile(r"\bdeadline\s+extended\s*:", re.I)
_EXTENDED = re.compile(r"\bextended\b", re.I)
_NOT_THE_APPLICANTS = re.compile(
    r"\b(?:letters?|references?|recommendations?|referees?|transcripts?|decisions?|results?|reports?|offers?|enrol\w*|"
    r"review|mentors?|judges?|volunteers?|sponsors?)\b", re.I)
_REPLACE_REACH = 300  # characters either side of the date it replaces
_ATTACHED = 60  # characters around a date in which "priority" is said of it
# "Mar 19, 2027 Final deadline": a timetable that writes each date before its label.
_LABEL_FOLLOWS = re.compile(r"^[\s,]{0,3}(?:\d{4}\s+)?(?:final|regular)\b[^.:]{0,20}?deadline\b(?!\s*[:\-\u2013])", re.I)


# "There are four deadlines each year: March 31, June 30, September 30, and December 31." (yearless, listed)
_YEARLESS_DAY = r"(?:{m})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?!\s*,?\s*20\d\d)".format(m=MONTH_PATTERN)
_DAY_LIST = re.compile(r"\b{d}(?:\s*(?:,\s*(?:and\s+|&\s*)?|\band\b|&)\s*{d})+".format(d=_YEARLESS_DAY), re.I)
_DEADLINES_LISTED = re.compile(r"\bdeadlines\b|\bdeadline\b.*\b(?:each|every)\s+year\b|\bannual\s+deadline\b", re.I)
# "between February 1 and March 31" is one window, not two deadlines.
_A_WINDOW = re.compile(r"\b(?:between|from)\s+$", re.I)


def _next_of_year(text: str, day: date, today: date) -> Optional[tuple]:
    """``(day, its sentence)``: the text lists several deadlines of every year, ``day`` among them, and another of
    them comes first from ``today``."""
    for _, _, sentence in _sentences(_ABBREV_DOT.sub(r"\1", text)):
        listed = _DAY_LIST.search(sentence)
        if not listed or not _DEADLINES_LISTED.search(sentence) or _A_WINDOW.search(sentence[:listed.start()]):
            continue
        ahead = [infer for infer in (_coming(d["start"], today) for d in parse_dates(listed.group(0), today.year)) if infer]
        if any((d.month, d.day) == (day.month, day.day) for d in ahead) and min(ahead) < day:
            return min(ahead), _clean_quote(sentence)
    return None


_CYCLE = re.compile(
    rf"\bopens?\s+(?:on\s+)?(?P<open>(?:{MONTH_PATTERN})\s+\d{{1,2}}){_ORD}(?!\s*,?\s*20\d\d)\s*(?:,|and|;)\s*"
    rf"(?:(?:and|it)\s+)?closes?\s+(?:on\s+)?(?P<close>(?:{MONTH_PATTERN})\s+\d{{1,2}}){_ORD}(?!\s*,?\s*20\d\d)", re.I)


def current_cycle(text: str, today: date) -> Optional[Dict]:
    """The window of a page that states two or more yearly cycles without a year ("opens May 15 and closes on
    July 15 ... opens November 30 and closes on January 31"): the one open today, else the next to open."""
    found = {}
    for _, _, sentence in _sentences(_ABBREV_DOT.sub(r"\1", text)):
        for match in _CYCLE.finditer(sentence):
            ends = [parse_dates(match.group(k), 2000) for k in ("open", "close")]
            if all(ends):
                first, last = (e[0]["start"] for e in ends)
                found[(first.month, first.day), (last.month, last.day)] = sentence
    if len(found) < 2:
        return None
    windows = []
    for (first, last), sentence in found.items():
        for year in (today.year - 1, today.year, today.year + 1):
            try:
                start, end = date(year, *first), date(year + (last < first), *last)
            except ValueError:
                continue
            if end >= today:
                quote = _clean_quote(sentence)
                windows.append({"start": start, "end": end, "quote": quote, "date_quote": quote, "exact": True,
                                "token": "closes on", "deadline_cue": True, "opening_paired": True,
                                "basis": "applicant_deadline_inferred_year"})
                break
    return min(windows, key=lambda w: (w["start"] > today, w["start"]), default=None)


# "Deadline: May 3." / "2026 Application Deadlines: March 27th ...": a line that opens with its deadline label.
_DEADLINE_LINE = re.compile(r"^(?:20\d\d\s+)?(?:application\s+)?deadlines?\s*:", re.I)
DIFFERENT_DEADLINE_LINES = 3


def deadlines_of_different_items(windows: List[Dict]) -> bool:
    """The page repeats a deadline label over ``DIFFERENT_DEADLINE_LINES`` or more different days without a
    year: a list of awards or terms, none of whose days is the page's one deadline."""
    days = {(w["end"].month, w["end"].day) for w in windows
            if w.get("deadline_cue") and _DEADLINE_LINE.match(str(w.get("quote") or ""))
            and not re.search(r"\b20\d\d\b", str(w.get("date_quote") or ""))}
    return len(days) >= DIFFERENT_DEADLINE_LINES


_GROUP_PERIOD = re.compile(r"\b(?P<group>[A-Z][A-Za-z-]+)\s+Application\s+(?:Period|Window|Dates?)\b")


def soonest_of_groups(windows: List[Dict], today: date) -> Optional[Dict]:
    """A page that gives each group of applicants its own period ("Junior Application Period: December 1 - March 1.
    Senior Application Period: December 1 - February 15"): of the periods open today the one that ends first, so
    that no group is told a date later than its own. ``None`` when the page names fewer than two groups."""
    if not windows or windows[0].get("basis") != "application_window":
        return None
    groups = {m.group("group").lower() for w in windows for m in _GROUP_PERIOD.finditer(str(w.get("quote") or ""))}
    running = [w for w in windows if w.get("basis") == "application_window" and w["start"] <= today <= w["end"]
               and _GROUP_PERIOD.search(str(w.get("quote") or ""))]
    if len(groups) < 2 or len({w["end"] for w in running}) < 2 or windows[0] not in running:
        return None
    # The shortest sentence of that end: it names one group only.
    return min(running, key=lambda w: (w["end"], len(str(w["quote"]))))


def _coming(day: date, today: date) -> Optional[date]:
    """The next occurrence of ``day``'s month and day from ``today`` on (none for 29 February in a common year)."""
    for year in (today.year, today.year + 1):
        try:
            found = day.replace(year=year)
        except ValueError:
            continue
        if found >= today:
            return found
    return None


def final_date(text: str, day: date, url: Optional[str] = None, today: Optional[date] = None) -> Optional[tuple]:
    """``(day, its sentence)`` applicants have in place of ``day``: the text gives ``day`` as a priority or early
    date, or says it was extended, and states the later one; or ``day`` is one of several deadlines of every year
    and another comes sooner. ``None`` when ``day`` stands."""
    listed = _next_of_year(text, day, today) if today else None
    if listed:
        return listed
    order = numeric_date_order(url, text)
    mentions = [d for d in parse_dates(text, day.year, today, order=order)
                if (d["start"].month, d["start"].day) == (day.month, day.day)]
    for mention in mentions:
        lo = max(0, mention["span"][0] - _REPLACE_REACH)
        near = text[lo:mention["span"][1] + _REPLACE_REACH]
        if _EXTENDED_LABEL.search(text) and not _EXTENDED_LABEL.search(near):
            near, lo = text, 0  # a banner about the page's one deadline, far from the timetable it replaces
        if _LABEL_FOLLOWS.match(text[mention["span"][1]:mention["span"][1] + 60]):
            continue  # this date is itself the final one
        early = bool(_EARLY_DATE.search(text[max(0, mention["span"][0] - _ATTACHED):mention["span"][1] + _ATTACHED]))
        label_after = any(d["label_after"] for d in date_roles(near, day.year, today, order))
        for label in _LAST_DATE.finditer(near):
            if _NOT_THE_APPLICANTS.search(near[max(0, label.start() - 40):label.end()]):
                continue
            if not early and not _EXTENDED.search(label.group(0)):
                continue
            # A timetable that writes each date before its label gives the date in front of "Final deadline".
            if label_after:
                head = near[max(0, label.start() - 40):label.start()]
                later = parse_dates(head, day.year, today, order=order)[-1:]
                if not later or head[later[0]["span"][1]:].strip(" \t\n.,:;|-\u2013\u2014"):
                    continue
                tail, end = head, label.end()
            else:
                tail = near[label.end():label.end() + 30]
                later = parse_dates(tail, day.year, today, order=order)
                if not later or later[0]["span"][0] > 3:
                    continue
                end = label.end() + later[0]["span"][1]
            if not re.search(r"\b\d{1,2}(?:st|nd|rd|th)?\b", later[0]["quote"]):
                continue
            last = later[0]["start"]
            if last < day and str(last.year) not in tail:
                last = last.replace(year=last.year + 1)  # "Priority: December 1. Final: January 15"
            if 0 < (last - day).days <= 200:
                start = max(0, label.start() - 80)
                if start:  # whole words only
                    start = near.find(" ", start, label.start()) + 1 or label.start()
                return last, _clean_quote(near[start:end])
    return None


def unbacked_deadline(quote: str, deadline: date, today: Optional[date] = None,
                      order: str = MONTH_FIRST) -> Optional[str]:
    """Why ``quote`` states the day of ``deadline`` (month and day, any year) but does
    not back it as an applicant deadline under the current rules, else None.

    "label:<cue>": every mention is labelled as an opening or an event ("Starts January
    25th", "Last date for submission of re-exam grades", "Application review starts
    February 1"); "organizer": a mentor or organisation date ("Mentor and organization
    applications ... are open until November 30"); "year_period": a whole fiscal or
    academic year ("April 1 to March 31"). None when the quote does not state the day,
    or when any mention may still be the deadline (an unlabelled date, a deadline cue):
    only an explicit rule ever rejects a stored date."""
    def same_day(value: date) -> bool:
        return (value.month, value.day) == (deadline.month, deadline.day)

    mentions = [d for d in date_roles(quote, None, today, order) if same_day(d["start"]) or same_day(d["end"])]
    if not mentions:
        return None
    if any(token in quote.lower() for token in ORGANIZER_WINDOW_TOKENS):
        return "organizer"
    reasons = []
    for item in mentions:
        if _not_a_deadline(item):
            reasons.append("label:{}".format(item["cue"]))
        elif item["range"] == "range" and _year_period({"start": item["start"], "end": item["end"],
                                                        "quote": quote, "date_quote": item["quote"]}):
            reasons.append("year_period")
        else:
            return None
    return reasons[0]


_OPEN_NOW_PATTERNS = (
    re.compile(r"\bapplications?\s+(?:are\s+|is\s+)?(?:now\s+|currently\s+)?open\b(?!\s+(?:on|in|from|soon|for\s+(?:the\s+)?(?:next|upcoming)))", re.I),
    re.compile(r"\b(?:now|currently)\s+(?:accepting|taking)\s+applications?\b", re.I),
    re.compile(r"\bcall\s+for\s+applications?\s+(?:is\s+)?(?:now\s+)?open\b", re.I),
    re.compile(r"\bapplications?\s+for\s+(?:the\s+)?[^.;:,]{1,60}?\s+(?:is|are)\s+now\s+open\b", re.I),
    # not a button naming only initials ("Apply Now for MSVF."): those may be another scheme's
    re.compile(r"\bapply\s+now\s+for\b(?!\s+(?:the\s+)?(?-i:[A-Z]{3,8})\s*[.!]?\s*$)", re.I),
    re.compile(r"\bapplication\s+(?:portal|window)\s+is\s+(?:now\s+|currently\s+)?open\b(?!\s+(?:on|in|from|soon))", re.I),
    re.compile(r"\bapplication\s+period\s*:\s*open\b(?!\s+(?:on|in|from|soon))", re.I),
)

_OPEN_NEGATION = re.compile(r"\b(?:not|no\s+longer|never|until|once|when|will|soon|closed|were|was)\b", re.I)

_OPENS_FROM_DAY = re.compile(
    rf"\b(?<!now )(?<!currently )open(?:s|ing)?\s+(?:(?:yearly|annually|each\s+year|every\s+year)\s+)?(?:beginning|starting)\s+"
    rf"(?:on\s+)?(?=(?:{MONTH_PATTERN})\s+\d)", re.I)

# "Applications open with each new cohort": when they open, not that they are open.
_OPENS_BY_ROUND = re.compile(r"\bapplications?\s+opens?\s+(?:with|for|before|at\s+the\s+start\s+of)\s+(?:each|every)\b", re.I)

_OPEN_UNTIL = re.compile(r"\bopen(?:\s+(?:until|till)\b|\s+and\s+will\s+(?:close|run|remain)\b)", re.I)

# "For individuals, the application is open to Malaysians": who may apply, not that it is open today.
_OPEN_TO_WHOM = re.compile(r"\bapplication\s+is\s+open\s+to\b", re.I)

_NEWS_DATE = re.compile(r"(?:20\d{2}-\d{2}-\d{2}|(?:%s)\s+\d{1,2},?\s+20\d{2}|\d{1,2}\s+(?:%s),?\s+20\d{2})[\s.|\u2013-]*$"
                        % (MONTH_PATTERN, MONTH_PATTERN), re.I)
_NEWS_DAYS = 180


_ROUND_YEAR = re.compile(r"\b(20\d\d)\s+(?:[\w-]+\s+){0,4}(?:program(?:me)?|cohort|batch|round|call|competition|edition|fellowship|accelerator)\b", re.I)


def _old_news(text: str, start: int, today: date) -> bool:
    """The sentence at ``start`` stands under a date long past ("2025-04-01 ... is now accepting applications"), or
    names a past year's round ("the 2025 Program is now accepting"): news of that day, not what the page says today."""
    sentence = next((s for a, _, s in _sentences(text[start:start + 600]) if a == 0), "")
    rounds = [int(y) for y in _ROUND_YEAR.findall(sentence)]
    if rounds and max(rounds) < today.year - (today.month <= 2):
        return True
    dated = _NEWS_DATE.search(text[max(0, start - 30):start])
    days = parse_dates(dated.group(0), None, today) if dated else []
    return bool(days and (today - days[0]["end"]).days > _NEWS_DAYS)


def _open_now_sentence(sentence: str) -> bool:
    # "Applications are open until 15 January" (or "and will close on") is open today; "not open until ..." still holds a "not".
    return any(p.search(sentence) for p in _OPEN_NOW_PATTERNS) \
        and not _OPEN_NEGATION.search(_OPEN_UNTIL.sub("open", sentence)) and not _OPENS_BY_ROUND.search(sentence) \
        and not _OPEN_TO_WHOM.search(sentence)

def _open_now(text: str, today: Optional[date] = None) -> bool:
    return any(_open_now_sentence(sentence) and not (today and _old_news(text, start, today))
               for start, _, sentence in _sentences(text))

_OPENS_IN = re.compile(rf"\bopens?\s+(?:on\s+|in\s+)?(?:(?:early|mid|late)[\s-]+)?(?P<month>{MONTH_PATTERN})\b\.?"
                       rf"(?:\s+(?P<day>\d{{1,2}})(?!\d))?(?!,?\s*(?:\d{{1,2}}(?:st|nd|rd|th)?,?\s*)?20\d\d)", re.I)


def _opening_passed(quote: str, closing: date, today: date) -> bool:
    """The yearless month the quote says applications open in, placed before the deadline ``closing``, is over:
    "will open in November" beside a deadline of 2 February 2027, read in December 2026."""
    found = _OPENS_IN.search(quote or "")
    if not found:
        return False
    month = _month_number(found.group("month"))
    day = min(int(found.group("day") or 28), 28)
    opening = date(closing.year - ((month, day) >= (closing.month, closing.day)), month, day)
    return opening < today


# "Applications for the 2027 program will be accepted ... beginning December 14, 2026": a day that opens them.
_ACCEPTED_FROM = re.compile(r"\bapplications?\b.{0,100}?\bwill\s+be\s+accepted\b.{0,100}?\b(?:beginning|starting)\b", re.I)
_JUST_OPENED_DAYS = 60


def _just_opened(window: Dict, today: date) -> bool:
    """The page's "will be accepted beginning <day>" for next year's round, on a day just passed."""
    quote, opening = str(window.get("quote") or ""), window["start"]
    return bool(window.get("exact") and 0 <= (today - opening).days <= _JUST_OPENED_DAYS
                and _ACCEPTED_FROM.search(quote) and str(opening.year + 1) in quote)


def classify_status(text: str, windows: List[Dict], today: date, formal_programme: bool, application_url: Optional[str]) -> str:
    status = _status_of(text, windows, today, formal_programme, application_url)
    if status == "non_actionable" and any(_starts_later(s, today) for _, _, s in _sentences(text or "")):
        return "opening_soon"
    return "opening_soon" if status == "open" and not_yet_open_statement(text, today) else status


def _status_of(text: str, windows: List[Dict], today: date, formal_programme: bool, application_url: Optional[str]) -> str:
    """Classify a page without making vague dates actionable."""
    if ended_quote(text):
        return "closed"  # before the rolling rule: an old "accepted on a rolling basis" may still stand on the page
    if formal_programme and application_url and states_rolling(text):
        if not rolling_over(text, today):
            return "rolling"
        if not any(w.get("deadline_cue") and w["end"] >= today for w in windows):
            return "closed"
    for window in windows:
        opening, closing = window["start"], window["end"]
        if window.get("opening_only"):
            # Only an opening date: opening soon when it is ahead; a passed opening
            # date says nothing about whether applications are still open.
            if opening > today and window.get("exact"):
                return "opening_soon"
            if _just_opened(window, today):
                return "open"
            continue
        if closing < today:
            return "closed"
        if opening <= today <= closing:
            return "open"
        if window.get("opening_paired") and opening > today:
            return "opening_soon"  # the page states the day it opens: an "Apply now" button does not open it earlier
        if opening > today and window.get("exact"):
            # A lone deadline ahead: applications are taken until then, unless the page says they open later.
            if window.get("deadline_cue"):
                if _open_now(text, today):
                    return "open"
                said, quote = _lexical_status(text, today)
                if opening == closing and (said != "opening_soon" or _opening_passed(quote, closing, today)):
                    return "open"
            return "opening_soon"
    return "non_actionable"

def _clean_quote(quote: Optional[str]) -> str:
    if not quote:
        return ""
    normalized = unicodedata.normalize("NFKC", str(quote))
    return re.sub(r"\s+", " ", normalized).strip()

def is_quality_evidence(quote: Optional[str]) -> bool:
    """Return whether text is a meaningful programme-related human quote."""
    cleaned = _clean_quote(quote)
    if not cleaned or re.fullmatch(r"https?://\S+", cleaned, re.I):
        return False
    if re.search(r"[{};]|(?:^|\s)[.#][\w-]+|[\w-]+\s+h[1-6]\s*,?$", cleaned, re.I):
        return False
    words = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9]+", cleaned)
    if len(words) < 2 or len(cleaned) < 8:
        return False
    # Short punctuated headings/titles are not programme evidence.
    if len(words) <= 2 and cleaned.endswith((".", "!", "?")):
        return False
    lowered = cleaned.casefold()
    anchors = ("application", "apply", "deadline", "due date", "nominat", "eligibility", "admission", "enrollment", "enrolment", "registration", "fellowship", "fellows", "programme", "program", "funding", "stipend")
    strong_anchors = ("application", "apply", "deadline", "due date", "nominat", "eligibility", "admission", "enrollment", "enrolment", "registration", "funding", "stipend")
    if len(words) <= 4 and not any(anchor in lowered for anchor in strong_anchors):
        return False
    return any(anchor in lowered for anchor in anchors) or bool(re.search(r"[.!?]$", cleaned) and len(words) >= 8)

# Who else a page recruits: "Judge applications are closed" says nothing to an applicant.
_OTHER_ROLES = r"(?:judge|mentor|volunteer|sponsor|speaker|reviewer|exhibitor|vendor)s?"
_OTHER_ROLE = re.compile(r"\b" + _OTHER_ROLES + r"\b[\s'\u2019-]{0,3}(?:applications?|registrations?|nominations?|sign[- ]?ups?)\b|"
                         r"\b(?:applications?|registrations?)\s+(?:for|to\s+(?:be|become)\s+(?:a|an))\s+(?:our\s+)?" + _OTHER_ROLES + r"\b",
                         re.I)


def stated_closed(text: str) -> Optional[str]:
    """The page's plain, undated sentence that applications are closed (to applicants, not to judges or
    mentors). "Applications closed at noon on September 25" states a date, not that it has passed."""
    for _, _, sentence in _sentences(text):
        if _OTHER_ROLE.search(sentence) or parse_dates(sentence, 2000):
            continue
        if any(pattern.search(sentence) for pattern in _CLOSED_PATTERNS[:7]):
            return _clean_quote(sentence)
    return None


_OPEN_WORD = re.compile(r"\bopen(?:s|ing)?\b\s*:?\s*(?:on\s+)?", re.I)


def _opening_day_over(sentence: str, today: date) -> bool:
    """The day, with its year, that the sentence writes right after "open" has come."""
    for word in _OPEN_WORD.finditer(sentence):
        days = parse_dates(sentence[word.end():word.end() + 40], None, today)
        if days and days[0]["span"][0] <= 10 and days[0]["start"] <= today \
                and re.search(r"\d{4}|/\d\d$", days[0]["quote"]):
            return True
    return False


def _lexical_status(text: str, today: date) -> Tuple[Optional[str], Optional[str]]:
    """Return a high-confidence sentence-scoped lexical status, if present."""
    ended = ended_quote(text)
    if ended:
        return "closed", ended
    not_running = not_running_quote(text, today)
    if not_running:
        return "closed", not_running
    for start, _, sentence in _sentences(text):
        if _STATUS_CLOSED.match(sentence):
            return "closed", _clean_quote(sentence)
        lowered = sentence.casefold()
        relevant = any(token in lowered for token in _LEXICAL_RELEVANCE_TOKENS)
        if not relevant or not is_quality_evidence(sentence) or _OTHER_ROLE.search(sentence):
            continue
        closed = any(pattern.search(sentence) for pattern in _CLOSED_PATTERNS)
        if not closed:
            generic_closed = _GENERIC_CLOSED_PATTERN.search(sentence)
            if generic_closed:
                nearby = sentence[max(0, generic_closed.start() - 96):generic_closed.start()]
                nearby += sentence[generic_closed.end():generic_closed.end() + 96]
                closed = bool(_CLOSED_CONTEXT_PATTERN.search(nearby))
        if closed:
            return "closed", _clean_quote(sentence)
        from_day = _OPENS_FROM_DAY.search(sentence)
        days = parse_dates(sentence[from_day.end():from_day.end() + 30], None, today) if from_day else []
        if days and days[0]["start"] > today:
            return "opening_soon", _clean_quote(sentence)  # "open yearly beginning February 1": not yet
        if _open_now_sentence(sentence):
            if _old_news(text, start, today):
                continue
            return "open", _clean_quote(sentence)
        if not any(pattern.search(sentence) for pattern in _OPENING_PATTERNS):
            continue
        if _opening_day_over(sentence, today):
            continue  # "The portal will open on December 15th, 2026", read after that day
        # Explicit month/year signals are only opening-soon evidence when they
        # are demonstrably in the future.  Do not invent a day or a date.
        year_match = re.search(r"\b(20\d{2})\b", sentence)
        month_match = re.search(rf"\b({MONTH_PATTERN})\b", sentence, re.I)
        if year_match and int(year_match.group(1)) < today.year:
            continue
        if year_match and int(year_match.group(1)) == today.year and month_match:
            if _month_number(month_match.group(1)) < today.month:
                continue
        if month_match and not year_match and _month_number(month_match.group(1)) < today.month:
            continue
        return "opening_soon", _clean_quote(sentence)
    return None, None

# Words of a programme name that do not tell one programme from another (``_quote_with(name=...)``).
_NAME_KIND_WORDS = frozenset((
    "program", "programme", "scholarship", "fellowship", "grant", "award", "prize", "fund", "internship",
    "research", "summer", "student", "undergraduate", "graduate", "international", "university", "college",
    "foundation", "institute", "school", "national", "center", "centre", "scheme", "opportunity",
))


def _name_hits(sentence: str, name: Optional[str]) -> int:
    """How many distinctive words of the programme ``name`` the sentence holds."""
    if not name:
        return 0
    words = {w for w in name_match.tokens(name) if w not in _NAME_KIND_WORDS and len(w) > 2}
    return len(words & set(name_match.tokens(sentence)))


def _quote_with(text: str, tokens: Iterable[str], minimum_words: int = 1, prefer_relevant: bool = False,
                deadline_cues: bool = False, name: Optional[str] = None) -> Optional[str]:
    """First quality sentence holding one of ``tokens``. With ``name``, a sentence naming more of the
    programme's distinctive words comes first: a page's menu names other programmes ("Behavioral
    Health Workforce Scholarship Program." on the Massachusetts Part-Time Grant page)."""
    candidates = []
    token_values = tuple(token.casefold() for token in tokens)
    for start, _, sentence in _sentences(text):
        lowered = sentence.casefold()
        if deadline_cues:
            if not _deadline_candidate(sentence, _year_near(text, start)):
                continue
        elif not any(token in lowered for token in token_values):
            continue
        if len(re.findall(r"\b\w+\b", sentence)) < minimum_words:
            continue
        cleaned = _clean_quote(sentence)
        if is_quality_evidence(cleaned):
            relevant = any(token in lowered for token in _LEXICAL_RELEVANCE_TOKENS)
            candidates.append((-_name_hits(cleaned, name), not (prefer_relevant and relevant), cleaned))
    if candidates:
        candidates.sort(key=lambda item: item[:2])
        return candidates[0][-1]
    return None

_RECUR = re.compile(r"\b(?:once\s+a\s+year|every\s+(?:year|january|february|march|april|may|june|july|august|september|october|november|december)|each\s+year|annually|yearly)\b", re.I)

_OPENS_VERB = re.compile(r"\b(?:opens?|begins?|launch(?:es)?|starts?|accepting)\b", re.I)

_MONTH_NUM = {m.lower(): i + 1 for i, m in enumerate(MONTHS)}

_MONTH_DAY = re.compile(rf"\b(?:(?P<d1>\d{{1,2}}){_ORD}\s+(?:of\s+)?(?P<m1>{MONTH_PATTERN})|(?P<m2>{MONTH_PATTERN})(?:\s+(?P<d2>\d{{1,2}}){_ORD})?)\b(?!\s+\d{{4}})", re.I)

def _month_day(sentence: str, start: int = 0) -> Optional[Tuple[int, Optional[int]]]:
    """(month, day|None) of the first undated-year month mention at or after ``start``."""
    m = _MONTH_DAY.search(sentence, start)
    if not m:
        return None
    month = _MONTH_NUM.get((m.group("m1") or m.group("m2")).lower())
    day = int(m.group("d1") or m.group("d2") or 0) or None
    if _APPROX_BEFORE.search(sentence[max(0, m.start() - 40):m.start()]):
        day = None  # "closest to 1 December" states the month, not the day
    return (month, day) if month and (day is None or 1 <= day <= 31) else None

def _recurring_sentences(text: str):
    for _, _, sentence in _sentences(_ABBREV_DOT.sub(r"\1", text.replace("\xa0", " "))):
        if len(sentence) <= 200 and _RECUR.search(sentence):
            yield sentence

def detect_opens_pattern(text: str, url: str) -> Optional[Dict]:
    """An explicit recurring opening statement ("applications open every September",
    "opens annually on 1 March") as {month, day|None, quote, url}. Only explicit
    every/each year/annually/yearly/once a year wording plus a month; never inferred from
    dates. The sentence must name the application ("which usually begins on July 1" about a
    fellowship's start is not an opening). In a sentence that also states a deadline only
    the month between the opening verb and the deadline cue counts ("the application opens
    annually on the 15th of August and is due on the 15th of November": August)."""
    for sentence in _recurring_sentences(text):
        verb = _OPENS_VERB.search(sentence)
        if not verb or not _APPLY_WORD.search(sentence) or _NOT_DEADLINE.search(sentence):
            continue
        cue = _DEADLINE_VERB.search(sentence)
        if cue and cue.start() < verb.start():
            continue
        found = _month_day(sentence[:cue.start()], verb.end()) if cue else _month_day(sentence)
        if found:
            return {"month": found[0], "day": found[1], "quote": _clean_quote(sentence), "url": url}
    return None

# --- A stated next opening: month and year, no day ("Applications will open in January 2027") ---
# An opening verb (``_OPENS_VERB`` plus "reopen"), a month followed by a four-digit year.
_STATED_VERB = re.compile(_OPENS_VERB.pattern + r"|\bre-?opens?\b", re.I)
_MONTH_YEAR = re.compile(rf"\b(?P<m>{MONTH_PATTERN})\.?,?\s+(?P<y>20\d{{2}})\b", re.I)
_DAY_BEFORE = re.compile(rf"\b\d{{1,2}}{_ORD}\s+(?:of\s+)?$", re.I)
# The application is the subject: an application word before the verb with no clause break
# between them ("The KHS application to join the 2028 cohort will open"), or the verb takes
# the applications as its object ("begin accepting applications", "opens for applications").
_CLAUSE_BREAK = re.compile(r"[;:,]|\b(?:and|but|while|whereas|then)\b", re.I)
_VERB_TAKES_APPLY = re.compile(r"^\w*\s+(?:(?:accepting|taking|receiving|for)\s+)?(?:\w+\s+)?applic", re.I)
# "begins"/"starts" with the application word right before it (the programme's start is not
# an opening): "Applications start in June 2027", "The application cycle begins in May 2027".
_START_SUBJECT = re.compile(r"\bapplic\w*(?:\s+(?:process|period|window|site|portal|form|cycle|round|system))?"
                            r"\s+(?:will\s+(?:be\s+)?)?$", re.I)
# "They will open again in January 2027" after "Applications are now closed ...".
_PRONOUN_SUBJECT = re.compile(r"^\s*(?:they|it)\b", re.I)
_PAST_VERB_BEFORE = re.compile(r"\b(?:was|were|had\s+been|has\s+been)\s+(?:\w+\s+)?$", re.I)
_STATED_GAP_MAX = 40  # characters between the opening verb and the month
_INITIAL_END = re.compile(r"(?:^|[\s.])[A-Z]\.\s*$")  # "The U." of "The U.S. application"


def _stated_sentences(text: str):
    """(previous sentence, sentence) pairs; abbreviation fragments ("U.S.") and lower-case
    continuations are joined to the sentence they belong to, verbatim."""
    clean = _ABBREV_DOT.sub(r"\1", text.replace("\xa0", " "))
    merged: List[List[int]] = []
    for start, end, sentence in _sentences(clean):
        if not sentence:
            continue
        joins = merged and (sentence[0].islower() or (bool(_INITIAL_END.search(clean[merged[-1][0]:merged[-1][1]]))
                                                and bool(re.match(r"[A-Z]\.", sentence))))
        if joins:
            merged[-1][1] = end
        else:
            merged.append([start, end])
    previous = ""
    for start, end in merged:
        sentence = clean[start:end].strip()
        yield previous, sentence
        previous = sentence


def _stated_subject(sentence: str, verb, previous: str) -> Optional[str]:
    """The quote when the application is the subject of the opening verb, else None."""
    before = sentence[:verb.start()]
    if _VERB_TAKES_APPLY.match(sentence[verb.start():]):
        return sentence
    apply_words = list(_APPLY_WORD.finditer(before))
    if apply_words:
        if verb.group(0).lower().startswith(("begin", "start")):
            return sentence if _START_SUBJECT.search(before) else None
        return None if _CLAUSE_BREAK.search(before[apply_words[-1].end():]) else sentence
    if (_PRONOUN_SUBJECT.match(sentence) and _APPLY_WORD.search(previous)
            and not _NOT_DEADLINE.search(previous) and not verb.group(0).lower().startswith(("begin", "start"))):
        return previous + " " + sentence
    return None


def detect_stated_opening(text: str, url: str, today: Optional[date] = None) -> Optional[Dict]:
    """The next opening an official page states with a month and a year and no day ("The KHS
    application to join the 2028 cohort will open in June 2027", "The application site will
    open mid-March 2027") as {month, day: None, year, quote, url}: a one-time (year-bound)
    opening statement, the same fact as ``detect_opens_pattern``'s recurring one. Rules:
    an opening verb whose subject is the application (or "they"/"it" after a sentence about
    applications), the first month + four-digit year within ``_STATED_GAP_MAX`` characters
    after the verb, before any deadline cue (a cue before the verb: no opening); never a
    result, event or programme date (``_NOT_DEADLINE``), never a recurring statement (left to
    ``detect_opens_pattern``), never a day ("open on 15 June 2027" is a dated opening for the
    window parser). With ``today``, a month already past (or more than ``FAR_YEAR_AHEAD``
    years ahead) gives nothing. Never inferred from dates alone."""
    for previous, sentence in _stated_sentences(text or ""):
        if len(sentence) > 300 or _RECUR.search(sentence) or _NOT_DEADLINE.search(sentence):
            continue
        verb = _STATED_VERB.search(sentence)
        if not verb or _PAST_VERB_BEFORE.search(sentence[:verb.start()]):
            continue
        cue = _DEADLINE_VERB.search(sentence)
        if cue and cue.start() < verb.start():
            continue
        quote = _stated_subject(sentence, verb, previous)
        if not quote or len(quote) > 300:
            continue
        region = sentence[:cue.start()] if cue else sentence
        found = _MONTH_YEAR.search(region, verb.end())
        if not found or found.start() - verb.end() > _STATED_GAP_MAX:
            continue
        if _DAY_BEFORE.search(sentence[:found.start()]) or re.match(r"\s*\d{1,2}\b", sentence[found.end():]):
            continue  # a day: the dated opening path owns it
        month, year = _month_number(found.group("m")), int(found.group("y"))
        if today is not None and ((year, month) < (today.year, today.month) or year > today.year + FAR_YEAR_AHEAD):
            continue
        return {"month": month, "day": None, "year": year, "quote": _clean_quote(quote), "url": url}
    return None


# A curated sentence is already known to be about this programme's applications.
_CURATED_OPENING = re.compile(
    rf"\b(?:re-?)?open(?:s|ing)?\b[^.;]{{0,30}}?"
    rf"(?:\b(?P<d1>\d{{1,2}}){_ORD}\s+(?P<m1>{MONTH_PATTERN})|\b(?P<m2>{MONTH_PATTERN})"
    rf"(?:\s+(?P<d2>\d{{1,2}}){_ORD})?)(?:,|\s+of)?\s+(?P<y>20\d{{2}})\b", re.I)


def curated_opening(quote: str, url: str) -> Optional[Dict]:
    """The next opening a hand-checked sentence states, with its day when it gives one ("the
    call is scheduled to open on 7 April 2027"), as a year-bound ``opens_pattern``. Unlike
    ``detect_stated_opening`` it asks for no subject, so never use it on page text."""
    found = _CURATED_OPENING.search(quote)
    if not found:
        return None
    day = found.group("d1") or found.group("d2")
    return {"month": _month_number(found.group("m1") or found.group("m2")), "day": int(day) if day else None,
            "year": int(found.group("y")), "quote": _clean_quote(quote), "url": url}


def detect_next_opening(text: str, url: str, today: Optional[date] = None) -> Optional[Dict]:
    """The row's ``opens_pattern``: a stated next opening bound to one year
    (``detect_stated_opening``, it names the next cycle) when the page gives one, else a
    recurring opening statement (``detect_opens_pattern``)."""
    return detect_stated_opening(text, url, today) or detect_opens_pattern(text, url)


# --- A statement that the programme takes applications again and again -----------
# "annual call", "every year we select ...", "awarded annually": no month needed. Money
# ("$5,000 annually"), events and reports held yearly, and renewals are not one.
_EACH_CYCLE = (r"(?:annually|yearly|once\s+a\s+year|twice\s+a\s+year|"
               r"(?:each|every)\s+(?:year|spring|summer|autumn|fall|winter|january|february|march|april|may|june|"
               r"july|august|september|october|november|december))")
_CALL_NOUN = (r"(?:calls?|competitions?|application\s+(?:cycle|round|process|window|period)s?|selection\s+(?:round|process)|"
              r"call\s+for\s+(?:applications|proposals|nominations))")
_GIVEN_NOUN = r"(?:fellowships?|fellows|scholarships?|scholars|awards?|awardees|grants?|internships?|interns|places|positions)"
_GIVE_VERB = (r"(?:award(?:s|ed)?|offer(?:s|ed)?|select(?:s|ed)?|appoint(?:s|ed)?|invit(?:e|es|ed)|accept(?:s|ed)?|"
              r"recruit(?:s|ed)?|choos(?:e|es)|chosen|funded|recogni[sz]e[sd]?|welcom(?:e|es|ed)|grant(?:s|ed)?)")
_APPLICATIONS = r"(?:applications?|nominations?|proposals?)"
_RECURS = tuple(re.compile(p, re.I) for p in (
    r"\b(?:annual|yearly)\s+(?:open\s+)?" + _CALL_NOUN + r"\b",
    r"\b" + _CALL_NOUN + r"\b[^.;]{0,80}?\b(?:is|are)\b[^.;]{0,60}?\b" + _EACH_CYCLE + r"\b",
    r"\b" + _APPLICATIONS + r"\b[^.;]{0,60}?\b(?:opens?|accepted|invited|received|solicited|are\s+due|close[sd]?)\b"
    r"[^.;]{0,50}?\b" + _EACH_CYCLE + r"\b",
    r"\b(?:apply|opens?\s+(?:for\s+" + _APPLICATIONS + r"\s+)?|accept(?:s|ing)?\s+" + _APPLICATIONS + r")\b[^.;]{0,40}?\b"
    + _EACH_CYCLE + r"\b",
    r"\b(?:each|every)\s+year\b[^.;]{0,100}?\b" + _GIVE_VERB + r"\b[^.;]{0,100}?\b" + _GIVEN_NOUN + r"\b",
    r"\b" + _GIVEN_NOUN + r"\b[^.;]{0,60}?\b" + _GIVE_VERB + r"\b[^.;]{0,40}?\b" + _EACH_CYCLE + r"\b",
    r"\b" + _GIVEN_NOUN + r"\b[^.;]{0,30}?\b(?:is|are)\s+(?:an?\s+)?(?:annual|yearly)\b",
    r"\b(?:is|are)\s+(?:an?\s+)(?:annual|yearly)\s+(?:[\w\-]+\s+){0,4}?(?:fellowship|scholarship|award|grant|"
    r"program(?:me)?|competition|internship)\b",
    r"\b" + _GIVE_VERB + r"\b[^.;]{0,60}?\b" + _GIVEN_NOUN + r"\b[^.;]{0,50}?\b" + _EACH_CYCLE + r"\b",
))
_NOT_A_CYCLE = re.compile(
    r"[$£€₹]|\b(?:USD|EUR|GBP|INR|stipend|salary|allowance|tuition|renew\w*|per\s+(?:year|annum)|"
    r"(?:annual|yearly)\s+(?:report|conference|meeting|review|fee|leave|income|salary|budget|symposium|event|summit|"
    r"gathering|dinner|retreat|gala)|no\s+longer|not\s+(?:be\s+)?(?:offered|awarded|run)|discontinued|final\s+(?:call|cohort|year)|"
    r"every\s+(?:two|three|other)|biennial\w*|summit|unfilled)\b", re.I)
RECURRENCE_QUOTE_MAX = 300


# The named scheme itself takes no more applications (never one year's round).
_SCHEME_STOPPED = re.compile(
    r"\bno\s+longer\s+accepting\s+applications\s+for\s+the\s+[^.\d]{0,80}?(?:program(?:me)?|scholarships|fellowships)\b"
    r"|\b(?:program(?:me)?|scholarships|fellowships)\s+is\s+no\s+longer\s+accepting\s+applications\b", re.I)


def stops_recurring(text: str) -> bool:
    """The page says the programme will not come round again: ``ended_quote``, or the
    scheme itself "is no longer accepting applications"."""
    return bool(ended_quote(text) or _SCHEME_STOPPED.search(text or ""))


def detect_recurrence(text: str) -> Optional[str]:
    """The sentence stating that applications, a call or the awards themselves come round
    every year ("MSCA has an annual call", "Each year we select 20 fellows"), else None.
    Never a yearly sum of money, event, report or renewal; never on a page that says the
    programme ended (``stops_recurring``). The past years of a programme are no statement."""
    if stops_recurring(text):
        return None
    for _, _, sentence in _sentences(_ABBREV_DOT.sub(r"\1", (text or "").replace("\xa0", " "))):
        if len(sentence) > RECURRENCE_QUOTE_MAX or _NOT_A_CYCLE.search(sentence):
            continue
        if any(pattern.search(sentence) for pattern in _RECURS):
            return _clean_quote(sentence)
    return None


_DEADLINE_VERB = re.compile(r"\b(?:deadlines?|clos(?:e|es|ing)|due)\b", re.I)

# Dates of what happens after applying, or of events: never an applicant deadline.
_NOT_DEADLINE = re.compile(r"\b(?:results?|announce\w*|notif\w*|decisions?|interviews?|ceremon\w*|conferences?|"
                           r"held|takes?\s+place|events?|summits?|orientation|arrival|winners?|selected|"
                           r"program(?:me)?s?\s+(?:starts?|begins?|runs?)|reports?)\b", re.I)

def detect_deadline_pattern(text: str, url: str) -> Optional[Dict]:
    """An explicit recurring applicant DEADLINE statement ("the deadline is 15 January each
    year", "applications close annually in March") as {month, day|None, quote, url}: explicit
    every/each year/annually/yearly/once a year wording, an application word, a deadline/close cue and a
    month after the cue with no year. Never an event, result or programme date; never inferred."""
    for sentence in _recurring_sentences(text):
        cue = _DEADLINE_VERB.search(sentence)
        if not cue or not _APPLY_WORD.search(sentence) or _NOT_DEADLINE.search(sentence):
            continue
        found = _month_day(sentence, cue.start())
        if found:
            return {"month": found[0], "day": found[1], "quote": _clean_quote(sentence), "url": url}
    return None

# "Deadlines vary by country", "application deadlines ... by country of origin will be
# published here", "each university sets its own deadline", "deadlines differ per Faculty or
# Graduate School": the programme has no single
# deadline to serve. All three parts must be in one sentence.
_VARIES_DEADLINE = re.compile(r"\b(?:deadlines?|closing\s+dates?|application\s+(?:dates?|periods?))\b", re.I)
_VARIES_HOW = re.compile(
    r"\bvar(?:y|ies|ying)\b|\bdiffer(?:s|ent)?\b|\bdepend(?:s|ing)?\s+on\b|\bown\s+deadlines?\b"
    r"|\b(?:by|per|for\s+each|each)\s+(?:country|countries|nation|institution|university|campus|embassy|state|region)\b"
    r"|\bcountry[- ]specific\b", re.I)
_VARIES_SCOPE = re.compile(r"\b(?:country|countries|nationalit\w*|embass\w*|institutions?|universit\w*|campus\w*"
                           r"|states?|regions?|host\s+(?:institutions?|universit\w*)|facult(?:y|ies)|graduate\s+schools?)\b", re.I)
_VARIES_NOT = re.compile(r"\b(?:recommend\w*|referee|reference|letters?|tuition|fees?|refund)\b", re.I)
VARIES_QUOTE_MAX = 300


def detect_deadline_varies(text: str) -> Optional[str]:
    """The sentence stating that the applicant deadline differs by country, institution or
    campus (no single deadline to serve), else None. A deadline word, a varies/by-country
    phrase and the scope must all be in one sentence; reference-letter and fee deadlines are
    not the applicant's."""
    for _, _, sentence in _sentences(_ABBREV_DOT.sub(r"\1", (text or "").replace("\xa0", " "))):
        if len(sentence) > VARIES_QUOTE_MAX or _VARIES_NOT.search(sentence):
            continue
        if _VARIES_DEADLINE.search(sentence) and _VARIES_HOW.search(sentence) and _VARIES_SCOPE.search(sentence):
            return _clean_quote(sentence)
    return None


def quote_has_date(quote: Optional[str], iso_date: Optional[str], order: str = MONTH_FIRST) -> bool:
    """True when ``quote`` writes out ``iso_date`` (month name/abbrev + day, day +
    month, ISO or numeric forms; the year may come from the quote or the date). An ambiguous
    slash date is read in ``order``; with ``ORDER_UNKNOWN`` (and no evidence in the quote) it
    writes out either reading: this only asks whether the quote can state a stored date."""
    if not quote or not iso_date:
        return False
    try:
        want = date.fromisoformat(str(iso_date)[:10])
    except ValueError:
        return False
    quote = _ABBREV_DOT.sub(r"\1", str(quote))  # "Feb. 21, 2027"
    if order == ORDER_UNKNOWN:
        order = text_date_order(str(quote)) or ORDER_UNKNOWN
    orders = (DAY_FIRST, MONTH_FIRST) if order == ORDER_UNKNOWN else (order,)
    return any(want in (p["start"], p["end"]) for o in orders for p in parse_dates(str(quote), want.year, order=o))

_NOT_OPENING = re.compile(r"\b(?:clos(?:e|es|ed|ing)|deadlines?|due|notif\w*|decisions?|announce\w*|results?|interviews?|programme?s?\s+(?:dates?|starts?|begins?)|start\s+dates?|orientation|arrival)\b", re.I)

# "open source" / "Open-Source" names software, never an opening ("By Google Open Source, Mar 16, 2026").
_OPEN_SOURCE_AFTER = r"(?![\s-]+source\b)"
_OPENING_CUE = re.compile(r"\bopen(?:s|ing)?\b" + _OPEN_SOURCE_AFTER + r"|\bbegin(?:s)?\b|\bstarts?\s+accepting|\blaunch\w*|\baccepted\s+between|\bapplication\s+(?:period|window)|\bonline\s+application|\bfrom\s*$", re.I)

OPENING_QUOTE_MAX = 220

# "open on 4 January 2027 and close on 15 March 2027": the close cue right after the opening
# date introduces the window's later end date, so it does not make the opening a close.
_WINDOW_END = re.compile(r"[\s,;]*(?:and\s+)?(?:will\s+)?(?:clos(?:e|es|ing)|ends?)\s+(?:on\s+)?", re.I)


def _window_end_after(quote: str, dates: List[Dict], at: int, want: date) -> bool:
    """The text from ``at`` is "and close(s) on <date>" with that date after ``want``."""
    m = _WINDOW_END.match(quote, at)
    if not m:
        return False
    def begins(d: Dict) -> int:  # a parsed span may start with the space before the date
        a, b = d["span"]
        return a + len(quote[a:b]) - len(quote[a:b].lstrip())
    return any(begins(d) == m.end() and d["start"] > want for d in dates)


# A timetable row, "<day> [- 18:00 UTC] <label>": its whole label names the event, so an
# "application period begins" further than a few words from the day still counts.
_ROW_CLOCK = re.compile(r"^[\s,\u2013\u2014-]*\d{1,2}:\d{2}\s*(?:[ap]\.?m\.?\s*)?(?:UTC|GMT|[A-Z]{2,4}T)?\b")
_ROW_OPENS = re.compile(r"\bapplications?\b(?:\s+(?:period|window|round|cycle))?\s+(?:opens?|begins?|starts?)\s*\.?$", re.I)


def _timetable_row_opens(quote: str, dates: List[Dict], want: date) -> bool:
    if len(dates) != 1 or dates[0]["start"] != want or quote[:dates[0]["span"][0]].strip():
        return False
    label = _ROW_CLOCK.sub("", quote[dates[0]["span"][1]:]).strip()
    return len(label) <= 80 and bool(_ROW_OPENS.search(label)) and not _NOT_OPENING.search(label)


def _opening_ok(quote: str, want: date, order: str = MONTH_FIRST) -> bool:
    if len(quote) > OPENING_QUOTE_MAX:
        return False
    dates = parse_dates(quote, want.year, order=order)
    if _timetable_row_opens(quote, dates, want):
        return True
    for p in dates:
        if p["start"] != want:
            continue
        a, b = p["span"]
        before, after = quote[max(0, a - 70):a], quote[b:b + 30]
        if re.search(r"(?:[–—-]|\bto\b)\s*$", before):
            continue  # the second date of a window is its end
        if _NOT_OPENING.search(before[-50:]):
            continue
        if _NOT_OPENING.search(after[:25]) and not _window_end_after(quote, dates, b, want):
            continue
        if _OPENING_CUE.search(before + " " + after):
            return True
    return False

def official_opening_quote(quote: Optional[str], iso_date: Optional[str],
                           order: str = MONTH_FIRST) -> Optional[str]:
    """The quote (trimmed to the single sentence/line holding the date when long)
    if it is an official OPENING statement for ``iso_date``: it has the date as the
    first/only date, an opening cue next to it, and no close/deadline/decision/
    programme-start wording next to it. Else None."""
    quote = _clean_quote(quote)
    if not quote or not iso_date:
        return None
    try:
        want = date.fromisoformat(str(iso_date)[:10])
    except ValueError:
        return None
    parts = [x.strip() for x in re.split(r"(?<=[.!?])\s+", quote) if x.strip()]
    options = [" ".join(parts[i:i + n]) for n in (1, 2, 3) for i in range(len(parts) - n + 1)]
    for piece in sorted(options, key=len) + [quote]:
        if _opening_ok(piece, want, order):
            return piece
    return None

_RANGE_JOIN = re.compile(r"^\s*(?:[-\u2013\u2014]|to|through|until|and)\s*$", re.I)

def closing_from_opening_quote(quote: Optional[str], iso_date: Optional[str],
                               order: str = MONTH_FIRST) -> Optional[str]:
    """ISO end date when ``quote`` states a range "<opening date> - <end date>" whose
    opening date is written with a year; a missing end year is the opening year and
    needs an end month no earlier than the start month. Else None."""
    if not quote or not iso_date:
        return None
    try:
        start = date.fromisoformat(str(iso_date)[:10])
    except ValueError:
        return None
    first = parse_dates(quote, order=order)
    if not first or first[0]["start"] != start:
        return None
    dates = first if len(first) > 1 else parse_dates(quote, nearby_year=start.year, order=order)
    if len(dates) != 2 or dates[0]["start"] != start:
        return None
    a, b = dates
    if not _RANGE_JOIN.match(quote[a["span"][1]:b["span"][0]]):
        return None
    end = b["start"]
    return end.isoformat() if end > start and (len(first) > 1 or end.month >= start.month) else None

def _evidence(quote: Optional[str], url: str) -> Dict:
    cleaned = _clean_quote(quote)
    return {"quote": cleaned, "url": url} if is_quality_evidence(cleaned) else {}


# --------------------------------------------------------------------------- #
# Date roles: what kind of date each date in a quote is (deadline, opening, event)
# --------------------------------------------------------------------------- #
# Cue word lists are data. Each date takes the role of the cue nearest to it on its
# label side (see ``date_roles``). "window" is an application/registration period
# label: its range end is the close, a single date under it is not a deadline.
# A byline names its author; "By Friday, 1 March" / "By March 1" is a deadline.
_WEEKDAY_OR_MONTH = (r"(?:(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?|jan(?:uary)?|feb(?:ruary)?|"
                     r"mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|"
                     r"dec(?:ember)?|today|tomorrow|midnight|noon|the\s+end|end)\b")
DATE_ROLE_CUES = {
    "deadline": re.compile(
        r"\bdeadlines?\b|\blast\s+(?:date|day)\b|\bclos(?:e|es|ed|ing)\b|\bdue\b|\bcut-?\s?off\b"
        r"|\buntil\b|\btill\b|\bno\s+later\s+than\b"
        r"|\b(?:open|accepted|accepting\s+applications)\s+(?:through|thru)\b"
        r"|\b(?:apply|submit(?:ted)?|received|register|submissions?)\s+(?:by|before)\b|\bby(?=\s*:?\s*$)"
        r"|\b(?:applications?|registrations?|submissions?|nominations?)\s+(?:period\s+)?end(?:s|ing)?\b|\bends?\s+on\b", re.I),
    "window": re.compile(
        r"\b(?:applications?|registrations?|submissions?|nominations?|enrol?lments?)"
        r"(?:\s+(?:period|window|dates?)|\s*\.?\s*:)", re.I),
    "opening": re.compile(
        r"\bopen(?:s|ed|ing)?\b(?!\s+in\s+(?:a\s+)?new\s+(?:tab|window))(?![\s-]+source\b)|\blaunch(?:es|ed)?\b|\baccepted\b(?:(?!rolling)[^.;:]){0,60}?\b(?:starting|beginning)\b|\bstarts?\s+accepting\b|\baccepting\s+applications\s+from\b"
        r"|\bbegin(?:s|ning)?\b|\bstart(?:s)?\b|\bcommenc\w*"
        # "from <date>" opens a period; "Applicants from all regions: <date>" is not a label.
        r"|\bfrom(?=\s*:?\s*$)", re.I),
    "event": re.compile(
        # Longer phrases first: "screening begins" must not stop at "screening".
        r"\b(?:screening|review|interviews?|selection|evaluation)\s+(?:will\s+)?(?:starts?|begins?)\b"
        r"|(?<!deadline )(?<!deadlines )\btak(?:es?|ing)\s+place(?:\s+(?:from|between|on))?\b"
        # A selected applicant's answer, not an application.
        r"|\bdeadline\s+to\s+(?:accept|decline)\b"
        r"|\b(?:program(?:me)?|fellowship|internship|cohort|course|camp|batch|term|residency)s?\s+"
        r"(?:will\s+)?(?:starts?|begins?|dates?|period|runs?)\b"
        r"|\b(?:program(?:me)?|residency|camp|course)\s+(?:will\s+(?:be|run|be\s+held)|runs|is\s+held)\s+from\b"
        r"|\bevents?\b|\bceremon(?:y|ies)\b|\bresults?\b|\binterviews?\b|\bannounce\w*|\bnotif\w*|\bdecisions?\b"
        r"|\borientation\b|\bconferences?\b|\bworkshops?\b|\bwebinars?\b|\bscreening\b|\bexam(?:s|ination)?\b"
        r"|\btests?\b|\bselection\b|\bshortlist\w*|\bacceptance\b|\barrival\b|\bkick-?off\b|\bdemo\s+day\b"
        r"|\bstart\s+dates?\b|\bstarting\b|\bwork\s*:"
        # A publication date is not an applicant date: "Posted on", "Published", "Last updated",
        # and a news-card byline that starts a sentence ("By Google Open Source, Mar 16, 2026").
        r"|\b(?:posted|published)(?:\s+on)?\b|\b(?:updated|modified)\s+on\b|\blast\s+(?:updated|modified|reviewed)\b"
        r"|(?:^|(?<=[.!?\n]\s)|(?<=[.!?]))\s*(?-i:By)\s+(?!" + _WEEKDAY_OR_MONTH + r")(?-i:[A-Z][\w&'.-]*)(?:\s+(?-i:[A-Z][\w&'.-]*)){0,5}\s*,\s*$"
        # A clock-time range is a session on that day ("Thursday, December 17, from
        # 7:00-8:00 PM ET"); a deadline has one time ("by 5:00 p.m.").
        r"|\b\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?\s*)?[-\u2013\u2014]\s*\d{1,2}(?::\d{2})?\s*[ap]\.?m\b", re.I),
}
# Two dates joined by one of these are a range ("from" date, "until" date).
_ROLE_RANGE_JOIN = re.compile(r"\s*(?:[-\u2013\u2014]|to|through|until|till)\s*", re.I)
# "between <date> and <words>" (not "and <date>"): the date is a window's opening.
_OPEN_BETWEEN_BEFORE = re.compile(r"\bbetween\s*$", re.I)
_OPEN_BETWEEN_AFTER = re.compile(r"\s*and\s+(?:the|a|an|your|their|its)\b", re.I)
# A label is read from at most this many characters next to its date.
_ROLE_REACH = 80


def _cues_in(gap: str) -> List[Tuple[int, int, str]]:
    found = []
    for role, pattern in DATE_ROLE_CUES.items():
        found.extend((m.start(), m.end(), role) for m in pattern.finditer(gap))
    return found


def _nearest_cue(gap: str, side: str) -> Optional[Tuple[str, str, int]]:
    """(role, cue text, distance in characters) of the cue nearest to the date. ``side``
    "before": the gap ends at the date (the last cue wins); "after": the gap starts at
    the date (the first cue wins). On a tie the longer, more specific cue wins
    ("programme starts" > "starts")."""
    if side == "before":
        window = gap[-_ROLE_REACH:]
        cues = _cues_in(window)
        if not cues:
            return None
        a, b, role = max(cues, key=lambda c: (c[1], c[1] - c[0]))
        if role == "window":
            # "Deadline for the contributors applications: <date>": the window word
            # names what the deadline is for.
            a, b, role = max([c for c in cues if c[2] == "deadline"] or [(a, b, role)], key=lambda c: c[1])
        return role, window[a:b], len(window) - b
    window = gap[:_ROLE_REACH]
    cues = _cues_in(window)
    if not cues:
        return None
    a, b, role = min(cues, key=lambda c: (c[0], -(c[1] - c[0])))
    if role == "window":
        a, b, role = min([c for c in cues if c[2] == "deadline"] or [(a, b, role)], key=lambda c: c[0])
    return role, window[a:b], a


def _layout_labels(gaps: List[str], label_after: bool) -> List[Optional[Tuple[str, str, int]]]:
    """The nearest cue on each date's label side under one layout."""
    if label_after:
        return [_nearest_cue(gaps[i + 1], "after") for i in range(len(gaps) - 1)]
    return [_nearest_cue(gaps[i], "before") for i in range(len(gaps) - 1)]


def _layout_score(labels: List[Optional[Tuple[str, str, int]]]) -> Tuple[int, float]:
    found = [label[2] for label in labels if label]
    return len(found), -(sum(found) / len(found)) if found else 0.0


def date_roles(text: str, nearby_year: NearbyYear = None, today: Optional[date] = None,
               order: str = MONTH_FIRST) -> List[Dict]:
    """Every date or range in ``text`` with the role of its label.

    The label of a date is the text on one side of it, up to the next date. Most
    quotes put the label first ("Deadline: 1 March 2027"); timeline blocks put it
    after the date ("7 January 2026. Applications open. 15 February 2026. Deadline
    for applications."). A block is label-after only when nothing labels its first
    date from the left and that layout labels more dates, or as many more closely.
    Within a label the cue nearest the date decides; a date with no cue on its label
    side takes the nearest cue on its free other side (first or last date only).
    Returns the ``parse_dates`` items (spans index the text with abbreviation dots
    removed) plus ``role`` (deadline, window, opening, event or None), ``cue``,
    ``label_after`` and ``range``: "range" for one parsed range, "start"/"end" for
    two dates joined by a dash, to, through or until (the end shares the start's
    label), else None."""
    normalized = _ABBREV_DOT.sub(r"\1", (text or "").replace("\xa0", " "))
    dates = parse_dates(normalized, nearby_year, today, order=order)
    if not dates:
        return []
    bounds = [0] + [d["span"][1] for d in dates]
    gaps = [normalized[bounds[i]:dates[i]["span"][0]] for i in range(len(dates))] + [normalized[dates[-1]["span"][1]:]]
    first, after = _layout_labels(gaps, False), _layout_labels(gaps, True)
    # Label-after needs an unlabelled first date: "Deadline on 1 December. Applications
    # open two weeks before." keeps its label in front.
    label_after = first[0] is None and _layout_score(after) > _layout_score(first)
    labels = after if label_after else first
    # A date with no label on its side takes the nearest cue on its free other side
    # (the first date's left in a label-after block, the last date's right otherwise).
    if label_after and labels[0] is None:
        labels[0] = _nearest_cue(gaps[0], "before")
    if not label_after and labels[-1] is None:
        labels[-1] = _nearest_cue(gaps[-1], "after")
    out = []
    for i, (item, label) in enumerate(zip(dates, labels)):
        role, cue = (label[0], label[1]) if label else (None, None)
        entry = dict(item, role=role, cue=cue, label_after=label_after,
                     range="range" if item["start"] != item["end"] else None)
        if i and _ROLE_RANGE_JOIN.fullmatch(gaps[i]) and out[-1]["range"] is None:
            # "2026-03-04 – 2026-12-08": two dates joined into one range; the end
            # date shares the start date's label.
            out[-1]["range"] = "start"
            entry.update(range="end", role=out[-1]["role"], cue=out[-1]["cue"])
        elif (entry["range"] is None and _OPEN_BETWEEN_BEFORE.search(gaps[i])
              and _OPEN_BETWEEN_AFTER.match(gaps[i + 1])):
            # "possible between 1 June and the stated application deadline": the date opens
            # a window whose close is not this date, whatever cue follows the "and".
            m = _OPEN_BETWEEN_BEFORE.search(gaps[i])
            entry.update(role="opening", cue=m.group(0).strip(), label_after=False)
        out.append(entry)
    return out


# --------------------------------------------------------------------------- #
# Date cells: a page block that is only a date, or only a date label
# --------------------------------------------------------------------------- #
# Timelines and date cards often print a date and its label as two blocks ("October 15, 2026"
# / "Application Opens"). ``cell_kind`` names such blocks so the page text can keep each
# date with its own label (``programme_core._pair_cells``); a block that labels itself
# ("Deadline: 1 March 2027") or says more is no cell.
CELL_MAX = 60
# A date cell may add a qualifier before the date and a clock time / weekday / time zone.
_CELL_QUALIFIER = re.compile(
    r"^\s*(?:no\s+later\s+than|on\s+or\s+before|by|before|until|till|through|on|from|starting|beginning|"
    r"around|approximately|estimated|est\.?)\b", re.I)
_CELL_FILLER = re.compile(
    r"\b(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)(?=\W|$)|\b(?:at\s+)?(?:noon|midnight)\b"
    r"|\b(?:[ECMP][SD]?T|IST|GMT|UTC|AoE)\b|\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\b|[\s.,:;()\-\u2013\u2014]", re.I)


def cell_kind(text: Optional[str]) -> Optional[str]:
    """``"date"`` for a short block that is only a date (optionally "No later than", a clock
    time, a weekday or a time zone), ``"label"`` for a short dateless block carrying a date
    role cue ("Application Deadline", "Decisions on or before"), else None."""
    cell = (text or "").replace("\xa0", " ").strip()
    if not cell or len(cell) > CELL_MAX:
        return None
    dates = parse_dates(_ABBREV_DOT.sub(r"\1", cell), 2000)
    if dates:
        rest = cell
        for item in dates:
            rest = rest.replace(item["quote"], " ")
        return "date" if not _CELL_FILLER.sub("", _CELL_QUALIFIER.sub(" ", rest)) else None
    return "label" if _cues_in(cell) else None
