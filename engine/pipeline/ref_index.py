"""A category's reference index as part rows plus a manifest (pure, no I/O).

The index (``reference_doc.index_entry`` for every slug, sorted by slug) outgrew one row:
2,040 scholarship entries are ~1.2 MB, over the engine's Turso request bound
(``turso.MAX_BODY``) and on the way to D1's 2 MB row limit. It is stored in ``ref_index``
(``category`` primary key) under these keys:

- ``<cat>/part/<hash16>``: a slice of the entries in slug order (a JSON list),
  ``doc_hash`` = sha1 of that JSON. The key names its content, so a part is written once and
  never changed in place: an unchanged part is never rewritten, and a reader never sees a
  part change under it.
- ``<cat>/manifest``: ``{"v", "total", "updated_at", "parts": [{key, hash, first, n, bytes}]}``,
  ``doc_hash`` = the generation id (sha1 of the part list). Written after every part it names.
- ``<cat>``: the legacy single row (the whole list), still written while it fits
  (``LEGACY_MAX_BYTES``), so a reader that predates parts keeps working; once the index is
  larger it is no longer written and goes stale with an older ``updated_at``.
- derived rows (``plan(derive=...)``, e.g. ``<cat>/summary``, ``pipeline.ref_summary``;
  ``<cat>/featured``, ``pipeline.ref_featured``; ``<cat>/directory``, ``pipeline.ref_directory``):
  small rows built from the same entries (and the category's rows) for readers that must not
  parse the whole index. Each is rewritten only when its content changed: its ``doc_hash`` is
  the sha1 of its JSON, or of the part a ``Derived`` value names (so a ``generated_at`` stamp
  never forces a write). A derived key mapped to None is deleted when stored (a directory page
  past the end). Derived rows are written in the order ``derive`` gives them.

Write order (``IndexPlan.order``): new parts, then the manifest (the switch), then the legacy
row, then the derived rows, then deletes. A reader takes the newer of manifest and legacy row
by ``updated_at`` (a tie goes to the manifest) and accepts a generation only when every part
the manifest names is present with that hash; else it keeps what it had. Deletes spare the parts of the generation
being replaced as well as the new one, so a reader holding the previous manifest still finds
its parts until the next switch; parts no manifest names (a run that stopped before its
switch, generations older than the previous one) go.

Partitioning (``partition``) keeps the previous manifest's slug boundaries: an entry goes to
the part whose ``first`` is the greatest at or below its slug, so adding, changing or removing
one programme changes one part. A part over ``MAX_PART_BYTES`` or ``MAX_PART_ENTRIES`` splits at
its middle entry; neighbours that together fit in half the bound merge. Fresh boundaries
(no manifest yet) come from halving the whole list, so parts sit between half and the full
bound and the split/merge thresholds never oscillate.
"""
from __future__ import annotations

import bisect
import hashlib
import json
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

MANIFEST_VERSION = 1
# Per part: well under D1's 2 MB row and 100-bound-parameter limits and the engine's 1 MB
# Turso request bound (a part is one bound parameter; JSON escaping adds ~10%).
MAX_PART_BYTES = 200_000
MAX_PART_ENTRIES = 400
# The legacy single row is written only while the whole list is at most this big
# (its Turso request body, with escaping, stays under turso.MAX_BODY).
LEGACY_MAX_BYTES = 800_000


class Derived(NamedTuple):
    """A derived row's value and what its ``doc_hash`` is computed from (the value without its stamp)."""
    value: Any
    hash_basis: Any


def manifest_key(cat: str) -> str:
    return cat + "/manifest"


def summary_key(cat: str) -> str:
    return cat + "/summary"


def part_key(cat: str, h: str) -> str:
    return "%s/part/%s" % (cat, h[:16])


def key_range(cat: str) -> Tuple[str, str]:
    """[lo, hi) of every key under ``<cat>/`` ('0' follows '/')."""
    return cat + "/", cat + "0"


def _json(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _size(entry: dict) -> int:
    return len(_json(entry).encode("utf-8")) + 1  # the comma


def partition(entries: Sequence[dict], bounds: Sequence[str], max_bytes: int = MAX_PART_BYTES,
              max_entries: int = MAX_PART_ENTRIES) -> List[Tuple[str, List[dict]]]:
    """[(first, entries)] in slug order. ``entries`` sorted by slug; ``bounds`` the previous
    manifest's ``first`` values (empty: fresh). The first part's bound is always ""."""
    size = {id(e): _size(e) for e in entries}

    def too_big(es: Sequence[dict], mb: int, me: int) -> bool:
        return len(es) > me or sum(size[id(e)] for e in es) + 1 > mb

    bounds = sorted(set(bounds) | {""})
    buckets: List[List[dict]] = [[] for _ in bounds]
    for e in entries:
        buckets[bisect.bisect_right(bounds, e["slug"]) - 1].append(e)
    parts = [(b, es) for b, es in zip(bounds, buckets) if es]
    if not parts:
        return [("", [])]
    parts[0] = ("", parts[0][1])
    out: List[Tuple[str, List[dict]]] = []
    stack = list(reversed(parts))
    while stack:  # split, depth first, so the result stays in slug order
        first, es = stack.pop()
        if len(es) > 1 and too_big(es, max_bytes, max_entries):
            mid = len(es) // 2
            stack.append((es[mid]["slug"], es[mid:]))
            stack.append((first, es[:mid]))
        else:
            out.append((first, es))
    merged: List[Tuple[str, List[dict]]] = []
    for first, es in out:  # neighbours that together fit in half the bound become one part
        if merged and not too_big(merged[-1][1] + es, max_bytes // 2, max_entries // 2):
            merged[-1] = (merged[-1][0], merged[-1][1] + es)
            continue
        merged.append((first, es))
    return merged


def parse_manifest(doc: Optional[str]) -> Optional[dict]:
    try:
        m = json.loads(doc) if doc else None
    except ValueError:
        return None
    if not isinstance(m, dict) or not isinstance(m.get("parts"), list):
        return None
    return m


def generation_id(parts: Sequence[dict]) -> str:
    return sha1(_json([[p["key"], p["hash"], p["first"]] for p in parts]))


class IndexPlan:
    """What one sync writes for the index. ``order()`` gives the writes in their required order."""

    def __init__(self):
        self.parts: List[dict] = []                     # the new manifest's parts (key, hash, first, n, bytes)
        self.part_writes: List[Tuple[str, str, str]] = []  # (key, json, hash) not yet stored
        self.manifest: Optional[Tuple[str, str]] = None  # (json, generation id) when the generation changed
        self.legacy: Optional[Tuple[str, str]] = None    # (json, hash) when changed and it fits
        self.legacy_state = "same"                       # same | written | too_big
        self.derived: List[Tuple[str, str, str]] = []    # (key, json, hash) of changed derived rows
        self.deletes: List[str] = []                     # stale part keys and dropped derived rows, after the switch
        self.generation = ""
        self.total = 0
        self.bytes = 0

    @property
    def changed(self) -> bool:
        return bool(self.part_writes or self.manifest or self.legacy or self.derived or self.deletes)

    def rows(self) -> Dict[str, int]:
        return {"inserts": len(self.part_writes),
                "upserts": int(bool(self.manifest)) + int(bool(self.legacy)) + len(self.derived),
                "deletes": len(self.deletes)}

    def order(self, cat: str) -> List[Tuple[str, str, Optional[str], Optional[str]]]:
        """[(op, key, doc, hash)]: op ``put`` or ``delete``. Parts, manifest, legacy, derived rows, deletes."""
        out = [("put", k, j, h) for k, j, h in self.part_writes]
        if self.manifest:
            out.append(("put", manifest_key(cat), self.manifest[0], self.manifest[1]))
        if self.legacy:
            out.append(("put", cat, self.legacy[0], self.legacy[1]))
        out += [("put", k, j, h) for k, j, h in self.derived]
        out += [("delete", k, None, None) for k in self.deletes]
        return out


def plan(cat: str, entries: Sequence[dict], stored: Dict[str, dict], now_iso: str,
         max_bytes: int = MAX_PART_BYTES, max_entries: int = MAX_PART_ENTRIES,
         legacy_max: int = LEGACY_MAX_BYTES,
         derive: Optional[Callable[[List[dict], str], Dict[str, Any]]] = None) -> IndexPlan:
    """The index writes for ``entries`` (sorted by slug) against ``stored``: {key: {doc_hash,
    doc?}} for the legacy key, the manifest (with its doc), every stored part key and every
    derived key. ``derive(entries, generation)`` gives the derived rows {key under ``<cat>/``
    (never ``<cat>/part/``): value, ``Derived`` or None}; each value is written when its hash
    differs from the stored one, a None is deleted when stored."""
    p = IndexPlan()
    entries = sorted(entries, key=lambda e: e["slug"])
    p.total = len(entries)
    whole = _json(list(entries))
    p.bytes = len(whole.encode("utf-8"))
    mkey = manifest_key(cat)
    current = parse_manifest((stored.get(mkey) or {}).get("doc"))
    bounds = [str(x.get("first") or "") for x in (current or {}).get("parts") or [] if isinstance(x, dict)]
    for first, es in partition(entries, bounds, max_bytes, max_entries):
        j = _json(es)
        h = sha1(j)
        key = part_key(cat, h)
        p.parts.append({"key": key, "hash": h, "first": first, "n": len(es), "bytes": len(j.encode("utf-8"))})
        if (stored.get(key) or {}).get("doc_hash") != h:
            p.part_writes.append((key, j, h))
    gen = p.generation = generation_id(p.parts)
    if (stored.get(mkey) or {}).get("doc_hash") != gen or p.part_writes:
        p.manifest = (_json({"v": MANIFEST_VERSION, "total": p.total, "updated_at": now_iso, "parts": p.parts}), gen)
    lh = sha1(whole)
    if (stored.get(cat) or {}).get("doc_hash") != lh:
        if p.bytes <= legacy_max:
            p.legacy, p.legacy_state = (whole, lh), "written"
        else:
            p.legacy_state = "too_big"
    dropped = []
    for key, value in (derive(list(entries), gen) if derive else {}).items():
        if not key.startswith(cat + "/") or key.startswith(cat + "/part/") or key == mkey:
            raise ValueError("derived key %r is not a derived row of %s" % (key, cat))
        if value is None:
            if key in stored:
                dropped.append(key)
            continue
        if isinstance(value, Derived):
            j, h = _json(value.value), sha1(_json(value.hash_basis))
        else:
            j = _json(value)
            h = sha1(j)
        if (stored.get(key) or {}).get("doc_hash") != h:
            p.derived.append((key, j, h))
    keep = {x["key"] for x in p.parts}
    if current:
        keep |= {str(x.get("key")) for x in current["parts"] if isinstance(x, dict)}
    p.deletes = sorted(k for k in stored if k.startswith(cat + "/part/") and k not in keep) + sorted(dropped)
    return p


def read(cat: str, rows: Dict[str, dict]) -> Optional[List[dict]]:
    """The index a reader serves from ``rows`` ({key: {doc, doc_hash, updated_at}}), by the
    rule the API reader (xlake-frontend mcp/src/reference.ts) follows: the newer of manifest
    and legacy row by ``updated_at`` (a tie goes to the manifest); a manifest counts only when
    every part it names is present with its hash (else the legacy row, else None)."""
    legacy, man = rows.get(cat), rows.get(manifest_key(cat))
    m = parse_manifest((man or {}).get("doc"))
    whole: Optional[List[dict]] = None
    if m is not None and not (legacy and str(legacy.get("updated_at") or "") > str(man.get("updated_at") or "")):
        whole = []
        for part in m["parts"]:
            r = rows.get(str(part.get("key")))
            if not r or r.get("doc_hash") != part.get("hash") or r.get("doc") is None:
                whole = None
                break
            whole.extend(json.loads(r["doc"]))
    if whole is None and legacy and legacy.get("doc") is not None:
        whole = json.loads(legacy["doc"])
    return whole
