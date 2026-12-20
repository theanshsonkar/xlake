"""A category's directory: every served programme's name, plain, in pages (pure, no I/O).

Search engines and AI crawlers must be able to find every programme Xlake serves, also those with no reference
page. The site renders these rows as plain
directory pages (``/directory/<category>?page=N``) without a database read per visit; the open dataset
(``pipeline.open_dataset``) is built from the same entries, so the two never disagree.

Who is in it (``served_records``): every row of the category the API serves (``export_d1.route``: the serving
rule and the quality gate, one record per id) that is a programme or a hackathon. Never a single job posting
(``serving_quality.job_posting_gate``), an open-source issue (record type contribution) or a hidden, duplicate or
withheld row, or one the single-institution rule leaves unserved (the serving rule drops those); entrance awards are in it. Internship programmes are their own shard; postings never are.

One entry (``entry``): ``{"name", "org", "country", "url", "slug"}`` (plus ``own`` for an institution-scope award): the served name, organiser (or None),
country (ISO code, else None), official link, and the reference page slug (None when the row has no page). No
deadlines, statuses, quotes or summaries. Entries sort by name (case folded), then id.

Rows in ``ref_index`` (``rows``), pages of ``PAGE_SIZE``:

- ``<cat>/directory/<n>`` (n from 1): ``{"page", "pages", "total", "generated_at", "entries"}``;
- ``<cat>/directory``: ``{"pages", "total", "generated_at"}``;
- a stored page past the last one is deleted.

Each row's hash leaves ``generated_at`` out (``ref_index.Derived``), so an unchanged page is never rewritten.
The meta row's hash is that of every entry, which makes it the directory's version: when it changed and the
stored meta row was already written on ``today`` (UTC), the whole directory waits for the next day's run, so a
category synced several times a day rewrites its directory at most once a day.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import audience, serving_quality
from pipeline import export_d1 as ex
from pipeline import publish_supabase as ps
from pipeline import ref_index as ri
from pipeline import ref_summary

PAGE_SIZE = 300
RECORD_TYPES = ("programme", "hackathon")  # reference_doc.DOC_FACTS: programmes and hackathons
FIELDS = ("name", "org", "country", "url", "slug")
_PAGE_KEY = re.compile(r"/directory/([0-9]+)$")


def meta_key(cat: str) -> str:
    return cat + "/directory"


def page_key(cat: str, n: int) -> str:
    return "%s/directory/%d" % (cat, n)


def served_records(rows: Iterable[dict]) -> List[Dict[str, Any]]:
    """The served records (``export_d1.to_record``) of a category's programme and hackathon rows, by id."""
    keep = [r for r in rows if isinstance(r, dict) and ps.record_type(r) in RECORD_TYPES
            and not serving_quality.job_posting_gate(r)]
    return sorted((rec for recs in ex.route(keep).values() for rec in recs), key=lambda rec: rec["id"])


def _text(v: Any) -> Optional[str]:
    return v.strip() if isinstance(v, str) and v.strip() else None


def entry(rec: Dict[str, Any], slug: Optional[str]) -> Dict[str, Any]:
    """One directory entry. ``own`` (true, else absent) marks an award for one university's own entrants or
    students (the served ``scope``, ``core.audience.INSTITUTION_SCOPES``): the site's directory lists it, the
    open dataset leaves it out (owner decision 2026-12-20)."""
    e = {"name": _text(rec.get("title")), "org": _text(rec.get("org")),
         "country": ref_summary.country_code(rec.get("country")), "url": _text(rec.get("url")),
         "slug": slug or None}
    if rec.get("scope") in audience.INSTITUTION_SCOPES:
        e["own"] = True
    return e


def entries(records: Iterable[Dict[str, Any]], slugs: Dict[str, str]) -> List[Dict[str, Any]]:
    """Directory entries of served ``records``; ``slugs``: {id: page slug} of the rows that have a page."""
    out = [(rec["id"], entry(rec, slugs.get(rec["id"]))) for rec in records]
    out = [(i, e) for i, e in out if e["name"] and e["url"]]
    out.sort(key=lambda ie: (ie[1]["name"].casefold(), ie[0]))
    return [e for _, e in out]


def page_slugs(index_entries: Iterable[dict]) -> Dict[str, str]:
    """{id: slug} of index entries whose page resolves for a reader (not withdrawn, not withheld)."""
    return {e["id"]: e["slug"] for e in index_entries
            if isinstance(e, dict) and e.get("id") and e.get("slug") and e.get("title")
            and e.get("state") != "withdrawn" and not e.get("withheld")}


class Stats:
    def __init__(self):
        self.total = 0
        self.pages = 0
        self.state = "same"  # same | changed | deferred (changed, but already written today) | empty

    def line(self, cat: str, written: int) -> str:
        return "directory %s: total=%d pages=%d written=%d state=%s" % (cat, self.total, self.pages, written,
                                                                         self.state)


def rows(cat: str, items: List[Dict[str, Any]], stored: Dict[str, dict], today: str, now_iso: str,
         st: Optional[Stats] = None) -> Dict[str, Any]:
    """{key: ``ref_index.Derived`` or None (delete)} for ``ref_index.plan``'s ``derive``: the pages, then the meta
    row, then stale pages; {} when the directory changed but was already written today, or holds no entry (a
    failed read never empties it) (``stored``: the category's stored index rows {key: {doc_hash, updated_at}})."""
    st = st if st is not None else Stats()
    total = len(items)
    n = math.ceil(total / PAGE_SIZE)
    st.total, st.pages = total, n
    if not total:
        st.state = "empty"
        return {}
    meta = stored.get(meta_key(cat)) or {}
    if meta.get("doc_hash") == ri.sha1(ri._json(items)):
        st.state = "same"
    elif str(meta.get("updated_at") or "")[:10] == today:
        st.state = "deferred"
        return {}
    else:
        st.state = "changed"
    out: Dict[str, Any] = {}
    for i in range(n):
        chunk = items[i * PAGE_SIZE:(i + 1) * PAGE_SIZE]
        basis = {"page": i + 1, "pages": n, "total": total, "entries": chunk}
        out[page_key(cat, i + 1)] = ri.Derived(dict(basis, generated_at=now_iso), basis)
    out[meta_key(cat)] = ri.Derived({"pages": n, "total": total, "generated_at": now_iso}, items)
    for key in sorted(stored):
        m = _PAGE_KEY.search(key)
        if key.startswith(cat + "/directory/") and m and int(m.group(1)) > n:
            out[key] = None
    return out


def written(cat: str, ip: Optional[ri.IndexPlan]) -> int:
    """Directory rows an index plan writes or deletes."""
    if ip is None:
        return 0
    mine = lambda k: k == meta_key(cat) or k.startswith(cat + "/directory/")  # noqa: E731
    return sum(1 for k, _, _ in ip.derived if mine(k)) + sum(1 for k in ip.deletes if mine(k))


def parse_page(doc: Optional[str]) -> Tuple[int, List[dict]]:
    """(page number, entries) of a stored page row's JSON (a reader's view, e.g. the open dataset)."""
    try:
        v = json.loads(doc) if doc else None
    except ValueError:
        return 0, []
    if not isinstance(v, dict) or not isinstance(v.get("entries"), list):
        return 0, []
    return int(v.get("page") or 0), [e for e in v["entries"] if isinstance(e, dict)]
