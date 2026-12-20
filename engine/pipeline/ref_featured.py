"""A category's featured list: the ``ref_index`` row(s) of its showcase (pure, no I/O).

``core.featured`` holds the rule (who is a candidate, the score order, the variety caps). This module builds its
candidates from a category's reference-index entries (``reference_doc.index_entry``, as the index after this
run holds them) and lake rows, and shapes the stored row:

- ``<cat>/featured``: ``{"generated_at", "count", "entries"}``, each entry exactly the index entry plus
  ``featured_rank`` (1-based) and ``famous`` (it matched a benchmark must-have programme).
- When that JSON is over ``MAX_BYTES`` (``ref_index.MAX_PART_BYTES``), it is split: ``<cat>/featured`` holds
  ``{"generated_at", "count", "parts": N}`` and ``<cat>/featured/part/<n>`` (n from 1) ``{"part": n, "entries"}``
  in rank order. Stored parts past N are deleted.

Each row's hash leaves ``generated_at`` out (``ref_index.Derived``), so an unchanged list is never rewritten.

Inputs per candidate: the entry (linkable, not withheld, served status from ``ref_summary.served_status``), the
row's served record id (only programmes the API serves), its scope (``core.audience``), its standard row
(``rowshape.to_standard``: country, served funding amount and currency, official link host, and the served
``audience`` / ``experience_required`` that make it experienced-only, ``core.audience.ranked_last``) and whether it
matches a benchmark item of the category (``famous_ids``: ``pipeline.coverage.best_match``, the coverage
check's own matcher).
"""
from __future__ import annotations

import functools
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from core import audience, featured, org_logo
from pipeline import coverage
from pipeline import publish_supabase as ps
from pipeline import ref_index as ri
from pipeline import ref_summary
from pipeline import rowshape

MAX_BYTES = ri.MAX_PART_BYTES
# Reference shard -> its benchmark category (data/benchmarks items' ``category``).
BENCH_CATEGORY = {"internship_programmes": "internships"}
_PART_KEY = re.compile(r"/featured/part/([0-9]+)$")


def key(cat: str) -> str:
    return cat + "/featured"


def part_key(cat: str, n: int) -> str:
    return "%s/featured/part/%d" % (cat, n)


@functools.lru_cache(maxsize=None)
def _bench(cat: str) -> tuple:
    return tuple(coverage.load_benchmark(BENCH_CATEGORY.get(cat, cat)))


def famous_ids(cat: str, rows: Iterable[dict], items: Optional[Sequence[dict]] = None) -> Set[str]:
    """Ids of ``rows`` that a benchmark item of ``cat`` best matches (``coverage.best_match``)."""
    rows = [r for r in rows if isinstance(r, dict)]
    out: Set[str] = set()
    for item in (_bench(cat) if items is None else items):
        out |= {ps.stable_id(r) for r in coverage.best_match(item, rows)}
    return out


def official_logo(logo: Any, row: dict) -> bool:
    """The entry's logo is the organiser's own crisp logo, verified on its site (``core.org_logo.verified``):
    never an aggregator or platform icon, a Google s2 favicon or a stored logo nobody checked."""
    return org_logo.verified(logo, row.get("host_logo"))


def candidate(e: dict, row: dict, famous: bool, today: str) -> Optional[featured.Candidate]:
    """The candidate of one index entry and its lake row, or None when it cannot be featured."""
    if not ref_summary.linkable(e) or e.get("withheld") or featured.institution_only(audience.scope_of(row)):
        return None
    status = featured.status_rank(ref_summary.served_status(e, today), e.get("deadline"),
                                  bool(e.get("predicted")), today)
    if status is None:
        return None
    std = rowshape.to_standard(row)
    return featured.Candidate(
        slug=e["slug"], famous=famous, status=status, logo=official_logo(e.get("logo"), row), tech=bool(e.get("tech")),
        funding=featured.funding_tier(std.get("funding_amount"), std.get("currency")),
        organisers=featured.organiser_keys(e.get("org"), coverage.host(std.get("url"))),
        region=featured.region_of(e.get("country")), name=featured.name_key(e.get("title")),
        experienced=audience.ranked_last(std.get("audience"), std.get("experience_required")))


class Stats:
    def __init__(self):
        self.candidates = 0
        self.chosen = 0
        self.famous = 0
        self.with_logo = 0
        self.experienced = 0
        self.by_region: Dict[str, int] = {}
        self.parts = 0
        self.top: List[str] = []

    def line(self, cat: str) -> str:
        return "featured %s: candidates=%d chosen=%d famous=%d with_logo=%d experienced=%d by_region=%s parts=%d" % (
            cat, self.candidates, self.chosen, self.famous, self.with_logo, self.experienced,
            ",".join("%s:%d" % (r, self.by_region.get(r, 0)) for r in featured.REGIONS), self.parts)


def choose(index_entries: Iterable[dict], rows_by_id: Dict[str, dict], served: Set[str], famous: Set[str],
           today: str, limit: int = featured.LIMIT, st: Optional[Stats] = None) -> List[dict]:
    """The featured entries in rank order: index entry + ``featured_rank`` + ``famous``."""
    st = st if st is not None else Stats()
    by_slug: Dict[str, dict] = {}
    cands = []
    for e in index_entries:
        row = rows_by_id.get(e.get("id")) if isinstance(e, dict) else None
        if row is None or e.get("id") not in served:
            continue
        c = candidate(e, row, e["id"] in famous, today)
        if c is not None:
            cands.append(c)
            by_slug[c.slug] = e
    chosen = featured.select(cands, limit)
    out = [dict(by_slug[c.slug], featured_rank=i + 1, famous=c.famous) for i, c in enumerate(chosen)]
    st.candidates, st.chosen = len(cands), len(chosen)
    st.famous = sum(1 for c in chosen if c.famous)
    st.with_logo = sum(1 for c in chosen if c.logo)
    st.experienced = sum(1 for c in chosen if c.experienced)
    st.by_region = {r: sum(1 for c in chosen if c.region == r) for r in featured.REGIONS}
    st.top = [str(e.get("title")) for e in out[:10]]
    return out


def _split(items: List[dict], max_bytes: int) -> List[List[dict]]:
    parts: List[List[dict]] = [[]]
    size = 2
    for e in items:
        n = len(ri._json(e).encode("utf-8")) + 1
        if parts[-1] and size + n > max_bytes:
            parts.append([])
            size = 2
        parts[-1].append(e)
        size += n
    return parts


def rows(cat: str, items: List[dict], stored: Dict[str, dict], now_iso: str, max_bytes: int = MAX_BYTES,
         st: Optional[Stats] = None) -> Dict[str, Any]:
    """{key: ``ref_index.Derived`` or None (delete)} for ``ref_index.plan``'s ``derive``: one row, or parts then
    the manifest row, then stale parts."""
    st = st if st is not None else Stats()
    whole = {"count": len(items), "entries": items}
    out: Dict[str, Any] = {}
    n = 0
    if len(ri._json(whole).encode("utf-8")) + 64 <= max_bytes:
        out[key(cat)] = ri.Derived(dict(whole, generated_at=now_iso), whole)
    else:
        chunks = _split(items, max_bytes - 64)
        n = len(chunks)
        for i, chunk in enumerate(chunks):
            basis = {"part": i + 1, "entries": chunk}
            out[part_key(cat, i + 1)] = ri.Derived(basis, basis)
        meta = {"count": len(items), "parts": n}
        out[key(cat)] = ri.Derived(dict(meta, generated_at=now_iso), {"meta": meta, "entries": items})
    st.parts = n
    for k in sorted(stored):
        m = _PART_KEY.search(k)
        if k.startswith(cat + "/featured/part/") and m and int(m.group(1)) > n:
            out[k] = None
    return out
