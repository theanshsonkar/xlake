"""Stored programme facts re-judged with the current rules, without a page read.

A rule fix changes what new reads store; rows not due for a read would keep the old claim for
weeks. Runs at finalize on every programme row:

* a row whose only level is "undergraduate" while its eligibility sentence asks for a bachelor's
  degree already held loses that level (its name naming undergraduates keeps it);
* a summary that says who may apply, against what the official sentences state
  (``programme_enrich.stated_access``), is composed again from the row's own facts.
"""
from __future__ import annotations

import re
from typing import Dict, Iterable

from categories import programme_enrich as enrich
from core import levels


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


def _summary_access(summary: str):
    return next((claim for claim in (enrich.CITIZENS_ONLY, enrich.INTERNATIONAL) if claim in summary.lower()), None)


def rejudge(rows: Iterable[Dict]) -> Dict[str, int]:
    counts = {"levels_dropped": 0, "summaries": 0}
    for row in rows:
        if not row.get("programme_id"):
            continue
        dropped = _drop_level(row)
        counts["levels_dropped"] += dropped
        summary = row.get("summary")
        claimed = _summary_access(summary) if isinstance(summary, str) else None
        if summary and (dropped or claimed and claimed != enrich.stated_access(row)):
            fresh = enrich.build_summary(row)
            if fresh and fresh != summary:
                row["summary"] = fresh
                counts["summaries"] += 1
    return counts


def summary_line(category: str, counts: Dict[str, int]) -> str:
    return "stored_facts category={} levels_dropped={levels_dropped} summaries={summaries}".format(category, **counts)
