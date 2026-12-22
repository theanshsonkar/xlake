"""An employer's own career site stands in for its blocked board (pure, no I/O).

Owner rule (2026-12-19): when a company's board blocks us (``core.board_access``:
blocked) and its own official careers site (a registered "front": a registry entry whose
``fronts`` name that board, proven by the site's own apply links or careers page,
``pipeline.link_fronts``) reads cleanly, the careers site is read instead and its live
rows replace the board's old rows:

  * a stale board row whose requisition is live on the careers site is that site's twin
    (``core.dedupe``: same employer domain + requisition, the live row serves);
  * a stale board row that is ABSENT from the careers site is closed as
    ``not_on_employer_site`` (a named reason; a later read that lists it re-opens it),
    only when all of these hold:
      - the board is blocked now (a readable board's own reads rule, never this);
      - the careers site's read covered the row's country completely
        (``core.read_scope``: a partial, failed or other-country read judges nothing);
      - that read happened after the row was last confirmed;
      - the row carries a requisition (without one, absence cannot be told);
      - the read lists at least ``MIN_MATCHED`` requisitions of the board's own rows, so
        the two sites provably number jobs the same way.
    Every other stale row stays served as recheck_due.

The same read confirms (``present``) a blocked board's row whose requisition the careers
site lists: the row is open again with the read's time as ``last_seen`` and keeps its
identity, so the job keeps serving under the id it already had (the careers site's own
copy of it is its duplicate, ``core.dedupe``). Under the same conditions as above, except
that a listed requisition needs no complete read.

A front read record (``record``) is what the career site's shard tells the board's
shard: the front, the boards it fronts, when it was read, which scopes it read
completely and every requisition it listed in them (all postings, kept or not). Records
travel in the shard's twin index (``front_reads``) and are used for
``dedupe.PEER_MAX_AGE_DAYS``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from core import read_scope

NOT_ON_EMPLOYER_SITE = "not_on_employer_site"
MIN_MATCHED = 3
MAX_AGE_DAYS = 3


@dataclass(frozen=True)
class FrontRead:
    front: str                    # "platform:token" of the career site
    fronts: Tuple[str, ...]       # case-folded "platform:token" of the boards it fronts
    read_at: str
    scopes: FrozenSet[str]        # read_scope coverage of the read
    requisitions: FrozenSet[str]  # lower-case requisitions listed in the covered scopes


def _req(value) -> str:
    return str(value or "").strip().lower()


def record(front: str, fronts: Sequence[str], read_at: str, coverage: Iterable[str],
           postings: Iterable) -> Optional[Dict]:
    """The serialisable record of one front read, None when it covered nothing.
    ``postings``: the read's postings (``meta['requisition']``, ``meta['read_scopes']``)."""
    covered = frozenset(coverage or ())
    if not fronts:
        return None
    reqs: Set[str] = set()
    for p in postings:
        meta = getattr(p, "meta", None) or {}
        req = _req(meta.get("requisition"))
        if not req:
            continue
        scopes = set(read_scope.merge(meta.get("read_scopes"), None))
        if not covered or read_scope.WHOLE in covered or not scopes or scopes & covered:
            reqs.add(req)
    if not covered and not reqs:
        return None
    return {"front": front, "fronts": sorted({f.lower() for f in fronts}), "read_at": read_at,
            "scopes": sorted(covered), "requisitions": sorted(reqs)}


def from_record(d: Mapping) -> Optional[FrontRead]:
    try:
        return FrontRead(front=str(d["front"]), fronts=tuple(str(f).lower() for f in d["fronts"]),
                         read_at=str(d["read_at"]), scopes=frozenset(d.get("scopes") or ()),
                         requisitions=frozenset(_req(x) for x in d.get("requisitions") or ()))
    except (KeyError, TypeError):
        return None


def fresh(records: Iterable[Mapping], now: Optional[datetime] = None,
          max_age_days: int = MAX_AGE_DAYS) -> List[Dict]:
    """Records read within ``max_age_days`` of ``now``; the newest per front."""
    now = now or datetime.now(timezone.utc)
    best: Dict[str, Dict] = {}
    for d in records:
        if not isinstance(d, Mapping) or not d.get("front"):
            continue
        try:
            at = datetime.fromisoformat(str(d.get("read_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if now - at > timedelta(days=max_age_days):
            continue
        if d["front"] not in best or str(d.get("read_at")) > str(best[d["front"]].get("read_at")):
            best[d["front"]] = dict(d)
    return [best[k] for k in sorted(best)]


def by_board(records: Iterable[Mapping]) -> Dict[str, List[FrontRead]]:
    """``{case-folded board key: [FrontRead]}`` for every board a read fronts."""
    out: Dict[str, List[FrontRead]] = {}
    for d in records:
        fr = from_record(d)
        if fr is None:
            continue
        for b in fr.fronts:
            out.setdefault(b, []).append(fr)
    return out


def _board(row: Mapping) -> str:
    return "{}:{}".format(row.get("platform"), row.get("token") or "").lower()


def _candidates(rows: Sequence[Dict], reads: Mapping[str, List[FrontRead]],
                blocked: Set[Tuple[str, str]], requisition_of):
    """``(row, requisition, read)`` for every row of a blocked, fronted board and every
    read newer than the row whose numbering it provably shares (``MIN_MATCHED``)."""
    if not reads or not blocked:
        return
    blocked_keys = {"{}:{}".format(p, t or "").lower() for p, t in blocked}
    # Requisitions of each board's rows, to prove the two sites share a numbering.
    board_reqs: Dict[str, Set[str]] = {}
    for r in rows:
        b = _board(r)
        if b in blocked_keys and b in reads:
            req = _req(requisition_of(r))
            if req:
                board_reqs.setdefault(b, set()).add(req)
    for r in rows:
        b = _board(r)
        if b not in blocked_keys or b not in reads:
            continue
        req = _req(requisition_of(r))
        if not req:
            continue
        seen = str(r.get("last_seen") or "")
        for fr in reads[b]:
            if len(board_reqs.get(b, set()) & fr.requisitions) < MIN_MATCHED:
                continue
            if seen and seen < fr.read_at:
                yield r, req, fr


def present(rows: Sequence[Dict], reads: Mapping[str, List[FrontRead]],
            blocked: Set[Tuple[str, str]], requisition_of) -> Dict[int, FrontRead]:
    """``{id(row): the newest front read that lists it}`` for rows the rule confirms."""
    out: Dict[int, FrontRead] = {}
    for r, req, fr in _candidates(rows, reads, blocked, requisition_of):
        if req in fr.requisitions and (id(r) not in out or fr.read_at > out[id(r)].read_at):
            out[id(r)] = fr
    return out


def absent(rows: Sequence[Dict], reads: Mapping[str, List[FrontRead]],
           blocked: Set[Tuple[str, str]], requisition_of) -> Dict[int, FrontRead]:
    """``{id(row): the front read that shows it is gone}`` for rows the rule closes: no
    newer front read lists it and one covered its country completely. ``rows``: candidate
    rows (the caller passes only rows the sweep may judge); ``requisition_of``: row ->
    requisition ('' when unknown; ``core.dedupe``)."""
    listed = present(rows, reads, blocked, requisition_of)
    out: Dict[int, FrontRead] = {}
    for r, _req_, fr in _candidates(rows, reads, blocked, requisition_of):
        if id(r) not in listed and id(r) not in out and read_scope.judged(r, fr.scopes):
            out[id(r)] = fr
    return out


# --------------------------------------------------------------------------- #
# Transport: the twin index of the career site's shard carries its front reads.
# --------------------------------------------------------------------------- #
def save_pending(path: str, records: List[Dict]) -> None:
    """This run's front reads, for finalize to fold into the twin index."""
    import json
    import os
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(records, fh)
    os.replace(path + ".tmp", path)


def merged(previous: Iterable[Mapping], new: Iterable[Mapping],
           now: Optional[datetime] = None) -> List[Dict]:
    """The shard's front reads after a run: this run's read of a front replaces the
    earlier one; a front not read this run keeps its earlier read while fresh."""
    return fresh(list(previous or ()) + list(new or ()), now)


def load(twins_dir: str, own: Optional[str], now: Optional[datetime] = None) -> List[Dict]:
    """Fresh front reads published by every other shard's twin index."""
    import json
    import os
    out: List[Dict] = []
    if not os.path.isdir(twins_dir):
        return out
    for name in sorted(os.listdir(twins_dir)):
        if not name.endswith(".json") or name[:-5] == own:
            continue
        try:
            with open(os.path.join(twins_dir, name), encoding="utf-8") as fh:
                idx = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(idx, dict):
            out.extend(r for r in idx.get("front_reads") or [] if isinstance(r, dict))
    return fresh(out, now)
