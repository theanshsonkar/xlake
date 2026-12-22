"""Duplicate marking for job rows. Never changes ids and never deletes rows.

Two postings are the same opportunity when they share a canonical URL; or the
same employer and the same requisition (on a platform whose job id is the
employer's requisition number, shared by all of its career sites, and the posting
URL carries it); or the same employer, normalised title and normalised location.
Distinct requisitions with different titles or locations are never merged. A posting URL with a
platform-wide posting id (``GLOBAL_POSTING_IDS``: Workable shortcode, Lever/Ashby UUID, Greenhouse job id) is
one posting whichever account path or shard lists it (``posting_key``).

The employer is the company_domain, else the board-derived key of the employer's
tenant: a Workday token ``host|tenant|site`` and an Oracle token ``host|site``
name one career site of one employer, so the site part is dropped
(``EMPLOYER_TOKEN_PARTS``) and Salesforce's two Workday sites are one employer.

The requisition is the row's own ``requisition`` (set by adapters whose data names
the employer's requisition: Eightfold ``atsJobId``, Phenom ``reqId``), else the job id
on a platform whose job id is one. With the employer's company_domain on both rows,
the same requisition on two platforms (a Workday board and the employer's own
Eightfold or Phenom career site) is one posting.

The winner keeps serving: a company board before an aggregator listing, then a live
row before a pending (listed / recheck_due) one, then the freshest. The others get
``is_duplicate=True`` and ``duplicate_of=<winner url>`` and are not published.
Marking is recomputed from scratch every run, so a duplicate whose twin disappears is
un-marked automatically.

Job shards are swept by separate legs, so twins on two platforms sit in two shards.
Each shard publishes a small twin index (``twin_index``: the requisition key and the
ranking facts of its served rows; ``data/lake/twins/<shard>.json``) and the sweep of
another shard passes those records as ``peers``: a peer never changes, but a local
row loses to a peer that ranks higher (the live Eightfold row hides its stale Workday
twin in the workday shard, and the Eightfold row is kept in its own shard). An index
older than ``PEER_MAX_AGE_DAYS`` is not used.

A programme posted as a job is one opportunity: each programme category shard publishes a programme twin
index (``programme_twin_index``: name, organiser and host of its served programmes;
``data/lake/programme_twins/<category>.json``, written by that category's run) and the sweep passes its
records with the job peers. A job row is hidden as a duplicate of the programme (``duplicate_of`` = the
programme's page) when its employer is the programme's organiser or host and its title is the programme's
name plus programme nouns and edition words only (``programme_twin``): "2027 National Hearst Journalism
Fellowship Program" at Hearst is the Hearst Journalism Fellowship on hearstfellowships.com; "Fellowship
Program Manager" is a job.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence

from core import aggregators, jobmeta, lifecycle, name_match, quality, roles

# Leading ``|`` parts of a board token that name the employer's tenant; the parts
# after them name one of its career sites (adapters.boards token shapes).
EMPLOYER_TOKEN_PARTS = {"workday": 2, "oracle": 1}
# Platforms whose job id is the employer's requisition number, the same on every
# career site of the tenant (Workday "JR366655", Oracle requisition Id).
REQUISITION_PLATFORMS = frozenset(EMPLOYER_TOKEN_PARTS)
# A peer shard's twin index older than this is stale evidence and is not used.
PEER_MAX_AGE_DAYS = 3


def _loc_key(r: Dict) -> str:
    # A Workday "2 Locations" posting is keyed by the primary location its own URL names
    # too, so two multi-location postings in different cities stay two rows.
    loc = str(r.get("location") or "")
    primary = roles.listed_location(loc, r.get("url"))
    if primary != loc:
        loc = loc + " " + primary
    return re.sub(r"[^a-z0-9]+", " ", loc.lower()).strip()


def _company_key(r: Dict) -> str:
    dom = (r.get("company_domain") or "").lower()
    if dom:
        return "d:" + dom
    platform, token = str(r.get("platform") or ""), str(r.get("token") or "")
    parts = EMPLOYER_TOKEN_PARTS.get(platform)
    if parts and token.count("|") >= parts:
        return "t:{}:{}".format(platform, "|".join(token.lower().split("|")[:parts]))
    return "c:" + str(r.get("company") or quality.company_key(platform, token))


def _requisition(r: Dict) -> str:
    """The employer's requisition number: the row's own ``requisition`` (named by the
    career site's data), else the job id on platforms where the job id is one, and only
    when the posting's own URL carries it (a Workday job id read from a label such as
    "Spotlight Job" is not a requisition)."""
    explicit = str(r.get("requisition") or "").strip().lower()
    if explicit:
        return explicit
    if r.get("platform") not in REQUISITION_PLATFORMS:
        return ""
    req = str(r.get("job_id") or "").strip().lower()
    url = str(r.get("url") or "").lower()
    return req if req and re.search(r"(?<![a-z0-9])" + re.escape(req) + r"(?![a-z0-9])", url) else ""


requisition_of = _requisition

# ATS posting URLs whose id names one posting on the whole platform, whichever account or URL form shows it
# (``apply.workable.com/j/71AEBBCADE`` and ``apply.workable.com/bask-health-1/j/71AEBBCADE/``): the same id is
# the same posting, with no employer needed. (platform, host pattern, path/query pattern with the id as group 1).
GLOBAL_POSTING_IDS = (
    ("workable", re.compile(r"^apply\.workable\.com$"), re.compile(r"^/(?:[^/]+/)?j/([0-9a-f]{8,12})(?:/|$)", re.I)),
    ("lever", re.compile(r"^jobs\.(?:eu\.)?lever\.co$"),
     re.compile(r"^/[^/]+/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)", re.I)),
    ("ashby", re.compile(r"^jobs\.ashbyhq\.com$"),
     re.compile(r"^/[^/]+/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)", re.I)),
    ("greenhouse", re.compile(r"^(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io$"),
     re.compile(r"^/[^/]+/jobs/(\d{5,})(?:/|$)")),
)


def posting_key(r: Dict) -> Optional[tuple]:
    """("p:<platform>", id) when the row's URL is an ATS posting URL with a platform-wide posting id
    (``GLOBAL_POSTING_IDS``), else None."""
    url = str(r.get("url") or "").strip()
    m = re.match(r"^https?://([^/?#]+)([^?#]*)", url, re.I)
    if not m:
        return None
    host, path = m.group(1).lower(), m.group(2)
    for platform, host_rx, path_rx in GLOBAL_POSTING_IDS:
        found = host_rx.match(host) and path_rx.match(path)
        if found:
            return ("p:" + platform, found.group(1).lower())
    return None


def requisition_key(r: Dict) -> Optional[tuple]:
    """(employer, requisition) of a row, None without a requisition."""
    req = _requisition(r)
    return (_company_key(r), req) if req else None


def _own_board(r: Dict) -> bool:
    """Read from the employer's own board, not taken from a published list of postings (whose link is
    official, but which states no pay, text or requirements). Works on a row and on a peer record."""
    return not str(r.get("platform") or "").endswith("-list")


def _rank(r: Dict, incumbent: bool) -> tuple:
    """Ranking facts of a row (a peer record stores them as ``rank``). A company board
    beats an aggregator listing; a live row beats a pending (listed / recheck_due) twin;
    the employer's own board beats a list's copy of the posting (``_own_board``);
    then a blocked board's row the employer's careers site confirms (``core.front_replace``:
    it keeps its id), then the row already serving (``incumbent``: marked not-duplicate by the last run)
    keeps serving, so a recount never swaps served rows for equal twins; then the
    freshest; the URL last, so two shards ranking new twins always agree."""
    return (not aggregators.is_aggregator_url(r.get("url") or ""), lifecycle.is_live_state(r),
            _own_board(r), 2 if r.get("confirmed_by_front") else int(bool(incumbent)),
            r.get("last_seen") or "", r.get("posted_at") or r.get("posted_on") or "",
            r.get("first_seen") or "", r.get("url") or "")


def _peer_rank(p: Dict) -> tuple:
    """A peer's stored rank; an index written before incumbency (6 facts) is a served row, and one
    written before ``_own_board`` (7 facts) says it by its platform."""
    rank = list(p["rank"])
    if len(rank) == 6:
        rank.insert(2, True)
    if len(rank) == 7:
        rank.insert(2, _own_board(p))
    return tuple(rank)


def _eligible(r: Dict) -> bool:
    """Served candidates: live, listed or recheck_due (all are served, so all are deduped)."""
    return not r.get("record_type") and lifecycle.is_active(r)


def mark_duplicates(rows: Iterable[Dict], peers: Sequence[Dict] = ()) -> Dict[str, int]:
    """Mark duplicates among ``rows``. ``peers``: twin-index records of other shards
    (``twin_index``), compared by requisition only and never marked."""
    rows = [r for r in rows if not r.get("record_type")]
    # Serving now: marked not-duplicate by the last run (a row never marked is new).
    incumbent = {id(r) for r in rows if r.get("is_duplicate") is False}
    for r in rows:
        r["is_duplicate"] = False
        r["duplicate_of"] = None
    live = [r for r in rows if _eligible(r)]

    def _freshness(r: Dict) -> tuple:
        return _peer_rank(r) if r.get("_peer") else _rank(r, id(r) in incumbent)

    peer_rows = [dict(p, _peer=True, is_duplicate=False) for p in peers
                 if isinstance(p, dict) and p.get("key") and p.get("rank")]

    by_peer = [0]

    def collapse(keyfn, with_peers=False) -> int:
        groups: Dict[object, List[Dict]] = {}
        for r in live + (peer_rows if with_peers else []):
            if r["is_duplicate"]:
                continue
            k = keyfn(r)
            if k is not None:
                groups.setdefault(k, []).append(r)
        n = 0
        for g in groups.values():
            if len(g) < 2:
                continue
            g.sort(key=_freshness, reverse=True)
            win = g[0]
            for loser in g[1:]:
                if loser.get("_peer"):
                    continue  # another shard's row: that shard marks it
                loser["is_duplicate"] = True
                loser["duplicate_of"] = win.get("url") or win.get("job_id")
                n += 1
                if win.get("_peer"):
                    by_peer[0] += 1
        return n

    by_url = collapse(lambda r: jobmeta.canonical_url(r.get("url")) or None)
    by_req = collapse(lambda r: tuple(r["key"]) if r.get("_peer") else requisition_key(r),
                      with_peers=True)
    by_req += collapse(lambda r: tuple(r["key"]) if r.get("_peer") else posting_key(r), with_peers=True)
    by_text = collapse(lambda r: (
        _company_key(r),
        r.get("title_norm") or quality.normalise_title(r.get("title", "")),
        _loc_key(r)) if (r.get("title") or "").strip() else None)
    by_programme = 0
    programmes = programme_lookup(p for p in peers if isinstance(p, dict) and p.get("kind") == PROGRAMME_KIND)
    for r in live:
        twin = None if r["is_duplicate"] else programme_twin(r, programmes)
        if twin:
            r["is_duplicate"] = True
            r["duplicate_of"] = twin.get("url")
            by_programme += 1
    return {"by_url": by_url, "by_requisition": by_req, "by_company_title_location": by_text,
            "by_peer": by_peer[0], "by_programme": by_programme,
            "total": by_url + by_req + by_text + by_programme}


def twin_index(rows: Iterable[Dict], now: Optional[str] = None) -> Dict:
    """This shard's twin index: the requisition key and ranking facts of every served
    candidate with a requisition (rows already marked duplicate are left out)."""
    out = []
    for r in rows:
        if not isinstance(r, dict) or not _eligible(r) or r.get("is_duplicate") is True:
            continue
        key = requisition_key(r)
        keys = [key] if key and key[0].startswith("d:") else []  # only an employer domain links two platforms
        keys += [k for k in (posting_key(r),) if k]  # a platform-wide posting id links any two shards
        for k in keys:
            out.append({"key": list(k), "url": r.get("url"), "platform": r.get("platform"),
                        "rank": list(_rank(r, True))})
    return {"generated_at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "rows": out}


def load_peers(twins_dir: str, own: Optional[str], now: Optional[datetime] = None) -> List[Dict]:
    """Twin-index records of every other shard in ``twins_dir`` (``<shard>.json``), fresh
    ones only (``PEER_MAX_AGE_DAYS``). A missing directory or unreadable file adds none."""
    now = now or datetime.now(timezone.utc)
    out: List[Dict] = []
    if not os.path.isdir(twins_dir):
        return out
    for name in sorted(os.listdir(twins_dir)):
        if not name.endswith(".json") or name[:-5] == own:
            continue
        try:
            with open(os.path.join(twins_dir, name), encoding="utf-8") as fh:
                idx = json.load(fh)
            made = datetime.fromisoformat(str(idx.get("generated_at")).replace("Z", "+00:00"))
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        if made.tzinfo is None:
            made = made.replace(tzinfo=timezone.utc)
        if now - made > timedelta(days=PEER_MAX_AGE_DAYS):
            continue
        out.extend(r for r in idx.get("rows") or [] if isinstance(r, dict))
    return out


# --- Programme twins: a programme of a category shard also posted as a job ------------------------------
PROGRAMME_KIND = "programme"
# Words that make a job title a programme's name: the job's title must hold one of them.
PROGRAMME_NOUNS = frozenset(("fellowship", "scholarship", "program", "programme"))
# Edition words a posting adds to a programme's name ("2027 National ... Program", "Summer ... Fellowship");
# years are already dropped by ``name_match.name_words``.
EDITION_WORDS = frozenset(("national", "annual", "summer", "winter", "spring", "fall", "autumn", "cohort",
                           "class", "edition"))


def _name_core(text: object) -> tuple:
    """(core words, programme nouns) of a name: its ``name_match.name_words`` without programme nouns and
    edition words, and the programme nouns it holds ("programme" counted as "program")."""
    words = name_match.name_words(text)
    nouns = {"program" if w == "programme" else w for w in words if w in PROGRAMME_NOUNS}
    core = frozenset(w for w in words if w not in PROGRAMME_NOUNS and w not in EDITION_WORDS)
    return core, frozenset(nouns)


def programme_twin_index(records: Iterable[Dict], now: Optional[str] = None) -> Dict:
    """A programme shard's twin index. ``records``: its served programmes as ``{name, org, host, url, id}``
    (``org`` the served organiser or empty, ``host`` the official page's host); kept only when the name
    has at least one core word and a programme noun, so a bare organisation name never matches a job."""
    out = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        core, nouns = _name_core(rec.get("name"))
        if not core or not nouns or not rec.get("url"):
            continue
        out.append({"kind": PROGRAMME_KIND, "name": rec.get("name"), "org": rec.get("org") or None,
                    "host": (rec.get("host") or "").lower() or None, "url": rec.get("url"), "id": rec.get("id")})
    return {"generated_at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"), "rows": out}


def programme_lookup(records: Iterable[Dict]) -> Dict[frozenset, List[Dict]]:
    """Programme twin records by the core words of their name."""
    out: Dict[frozenset, List[Dict]] = {}
    for rec in records:
        core, nouns = _name_core(rec.get("name"))
        if core and nouns:
            out.setdefault(core, []).append(rec)
    return out


def _employer_runs(job: Dict, rec: Dict) -> bool:
    """The job's employer is the programme's organiser or host: the same registrable domain, the same
    organiser name, or a programme host named for the employer ("hearstfellowships.com" for Hearst: the
    host's name is the employer's name followed by nothing or one programme noun)."""
    host = jobmeta.registrable_domain(rec.get("host") or "") or ""
    dom = jobmeta.registrable_domain(str(job.get("company_domain") or "")) or ""
    if host and dom and host == dom:
        return True
    company = name_match.name_words(job.get("company_name") or job.get("company") or "")
    if not company:
        return False
    if rec.get("org") and tuple(company) == tuple(name_match.name_words(rec["org"])):
        return True
    label = host.split(".")[0] if host else ""
    joined = "".join(company)
    if not label or not joined or not label.startswith(joined):
        return False
    rest = label[len(joined):]
    return rest == "" or (rest[:-1] if rest.endswith("s") else rest) in PROGRAMME_NOUNS


def programme_twin(job: Dict, programmes: Dict[frozenset, List[Dict]]) -> Optional[Dict]:
    """The programme record (``programme_lookup``) a job row is a posting of, else None: the job title's
    core words are the programme name's, the title names a programme noun the name names too (or the name
    says only "program"), and the employer runs the programme (``_employer_runs``)."""
    if not programmes:
        return None
    core, nouns = _name_core(job.get("title"))
    if not core or not nouns:
        return None
    for rec in programmes.get(core, ()):
        _, rec_nouns = _name_core(rec.get("name"))
        if not (rec_nouns & nouns or rec_nouns <= {"program"}):
            continue
        if _employer_runs(job, rec):
            return rec
    return None
