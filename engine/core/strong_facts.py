"""Which facts of a record may be shown, by the source's ``fact_policy`` (pure: record in, record out).

``full`` (the default) keeps every fact read. ``strong`` is for single pages of unknown layout: a loose sentence
states nothing there, so only strongly stated facts are kept. Name, organiser, link, dates and status stay.

* level: the programme's own title names it, or a labelled field or the page's own list of conditions does;
* amount: a labelled box, or the only money amount the page's award sentences state;
* eligibility: the page's own list of conditions or a labelled field;
* other facts about who may apply are read from loose sentences, so none is kept.

Each kept fact says where it came from in its evidence, ``official_evidence[fact]["basis"]``: ``title``, ``field``
or ``list`` (level), ``box`` or ``only`` (funding), ``list`` or ``field`` (eligibility, set by its reader). A fact
without one of these is dropped, so the rule holds wherever a stored row is read again.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from core import fact_quotes, level_proof

FULL, STRONG = "full", "strong"
LIST = "list"  # the page's own list of entry conditions (core.eligibility_list)
POLICIES = (FULL, STRONG)
FIELD = "fact_policy"

BASES = {"level": ("title", "field", LIST), "funding": ("box", "only"), "eligibility": (LIST, "field")}
_LOOSE_EVIDENCE = ("applicants", "gender", "international_eligibility")
_LOOSE_FIELDS = ("gender", "age_limit", "underrepresented", "intl_eligible", "covers", "requirements")
_FUNDING_FIELDS = ("funding_amount", "funding_amount_usd", "funding_amount_max", "funding_currency", "funding_period")
_AWARD_WORD = re.compile(r"\b(?:awards?|scholarships?|fellowships?|stipends?|grants?|prizes?|bursar(?:y|ies))\b", re.I)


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
    if len(stated) != 1 or shown != stated or fact_quotes.not_an_award(sentences[0]):
        return None
    return sentences[0]


def _tag(record: Dict, evidence: Dict, page: str) -> None:
    """Say which level and amount the page states strongly, from the page's own text."""
    name, url = record.get("programme_name"), record.get("official_url")
    proven, quote, basis = level_proof.title_levels(name), name, "title"
    if not proven:
        (proven, quote), basis = level_proof.field_levels(page), "field"
    if proven:
        record["levels"] = proven
        evidence["level"] = {"quote": quote, "url": url, "basis": basis}
    funding = str(record.get("funding") or "")
    box = fact_quotes.labelled_award(page)
    quoted = str((evidence.get("funding") or {}).get("quote") or "")
    if box and fact_quotes.normalise(box) == fact_quotes.normalise(quoted):
        evidence["funding"] = dict(evidence["funding"], basis="box")
    else:
        sentence = _only_amount(page, funding)
        if sentence:
            evidence["funding"] = {"quote": sentence, "url": url, "basis": "only"}


def apply(record: Dict[str, Any], page: Optional[str] = None, policy: Optional[str] = None) -> Dict[str, Any]:
    """The record as its ``fact_policy`` shows it (``policy``: the seed's, where the record is first built, with
    the text of the ``page`` it was read from). A ``full`` record is returned as it is."""
    if policy_of({FIELD: policy} if policy else record) == FULL:
        return record
    out = dict(record, **{FIELD: STRONG})
    evidence = dict(out.get("official_evidence") or {})
    if page is not None:
        _tag(out, evidence, page)
    kept = {fact: (evidence.get(fact) or {}).get("basis") in bases for fact, bases in BASES.items()}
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
