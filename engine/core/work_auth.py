"""What a job posting states about the right to work (pure, no I/O).

A posting's text is read for three plain statements; only the state is kept, never the text:

* ``us_persons``     the applicant must be a U.S. citizen or U.S. person (citizenship, permanent
                     residence, ITAR / export-control status, or an existing security clearance)
* ``no_sponsorship`` the employer does not sponsor a work visa for the job
* ``sponsorship``    the employer does

A sentence that only asks about status, that refuses to discriminate by citizenship, or that names
citizenship as one option among others states nothing. Two statements that disagree (sponsorship offered
and refused) give no answer. ``us_persons`` wins over the others: it shuts a visa holder out either way.
"""
from __future__ import annotations

import re
from typing import Optional

US_PERSONS = "us_persons"
NO_SPONSORSHIP = "no_sponsorship"
SPONSORSHIP = "sponsorship"
# The sentence served for each state: our words, not the posting's.
STATEMENT = {
    US_PERSONS: "The posting asks for U.S. citizenship or U.S. person status.",
    NO_SPONSORSHIP: "The posting says no visa sponsorship.",
    SPONSORSHIP: "The posting says visa sponsorship is offered.",
}
# The bare fact kept instead of a job text that is not stored (``filters.experience_facts``); ``stated`` reads it back.
FACT = {
    US_PERSONS: "U.S. citizenship is required.",
    NO_SPONSORSHIP: "No visa sponsorship.",
    SPONSORSHIP: "Visa sponsorship is available.",
}

_I = re.I
_US = r"(?:u\.?\s?s\.?a?\.?|united\s+states|american)"
_SENTENCE = re.compile(r"(?<=[.!?;])\s+(?=[A-Z(\"'*\-\u2022])|[\n\r\u2022]+")
# Equal-opportunity and status-question sentences name citizenship without asking for it.
_NOT_A_RULE = re.compile(
    r"\bregardless\b|\bwithout\s+regard\b|\bdiscriminat\w*|\bequal\s+(?:employment\s+)?opportunity\b|\bprotected\s+(?:class|veteran|status)|"
    r"\bpreferred\b|\bpreference\b|\ba\s+plus\b|\bnice\s+to\s+have\b|\bdesired\b|\bdesirable\b|\bnot\s+(?:required|necessary|a\s+requirement)\b|"
    r"\bmay\s+(?:be\s+)?requir\w*|\bif\s+(?:applicable|required|needed)\b|\?\s*$", _I)
_US_PERSONS = re.compile(
    r"\b(?:must|need(?:s)?\s+to|required\s+to|have\s+to)\s+(?:be|hold|have|possess|provide\s+proof\s+of)\s+(?:an?\s+)?(?:\w+\s+){0,3}?"
    + _US + r"[\s-]*(?:citizens?|citizenship|persons?|nationals?)\b|"
    r"\b" + _US + r"\s*citizenship\s+(?:is\s+)?(?:required|mandatory|a\s+must)|"
    r"\brequires?\s+(?:\w+\s+){0,2}" + _US + r"\s*(?:citizenship|persons?\s+status)|"
    r"\b" + _US + r"\s*citizens?(?:hip)?\s+only\b|\bonly\s+(?:\w+\s+){0,2}" + _US + r"\s*(?:citizens?|persons?)\b|"
    r"\b(?:limited|restricted)\s+to\s+" + _US + r"\s*(?:citizens?|persons?)\b|"
    r"\bmust\s+be\s+(?:an?\s+)?(?:citizens?|nationals?)\s+of\s+the\s+united\s+states\b|"
    r"\bmust\s+(?:currently\s+)?(?:have|hold|possess)\s+(?:an?\s+)?(?:active|current)\s+(?:[\w/.-]+\s+){0,4}(?:security\s+)?clearance\b", _I)
# "must be a U.S. citizen, permanent resident, or otherwise authorized to work": status is one option.
_OR_AUTHORISED = re.compile(r"\b(?:or|and/or)\b[^.;]{0,80}\b(?:authori[sz]ed\s+to\s+work|work\s+authori[sz]ation|valid\s+(?:work\s+)?visa|"
                            r"visa\s+holders?|eligible\s+to\s+(?:obtain|work)|able\s+to\s+obtain|licen[cs]e)\b", _I)
_VISA = r"(?:visas?|h-?1-?b|immigration|employment|work(?:\s+(?:visa|permit|authori[sz]ation))?)"
_SPONSOR_TOPIC = re.compile(r"\bsponsor\w*[^.;]{0,60}\b" + _VISA + r"\b|\b" + _VISA + r"\b[^.;]{0,40}\bsponsor\w*|"
                            r"\bsponsorship\b[^.;]{0,40}\b(?:for\s+this\s+(?:role|position|job)|available|provided|offered)\b", _I)
_REFUSES = re.compile(
    r"\b(?:not|unable|cannot|can['\u2019]?t|won['\u2019]?t|don['\u2019]?t|doesn['\u2019]?t|isn['\u2019]?t|aren['\u2019]?t|no|never|ineligible)\b[^.;]{0,70}\bsponsor|"
    r"\bsponsor\w*[^.;]{0,60}\b(?:not|unavailable|cannot)\b|\bwithout\b[^.;]{0,60}\bsponsor|"
    r"\bno\s+(?:visa|sponsor)\w*", _I)
_OFFERS = re.compile(
    r"\bwe\s+(?:do\s+|can\s+|will\s+|are\s+able\s+to\s+|also\s+|happily\s+)*(?:offer|provide|sponsor|support)\w*\b[^.;]{0,50}(?:visa|sponsor|h-?1-?b)|"
    r"\b(?:visa|h-?1-?b|immigration)\s+(?:sponsorship|support)\s+(?:is\s+|are\s+)?(?:available|provided|offered|possible)|"
    r"\bsponsorship\s+(?:is\s+)?(?:available|provided|offered)\b|\b(?:offers?|provides?)\s+(?:\w+\s+){0,2}(?:visa|h-?1-?b)\s+sponsorship", _I)
_HEDGED = re.compile(r"\b(?:may|might|case[- ]by[- ]case|certain\s+roles|some\s+roles|not\s+(?:able|every|all)|however|but)\b", _I)

# Every pattern above needs one of these words; most sentences hold none.
_WORDS = ("sponsor", "citizen", "clearance", "person", "national", "h1b", "h-1b", "immigration")


def stated(text: Optional[str]) -> Optional[str]:
    """The state one posting text gives, else None."""
    found = set()
    for sentence in _SENTENCE.split(str(text or "").replace("\xa0", " ")):
        lowered = sentence.lower()
        if not any(word in lowered for word in _WORDS):
            continue
        if len(sentence) > 1200 or _NOT_A_RULE.search(sentence):
            continue
        if _US_PERSONS.search(sentence) and not _OR_AUTHORISED.search(sentence):
            found.add(US_PERSONS)
        if _SPONSOR_TOPIC.search(sentence):
            if _REFUSES.search(sentence):
                found.add(NO_SPONSORSHIP)
            elif _OFFERS.search(sentence) and not _HEDGED.search(sentence):
                found.add(SPONSORSHIP)
    if US_PERSONS in found:
        return US_PERSONS
    return next(iter(found)) if len(found) == 1 else None
