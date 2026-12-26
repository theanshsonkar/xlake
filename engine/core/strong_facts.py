"""Which facts of a record may be shown, by the source's ``fact_policy`` (pure: record in, record out).

``full`` (the default) keeps every fact read. ``strong`` is for single pages of unknown layout: a loose sentence
states nothing there, so only strongly stated facts are kept. Name, organiser, link, dates and status stay.

* level: only the one the funder's programme is defined for (``PROGRAMME_LEVELS``), where the page names that
  programme. Otherwise never. A title ("Graduate Student Scholarship" that also takes seniors) or one line of a list names one
  group of several too often; the conditions kept under eligibility say it in the page's own words;
* amount: a labelled box, or the only money amount the page's award sentences state;
* eligibility: the page's own list of conditions or a labelled field;
* amount and eligibility come from the programme's own page, not from a page it links to, except in a checked
  record, which quotes the sentence and names the official page it stands on;
* other facts about who may apply are read from loose sentences, so none is kept.

Each kept fact says where it came from in its evidence, ``official_evidence[fact]["basis"]``: ``box`` or ``only``
(funding), ``list`` or ``field`` (eligibility, set by its reader), ``programme`` (level), ``record`` (a checked verification record). A fact without one of these is dropped, so the
rule holds wherever a stored row is read again.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from core import fact_quotes

FULL, STRONG = "full", "strong"
LIST = "list"  # the page's own list of entry conditions (core.eligibility_list)
POLICIES = (FULL, STRONG)
FIELD = "fact_policy"

PROGRAMME = "programme"
RECORD = "record"  # a verification record's quoted fact, checked against its official page

BASES = {"level": (PROGRAMME,), "funding": ("box", "only", RECORD), "eligibility": (LIST, "field", RECORD)}
_LOOSE_EVIDENCE = ("applicants", "gender", "international_eligibility")
_LOOSE_FIELDS = ("gender", "age_limit", "underrepresented", "intl_eligible", "covers", "requirements")
_FUNDING_FIELDS = ("funding_amount", "funding_amount_usd", "funding_amount_max", "funding_currency", "funding_period")
_AWARD_WORD = re.compile(r"\b(?:awards?|scholarships?|fellowships?|stipends?|grants?|prizes?|bursar(?:y|ies)|"
                         r"(?:first|second|third|1st|2nd|3rd)[\s-]+place|winners?|recipients?|finalists?)\b", re.I)
# "€190,- per week": an amount shown without its period says too little.
_PER_PERIOD = re.compile(r"\b(?:per|a|each)\s+(?:day|week|month)\b|\b(?:daily|weekly|monthly)\b|/\s?(?:day|week|wk|month|mo)\b", re.I)


# seed_origin -> (the funder's programme as its sites write it, the level it is defined for). An NSF REU Site is by
# definition a "Research Experiences for Undergraduates" site.
PROGRAMME_LEVELS = {
    "nsf_reu_lead": ((re.compile(r"\bresearch\s+experiences?\s+(?:for|in)\s+undergraduates?\b", re.I),
                      re.compile(r"\bREU\b")), "undergraduate"),
}


def policy_of(source: Dict[str, Any]) -> str:
    """The ``fact_policy`` of a seed or row; an unknown value is an error, never silently ``full``."""
    value = source.get(FIELD) or FULL
    if value not in POLICIES:
        raise ValueError("unknown fact_policy: {!r}".format(value))
    return value


def is_strong(source: Dict[str, Any]) -> bool:
    return policy_of(source) == STRONG


def _only_amount(page: str, funding: str) -> Optional[str]:
    """The page's first award sentence with money, when its award sentences state one amount only and that is
    ``funding``'s."""
    stated, sentences = set(), []
    for sentence in re.split(r"(?<=[.!?])\s+|\n", page):
        found = [re.sub(r"\D", "", m.group(0)) for m in fact_quotes._AMOUNT.finditer(sentence)]
        if found and _AWARD_WORD.search(sentence):
            stated.update(found)
            sentences.append(sentence.strip())
    shown = {re.sub(r"\D", "", m.group(0)) for m in fact_quotes._AMOUNT.finditer(funding)}
    if len(stated) != 1 or shown != stated or any(fact_quotes.not_an_award(s) for s in sentences):
        return None
    if any(_PER_PERIOD.search(s) for s in sentences) and not _PER_PERIOD.search(funding):
        return None
    return sentences[0]


def _tag(record: Dict, evidence: Dict, page: str, origin: Optional[str]) -> None:
    """Say which amount and level the page states strongly, from the page's own text."""
    url = record.get("official_url")
    names, level = PROGRAMME_LEVELS.get(origin, ((), None))
    named = next((m for m in (name.search(page) for name in names) if m), None)
    if named:
        record["levels"] = [level]
        evidence["level"] = {"quote": named.group(0), "url": url, "basis": PROGRAMME}
    funding = str(record.get("funding") or "")
    box = fact_quotes.labelled_award(page)
    quoted = str((evidence.get("funding") or {}).get("quote") or "")
    if box and fact_quotes.normalise(box) == fact_quotes.normalise(quoted):
        evidence["funding"] = dict(evidence["funding"], basis="box")
    else:
        sentence = _only_amount(page, funding)
        if sentence:
            evidence["funding"] = {"quote": sentence, "url": url, "basis": "only"}


def _strongly_stated(item: Dict[str, Any], bases: tuple, page_url: Optional[str]) -> bool:
    if item.get("basis") == RECORD:
        return RECORD in bases and bool(item.get("quote") and item.get("url"))
    own_page = not item.get("url") or not page_url or str(item["url"]).rstrip("/") == str(page_url).rstrip("/")
    return item.get("basis") in bases and own_page


def of_record(evidence: Dict[str, Any]) -> Dict[str, Any]:
    """A verification record's evidence, its quoted facts marked as such."""
    return {fact: dict(item, basis=RECORD) if RECORD in BASES.get(fact, ()) and isinstance(item, dict) else item
            for fact, item in evidence.items()}


def apply(record: Dict[str, Any], page: Optional[str] = None, policy: Optional[str] = None,
          origin: Optional[str] = None) -> Dict[str, Any]:
    """The record as its ``fact_policy`` shows it (``policy``: the seed's, where the record is first built, with
    the text of the ``page`` it was read from and the seed's ``origin``). A ``full`` record is returned as it is."""
    if policy_of({FIELD: policy} if policy else record) == FULL:
        return record
    out = dict(record, **{FIELD: STRONG})
    evidence = dict(out.get("official_evidence") or {})
    if page is not None:
        _tag(out, evidence, page, origin)
    kept = {fact: _strongly_stated(evidence.get(fact) or {}, bases, out.get("official_url"))
            for fact, bases in BASES.items()}
    if not kept["level"]:
        out.pop("levels", None)
    if not kept["funding"]:
        out["funding"] = "not_stated"
        for key in _FUNDING_FIELDS:
            out.pop(key, None)
    if not kept["eligibility"]:
        out["eligibility"] = "needs_confirmation"
    for fact, ok in kept.items():
        if not ok:
            evidence.pop(fact, None)
    for key in _LOOSE_EVIDENCE:
        evidence.pop(key, None)
    for key in _LOOSE_FIELDS:
        out.pop(key, None)
    if "international_eligibility" in out:
        out["international_eligibility"] = "needs_confirmation"
    out["official_evidence"] = evidence
    return out
