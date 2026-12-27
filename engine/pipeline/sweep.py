"""The sweep. Company-scoped, board-scoped liveness.

Reads `data/operations/registry.json` — boards the resolver has already
confirmed for a named company — fetches each one, filters on title and
location, runs the hygiene layer, and writes the canonical lake stores under
`data/lake/` plus an operational report under `data/operations/`.

This does not sweep the raw Common Crawl discovery universe. Every row traces
back to a company someone or the resolver actually looked up.

The board-scoped liveness behavior supersedes the historical implementation
preserved in `archive/opportunity-lake-oldengine-2026-08-16/`; uncertain reads
never establish closure.

No AI in this file.

Usage:
    LAKE_LIMIT=20 LAKE_WORKERS=2 python3 sweep.py          # cheap local test
    python3 sweep.py                                       # full sweep, CI
    python3 sweep.py --segment quant                        # one segment
"""

from __future__ import annotations

import collections
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple

from core import (board_access, dedupe, filters, front_replace, history, job_scope, jobmeta, lifecycle,
                  pacing, quality, read_scope, retire, shards, tiering)
from core.paths import (
    DATA_ROOT, FRONT_READS_PATH, HIDDEN_PATH, OPPORTUNITIES_PATH, REGISTRY_PATH, RUNS_PATH,
    PROGRAMME_TWINS_DIR, TWINS_DIR,
)
from adapters.boards import (DETAIL_PLATFORMS, board_lane, is_deferred, list_board,
                             posting_detail, refinish_meta, wants_detail)
from pipeline import history as history_files

DATA = DATA_ROOT
REGISTRY = os.environ.get("LAKE_REGISTRY", REGISTRY_PATH)
OUT_JOBS = OPPORTUNITIES_PATH
OUT_HIDDEN = HIDDEN_PATH
OUT_RUNS = RUNS_PATH

WORKERS = int(os.environ.get("LAKE_WORKERS", "4"))
# Sweep only the first N registry entries. Local testing should never need the
# whole registry — verify the logic on a handful, run the real thing on CI.
LIMIT = int(os.environ.get("LAKE_LIMIT", "0"))  # 0 = no limit
# Wall-clock minutes in which new boards may start and paced clusters may be
# waited out (core.pacing). Boards not started by then are DEFERRED: not read,
# not failed, first in line next run. 0 = no budget.
SWEEP_BUDGET_MIN = float(os.environ.get("LAKE_SWEEP_BUDGET_MIN", "0"))

# Maximum rows one company may surface. Same measured reason as the old
# engine: a single high-volume poster can dominate the lake. Kept even though
# the new registry is small — a company-scoped registry can still resolve to
# a board (e.g. a big-tech Workday tenant) that posts hundreds of roles.
COMPANY_CAP = int(os.environ.get("LAKE_COMPANY_CAP", "10"))
INDIA_SOURCE_PLATFORMS = {"unstop", "keka", "darwinbox"}
# Large employers' own job lists: a read with under half the board's live rows closes nothing
# (retire.sharp_drop).
SHARP_DROP_PLATFORMS = {"eightfold", "employerfeed"}

# Structured fields copied from Posting.meta onto lake rows (published as
# extra.* by pipeline.publish_supabase).
META_KEYS = (
    "employment_type", "workplace", "salary_min", "salary_max", "salary_currency",
    "salary_text", "salary_interval", "salary_bare_dollar", "posted_at", "deadline", "level", "team",
    "company_display_name", "company_domain", "logo_url",
    "skills", "gender", "eligibility", "openings", "funding", "source_kind",
    "listed_on", "official_url", "description", "views", "participants",
    "registration_start", "festival", "requisition", "page_read", "detail_read", "place_read",
)
# Workable boards come from discovery (unclassified): a posting needs real
# content to be admitted. Thin postings go to the hidden store, not the feed.
THIN_POSTING_MIN_DESC = int(os.environ.get("LAKE_THIN_DESC_MIN", "80"))
THIN_POSTING_PLATFORMS = {"workable"}
# Detail reads (Workday CXS detail, Phenom and SuccessFactors job pages) per board per run, spent only
# on postings that survived the title filter. Postings past the budget keep their
# listing fields and are counted as detail_deferred; they get a detail next run.
WD_DETAIL_PER_BOARD = int(os.environ.get("LAKE_WD_DETAIL_PER_BOARD", "40"))
DETAIL_PER_BOARD = {"workday": WD_DETAIL_PER_BOARD,
                    "phenom": int(os.environ.get("LAKE_PHENOM_DETAIL_PER_BOARD", "40")),
                    "successfactors": int(os.environ.get("LAKE_SF_DETAIL_PER_BOARD", "100")),
                    "oracle": int(os.environ.get("LAKE_ORACLE_DETAIL_PER_BOARD", "15"))}
# Wall-clock minutes a whole run may spend on detail reads (they happen one at a time between
# boards, so they add straight to the leg's time). 0 = no limit.
DETAIL_BUDGET_MIN = float(os.environ.get("LAKE_DETAIL_BUDGET_MIN", "0"))


class DetailAllowance:
    """What a run may still spend on detail reads: so many postings per board and so many
    seconds in all. A posting refused here keeps its listing fields and is read on a later run
    (rows already read keep their text, so each run moves on to the next ones)."""

    def __init__(self, per_board: Dict[str, int], seconds: float = 0, clock=time.monotonic):
        self.per_board, self.seconds, self.clock = per_board, seconds, clock
        self.used = 0.0
        self.spent: Dict[Tuple[str, str], int] = collections.defaultdict(int)

    def allows(self, board: Tuple[str, str]) -> bool:
        if self.seconds and self.used >= self.seconds:
            return False
        return self.spent[board] < self.per_board.get(board[0], 0)

    def read(self, board: Tuple[str, str], posting) -> Dict:
        self.spent[board] += 1
        began = self.clock()
        try:
            return posting_detail(posting)
        finally:
            self.used += self.clock() - began


def rotate_boards(entries: List[Dict], cap: int, day: int) -> List[Dict]:
    """Take at most ``cap`` boards, rotating deterministically by ``day`` so
    every board is swept within ceil(n/cap) runs. Boards left out are neither
    read nor attempted, so retire.apply can never touch their rows."""
    if cap <= 0 or len(entries) <= cap:
        return entries
    ordered = sorted(entries, key=lambda e: (e.get("platform") or "", e.get("token") or ""))
    start = (day * cap) % len(ordered)
    return (ordered + ordered)[start:start + cap]


def _last_read(entry: Dict, state: Dict) -> str:
    h = state.get("{}|{}".format(entry.get("platform"), entry.get("token")))
    return (getattr(h, "last_swept_at", None) if h is not None else None) or ""


def plan_lanes(entries: List[Dict], state: Dict) -> List[pacing.Lane]:
    """Group boards into lanes (core.pacing.run_lanes): one lane per paced cluster
    (adapters.boards.board_lane), whose boards are read one after another, and one
    lane per other board. Inside a lane the board read longest ago goes first
    (never read first), so a board deferred by the budget leads its lane next run.
    Longer lanes start first: they decide how much of the budget gets used."""
    lanes: Dict[str, List[Dict]] = collections.OrderedDict()
    for e in entries:
        key = board_lane(e.get("platform"), e.get("token"))
        lanes.setdefault(key or "board:{}|{}".format(e.get("platform"), e.get("token")),
                         []).append(e)
    out = []
    for key, items in lanes.items():
        items.sort(key=lambda e: (_last_read(e, state), e.get("platform") or "",
                                  e.get("token") or ""))
        out.append((None if key.startswith("board:") else key, items))
    out.sort(key=lambda lane: (-len(lane[1]), _last_read(lane[1][0], state)))
    return out


def tier_filter(entries: List[Dict], state: Dict, now: datetime = None):
    """Drop boards whose tier says they are not due. Boards with no tier record
    are always due. XLAKE_SWEEP_ALL=1 disables skipping. Returns
    (due_entries, skipped_entries)."""
    if os.environ.get("XLAKE_SWEEP_ALL") == "1":
        return list(entries), []
    due, skipped = [], []
    for e in entries:
        h = state.get("{}|{}".format(e.get("platform"), e.get("token")))
        if h is None or tiering.sweep_due(h, now):
            due.append(e)
        else:
            skipped.append(e)
    return due, skipped


def load_registry(segment: str = None) -> List[Dict]:
    if not os.path.exists(REGISTRY):
        return []
    rows = json.load(open(REGISTRY))
    if segment:
        rows = [r for r in rows if r.get("segment") == segment]
    return rows


def _key(r: Dict) -> str:
    """Identity of an opportunity: its official URL, normalised."""
    record_type = r.get("record_type")
    u = (r.get("url") or "").strip().rstrip("/").lower()
    if record_type:
        identifier = (r.get("programme_id") or r.get("issue_id") or u
                      or "{}|{}|{}".format(r.get("platform"), r.get("token"),
                                           r.get("title")))
        return "{}|{}".format(record_type, identifier)
    if u:
        return u
    return "{}|{}|{}".format(r.get("platform"), r.get("token"), r.get("title"))


def _store_identity(r: Dict) -> Tuple[str, str, str]:
    """Stable board identity used to reconcile the two canonical stores."""
    return (r.get("platform"), r.get("token"), r.get("job_id"))


def _reconcile_jobs_with_hidden(hidden_rows: List[Dict],
                                jobs_path: str = OUT_JOBS,
                                jobs_rows: List[Dict] = None) -> int:
    """Mark kept rows rejected by this run as hidden, without deleting them."""
    rejected = {
        _store_identity(r): r for r in hidden_rows
        if all(_store_identity(r))
    }
    if not rejected:
        return 0

    if jobs_rows is None:
        if not os.path.exists(jobs_path):
            return 0
        try:
            jobs_rows = shards.read_rows(jobs_path)
        except Exception:
            return 0

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    reconciled = 0
    for row in jobs_rows:
        hidden = rejected.get(_store_identity(row))
        if hidden is None:
            continue
        # Classification rules change over time: an identity can move from
        # kept to rejected, so the kept store must record that disagreement.
        row["hidden_reason"] = hidden["hidden_reason"]
        row["eligibility_status"] = filters.ELIG_HIDDEN
        row["reconciled_at"] = now
        reconciled += 1

    if reconciled:
        os.makedirs(os.path.dirname(jobs_path) or ".", exist_ok=True)
        tmp = jobs_path + ".tmp"
        json.dump(jobs_rows, open(tmp, "w"), indent=1)
        os.replace(tmp, jobs_path)
    return reconciled


def _dedupe(rows: List[Dict]) -> List[Dict]:
    seen: Set[str] = set()
    unique = []
    for r in rows:
        k = _key(r)
        if k in seen:
            continue
        seen.add(k)
        unique.append(r)
    return unique


def _row_meta(p, entry: Dict, board_extra: Dict, bucket: str,
              is_internship) -> Dict:
    """Lake-row fields derived from the ATS's structured data."""
    m = {k: v for k, v in (getattr(p, "meta", None) or {}).items()
         if k in META_KEYS and v not in (None, "", [], {})}
    # One employer per board: the registry's domain, else the board's most
    # common derived domain (so every posting of a board shares one identity).
    domain = (entry.get("company_domain") or board_extra.get("company_domain")
              or m.get("company_domain"))
    if domain:
        m["company_domain"] = domain
    if not m.get("company_display_name"):
        name = jobmeta.real_company(
            p.company or board_extra.get("company_display_name") or entry.get("company"))
        if name:
            m["company_display_name"] = name
    if board_extra.get("logo_url") and not m.get("logo_url"):
        m["logo_url"] = board_extra["logo_url"]
    m["region"] = jobmeta.region_of(bucket)
    return m


def _scope_fields(p) -> Dict:
    """``read_scopes`` of a posting listed by a scoped read (core.read_scope), else {}."""
    scopes = read_scope.merge((getattr(p, "meta", None) or {}).get("read_scopes"), None)
    return {"read_scopes": scopes} if scopes else {}


def _gate_reason(p, entry: Dict, m: Dict) -> str:
    """Admission gate for discovery-sourced platforms (Workable): require a
    company identity and a real description. Returns a hidden_reason or ''."""
    if p.platform not in THIN_POSTING_PLATFORMS:
        return ""
    if not (m.get("company_display_name") or entry.get("company")):
        return "no_company_identity"
    if len((p.description or "").strip()) < THIN_POSTING_MIN_DESC:
        return "thin_posting"
    return ""


def _merge_store(path: str, rows: List[Dict],
                 boards_read,
                 attempted: Set[Tuple[str, str]] = None,
                 registry_boards: Set[Tuple[str, str]] = None,
                 mark_dups: bool = False,
                 failures: Dict[Tuple[str, str], str] = None,
                 peers: List[Dict] = (),
                 registry_domains: Dict[Tuple[str, str], str] = None,
                 front_reads: Dict = None,
                 blocked: Set[Tuple[str, str]] = None) -> List[Dict]:
    """Merge one canonical store with board-scoped liveness.

    A row seen again updates last_seen. A row that has disappeared from a
    board we actually READ WITHOUT ERROR this run is closed (lifecycle) but
    KEPT, so a dead posting never resurfaces later as new, and history
    survives. A row no read has confirmed within its window becomes recheck_due
    at finalize (``lifecycle.reconcile``; never closed) until a read lists it again;
    ``failures`` (board -> failure text) labels the rows of a board that refused us
    (``retire.apply``). A row of a ``blocked`` board that the employer's own careers site
    (``front_reads``, core.front_replace) read completely no longer lists is closed as
    not_on_employer_site. The same merge is used for public rows and private rejects.
    """
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    lake: Dict[str, Dict] = {}
    passthrough: List[Dict] = []
    if os.path.exists(path):
        try:
            for r in shards.read_rows(path):
                if r.get("record_type"):
                    passthrough.append(r)
                else:
                    lake[_key(r)] = r
        except Exception:
            pass  # corrupt file: rebuild rather than crash

    found_now: Set[str] = set()
    for r in _dedupe(rows):
        k = _key(r)
        found_now.add(k)
        if k in lake:
            existing = lake[k]
            existing.update({
                "title": r["title"],
                "location": r["location"],
                "posted_on": r.get("posted_on", existing.get("posted_on", "")),
                "description": r.get("description") or existing.get("description"),
                "stage": r["stage"],
                "stage_title": r.get("stage_title", existing.get("stage_title", r["stage"])),
                "technical": r["technical"],
                "discipline": r["discipline"],
                "needs_description": r.get("needs_description", existing.get("needs_description", False)),
                "stage_resolved": r["stage_resolved"],
                "experience_min": r["experience_min"],
                "experience_max": r["experience_max"],
                "experience_conflict": r.get("experience_conflict", existing.get("experience_conflict", False)),
                "batch_years": r.get("batch_years", existing.get("batch_years", [])),
                "degree_required": r.get("degree_required", existing.get("degree_required", [])),
                "enrolled_required": r.get("enrolled_required", existing.get("enrolled_required")),
                "eligibility_evidence": r["eligibility_evidence"],
                "gates_found": r.get("gates_found", existing.get("gates_found", [])),
                "gates_missing": r.get("gates_missing", existing.get("gates_missing", filters.ELIGIBILITY_GATES)),
                "eligibility_status": r.get("eligibility_status", existing.get("eligibility_status", filters.ELIG_RULES_UNCLEAR)),
                "hidden_reason": r["hidden_reason"],
                "location_bucket": r["location_bucket"],
                "last_seen": now,
            })
            if r.get("title_senior"):
                existing["title_senior"] = True
            else:
                existing.pop("title_senior", None)
            lifecycle.transition(existing, lifecycle.SEEN_OPEN, now)  # revived: drops stale dead stamps
            existing.pop("closed_by_front", None)
            existing.pop("confirmed_by_front", None)
            if r.get("company_name"):
                existing["company_name"] = r["company_name"]
            # Promote only: this run's read says internship (the title rule in
            # filters.classify or the ATS employment_type), so a classifier
            # improvement reclassifies rows already in the lake. Never demote
            # True -> False here: a row once read as an internship stays one.
            if "is_internship" not in existing:
                existing["is_internship"] = r.get("is_internship")
            elif r.get("is_internship") and not existing.get("is_internship"):
                existing["is_internship"] = True
            for mk in META_KEYS + ("region",):
                if r.get(mk) not in (None, "", [], {}):
                    existing[mk] = r[mk]
            if r.get("read_scopes"):
                # Every scope a read ever listed it under (core.read_scope): absence is
                # judged only once all of them were read completely.
                existing["read_scopes"] = read_scope.merge(existing.get("read_scopes"),
                                                           r["read_scopes"])
        else:
            r = dict(r)
            r["first_seen"] = now
            r["last_seen"] = now
            lifecycle.initial(r, lifecycle.OPEN, now)
            lake[k] = r

    # The registry's company domain is the employer identity of every row of its board,
    # also rows of boards not read this run (a blocked Workday board), so a twin on the
    # employer's own career site can be matched (core.dedupe).
    for r in lake.values():
        dom = (registry_domains or {}).get((r.get("platform"), r.get("token")))
        if dom and not r.get("company_domain"):
            r["company_domain"] = dom

    # Liveness: board-scoped, per the fix above. Only a row whose OWN
    # (platform, token) pair was actually read this run is eligible to be
    # marked dead if it did not reappear.
    found_ids = {id(lake[k]) for k in found_now if k in lake}
    rstats = retire.apply(lake.values(), found_ids, boards_read, attempted,
                          registry_boards, now, failures=failures, front_reads=front_reads,
                          blocked=blocked, requisition_of=dedupe.requisition_of)
    disappeared = rstats["absent_from_board"] + rstats["board_gone_unconfirmed"]
    if rstats["blocked_failed_board"]:
        print("   retire guard: {} unconfirmed rows kept (board fetch failed)".format(
            rstats["blocked_failed_board"]))
    if rstats[front_replace.NOT_ON_EMPLOYER_SITE]:
        print("   employer careers site: {} rows of blocked boards closed as {} (read completely "
              "for their country, requisition not listed)".format(
                  rstats[front_replace.NOT_ON_EMPLOYER_SITE], front_replace.NOT_ON_EMPLOYER_SITE))
    if rstats["confirmed_by_front"]:
        print("   employer careers site: {} rows of blocked boards confirmed (requisition "
              "listed)".format(rstats["confirmed_by_front"]))
    if rstats["read_blocked"]:
        print("   retire guard: {} rows on boards that refused the read labelled read_blocked "
              "(recheck_due as blocked once unconfirmed for {} days)".format(
                  rstats["read_blocked"], lifecycle.POSTING_CONFIRM_DAYS))

    job_rows = list(lake.values())

    # Set-level hygiene runs over the WHOLE job lake, not just this run's rows,
    # because "is this company over its cap" and "is this a duplicate" are
    # questions about the set. Non-job records are pass-through rows and must
    # never receive job annotations or participate in job liveness.
    quality.annotate(job_rows, cap=COMPANY_CAP)
    if mark_dups:
        dstats = dedupe.mark_duplicates(job_rows, peers=peers)
        print("   duplicates marked: {} (twins on other shards' boards: {} of {} peer rows; "
              "postings of served programmes: {})".format(
                  dstats["total"], dstats.get("by_peer", 0), len(peers), dstats.get("by_programme", 0)))
    out = job_rows + passthrough

    os.makedirs(DATA, exist_ok=True)
    tmp = path + ".tmp"
    json.dump(out, open(tmp, "w"), indent=1)
    os.replace(tmp, path)  # atomic; never a half-written lake
    print("   lake: {} rows total, {} live, {} surfaced, {} newly dead".format(
        len(out), sum(1 for r in out if lifecycle.is_live_state(r)),
        sum(1 for r in out if r.get("surfaced")), disappeared))
    return out


def _write_jobs(rows: List[Dict], boards_read,
                attempted: Set[Tuple[str, str]] = None,
                registry_boards: Set[Tuple[str, str]] = None,
                failures: Dict[Tuple[str, str], str] = None,
                peers: List[Dict] = (),
                registry_domains: Dict[Tuple[str, str], str] = None,
                front_reads: Dict = None,
                blocked: Set[Tuple[str, str]] = None) -> List[Dict]:
    """Merge this run's public finds into jobs.json."""
    return _merge_store(OUT_JOBS, rows, boards_read, attempted,
                        registry_boards, mark_dups=True, failures=failures,
                        peers=peers, registry_domains=registry_domains,
                        front_reads=front_reads, blocked=blocked)


def _described_rows() -> Dict[str, Dict]:
    """What earlier detail reads found, by _key: the description of every lake row that
    has one, and the title and location of one whose own page stated them."""
    if not os.path.exists(OUT_JOBS):
        return {}
    try:
        return {_key(r): {k: r.get(k) for k in ("description", "title", "location", "page_read", "detail_read", "place_read")}
                for r in shards.read_rows(OUT_JOBS)
                if not r.get("record_type") and r.get("description")
                and r.get("platform") in DETAIL_PLATFORMS}
    except Exception:  # noqa: BLE001
        return {}


def _live_rows(paths) -> Dict[Tuple[str, str], int]:
    """Live postings per board of the SHARP_DROP_PLATFORMS across the job stores."""
    found: Dict[Tuple[str, str], Set[str]] = collections.defaultdict(set)
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            rows = shards.read_rows(path)
        except Exception:  # noqa: BLE001  (_merge_store rebuilds a corrupt store: nothing to close)
            continue
        for r in rows:
            if (not r.get("record_type") and r.get("platform") in SHARP_DROP_PLATFORMS
                    and lifecycle.is_live_state(r)):
                found[(r.get("platform"), r.get("token"))].add(_key(r))
    return {board: len(keys) for board, keys in found.items()}


def restore_detail(p, stored: Optional[Dict]) -> None:
    """A detail is read once; the listing alone says less. Give the posting back what its
    detail read found, so later runs judge it on the same facts."""
    if not stored:
        return
    if stored.get("detail_read"):  # the full text replaces the listing's short summary
        p.description, p.meta["detail_read"] = stored.get("description"), True
    p.description = p.description or stored.get("description")
    if stored.get("page_read"):
        p.title = stored.get("title") or p.title
        p.location = stored.get("location") or p.location
    if stored.get("place_read"):
        p.meta["place_read"] = True


def coverage(rows: List[Dict]) -> Dict:
    """Field coverage over live job rows (used by reports and the dry run)."""
    live = [r for r in rows if not r.get("record_type") and lifecycle.is_live_state(r)]
    n = len(live) or 1
    has = lambda k: round(100.0 * sum(1 for r in live if r.get(k) not in (None, "", [], {})) / n, 1)
    return {"live": len(live),
            **{k + "_pct": has(k) for k in (
                "description", "employment_type", "workplace", "salary_min",
                "posted_at", "deadline", "company_domain", "level", "team")},
            "duplicates": sum(1 for r in live if r.get("is_duplicate"))}


def _note_refusal(tier_state: Dict, entry: Dict, why) -> None:
    """Record a refused read (core.board_access) when the failure says the site refused us."""
    label = retire.blocked_label(why)
    if label:
        tiering.record_refusal(tier_state, entry["platform"], entry["token"], label)


def sweep(entries: List[Dict], workers: int = WORKERS,
          budget_seconds: float = None, shard: str = None, rotated_out: List[Dict] = ()) -> Dict:
    started = time.time()
    if budget_seconds is None:
        budget_seconds = SWEEP_BUDGET_MIN * 60
    pacer = pacing.configure(budget_seconds, wait_enabled=True)
    rows: List[Dict] = []
    hidden_rows: List[Dict] = []
    # board -> what its read covered (core.read_scope); only covered rows can close.
    boards_read: Dict[Tuple[str, str], frozenset] = {}
    # board -> why its read failed (retire.apply labels rows of a board that refused us).
    board_failures: Dict[Tuple[str, str], str] = {}
    # Tier history plus read access per board (core.board_access; seeded from the run log
    # for records saved before access was recorded).
    tier_state = board_access.load()
    entries, skipped_entries = tier_filter(entries, tier_state)
    skipped_tiers = collections.Counter(
        tiering.tier_for(tier_state["{}|{}".format(e.get("platform"), e.get("token"))])
        for e in skipped_entries)
    print("tiering: due={} skipped={} (hot={} warm={} cold={} dormant={}) dormant_total={}".format(
        len(entries), len(skipped_entries), skipped_tiers["hot"],
        skipped_tiers["warm"], skipped_tiers["cold"], skipped_tiers["dormant"],
        sum(1 for h in tier_state.values() if tiering.tier_for(h) == "dormant")))

    stats: Dict[str, Dict] = {"_total": {
        "boards": 0, "ok": 0, "empty": 0, "failed": 0, "truncated": 0,
        "postings": 0, "kept": 0, "detail_deferred": 0, "deferred": 0,
    }}
    fails: collections.Counter = collections.Counter()
    deferred: collections.Counter = collections.Counter()
    filtered_out: collections.Counter = collections.Counter()
    board_qualifying: Dict[Tuple[str, str], int] = collections.defaultdict(int)

    print("sweeping {} registry entries...".format(len(entries)))
    # Daily history (core.history): every posting a board listed, counted before any filter.
    tally = history.Tally()
    for e in list(skipped_entries) + list(rotated_out):
        tally.board(e, state=history.NOT_DUE)
    attempted = {(e["platform"], e["token"]) for e in entries}
    full_registry = load_registry()
    registry_boards = {(e.get("platform"), e.get("token")) for e in full_registry} or None
    registry_domains = {(e.get("platform"), e.get("token")): e["company_domain"]
                        for e in full_registry if e.get("company_domain")}
    # Served rows of the other job shards that carry a requisition (core.dedupe twins).
    peers = dedupe.load_peers(TWINS_DIR, shard) if shard else []
    # Served programmes of the category shards (core.dedupe programme twins): a job posting of one is hidden.
    peers += dedupe.load_peers(PROGRAMME_TWINS_DIR, None)
    # Reads of employer career sites published by the other shards (core.front_replace).
    front_reads = front_replace.by_board(front_replace.load(TWINS_DIR, shard)) if shard else {}
    # Reads of this shard's own career-site fronts, published for the other shards.
    own_front_reads: List[Dict] = []
    described = _described_rows() if any(
        e["platform"] in DETAIL_PLATFORMS for e in entries) else {}
    details = DetailAllowance(DETAIL_PER_BOARD, DETAIL_BUDGET_MIN * 60)
    live_before = _live_rows((OUT_JOBS, OUT_HIDDEN)) if any(
        e["platform"] in SHARP_DROP_PLATFORMS for e in entries) else {}

    def _fetch(entry: Dict):
        return list_board(entry["platform"], entry["token"])

    lanes = plan_lanes(entries, tier_state)
    print("lanes: {} ({} paced cluster(s)); budget: {}".format(
        len(lanes), sum(1 for k, _ in lanes if k),
        "{:.0f} min".format(budget_seconds / 60) if budget_seconds else "none"))
    done = 0
    for entry, r, why in pacing.run_lanes(
            lanes, _fetch, workers, pacer.may_start):
        done += 1
        s = stats["_total"]
        if why is None and is_deferred(r):
            why = r.error  # first request refused by the pacer: never read
        if why is not None:
            # Deferred: not read and not failed. Never enters boards_read,
            # never touches tier history; read on a later run.
            tally.board(entry, why=why)
            s["deferred"] += 1
            deferred[str(why)[:48]] += 1
            # A pacer that gave up on the cluster (bot challenge, 429s) labels the board's rows.
            board_failures[(entry["platform"], entry["token"])] = str(why)
            _note_refusal(tier_state, entry, why)
            continue
        board = (entry["platform"], entry["token"])
        s["boards"] += 1
        # What the read covered (core.read_scope): the whole board for a clean read,
        # the completely read scopes (countries) of a scoped read, else nothing. A
        # failed, partial or truncated read covers nothing, so it never closes a row;
        # a scoped read closes only rows inside the scopes it read completely.
        if not r.error and retire.sharp_drop(live_before.get(board, 0), r.count):
            r.truncated = True
            print("   sharp drop: {}:{} listed {} of {} live rows; closes nothing".format(
                board[0], board[1], r.count, live_before[board]))
        covered = r.coverage()
        if covered:
            boards_read[board] = covered
        tally.board(entry, result=r, covered=covered)
        if entry.get("fronts"):
            rec = front_replace.record("{}:{}".format(*board), entry["fronts"],
                                       datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                       frozenset() if r.extra.get("no_absence_evidence")
                                       else covered, r.postings)
            if rec:
                own_front_reads.append(rec)

        if r.error:
            s["failed"] += 1
            fails[r.error[:40]] += 1
            board_failures[board] = str(r.error)
            if not r.postings:
                _note_refusal(tier_state, entry, r.error)
            # Observed postings of a failed or partial read are still retained and
            # classified; only absence/closure requires a complete read.
            if not r.postings:
                continue

        if r.truncated:
            s["truncated"] += 1
        if r.count == 0:
            s["empty"] += 1
            tiering.record_sweep(tier_state, entry["platform"], entry["token"],
                                  qualifying_count=0,
                                  clean=not (r.error or r.truncated))
            continue
        if not r.error:
            s["ok"] += 1
        s["postings"] += r.count

        kept_this_board = 0
        doms = collections.Counter(
            p.meta.get("company_domain") for p in r.postings
            if p.meta.get("company_domain"))
        board_extra = dict(r.extra)
        if doms and not board_extra.get("company_domain"):
            board_extra["company_domain"] = doms.most_common(1)[0][0]
        india_source = entry["platform"] in INDIA_SOURCE_PLATFORMS
        for p in r.postings:
            def _judge():
                # A senior title the job-level rollout serves (core.job_scope; off by default).
                senior = (filters.stage_of(p.title) == "senior"
                          and job_scope.admits_title(p.title, p.meta.get("employment_type")))
                return senior, filters.classify(
                    p.title, p.location,
                    india_source=india_source or filters.india_hint(
                        p.platform, p.url, p.meta.get("company_domain")),
                    keep_senior=senior)

            restore_detail(p, described.get(_key({"url": p.url})))
            title_senior, v = _judge()
            # Detail reads stay for early-career candidates: a senior title never spends them,
            # except where only the page states the title (SuccessFactors sitemaps).
            if v.keep and wants_detail(p) and (not title_senior or p.platform == "successfactors"):
                if details.allows(board):
                    det = details.read(board, p)
                    p.description = det.pop("description", None) or p.description
                    title, location = det.pop("title", None), det.pop("location", None)
                    if title:
                        p.title, p.location = title, location or p.location
                        p.meta["page_read"] = True
                    p.meta.update({k: x for k, x in det.items() if k in META_KEYS})
                    refinish_meta(p)
                    if title:
                        title_senior, v = _judge()
                else:
                    s["detail_deferred"] += 1
            resolution = filters.resolve_stage(v.stage, p.description, p.title)
            tally.posting(entry, p, v, resolution)
            gates_found, gates_missing = filters.gates_of(
                resolution, v.stage, p.title)
            if not v.keep:
                reason = filters.canonical_reason(v.reason)
                filtered_out[reason] += 1
                hidden_rows.append({
                    "platform": p.platform,
                    "token": p.token,
                    "job_id": p.job_id,
                    "title": p.title,
                    "url": p.url,
                    "location": p.location,
                    "company_name": (jobmeta.real_company(p.company) or jobmeta.real_company(entry.get("company")) or None),
                    "segment": entry.get("segment"),
                    "stage": v.stage,
                    "stage_title": v.stage,
                    "stage_resolved": resolution.stage_resolved,
                    "technical": v.technical,
                    "discipline": v.discipline,
                    "is_internship": v.is_internship,
                    "location_bucket": v.bucket,
                    "experience_min": resolution.experience_min,
                    "experience_max": resolution.experience_max,
                    "experience_conflict": resolution.experience_conflict,
                    "batch_years": resolution.batch_years,
                    "degree_required": resolution.degree_required,
                    "enrolled_required": resolution.enrolled_required,
                    "eligibility_evidence": resolution.evidence,
                    "gates_found": gates_found,
                    "gates_missing": gates_missing,
                    "eligibility_status": filters.ELIG_HIDDEN,
                    "hidden_reason": reason,
                    "source_mechanism": "board",
                    **_scope_fields(p),
                    **({"company_domain": entry.get("company_domain")}
                       if entry.get("company_domain") else {}),
                })
                continue
            rm = _row_meta(p, entry, board_extra, v.bucket, v.is_internship)
            gate = _gate_reason(p, entry, rm)
            if gate:
                filtered_out[gate] += 1
                hidden_rows.append({
                    "platform": p.platform, "token": p.token,
                    "job_id": p.job_id, "title": p.title, "url": p.url,
                    "location": p.location,
                    "company_name": (jobmeta.real_company(p.company) or jobmeta.real_company(entry.get("company")) or None),
                    "segment": entry.get("segment"), "stage": v.stage,
                    "stage_title": v.stage, "technical": v.technical,
                    "discipline": v.discipline,
                    "is_internship": v.is_internship,
                    "location_bucket": v.bucket,
                    "eligibility_status": filters.ELIG_HIDDEN,
                    "hidden_reason": gate, "source_mechanism": "board",
                    **_scope_fields(p),
                })
                continue
            # A row the rollout serves is not hidden for seniority (the serving rule decides).
            row_hidden_reason = filters.hidden_reason(
                "unknown" if title_senior else resolution.stage_resolved, v.bucket, v.technical,
                None if title_senior else resolution.experience_min, v.discipline, v.is_internship)
            row_eligibility_status = filters.eligibility_status(
                row_hidden_reason, gates_found)
            s["kept"] += 1
            kept_this_board += 1
            if not rm.get("level"):
                _lv = filters.infer_level(
                    p.title, p.description, resolution.experience_min,
                    resolution.experience_max, resolution.experience_conflict,
                    rm.get("employment_type") or ("internship" if v.is_internship else None))
                if _lv:
                    rm["level"] = _lv
            rows.append({
                "platform": p.platform,
                "token": p.token,
                "job_id": p.job_id,
                "title": p.title,
                "location": p.location,
                "url": p.url,
                "posted_on": p.posted_on,
                # Not kept for senior titles: nothing serves it, and it would swell the shard.
                "description": None if title_senior else p.description,
                **({"title_senior": True} if title_senior else {}),
                "company_name": (jobmeta.real_company(p.company)
                                 or jobmeta.real_company(entry.get("company")) or None),
                "segment": entry.get("segment"),
                "stage": v.stage,
                "stage_title": v.stage,
                "stage_resolved": resolution.stage_resolved,
                "experience_min": resolution.experience_min,
                "experience_max": resolution.experience_max,
                "experience_conflict": resolution.experience_conflict,
                "batch_years": resolution.batch_years,
                "degree_required": resolution.degree_required,
                "enrolled_required": resolution.enrolled_required,
                "eligibility_evidence": resolution.evidence,
                "gates_found": gates_found,
                "gates_missing": gates_missing,
                "eligibility_status": row_eligibility_status,
                "hidden_reason": row_hidden_reason,
                "technical": v.technical,
                "discipline": v.discipline,
                "needs_description": v.needs_description,
                "is_internship": bool(v.is_internship
                                      or rm.get("employment_type") == "internship"),
                "location_bucket": v.bucket,
                "source_mechanism": "board",
                **_scope_fields(p),
                **rm,
            })
        board_qualifying[board] += kept_this_board
        tiering.record_sweep(tier_state, entry["platform"], entry["token"],
                              qualifying_count=kept_this_board,
                              clean=not (r.error or r.truncated))
        if done % 5 == 0 or done == len(entries):
            print("   {}/{}  postings={}  kept={}".format(
                done, len(entries), s["postings"], s["kept"]))

    blocked = board_access.blocked_boards(tier_state)
    unique = _write_jobs(rows, boards_read, attempted, registry_boards, failures=board_failures,
                         peers=peers, registry_domains=registry_domains,
                         front_reads=front_reads, blocked=blocked)
    unique_hidden = _merge_store(OUT_HIDDEN, hidden_rows, boards_read,
                                 attempted, registry_boards, failures=board_failures,
                                 registry_domains=registry_domains,
                                 front_reads=front_reads, blocked=blocked)
    # FRONT_READS_PATH under this sweep's data root (tests point DATA elsewhere).
    front_replace.save_pending(os.path.join(DATA, os.path.relpath(FRONT_READS_PATH, DATA_ROOT)),
                               own_front_reads)
    store_reconciled = _reconcile_jobs_with_hidden(
        hidden_rows, jobs_path=OUT_JOBS, jobs_rows=unique)
    tiering.save_tier_state(tier_state)
    history_files.save_boards(tally, shard or "all", datetime.now(timezone.utc),
                              os.path.join(DATA, "lake", "history"))

    job_rows = [r for r in unique if r.get("record_type") is None]
    report = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seconds": round(time.time() - started, 1),
        "entries_swept": len(entries),
        "tier_skipped": len(skipped_entries),
        "board_access": dict(collections.Counter(
            board_access.state(tier_state["{}|{}".format(e["platform"], e["token"])])
            if "{}|{}".format(e["platform"], e["token"]) in tier_state else board_access.UNKNOWN
            for e in entries + skipped_entries)),
        "front_reads": len(own_front_reads),
        front_replace.NOT_ON_EMPLOYER_SITE: sum(
            1 for r in unique if lifecycle.reason(r) == front_replace.NOT_ON_EMPLOYER_SITE),
        "boards_read_ok": len(boards_read),
        "totals": stats["_total"],
        "failure_modes": dict(fails.most_common(10)),
        "deferred": dict(deferred.most_common(10)),
        "pacing": pacer.report(),
        "kept_total": len(job_rows),
        "store_reconciled": store_reconciled,
        "by_stage": dict(collections.Counter(r.get("stage", "unknown") for r in job_rows)),
        "by_bucket": dict(collections.Counter(r.get("location_bucket", "unknown") for r in job_rows)),
        "technical": sum(1 for r in job_rows if r.get("technical") is True),
        "non_technical": sum(1 for r in job_rows if r.get("technical") is False),
        "unclassified": sum(1 for r in job_rows if r.get("technical") is None),
        "filtered_out": {
            "total": sum(filtered_out.values()),
            "by_reason": dict(filtered_out),
        },
        "hidden": {
            "total": sum(1 for r in job_rows if r.get("hidden_reason") is not None),
            "by_reason": dict(collections.Counter(
                r.get("hidden_reason", None) for r in job_rows
                if r.get("hidden_reason") is not None)),
        },
        "visible_total": sum(1 for r in job_rows
                              if r.get("hidden_reason") is None),
        "by_stage_resolved": dict(collections.Counter(
            r.get("stage_resolved", "unknown") for r in job_rows)),
        "stage_resolved_changed": sum(
            1 for r in job_rows if r.get("stage_resolved") != r.get("stage")),
        "experience_stated": sum(
            1 for r in job_rows if r.get("experience_min") is not None),
        "experience_conflicts": sum(
            1 for r in job_rows if r.get("experience_conflict") is True),
        "by_eligibility_status": dict(collections.Counter(
            r.get("eligibility_status", "unknown") for r in job_rows)),
        "worth_checking_total": sum(
            1 for r in job_rows
            if r.get("eligibility_status") == filters.ELIG_RULES_UNCLEAR),
    }

    india = [r for r in job_rows
             if r.get("location_bucket") in (filters.INDIA_LOCATED, filters.INDIA_REMOTE)]
    report["india_early_career"] = len(india)
    report["india_early_career_technical"] = sum(
        1 for r in india if r.get("technical") is True)
    report["quality"] = quality.report(unique)
    report["coverage"] = coverage(job_rows)

    os.makedirs(DATA, exist_ok=True)
    with open(OUT_RUNS, "a") as fh:
        fh.write(json.dumps(report) + "\n")
    return report


def main() -> None:
    args = sys.argv[1:]
    segment = None
    if "--segment" in args:
        segment = args[args.index("--segment") + 1]
    shard = None
    if "--shard" in args:
        shard = args[args.index("--shard") + 1]

    # Bare positional arguments are platform names; the segment value is not
    # itself a positional platform argument.
    positional = [
        arg for i, arg in enumerate(args)
        if not arg.startswith("--")
        and (i == 0 or args[i - 1] not in ("--segment", "--shard"))
    ]
    all_entries = load_registry()
    valid_platforms = sorted({r.get("platform") for r in all_entries
                               if r.get("platform")})
    if positional:
        invalid = sorted(set(positional) - set(valid_platforms))
        if invalid:
            print("unknown platform(s): {}\nvalid platforms: {}".format(
                ", ".join(invalid), ", ".join(valid_platforms) or "(none)"),
                file=sys.stderr)
            sys.exit(2)

    entries = load_registry(segment)
    if positional:
        entries = [r for r in entries if r.get("platform") in positional]
    if shard:
        from core import shards as _shards
        if not _shards.is_job_shard(shard):
            print("unknown job shard {!r}; valid: {}".format(
                shard, ", ".join(_shards.JOB_SHARDS)), file=sys.stderr)
            sys.exit(2)
        entries = [r for r in entries
                   if _shards.job_shard_of_platform(r.get("platform")) == shard]
    if LIMIT:
        entries = entries[:LIMIT]
    max_boards = int(os.environ.get("LAKE_MAX_BOARDS", "0"))
    rotated_out: List[Dict] = []
    if max_boards:
        n = len(entries)
        selected = rotate_boards(entries, max_boards,
                                 datetime.now(timezone.utc).toordinal())
        chosen = {id(e) for e in selected}
        rotated_out = [e for e in entries if id(e) not in chosen]
        entries = selected
        if len(entries) < n:
            print("rotation: sweeping {} of {} boards this run".format(len(entries), n))

    if not entries and shard:
        # Maintenance run: no boards for this shard, but the guard still
        # retires orphaned rows and re-marks duplicates.
        print("shard {}: no registry boards; maintenance pass only".format(shard))
    elif not entries:
        print("data/operations/registry.json has no entries{} — nothing to sweep. "
              "Run resolve_companies.py first.".format(
                  " for segment={}".format(segment) if segment else ""))
        sys.exit(1)

    rep = sweep(entries, shard=shard, rotated_out=rotated_out)

    print("\n" + "=" * 72)
    print("SWEEP REPORT   {}   ({}s)".format(rep["ts"], rep["seconds"]))
    print("=" * 72)
    t = rep["totals"]
    print("boards: {}  ok={} empty={} failed={} truncated={}".format(
        t["boards"], t["ok"], t["empty"], t["failed"], t["truncated"]))
    print("postings seen : {}".format(t["postings"]))
    print("kept (pre-dedupe) : {}".format(t["kept"]))
    print("boards read without error (liveness-eligible) : {}".format(
        rep["boards_read_ok"]))

    print("\nearly-career kept (deduped) : {}".format(rep["kept_total"]))
    print("  by stage                  : {}".format(rep["by_stage"]))
    print("  by location bucket        : {}".format(rep["by_bucket"]))
    print("  technical / non / unknown : {} / {} / {}".format(
        rep["technical"], rep["non_technical"], rep["unclassified"]))
    print("  india early-career         : {}  (technical: {})".format(
        rep["india_early_career"], rep["india_early_career_technical"]))

    if rep["failure_modes"]:
        print("\nfailure modes:")
        for k, n in rep["failure_modes"].items():
            print("  {:<40} {}".format(k, n))
    if rep.get("deferred"):
        print("\ndeferred (not read this run, not failed; first in line next run): {}".format(
            t.get("deferred", 0)))
        for k, n in rep["deferred"].items():
            print("  {:<48} {}".format(k, n))
    if rep.get("pacing"):
        print("\npaced clusters:")
        for k, c in rep["pacing"].items():
            print("  {:<26} {:<9} {:<20} req={} 429={} challenge={} waited={}s retry_after={}".format(
                k, c["state"], c["reason"] or "-", c["requests"], c["rate_limited"],
                c["challenged"], c["waited_s"], c["retry_after_s"] or "-"))

    q = rep["quality"]
    print("\nhygiene (flagged, never deleted)")
    print("  staffing agencies         : -{}".format(q["removed_recruiter"]))
    print("  duplicate titles          : -{}".format(q["removed_duplicate"]))
    print("  over per-company cap      : -{}".format(q["removed_over_cap"]))
    print("  stale (>{} days)          : -{}".format(
        quality.STALE_DAYS, q.get("removed_stale", 0)))
    print("  pay-to-intern             : -{}".format(q.get("removed_pay_to_intern", 0)))
    print("  surfaced                  : {} rows across {} companies".format(
        q["surfaced"], q["companies_surfaced"]))


if __name__ == "__main__":
    main()
