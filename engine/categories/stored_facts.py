"""Stored programme facts re-judged with the current rules, without a page read.

A rule fix changes what new reads store; rows not due for a read would keep the old claim for
weeks. Runs at finalize on every programme row:

* a row whose only level is "undergraduate" while its eligibility sentence asks for a bachelor's
  degree already held loses that level (its name naming undergraduates keeps it);
* a summary that says who may apply, against what the official sentences state
  (``programme_enrich.stated_access``), is composed again from the row's own facts;
* a level, eligibility or funding read from a page about another programme (``core.evidence_page``)
  is dropped: the row says "not stated" instead;
* "women only" stands only on the programme's name or a stored official sentence that says so;
* a bare "$" read on a national domain is that country's dollar, not the US one.
"""
from __future__ import annotations

import re
from typing import Dict, Iterable

from categories import programme_enrich as enrich
from core import evidence_page, levels


# The page also speaks to people starting or in a first degree: the degree sentence is one part's rule.
_FOR_UNDERGRADUATES = re.compile(r"\b(?:commenc\w+|enrolled|enter\w+|first[- ]year)\b[^.;]{0,40}\bundergraduate|"
                                 r"\bundergraduate\s+(?:applicants?|students?)\b", re.I)


def _level_quote(row: Dict) -> str:
    evidence = row.get("official_evidence")
    item = evidence.get("level") if isinstance(evidence, dict) else None
    return str(item.get("quote") or "") if isinstance(item, dict) else ""


def _drop_level(row: Dict) -> bool:
    if row.get("levels") != [levels.UNDERGRAD] or levels.UNDERGRAD in levels.of_name(row.get("programme_name")):
        return False
    quote = _level_quote(row)
    if levels.named(quote) or _FOR_UNDERGRADUATES.search(quote) or not levels.needs_first_degree(row.get("eligibility")):
        return False
    row.pop("levels")
    if isinstance(row.get("official_evidence"), dict):
        row["official_evidence"].pop("level", None)
    return True


# Fields a fact is stored in, by its evidence key, and the value that says "not stated".
_FACT_FIELDS = {
    "level": {"levels": None},
    "eligibility": {"eligibility": "needs_confirmation", "intl_eligible": None},
    "funding": {"funding": "not_stated", "funding_amount": None, "funding_amount_max": None,
                "funding_amount_usd": None, "funding_currency": None, "funding_period": None},
}


def _drop_foreign(row: Dict) -> int:
    """Facts whose evidence page is about another programme are no longer stated."""
    dropped = 0
    for field, blank in _FACT_FIELDS.items():
        if not evidence_page.foreign(row, field):
            continue
        for key, value in blank.items():
            if value is None:
                row.pop(key, None)
            elif key in row:
                row[key] = value
        row["official_evidence"].pop(field)
        dropped += 1
    return dropped


def _quotes(row: Dict):
    evidence = row.get("official_evidence")
    items = evidence.values() if isinstance(evidence, dict) else ()
    return [str(i["quote"]) for i in items if isinstance(i, dict) and i.get("quote")]


def _drop_gender(row: Dict) -> bool:
    """"women" with neither the name nor a stored official sentence behind it."""
    if row.get("gender") != "women" or row.get("verification_basis") or enrich.names_women(row.get("programme_name")):
        return False
    texts = _quotes(row) + [str(row.get(k) or "") for k in ("eligibility", "description")]
    if any(enrich.gender_quote(text) for text in texts):
        return False
    row.pop("gender")
    return True


def _own_dollar(row: Dict) -> bool:
    evidence = (row.get("official_evidence") or {}).get("funding")
    quote = evidence.get("quote") if isinstance(evidence, dict) else ""
    code = row.get("funding_currency")
    own = enrich.page_currency(code, row.get("official_url"), "{} {}".format(row.get("funding"), quote))
    if own == code:
        return False
    row["funding_currency"] = own
    row.pop("funding_amount_usd", None)
    return True


def _summary_access(summary: str):
    return next((claim for claim in (enrich.CITIZENS_ONLY, enrich.INTERNATIONAL) if claim in summary.lower()), None)


def _name_level(row: Dict) -> bool:
    """A row with no stated level takes the one its own name states ("REU Physics", "PhD Scholarships")."""
    if row.get("levels"):
        return False
    stated = levels.of_name(row.get("programme_name"))
    url = row.get("official_url")
    if not stated or not url:
        return False
    row["levels"] = stated
    evidence = row.get("official_evidence")
    if not isinstance(evidence, dict):
        evidence = row["official_evidence"] = {}
    evidence["level"] = {"quote": row["programme_name"], "url": url}
    return True


def rejudge(rows: Iterable[Dict]) -> Dict[str, int]:
    counts = {"levels_dropped": 0, "summaries": 0, "other_programme": 0, "gender_dropped": 0, "own_dollar": 0, "levels_named": 0}
    for row in rows:
        if not row.get("programme_id"):
            continue
        foreign, gender, dollar = _drop_foreign(row), _drop_gender(row), _own_dollar(row)
        level = _drop_level(row)
        counts["other_programme"] += foreign
        counts["gender_dropped"] += gender
        counts["own_dollar"] += dollar
        counts["levels_dropped"] += level
        dropped = foreign or gender or dollar or level
        named = _name_level(row)  # after the drops: a level taken away is not put back by guesswork
        counts["levels_named"] += named
        summary = row.get("summary")
        claimed = _summary_access(summary) if isinstance(summary, str) else None
        if summary and (dropped or named or claimed and claimed != enrich.stated_access(row)):
            fresh = enrich.build_summary(row)
            if fresh and fresh != summary:
                row["summary"] = fresh
                counts["summaries"] += 1
    return counts


def summary_line(category: str, counts: Dict[str, int]) -> str:
    return ("stored_facts category={} levels_dropped={levels_dropped} summaries={summaries} other_programme={other_programme} "
            "gender_dropped={gender_dropped} own_dollar={own_dollar} levels_named={levels_named}").format(category, **counts)
