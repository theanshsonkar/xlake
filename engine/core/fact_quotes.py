"""Eligibility and funding evidence quotes from an official page's text (pure).

A programme fact counts as quoted only when ``official_evidence`` holds an exact
quote from the official page for it. The extractors in ``categories.programme_enrich``
look for eligibility and funding VALUES and often keep a cue sentence that is not a
statement of the fact (a list intro "students who are:", a question, an
organisation's yearly total "$30M awarded each year"). This module picks the one
sentence that states the fact, or nothing: precision over recall, a wrong quote is
worse than none.

Every quote is an exact substring of ``normalise(text)`` (NFKC, whitespace
collapsed: the normalisation every stored evidence quote uses), one sentence, at
most ``MAX_QUOTE`` characters, and a complete statement (``is_fragment``).

* ``eligibility_quote(text)`` -- a sentence that says who can apply: an eligibility
  cue ("eligible", "open to <people>", "applicants must be", "who can apply", ...)
  and a WHO word (level, enrolment, citizenship, age, income, field, organisation
  type). Questions, list intros, mentors' or reviewers' rules and testimonials are
  refused.
* ``funding_quote(text)`` -- a sentence that states what one recipient gets: an
  amount (currency and number) or a covered cost ("full tuition", "stipend of",
  "covers tuition"), with an award or recipient word. An organisation's totals
  (``is_org_total``: "in total", "each year we award", "over 10,000 scholarships",
  millions without a per-recipient unit), fees and loans are refused.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterator, Optional, Tuple

MAX_QUOTE = 300
MIN_WORDS = 6
MAX_WORDS = 60


def normalise(text: Optional[str]) -> str:
    """NFKC with whitespace collapsed: the text every evidence quote is a substring of."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text or ""))).strip()


# --------------------------------------------------------------------------- #
# Sentences
# --------------------------------------------------------------------------- #
# A "." after one of these words (or after an initial, "U.S", "Ph.D") does not end a sentence.
_ABBREV = frozenset((
    "dr", "mr", "mrs", "ms", "prof", "st", "vs", "etc", "rs", "no", "nos", "inc", "ltd", "co",
    "jr", "sr", "approx", "dept", "govt", "univ", "e.g", "i.e", "u.s", "u.k", "ph.d", "b.tech",
    "m.tech", "b.sc", "m.sc", "b.e", "m.e", "b.a", "m.a", "b.com", "m.com", "m.phil", "b.ed",
    "m.ed", "b.s", "m.s", "fig", "vol", "max", "min", "sec", "art", "para",
))
_END = re.compile(r"[.!?](?=\s|$)")
_INITIALS = re.compile(r"^(?:[A-Z]\.)+[A-Z]$")


def sentences(text: str) -> Iterator[str]:
    """Sentences of already normalised ``text``; each one is an exact substring."""
    start = 0
    for match in _END.finditer(text):
        end = match.end()
        word = text[start:match.start()].rsplit(" ", 1)[-1].lstrip("([\"'“")
        if match.group() == "." and (word.casefold() in _ABBREV or _INITIALS.match(word)):
            continue
        piece = re.sub(r"\.{2,}$", ".", text[start:end].strip())
        if piece:
            yield piece
        start = end
    tail = text[start:].strip()
    if tail:
        yield tail


def _continues(sentence: str) -> bool:
    """The next piece starts in lowercase: inline markup cut the sentence before it."""
    first = sentence.lstrip("\"'“(")[:1]
    return bool(first) and first.islower()


def whole_sentences(text: str) -> list:
    """``sentences`` without those the next piece continues (a link or bold word cut them)."""
    items = list(sentences(text))
    return [s for s, nxt in zip(items, items[1:] + [""]) if not _continues(nxt)]


# --------------------------------------------------------------------------- #
# Complete statements
# --------------------------------------------------------------------------- #
# A sentence ending on one of these words stops mid-clause: inline markup (a link or
# bold word) split it, or it introduces a list.
_DANGLING = frozenset((
    "a", "an", "the", "of", "to", "for", "and", "or", "but", "nor", "who", "whom", "which", "that",
    "are", "is", "be", "was", "were", "been", "in", "on", "at", "with", "by", "from", "as", "into",
    "including", "include", "includes", "such", "following", "following:", "than", "per", "via",
    "their", "your", "our", "its", "his", "her", "if", "while", "whose", "must", "should", "will",
    "can", "may", "have", "has", "not", "this", "these", "those", "all", "any", "each", "every",
    "recognized", "recognised", "accredited",
))
_BAD_END = re.compile(r"(?:[:;,\-–—/(]|\.\.\.|…)\s*[.!?]?$")


def is_fragment(quote: Optional[str]) -> bool:
    """A quote that is not one complete statement: empty, over ``MAX_QUOTE``, starting
    mid-sentence (lowercase), ending on a colon, comma or a dangling word (a list intro
    or a sentence cut by inline markup), a question, unbalanced brackets or quotes."""
    q = normalise(quote)
    if not q or len(q) > MAX_QUOTE:
        return True
    first = q.lstrip("\"'“(•·*-– ")[:1]
    if not first or not (first.isupper() or first.isdigit() or first in "$₹€£¥"):
        return True
    if q.rstrip(" .").endswith("?") or _BAD_END.search(q):
        return True
    words = q.rstrip(".!? ").split()
    if not words or words[-1].casefold().strip("\"'”)") in _DANGLING:
        return True
    if q.count("(") != q.count(")") or q.count("“") != q.count("”"):
        return True
    return False


def _statement(sentence: str) -> bool:
    words = len(sentence.split())
    return MIN_WORDS <= words <= MAX_WORDS and not is_fragment(sentence)


# First-person stories and pointers elsewhere are not statements of the rule ("I" is
# matched case-sensitively).
_FIRST_PERSON = re.compile(r"\bI\b|\b(?:my|me)\b")
_POINTER = re.compile(
    r"^(?:for (?:more|further)|please|questions?|learn|read|click|see|visit|contact|check|find out|"
    r"if you have|to learn|sign up|subscribe)\b|cookie|newsletter|privacy|\bFAQs?\b", re.I)


def _not_a_rule(sentence: str) -> bool:
    return bool(_FIRST_PERSON.search(sentence) or _POINTER.search(sentence))


# --------------------------------------------------------------------------- #
# Eligibility
# --------------------------------------------------------------------------- #
_PEOPLE = (r"(?:students?|undergrad(?:uate)?s?|graduates?|postgraduates?|scholars?|applicants?|candidates?|"
           r"researchers?|scientists?|engineers?|women|girls|men|individuals|persons?|people|citizens?|"
           r"nationals?|residents?|professionals?|faculty|postdocs?|post-docs?|fellows?|youth|"
           r"entrepreneurs?|founders?|startups?|teams?|organi[sz]ations?|non-?profits?|institutions?|"
           r"universit(?:y|ies)|colleges?|schools?|teachers?|educators?|majors?|learners?|"
           r"high[- ]school(?:ers)?|sophomores?|juniors?|seniors?|freshm[ae]n|doctoral|phd|ph\.d\.?)")
_ELIG_CUE = re.compile(
    r"\b(?:eligible to apply|are eligible|is eligible|be eligible|(?:not|only|also) eligible|"
    r"eligible (?:for|if)\b|eligibility(?: criteria| requirements?)?\s*(?::|is\b|are\b|includes?\b)|"
    r"who can apply|who may apply|"
    r"open (?:only )?to (?:(?:all|any|both|current|eligible|qualified|full-time|part-time|enrolled|outstanding|"
    r"exceptional|talented|early-career|international|domestic)\s+)*(?:[\w'.-]+[\s,]+){0,3}?" + _PEOPLE + r"|"
    r"(?:is|are) (?:only )?(?:available|limited|restricted) to\b|invites? applications from|"
    r"(?:applicants?|candidates?|nominees?|students?|you|participants?|scholars?|fellows?)\s+(?:must|should|need to|are required to|shall)\s+"
    r"(?:(?:also|currently|already)\s+)?(?:be|have|hold|possess|reside|belong|demonstrate an?|"
    r"not be|not have|not exceed|not hold|enrol|enroll|pursue|study)\b|"
    r"must be (?:a|an|currently|enrolled|pursuing|studying|registered|between|under|over|at least)\b|"
    r"(?:awarded|given|granted|provided) to (?:(?:\w[\w'-]*)\s+){0,4}?" + _PEOPLE +
    r"\s+(?:who|whose|with|from|belonging|having|pursuing|studying|enrolled|of)\b)",
    re.I)
# What an eligibility statement names about the applicant.
_WHO = re.compile(
    r"\b(?:undergrad\w*|graduate|postgraduate|post-graduate|ph\.?\s?d|doctoral|doctorate|postdoc\w*|post-doc\w*|"
    r"master'?s|bachelor'?s|degree|diploma|enrol(?:l)?(?:ed|ment)|full-time|part-time|"
    r"citizens?(?:hip)?|nationals?|nationality|permanent residents?|residents?|domicile|"
    r"aged?|years? old|age of|under \d\d|below \d\d|(?:high|middle)[- ]school(?:ers?)?|secondary school|class (?:x|xi|xii|\d+)|"
    r"(?:first|second|third|final)[- ]year|sophomores?|juniors?|seniors?|freshm[ae]n|"
    r"women|female|girls?|minorit\w+|disabilit\w+|SC|ST|OBC|EWS|"
    r"income|GPA|CGPA|percent(?:age)?|marks|%|"
    r"early[- ]career|faculty|researchers?|scientists?|professionals?|students?|"
    r"universit(?:y|ies)|colleges?|institut(?:e|es|ion|ions)|"
    r"organi[sz]ations?|non-?profits?|for-profit|startups?|companies|individuals|"
    r"majors?|disciplines?|STEM|engineering|science|sciences|mathematics|computer)\b",
    re.I)
# Rules for someone other than the applicant, or for things rather than people.
_ELIG_OTHER = re.compile(
    r"^(?:the )?(?:mentors?|reviewers?|supervisors?|hosts?|referees?|recommenders?|advisors?|judges?|"
    r"faculty mentors?|nominators?|employers?)\b|"
    r"\b(?:expenses?|costs?|articles?|papers?|publications?|equipment|travel|programs?|programmes?|courses?|activities|"
    r"proposals?|items?|funds?)\s+(?:are|is)\s+(?:not\s+)?eligible\b|"
    r"\b(?:salary|vacanc\w+|job opening|pay scale|post of)\b|"
    # Hedged ("may be eligible"), not about applying ("eligible to receive"), vacuous
    # ("must meet specific criteria") or addressed to someone already in the programme.
    r"\b(?:may|might|could) (?:also )?be eligible\b|"
    r"\beligible to (?!apply|participate|enter|join|compete|be considered|be nominated|submit|register|take part)\w+|"
    r"\bmeet (?:the |all |specific |certain |these |its |our )?(?:eligibility )?(?:criteria|requirements)\b(?! of\b| set\b)|"
    r"\bshould have (?:received|been)\b",
    re.I)


# A sentence that is no rule of who may apply: a donor's or family's story, the staff's process, a pointer,
# or a rule for keeping or collecting an award already won.
_NOT_ENTRY = re.compile(
    r"\bwho\s+died\b|\bis\s+a\s+believer\b|\bare\s+benefiting\b|^to\s+honou?r\b|"
    r"\bstarted\s+the\b[^.]*\bin\s+the\s+(?:19|20)\d0s\b|"
    r"\bstaff\s+(?:must|will)\s+review\b|^(?:none\s*:|eligibility\s+and\s+how\s+to\s+apply|below\s+are)|"
    r"\bcan\s+find\s+more\s+information\b|"
    r"\bremain\s+eligible\s+for\s+(?:this\s+scholarship|subsequent|renewal)\b|\bsubsequent\s+years\b|\bno\s+longer\s+eligible\b|\bupon\s+receiving\s+an\s+award\b|"
    r"^(?:initial\s+)?(?:eligible\s+colleges\b|courses\s+eligible\s+for\b|eligibility\b[^:.]{0,50}(?:information|procedure|how\s+to\s+apply))[^:]{0,40}$|"
    r"^on\s+this\s+page\b[^.]*\brequirement\s+information\b|^start\s+by\s+searching\b|\bby\s+reviewing\s+the\s+eligibility\b|\bconsidered\s+for\s+all\s+scholarships\b|"
    # An institution's non-discrimination notice, a wish about the cohort, a duty of those already in, and
    # the form of an application video: none says who may apply.
    r"\bequal[\s-]+(?:opportunity|access)\b[^.]{0,60}\b(?:institution|employer|educator|university)\b|"
    r"\b(?:is|are)\s+an?\s+(?:equal[\s-]+opportunity|affirmative[\s-]+action)\b|\bdoes\s+not\s+discriminate\b|"
    r"^we\s+(?:also\s+)?(?:prioriti[sz]e|value|seek|strive\s+for|encourage)\s+(?:a\s+)?diversity\b|"
    r"^(?!.*\b(?:must|only|eligible|open\s+to)\b).*?\b(?:underrepresented|under-represented|women|minorit\w+)\b[^.]{0,120}"
    r"\b(?:are|is)\s+(?:(?:strongly|especially|particularly|highly|also)\s+)?(?:encouraged|recommended|invited|welcomed?)\b|"
    r"\b(?:students|participants|interns|fellows)\s+(?:must|will|are\s+(?:expected|required)\s+to)\s+(?:also\s+)?"
    r"(?:attend|participate\s+in|present\s+at|give)\s+(?:[\w-]+\s+){0,3}?(?:meetings?|seminars?|symposi\w+|presentations?)\b|"
    r"\bvideo\b[^.]*\b(?:(?:minutes?|seconds?)\s+(?:or\s+(?:shorter|less)|long|in\s+length)|no\s+(?:longer|more)\s+than\s+\w+\s+(?:minutes?|seconds?))\b|"
    r"\brenewal\s+consideration\b|\brecipients\s+will\s+be\s+eligible\s+to\s+receive\b|\beligible\s+to\s+receive\s+(?:their|the)\s+scholarships?\s+(?:immediately\s+)?upon\b", re.I)


def not_an_entry_rule(sentence: Optional[str]) -> bool:
    return bool(_NOT_ENTRY.search(normalise(sentence)))


def eligibility_ok(sentence: Optional[str]) -> bool:
    """One complete sentence that states who can apply (see the module docstring)."""
    s = normalise(sentence)
    return (_statement(s) and not _not_a_rule(s) and not _ELIG_OTHER.search(s) and not _NOT_ENTRY.search(s)
            and bool(_ELIG_CUE.search(s)) and bool(_WHO.search(_ELIG_CUE.sub(" ", s))))


def _eligibility_score(sentence: str) -> Tuple[int, int]:
    lowered = sentence.casefold()
    who = len({m.group(0).casefold() for m in _WHO.finditer(sentence)})
    strong = sum(cue in lowered for cue in ("eligible", "who can apply", "open to", "must be", "applicants must"))
    return (min(who, 4) + strong, -len(sentence))


# An eligibility heading: the item right under it states a rule without a cue
# ("Eligibility:" then "Be enrolled full-time in an undergraduate degree.").
_ELIG_HEADING = re.compile(
    r"^(?:eligibility(?: criteria| requirements?)?|who (?:can|may|should) apply|who is eligible|"
    r"am i eligible|applicant requirements?)\s*[:?]?\s*\.?$", re.I)
# An event FAQ question (hackathons): "Who can attend HackBI?", "Who can participate?". Only the
# answer right under it counts (the next sentence; a later one is about something else).
_EVENT_HEADING = re.compile(
    r"^who (?:can|may|should) (?:attend|participate|join|compete|enter|register|take part)(?: in)?"
    r"(?: [\w' .-]{1,40})?\s*[:?]?\s*\.?$", re.I)
# A list intro after a complete rule: "Applicants must be U.S. citizens and meet one of
# the following criteria:" keeps "Applicants must be U.S. citizens".
_LIST_TAIL = re.compile(
    r",?\s+(?:and|or)\s+(?:must\s+|should\s+)?(?:also\s+)?(?:meet|satisfy|fulfil+|have|be|hold|match)\s+"
    r"(?:(?:one or more|all|any|each|at least (?:one|two))\s+of\s+)?the following\b[^.]*:\s*\.?$", re.I)


_ITEM_START = re.compile(r"^(?:be|must|have|hold|currently|enrolled|open|only|applicants?|candidates?|you)\b"
                         # "<Event> is open to ..." answering the heading
                         r"|^[\w'.-]+(?: [\w'.-]+){0,3} (?:is|are) open to\b", re.I)
_PEOPLE_WORD = re.compile(r"\b" + _PEOPLE + r"\b", re.I)


def _heading_item_ok(sentence: str) -> bool:
    """An item under an eligibility heading: names the applicant or starts as a rule."""
    return (_statement(sentence) and not _not_a_rule(sentence) and not _ELIG_OTHER.search(sentence)
            and bool(_WHO.search(sentence))
            and bool(_PEOPLE_WORD.search(" ".join(sentence.split()[:3])) or _ITEM_START.match(sentence)))


def _eligibility_candidates(text: str) -> Iterator[Tuple[str, int]]:
    """(quote, bonus): cue sentences, rules before a list tail, items under a heading."""
    items = whole_sentences(normalise(text))
    for index, sentence in enumerate(items):
        tail = _LIST_TAIL.search(sentence)
        if tail:
            sentence = sentence[:tail.start()]
        if eligibility_ok(sentence):
            yield sentence, 1
        elif _ELIG_HEADING.match(sentence) or _EVENT_HEADING.match(sentence):
            for item in items[index + 1:index + (2 if _EVENT_HEADING.match(sentence) else 3)]:
                if _heading_item_ok(item):
                    yield item, 0
                    break


def eligibility_quote(text: Optional[str]) -> Optional[str]:
    """The sentence of the page that best states who can apply, else None."""
    best, best_score = None, None
    for sentence, bonus in _eligibility_candidates(text or ""):
        who, length = _eligibility_score(sentence)
        score = (who + bonus, length)
        if best_score is None or score > best_score:
            best, best_score = sentence, score
    return best


# --------------------------------------------------------------------------- #
# Funding
# --------------------------------------------------------------------------- #
_CURRENCY = r"(?:[$₹€£¥]|(?:US|CA|C|A|AU|NZ|S|HK)\$|(?<![A-Za-z])Rs\.?|INR|USD|EUR|GBP|CAD|AUD|CHF|SGD|NZD|JPY|CNY|SEK|NOK|DKK|HKD|KRW|ZAR)"
_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_AMOUNT = re.compile(
    r"(?:" + _CURRENCY + r"\s?" + _NUMBER + r"(?:\s?(?:k|K|lakhs?|lacs?|thousand|million|M|crores?|billion|bn)\b)?"
    r"|" + _NUMBER + r"\s?(?:lakhs?|lacs?|thousand|million|crores?)?\s?(?:USD|EUR|GBP|INR|CAD|AUD|CHF|SGD|euros?|dollars|rupees|pounds|francs)\b"
    r"|\b(?:Rs|INR)\.?\s?" + _NUMBER + r")")
_COVERED = re.compile(
    r"\b(?:full(?:y)?[- ]?(?:tuition|funded|scholarship)|tuition (?:fees? )?(?:waiver|is covered|are covered|covered|remission)|"
    r"stipend of|monthly stipend|living (?:allowance|stipend)|receives? (?:a |an )?(?:[\w-]+ ){0,2}(?:stipend|allowance)|(?:covers?|covering|pays?|paid|reimburses?)\s+(?:the\s+)?(?:full\s+|all\s+)?"
    r"(?:tuition|fees|cost of|living|accommodation|housing|travel|airfare|room and board))\b",
    re.I)
# The award or the person it goes to: the amount is what one recipient gets.
_AWARD = re.compile(
    r"\b(?:scholarships?|fellowships?|stipends?|awards?|awardees?|grants?|grantees?|bursar(?:y|ies)|allowances?|"
    r"funding|funded|prizes?|honorari(?:um|a)|studentships?|tuition|recipients?|scholars?|fellows?|"
    r"participants?|interns?|students?|winners?|selected (?:candidates|students|applicants)|each|per\s+(?:student|"
    r"fellow|scholar|recipient|awardee|participant|person|team|project))\b(?!\s+(?:year|month|semester|term|cycle|round))",
    re.I)
_PER_RECIPIENT = re.compile(
    r"\b(?:each(?!\s+(?:year|month|semester|term|cycle|round|summer|fall|spring))|per\s+(?:student|fellow|scholar|recipient|awardee|participant|person|individual|head|team|"
    r"project|grantee|applicant|winner)|every (?:student|fellow|scholar|recipient|awardee|participant|winner))\b",
    re.I)
# An organisation's totals, history or budget rather than one recipient's award.
_TOTAL = re.compile(
    r"\b(?:in total|a total of|total(?:ling|ing)?\s+(?:of\s+)?(?:over|more than|nearly|about|around)?|overall|to date|so far|"
    r"since (?:its )?(?:inception|founding|\d{4})|cumulative(?:ly)?|altogether|in aggregate|annual budget|budget|endowment|"
    r"raised|goal of raising|invested|portfolio|disburs\w+|makes? (?:\w+ )?grants|has (?:awarded|given|granted|distributed|provided|funded)|"
    r"have (?:awarded|given|granted|distributed|provided|funded|been awarded)|were awarded|was awarded|"
    r"(?:we|it|the (?:foundation|trust|programme|program|organi[sz]ation)) (?:awards?|gives?|distributes?|provides?|invests?)"
    r" (?:over|more than|nearly|about|around|approximately|up to)?\s*(?:[$₹€£]|\d))\b"
    r"|\b(?:thousands|hundreds|millions) of\b"
    r"|\b(?:were|was|have been|has been) (?:supported|awarded|funded|given|selected|granted)\b|\breceived\b(?!\s+(?:awards?\s+)?(?:ranging\s+)?(?:from|between)\s+[$₹€£])"
    r"|\b(?:over|more than|nearly|about|around|approximately|some)\s+" + _NUMBER +
    r"\+?\s+(?:scholarships|fellowships|grants|awards|students|scholars|fellows|recipients|projects|young people)\b"
    r"|\b" + _NUMBER + r"\+?\s+(?:scholarships|fellowships|grants|awards|recipients|scholars|fellows)\s+"
    r"(?:have been|were|are|each year|every year|annually|a year|per year)\b",
    re.I)
# A sum spread over many awards: "USD 40K in scholarships and awards" each year, "scholarships worth more
# than $20,000 every year". Only with a word that it is a year's or a round's whole sum.
_PLURAL_SUPPORT = r"(?:scholarships|fellowships|grants|awards|bursaries|prizes|financial aid)"
_SPREAD = re.compile(
    r"\d[\d,.]*\s*(?:k|K|M|million|thousand|lakhs?|crores?)?\+?\s+(?:in|worth of)\s+(?:[\w-]+\s+){0,2}?" + _PLURAL_SUPPORT + r"\b"
    r"|\b" + _PLURAL_SUPPORT + r"(?:\s+and\s+\w+)?\s+(?:worth|valued at|totall?ing)\s+(?:more than|over|nearly)\s", re.I)
_A_ROUND = re.compile(
    r"\b(?:annually|each year|every year|(?:in|at)\s+(?:the\s+)?(?:19|20)\d{2}(?![-/–]\d)|through\s+\d+|"
    r"to\s+\d+\s+(?:students|scholars|fellows|recipients))\b", re.I)
# A sum shared by many, said so in its own words: "a pool of $15,000" (one district's to share), "over
# $30,000 in scholarships", "$266,625 awarded in scholarships".
_SHARED = re.compile(
    r"\ba pool of (?:up to )?[$₹€£]\s?\d"
    r"|" + _NUMBER + r"\b[^.;$₹€£]{0,60}?\b(?:divided|shared|split)\s+(?:equally\s+)?(?:amongst|among|between)\b"
    r"|\b(?:over|more than|nearly)\s+[$₹€£]\s?" + _NUMBER + r"(?:\s?(?:k|K|M|million|thousand))?\+?\s+in\s+"
    r"(?:[\w-]+\s+){0,2}?(?:scholarships|fellowships|grants|awards|bursaries)\b"
    r"|" + _NUMBER + r"\+?\s+(?:awarded|given(?: out)?)\s+in\s+(?:[\w-]+\s+)?(?:scholarships|fellowships|grants)\b", re.I)
# A programme's pool ("Amount awarded: $24,405,784", "a fund of $750,000"), unless the
# sentence says it is per recipient ("funds are available up to $5,000 per student").
_POOL = re.compile(
    r"\b(?:amount (?:awarded|disbursed|distributed)|"
    r"(?:a|the) fund of|funds? (?:is|are) available|available (?:funding|funds))\b", re.I)
_BIG = re.compile(r"(?:\d\s?(?:million|M|billion|bn|crores?|cr)\b|\d{3,}\s?lakhs?\b|\bmillions\b)", re.I)
_NOT_AWARD = re.compile(
    r"\b(?:application|registration|processing|exam(?:ination)?|admission|entrance|late|tuition) fees? (?:is|are|of)\b|"
    r"\bfee of\b|\bcost of attendance\b|\b(?:costs?|price) (?:is|are|about|approximately|around)\b|"
    r"\bloans?\b|\brepay\w*\b|\bdonat\w+|\bgifts?\b|\bcharged\b|\bpayable by\b|\bsalary\b|\bproposal\b",
    re.I)


def is_org_total(quote: Optional[str]) -> bool:
    """An organisation's total, count, history or budget ("$30M awarded each year",
    "over 10,000 scholarships", "in total"), or a sum in millions or a pool ("amount
    awarded", "a fund of") with no per-recipient unit: not what one
    recipient gets."""
    q = normalise(quote)
    if _TOTAL.search(q) or _SHARED.search(q) or (_SPREAD.search(q) and _A_ROUND.search(q) and not _PER_RECIPIENT.search(q)):
        return True
    return bool(_BIG.search(q) or _POOL.search(q)) and not _PER_RECIPIENT.search(q)


# An amount that is a condition or a limit on the applicant, not what the award pays.
_CONDITION = re.compile(
    r"\blifetime\s+(?:[\w-]+\s+){0,2}(?:limit|maximum|cap)\b|\bnet price\b|"
    r"\b(?:income|AGI|earnings)\b[^.;$₹€£]{0,40}?(?:between\s+)?[$₹€£]\s?\d|"
    r"\b(?:funding|aid|support|income|awards?|scholarships?)\s+(?:of\s+)?(?:greater|more|less)\s+than\s+[$₹€£]\s?\d", re.I)


def is_condition(quote: Optional[str]) -> bool:
    """The sentence's money is a rule about the applicant ("family income between ...", "students with
    funding greater than $1000", "the lifetime funding limit is ...", "a net price of $0")."""
    return bool(_CONDITION.search(normalise(quote)))


def shared_or_condition(quote: Optional[str]) -> bool:
    """The sentence itself says its sum is shared by many or is a rule about the applicant: never read as an
    amount. (``is_org_total`` also refuses on size alone, which the statement sentence is judged on later.)"""
    q = normalise(quote)
    return bool(_SHARED.search(q) or _PAID_OUT.search(q)) or is_condition(quote) or is_open_ended(quote)


# One application, matched against every scholarship: the page speaks for many awards, none of them alone.
_MANY_AWARDS = re.compile(r"\b(?:considered\s+for|matched\b[^.]{0,40}?\bwith)\s+all\s+(?:the\s+|of\s+the\s+)?scholarships?\b", re.I)


def one_application_for_many(text: Optional[str]) -> bool:
    return bool(_MANY_AWARDS.search(normalise(text)))


# Money already paid out ("awarded $148,000 in scholarships", "students have received from $1,000"): history.
_PAID_OUT = re.compile(r"\bawarded\s+[$₹€£]\s?[\d,.]+(?:\s+million)?\s+in\s+scholarships\b|"
                       r"\bstudents\s+have\s+received\s+from\b|\b(?:award|amount)\s+sanctioned\s+was\b", re.I)


# "from $1,000 or less to several thousand dollars", "the average award was $7,230": no amount of the award.
_OPEN_ENDED = re.compile(r"[$₹€£]\s?[\d,]+\s+or\s+less\s+to\b|\bto\s+several\s+(?:hundred|thousand)\b|"
                         r"^[^$₹€£]*?\baverage\s+(?:\w+\s+){0,2}?(?:award|scholarship|grant)\b[^.;$₹€£]{0,40}?\bwas\s+[$₹€£]", re.I)
# What stands right before an amount that is only the least an award can be.
MINIMUM_BEFORE = re.compile(
    r"(?:\bminimum\s+(?:(?:[\w-]+\s+)?(?:award|amount|scholarship|grant|stipend)\b[^$₹€£.;]{0,30}?\b(?:is|of)|of)|"
    r"\bat\s+least)\s*$", re.I)


def is_open_ended(quote: Optional[str]) -> bool:
    return bool(_OPEN_ENDED.search(normalise(quote)))


def states_minimum(quote: Optional[str]) -> bool:
    """The sentence's first amount is a minimum, not what the award is."""
    q = normalise(quote)
    amount = _AMOUNT.search(q)
    return bool(amount and MINIMUM_BEFORE.search(q[:amount.start()]))


def not_an_award(quote: Optional[str]) -> bool:
    """The amount in this sentence is not what one recipient gets."""
    return is_org_total(quote) or is_condition(quote) or is_open_ended(quote) or bool(_PAID_OUT.search(normalise(quote)))


# One recipient's award above this (USD-equivalent) is a programme's budget or total, never a
# scholarship, fellowship, student research place or internship. Rates are coarse on purpose:
# the cap only has to tell a person's award from a budget, which differ by orders of magnitude.
PER_PERSON_CAP_USD = 1_000_000
PER_PERSON_CAPPED_TYPES = frozenset({"scholarship", "fellowship", "research", "internship"})
_USD_PER_UNIT = {
    "USD": 1.0, "EUR": 1.2, "GBP": 1.4, "CHF": 1.3, "CAD": 0.8, "AUD": 0.7, "NZD": 0.65, "SGD": 0.8,
    "HKD": 0.13, "INR": 0.013, "JPY": 0.007, "CNY": 0.14, "KRW": 0.0008, "SEK": 0.1, "NOK": 0.1,
    "DKK": 0.16, "ZAR": 0.06,
}


def implausible_award(amount: object, currency: Optional[str], opportunity_type: Optional[str]) -> bool:
    """True when ``amount`` cannot be what one person gets from a programme of this type:
    above ``PER_PERSON_CAP_USD`` (USD-equivalent) for the capped types. An unknown currency
    or an uncapped type (grants and startup funding can be millions per team) is never refused."""
    if opportunity_type not in PER_PERSON_CAPPED_TYPES or isinstance(amount, bool):
        return False
    if not isinstance(amount, (int, float)):
        return False
    rate = _USD_PER_UNIT.get(str(currency or "").upper())
    return rate is not None and amount * rate > PER_PERSON_CAP_USD


def funding_ok(sentence: Optional[str]) -> bool:
    """One complete sentence that states what one recipient gets (module docstring)."""
    s = normalise(sentence)
    if not _statement(s) or _not_a_rule(s) or _NOT_AWARD.search(s) or not_an_award(s):
        return False
    return bool(_AWARD.search(s)) and bool(_AMOUNT.search(s) or _COVERED.search(s))


def _funding_score(sentence: str) -> Tuple[int, int]:
    points = 2 * bool(_AMOUNT.search(sentence)) + bool(_COVERED.search(sentence)) + bool(_PER_RECIPIENT.search(sentence))
    return (points, -len(sentence))


# A fact box: a label cell naming what the award is worth, then the amount ("Award value. $30,400 (Renewable).",
# "Value: $10,000 per year for duration of degree."). Only the label's own cell, only an amount first.
_AWARD_LABEL = re.compile(
    r"(?:^|[.\n:]\s*)(?P<label>(?:(?:total|annual|award|scholarship|fellowship|bursary|grant|stipend|prize|funding)\s+)?(?:value|amount)"
    r"(?:\s+of\s+(?:the\s+)?(?:award|scholarship|fellowship|bursary|grant|prize))?|worth|annual\s+stipend|stipend)\s*[.:]+\s*"
    r"(?P<value>(?:up\s+to\s+)?(?:" + _AMOUNT.pattern + r")[^\n]*?)(?=\.\s|\.?$|\n)", re.I | re.M)


def labelled_award(text: Optional[str]) -> Optional[str]:
    """"Label: amount" of the page's own award-value box, else None. Boxes that disagree (a list of awards,
    each with its own) state no value of this programme."""
    found = {}
    for box in _AWARD_LABEL.finditer(normalise(text)):
        value = box.group("value").strip()
        if len(value) <= 160 and not _NOT_AWARD.search(value):
            found.setdefault(re.sub(r"\D", "", _AMOUNT.search(value).group(0)), "{}: {}".format(box.group("label"), value))
    return next(iter(found.values())) if len(found) == 1 else None


def funding_quote(text: Optional[str]) -> Optional[str]:
    """The sentence of the page that best states one recipient's award, else None."""
    best, best_score = None, None
    for sentence in whole_sentences(normalise(text)):
        if not funding_ok(sentence):
            continue
        score = _funding_score(sentence)
        if best_score is None or score > best_score:
            best, best_score = sentence, score
    return best
