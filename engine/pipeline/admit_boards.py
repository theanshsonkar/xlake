#!/usr/bin/env python3
"""admit_boards.py

Platform-generic admission bridge: turn cached ATS board leads
(engine/data/raw/discovery-cache/boards_<platform>.json) into verified,
screened, ready-to-admit registry entries.

Standalone (own cadence) - NOT wired into the daily sweep.
Dry-run by DEFAULT: reports everything, writes nothing. Pass --write to persist.

Reuses adapters.boards.list_board for verification; no new collection logic.
Platforms can be checked side by side (--workers); the boards of one platform are
always checked one after another. Check results are remembered (core.board_checks).
Add a platform in ONE line: add it to PLATFORM_POLICY (and optionally EVIDENCE_URL).
"""
import argparse
import collections
import datetime
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Optional

_ENGINE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ENGINE_ROOT not in sys.path:
    sys.path.insert(0, _ENGINE_ROOT)

from adapters import boards as _boards  # noqa: E402
from adapters.boards import list_board  # noqa: E402
from core import board_checks, job_scope, jobmeta, roles  # noqa: E402
from pipeline import board_names  # noqa: E402

PLATFORM_POLICY = {
    "keka": "admit",
    "greenhouse": "admit",
    "workable": "admit",
    "zohorecruit": "admit",
    "darwinbox": "admit",
    # adapters exist in adapters.boards; sweep legs: lever/ashby have their own,
    # workday has its own, smartrecruiters/recruitee are read by the "other" leg
    "workday": "admit",
    "ashby": "admit",
    "lever": "admit",
    "smartrecruiters": "admit",
    "recruitee": "admit",
    # Found on company careers pages by the resolver (company-list discovery);
    # common for large employers' India centres. Read by the sweep "other" leg.
    "successfactors": "admit",
    "eightfold": "admit",
    # Employer-run Phenom careers sites (careers.statestreet.com), found by the
    # resolver; read country-filtered by the sweep "other" leg. A site that fronts
    # an already-registered board is not admitted while that board is readable, and is
    # admitted in its place when the board blocks us (see run_admission).
    "phenom": "admit",
    # Kula boards on careers.kula.ai (many India tech employers), read from the
    # server-rendered board page by the sweep "other" leg.
    "kula": "admit",
    # Oracle Recruiting Cloud candidate sites (one pod host per employer), found by
    # the resolver on company careers pages; read by the sweep "other" leg.
    "oracle": "admit",
    # Each employer's own board feed, read by the sweep "other" leg.
    "gem": "admit",
    "breezy": "admit",
    "teamtailor": "admit",
}

EVIDENCE_URL = {
    "greenhouse": "job-boards.greenhouse.io/{token}",
    "keka": "{token}.keka.com",
    "workable": "apply.workable.com/{token}",
    "zohorecruit": "https://{zoho_host}/jobs/Careers",
    "darwinbox": "https://{token}.darwinbox.in",
    "lever": "jobs.lever.co/{token}",
    "ashby": "jobs.ashbyhq.com/{token}",
    "smartrecruiters": "jobs.smartrecruiters.com/{token}",
    "recruitee": "{token}.recruitee.com",
    "phenom": "{phenom_site}",
    "kula": "careers.kula.ai/{token}",
    "oracle": "{oracle_site}",
    "gem": "jobs.gem.com/{token}",
    "breezy": "{token}.breezy.hr",
    "teamtailor": "https://{token}/jobs",
}

DEFAULT_MAX_ADMIT = 300
# Stop checking a platform after this many consecutive blocked/read_failed
# results in one run (it is likely throttled or broken); the rest are deferred.
MAX_CONSECUTIVE_FAILURES = 5  # per service (see service_key)

# Outcome classes of one board check.
ADMITTED, VERIFIED, EMPTY, DEAD = "admitted", "verified", "empty", "dead"
BLOCKED, READ_FAILED = "blocked", "read_failed"
_DEAD_STATUSES = (404, 410)
_DEAD_ERRORS = frozenset({"http_404", "http_410", "invalid_token"})
_BLOCKED_STATUSES = (401, 403, 429)
# A refusal that is about one board only (the company made its careers page
# private), not about the service: blocked, but it does not count toward the
# failure streak that stops a platform, so one private Keka page does not
# defer the healthy boards behind it.
BOARD_ONLY_REFUSALS = frozenset({"careers_private"})
_BLOCKED_ERRORS = frozenset({
    "platform_robots_disallowed", "unsupported_platform", "rate_limited_429",
    "rate_limited_backoff", "http_401", "http_403", "http_429",
})


def classify_check(res):
    """Outcome class of one list_board result: empty | dead | blocked |
    read_failed | ok (read fine; the caller decides verified/admitted).
    Only a definite not-found is dead: we may not read a blocked board, and a
    failed read says nothing about whether the board exists."""
    error = getattr(res, "error", None)
    if not error:
        return EMPTY if not getattr(res, "count", 0) else "ok"
    status = getattr(res, "status", None)
    if status in _DEAD_STATUSES or error in _DEAD_ERRORS:
        return DEAD
    if (status in _BLOCKED_STATUSES or error in _BLOCKED_ERRORS
            or str(error).startswith("robots_")):
        return BLOCKED
    return READ_FAILED


# Platforms with one host per company: a 429 from one board's host is about
# that host only.
_HOST_PER_BOARD = frozenset({"keka", "zohorecruit", "darwinbox", "recruitee",
                             "personio", "successfactors", "eightfold", "phenom",
                             "oracle"})


def service_key(platform, token):
    """The service a board check talks to, for failure streaks: the Workday
    cluster (wd3.myworkdayjobs.com) for Workday, else the platform."""
    if platform == "workday" and "|" in (token or ""):
        host = token.split("|", 1)[0].lower()
        parts = host.split(".")
        if len(parts) >= 3:
            return "workday:" + ".".join(parts[-3:])
    return platform


def rate_limit_key(platform, token):
    """What a 429 covers: the board's own host on host-per-board platforms,
    else the service (one API host, or one Workday cluster)."""
    if platform in _HOST_PER_BOARD:
        return "{}:{}".format(platform, token)
    return service_key(platform, token)


def is_rate_limited(res):
    """429, a host back-off, or a request the cluster pacer refused (core.pacing):
    the service withdrew consent for now, so the check is deferred."""
    error = str(getattr(res, "error", "") or "")
    return (getattr(res, "status", None) == 429
            or "rate_limited" in error or "paced_deferred" in error)


def platform_refusal(platform):
    """Why list_board refuses a platform before any request, else None."""
    if platform not in getattr(_boards, "_ADAPTERS", {}):
        return "unsupported_platform"
    if (platform in _boards.ROBOTS_FORBIDDEN
            and os.environ.get("LAKE_IGNORE_ROBOTS") != "1"):
        return "platform_robots_disallowed"
    return None
def fronted_boards(res):
    """Readable boards a career-site front links its apply buttons to, as
    "platform:token" strings (a Phenom site fronting Workday names the Workday
    board). Read from the apply-URL sample the adapter keeps."""
    from pipeline.resolve import READABLE, _scan
    out = []
    for u in (getattr(res, "extra", None) or {}).get("apply_url_sample") or []:
        platform, token, _ev = _scan("", str(u))
        if platform in READABLE and token and platform != "phenom":
            key = "{}:{}".format(platform, token)
            if key not in out:
                out.append(key)
    return out


def _ci_key(platform, token):
    return "{}:{}".format(platform, (token or "").lower())


def fronted_keys(registry):
    """Case-folded "platform:token" of every board a registered front covers."""
    return {f.lower() for e in registry for f in (e.get("fronts") or [])}


def is_early_career_posting(p):
    """An intern or entry-level posting: the board's own level, jobmeta.detect_level,
    or core.roles.level_of on the title (graduate, fresher, trainee, apprentice,
    a plain "Associate"...; never "Associate Director" or "Principal ... Associate")."""
    title = getattr(p, "title", "") or ""
    meta = getattr(p, "meta", None) or {}
    if meta.get("level") in ("intern", "new_grad", "entry", "junior"):
        return True
    if jobmeta.detect_level(title, meta.get("employment_type")):
        return True
    return roles.level_of(title, employment_type=meta.get("employment_type")) in ("intern", "entry")

# Jobs and internships are tech-only (owner decision 2026-12-13): a board is admitted
# only with a posting that is early-career AND in one of these role families.
# TODO: unify with core.roles.TECH_FAMILIES (being added in parallel); the local
# tuple is only the fallback until it exists.
_LOCAL_TECH_FAMILIES = (
    "sde_backend", "sde_frontend", "sde_fullstack", "sde_general", "mobile",
    "ml_ai", "data_science", "data_engineering", "data_analytics",
    "devops_sre_cloud", "security", "qa_testing", "embedded_hardware", "it_support",
    "product_management", "design", "research_science", "core_engineering",
)


def tech_families():
    return frozenset(getattr(roles, "TECH_FAMILIES", _LOCAL_TECH_FAMILIES))


def is_tech_early_career_posting(p):
    """An early-career posting (intern, new grad, entry) in a tech role family."""
    if not is_early_career_posting(p):
        return False
    title = getattr(p, "title", "") or ""
    meta = getattr(p, "meta", None) or {}
    dept = meta.get("team") or meta.get("department")
    return roles.family_of(title, dept) in tech_families()


def is_served_tech_posting(p):
    """A tech posting the lake serves: an early-career one, or one of the rollout's families whose
    level is unstated or in the rollout (config/job_levels.json). With the rollout off, early career only."""
    if is_tech_early_career_posting(p):
        return True
    scope = job_scope.current()
    title = getattr(p, "title", "") or ""
    if not scope.levels or roles.named_family(title) not in scope.families:
        return False
    return roles.level_of(title) is None or job_scope.admits_title(title)


OUTLIER_COUNT = 200
AGENCY_PATTERNS = (
    "agency", "staffing", "recruit", "manpower", "talent",
    "consultanc", "hr-services", "outsourc",
)
DISCOVERY_SEGMENT = "unclassified"
DISCOVERY_SOURCE = "discovery"

_OPS_DIR = os.path.join(_ENGINE_ROOT, "data", "operations")
_CACHE_DIR = os.path.join(_ENGINE_ROOT, "data", "raw", "discovery-cache")
REGISTRY_PATH = os.path.join(_OPS_DIR, "registry.json")
REVIEW_PATH = os.path.join(_OPS_DIR, "discovery_review.json")
REJECTED_PATH = os.path.join(_OPS_DIR, "discovery_rejected.json")
PENDING_PATH = os.path.join(_OPS_DIR, "discovery_pending_enrichment.json")
CHECKS_PATH = os.path.join(_OPS_DIR, "board_checks.json")


def _load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return default


def _key(entry):
    return (entry.get("platform"), entry.get("token"))


# A board named for the employer's own staff, or for trying the system out ("acmeinternal",
# "acme-private", "acme_sandbox"): a person decides whether its jobs are open to everyone.
_RESTRICTED_BOARD = re.compile(
    r"internal(?:s|jobs|careers|only)?$|(?:^|[-_.])(?:internal|private|sandbox|demo|test)(?:[-_.]|$)", re.I)


_RESTRICTED_NAME = re.compile(r"\binternal (?:job|career)", re.I)
# A copy of the employer's board kept for a job site ("Acme - Indeed", "acme-linkedin"): the same jobs again.
_FEED_BOARD = re.compile(r"(?:linkedin|glassdoor|ziprecruiter)|\bindeed$", re.I)


def is_restricted_board(token):
    """True when a part of the board's token (a site name after "|" included) says it is not public."""
    return any(_RESTRICTED_BOARD.search(part) for part in (token or "").split("|"))


# Name kinds of a board whose own title says it is not the employer's public board.
INTERNAL_BOARD, FEED_BOARD = "internal-board", "feed-board"


def side_board_kind(title):
    """INTERNAL_BOARD, FEED_BOARD or None, from the title a board states for itself or its token."""
    if _RESTRICTED_NAME.search(title or ""):
        return INTERNAL_BOARD
    return FEED_BOARD if _FEED_BOARD.search(title or "") else None


def is_agency(token, company):
    hay = "{} {}".format(token or "", company or "").lower()
    return any(p in hay for p in AGENCY_PATTERNS)


def build_entry(platform, token, company, count, note=None, hint=None, fronts=None,
                replaces=None):
    """Registry entry for an admitted board. `hint` comes from a company-list
    candidate (pipeline.discover_companies): the company's listed name, its own
    domain and the careers page the board was found on."""
    tmpl = EVIDENCE_URL.get(platform)
    url = tmpl.format(token=token, zoho_host=_boards.zoho_host(token),
                      phenom_site=_boards.phenom_site_url(token),
                      oracle_site=_boards.oracle_site_url(token)) if tmpl else ""
    prefix = (url + " ") if url else ""
    hint = hint or {}
    origin = ("{} via {}".format(hint["source"], hint.get("careers_url") or "careers page")
              if hint.get("source") else "discovery-cache boards_{}.json".format(platform))
    evidence = "{}({}, verified {} live jobs)".format(prefix, origin, count)
    if note:
        evidence += " ({})".format(note)
    entry = {
        "platform": platform,
        "token": token,
        "company": hint.get("company") or company,
        "segment": DISCOVERY_SEGMENT,
        "source": DISCOVERY_SOURCE,
        "evidence": evidence,
    }
    if hint.get("company_domain"):
        entry["company_domain"] = hint["company_domain"]
    if fronts or replaces:
        entry["fronts"] = list(dict.fromkeys(list(fronts or []) + list(replaces or [])))
    if replaces:
        entry["replaces_blocked"] = list(replaces)
    return entry


def fronted_registered(fronts, hint, registry_by_key, platform, token):
    """Registered boards (case-folded keys) this career site stands for, on official
    evidence: boards the site itself names (``fronts``), or the board a company-list hint
    came from (``hint['replaces']``) when that board's recorded employer domain is the
    domain the site sits on (the company's own domain links both)."""
    from pipeline.link_fronts import own_domain
    out = [f.lower() for f in fronts if f.lower() in registry_by_key]
    dom = own_domain(platform, token)
    for b in (hint or {}).get("replaces") or []:
        e = registry_by_key.get(str(b).lower())
        if e and dom and (e.get("company_domain") or "").lower() == dom and b.lower() not in out:
            out.append(b.lower())
    return out


def _read_clean(res):
    """The career site read cleanly: no error and some scope (or the whole board) read
    completely (core.read_scope)."""
    if getattr(res, "error", None):
        return False
    cov = getattr(res, "coverage", None)
    return bool(cov()) if callable(cov) else True


@dataclass(frozen=True)
class _Run:
    """What every platform of one run shares. Read-only: platforms run side by side."""
    registry_by_key: dict
    existing_ci: set
    covered_ci: set
    rejected: set
    hints: dict
    access: dict
    list_board_fn: object
    fronts_fn: object
    refused_fn: object
    clock: object
    policy: dict
    outlier: int
    require_tech_posting: bool
    max_checks: Optional[int]
    max_consecutive_failures: int
    max_seconds_per_platform: Optional[float]
    memory: Optional[dict]
    name_fn: object
    today: datetime.date


@dataclass
class PlatformResult:
    """One platform's outcome, filled only by the thread checking it."""
    platform: str
    report: dict
    entries: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    review: list = field(default_factory=list)
    pending: list = field(default_factory=list)
    checks: dict = field(default_factory=dict)  # board_checks key -> event


def _new_report(policy):
    return {
        "policy": policy,
        "read": 0, "deduped": 0, "remembered": 0,
        "verified": 0, "empty": 0, "dead": 0,
        "blocked": 0, "failed": 0, "deferred": 0,
        "admit": 0, "flagged": 0, "pending": 0,
        "no_served_tech_posting": 0, "covered": 0,
        "replaces_blocked": 0, "front_not_clean": 0, "over_cap": 0,
        "checked": 0, "seconds": 0.0, "crashed": "",
    }


def _check_platform(run, out, tokens, cap):
    """Check one platform's candidates, one after another, into ``out``; admit at most ``cap``."""
    from core import board_access
    platform, r = out.platform, out.report
    pol = r["policy"]
    hints = run.hints
    registry_by_key = run.registry_by_key
    access = run.access

    uniq = list(dict.fromkeys(tokens))
    # Compared case-folded: "Acme" and "acme" are one board, whose jobs must not be read twice.
    new_tokens = [t for t in uniq
                  if _ci_key(platform, t) not in run.existing_ci and (platform, t) not in run.rejected]
    r["read"] = len(uniq)
    r["deduped"] = len(uniq) - len(new_tokens)

    if pol == "enrich":
        r["pending"] = len(new_tokens)
        if new_tokens:
            out.pending.append({
                "platform": platform,
                "cache_file": "boards_{}.json".format(platform),
                "new_tokens": len(new_tokens),
                "total_in_cache": len(uniq),
                "already_in_registry": r["deduped"],
                "note": ("list API lacks fields required for admission; "
                         "parked pending enrichment"),
            })
        return
    if pol != "admit":
        return
    if run.refused_fn(platform):
        # list_board would refuse every token: report, spend no checks.
        r["blocked"] = len(new_tokens)
        return

    if run.memory is not None:
        new_tokens, r["remembered"] = board_checks.plan(
            platform, new_tokens, run.memory, run.today,
            hinted={t for t in new_tokens if (platform, t) in hints})
    elif hints:
        new_tokens = ([t for t in new_tokens if (platform, t) in hints]
                      + [t for t in new_tokens if (platform, t) not in hints])

    # Failure streaks and rate limits are tracked per service, not per
    # platform: a 429 from one Workday cluster (wd3) says nothing about
    # wd1 or wd5, and must not stop the run from checking them.
    streaks = collections.Counter()
    limited = set()
    admitted_ci = set()
    # Each platform gets its own wall-clock budget, so one slow platform
    # cannot use up the run and the job always ends with results written.
    started = run.clock()
    try:
        for i, t in enumerate(new_tokens):
            if cap is not None and len(out.entries) >= cap:
                break
            if run.max_checks is not None and r["checked"] >= run.max_checks:
                break
            if (run.max_seconds_per_platform is not None
                    and run.clock() - started >= run.max_seconds_per_platform):
                # Out of time: the rest are deferred to the next run, not failed.
                r["deferred"] += len(new_tokens) - i
                break
            if _ci_key(platform, t) in run.covered_ci or _ci_key(platform, t) in admitted_ci:
                r["covered"] += 1
                continue
            svc = service_key(platform, t)
            if (rate_limit_key(platform, t) in limited
                    or streaks[svc] >= run.max_consecutive_failures):
                r["deferred"] += 1
                continue
            r["checked"] += 1
            board = board_checks.key(platform, t)
            res = run.list_board_fn(platform, t)
            outcome = classify_check(res)
            if is_rate_limited(res):
                # Consent withdrawn for this service: leave it alone for the
                # rest of the run. Deferred (retried next run), not a failure.
                limited.add(rate_limit_key(platform, t))
                r["deferred"] += 1
                continue
            if outcome in (BLOCKED, READ_FAILED):
                if getattr(res, "error", None) not in BOARD_ONLY_REFUSALS:
                    streaks[svc] += 1
                r["blocked" if outcome == BLOCKED else "failed"] += 1
                if outcome == BLOCKED:
                    out.checks[board] = board_checks.BLOCKED
                continue
            streaks[svc] = 0
            if outcome == DEAD:
                r["dead"] += 1
                out.checks[board] = board_checks.DEAD
                continue
            if outcome == EMPTY:
                r["empty"] += 1
                out.checks[board] = board_checks.EMPTY
                continue
            count = getattr(res, "count", 0)
            r["verified"] += 1
            postings = getattr(res, "postings", None) or []
            fronts = run.fronts_fn(platform, t, res)
            stands_for = fronted_registered(fronts, hints.get((platform, t)),
                                            registry_by_key, platform, t)
            if stands_for:
                if any(access.get(b, board_access.UNKNOWN) != board_access.BLOCKED
                       for b in stands_for):
                    r["covered"] += 1
                    continue
                if not _read_clean(res):
                    r["front_not_clean"] += 1
                    continue
                replaced = [registry_by_key[b]["platform"] + ":" + registry_by_key[b]["token"]
                            for b in stands_for]
                entry = build_entry(
                    platform, t, getattr(res, "token", None) or t, count,
                    hint=hints.get((platform, t)), fronts=fronts, replaces=replaced,
                    note="employer careers site standing for blocked board(s) {}".format(
                        ", ".join(replaced)))
                if not entry.get("company_domain"):
                    from pipeline.link_fronts import own_domain
                    if own_domain(platform, t):
                        entry["company_domain"] = own_domain(platform, t)
                if not hints.get((platform, t), {}).get("company"):
                    entry["company"] = registry_by_key[stands_for[0]].get("company") or entry["company"]
                r["admit"] += 1
                r["replaces_blocked"] += 1
                out.checks[board] = board_checks.ADMITTED
                admitted_ci.add(_ci_key(platform, t))
                out.entries.append(entry)
                out.rows.append({"platform": platform, "token": t, "company": entry["company"],
                                 "count": count, "location": "",
                                 "replaces": replaced})
                continue
            if run.require_tech_posting and not any(
                    is_served_tech_posting(p) for p in postings):
                r["no_served_tech_posting"] += 1
                out.checks[board] = board_checks.NO_TECH
                continue
            # The name the board states for its employer, else the token.
            stated = jobmeta.real_company(
                (getattr(res, "extra", None) or {}).get("company_display_name"))
            name, name_kind = run.name_fn(platform, t) if run.name_fn else (None, "unresolved")
            company = name or stated or getattr(res, "token", None) or t
            location = getattr(postings[0], "location", "") if postings else ""
            reasons = []
            if count >= run.outlier:
                reasons.append("outlier_count>={}".format(run.outlier))
            if is_agency(t, company):
                reasons.append("agency_pattern")
            if is_restricted_board(t) or name_kind == INTERNAL_BOARD:
                reasons.append("restricted_board_pattern")
            if FEED_BOARD in (name_kind, side_board_kind(t)):
                reasons.append("feed_board_pattern")
            if reasons:
                r["flagged"] += 1
                out.checks[board] = board_checks.FLAGGED
                out.review.append({
                    "platform": platform,
                    "token": t,
                    "company": company,
                    "count": count,
                    "reason": ", ".join(reasons),
                })
                continue
            r["admit"] += 1
            out.checks[board] = board_checks.ADMITTED
            admitted_ci.add(_ci_key(platform, t))
            entry = build_entry(platform, t, company, count,
                                hint=hints.get((platform, t)), fronts=fronts)
            if name and entry["company"] == name:
                entry.update(name_source=name_kind, name_checked=run.today.isoformat())
            out.entries.append(entry)
            out.rows.append({
                "platform": platform, "token": t, "company": entry["company"],
                "count": count, "location": location,
            })
    finally:
        r["seconds"] = round(run.clock() - started, 1)


def _run_platform(run, platform, tokens, cap):
    """``_check_platform`` that never raises: a crash marks this platform failed and keeps what
    it had already checked; the other platforms are unaffected."""
    out = PlatformResult(platform, _new_report(run.policy[platform]))
    try:
        _check_platform(run, out, tokens, cap)
    except Exception as exc:  # noqa: BLE001 - reported per platform
        out.report["crashed"] = "{}: {}".format(type(exc).__name__, str(exc)[:200])
        print("::warning::admission failed for platform {}: {}".format(platform, out.report["crashed"]))
        traceback.print_exc()
    return out


def run_admission(caches, registry, list_board_fn=list_board,
                  policy=PLATFORM_POLICY, outlier=OUTLIER_COUNT,
                  rejected=None, max_admit=None, require_tech_posting=False,
                  max_checks=None, refused_fn=platform_refusal,
                  max_consecutive_failures=MAX_CONSECUTIVE_FAILURES, hints=None,
                  max_seconds_per_platform=None, clock=time.monotonic,
                  access=None, fronts_fn=None, workers=1, memory=None, today=None,
                  name_fn=None):
    """`hints` maps (platform, token) to company-list facts. Hinted candidates
    were found on the company's own careers page, so they are checked first,
    before the bulk Common Crawl leads (with ``memory``: first among the
    never-checked boards, and among due rechecks of the same date).

    A career site ("front") standing for registered boards (``fronted_registered``):
    while any of them is readable it is "covered" (the same jobs are never admitted
    twice, rule of 2026-12-13); when every one of them is blocked
    (``access``: case-folded board key -> core.board_access state) and the site read
    cleanly, it is admitted in their place (``replaces_blocked``), without the
    tech-early-career and outlier checks: the employer was admitted already through the
    blocked board (owner rule 2026-12-19). ``fronts_fn(platform, token, res)``: boards a
    verified read names (default: a Phenom site's apply links).

    ``workers`` platforms are checked at the same time (1: one after another); the boards of
    one platform are always checked in turn, so each service is asked no faster.
    ``memory`` (core.board_checks records) orders the candidates and skips those whose
    recheck is not due; it is not changed here: ``checks`` in the result holds the events.
    ``name_fn(platform, token)`` -> (name, kind) reads the name a board that passed states for
    itself (one more request), so it is admitted under its real name."""
    from core import board_access
    registry_by_key = {board_access.board_key(e.get("platform"), e.get("token")): e
                       for e in registry}
    run = _Run(
        registry_by_key=registry_by_key,
        existing_ci={_ci_key(p, t) for p, t in (_key(e) for e in registry)},
        # Boards a registered front covers: the same jobs must never be admitted
        # twice under two platforms.
        covered_ci=fronted_keys(registry),
        rejected=set(rejected or ()),
        hints=hints or {},
        access=access or {},
        list_board_fn=list_board_fn,
        fronts_fn=fronts_fn or (lambda _p, _t, res: fronted_boards(res)),
        refused_fn=refused_fn, clock=clock, policy=policy, outlier=outlier,
        require_tech_posting=require_tech_posting, max_checks=max_checks,
        max_consecutive_failures=max_consecutive_failures,
        max_seconds_per_platform=max_seconds_per_platform, memory=memory, name_fn=name_fn,
        today=today or datetime.datetime.now(datetime.timezone.utc).date())
    platforms = [p for p in sorted(caches) if policy.get(p) is not None]
    result = {"report": {}, "admit_entries": [], "admit_rows": [], "review_rows": [],
              "pending_rows": [], "checks": {}}

    def room():
        return None if max_admit is None else max(0, max_admit - len(result["admit_entries"]))

    def merge(out):
        """Add one platform's result, applying the run's admission cap. A board cut by
        the cap is forgotten (never remembered as checked)."""
        keep = room()
        cut = [] if keep is None else out.entries[keep:]
        if cut:
            del out.entries[keep:], out.rows[keep:]
            out.report["admit"] -= len(cut)
            out.report["replaces_blocked"] -= sum(1 for e in cut if e.get("replaces_blocked"))
            out.report["over_cap"] = len(cut)
        result["report"][out.platform] = out.report
        result["admit_entries"] += out.entries
        result["admit_rows"] += out.rows
        result["review_rows"] += out.review
        result["pending_rows"] += out.pending
        result["checks"].update(out.checks)

    if workers <= 1:
        # One at a time, each platform given only the room left under the cap.
        for p in platforms:
            merge(_run_platform(run, p, caches[p], room()))
    else:
        # Side by side, so the room left is not known yet: merge (in platform order,
        # whatever finished first) applies the cap.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_run_platform, run, p, caches[p], max_admit)
                       for p in platforms]
            for future in futures:
                merge(future.result())
    return result


def write_step_summary(result, mode, path=None):
    """Candidates, admitted and rejected-by-reason as markdown, appended to
    $GITHUB_STEP_SUMMARY when set (no-op locally)."""
    path = path or os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    rep = result["report"]
    lines = ["### Board admission ({})".format(mode), "",
             "| platform | candidates | new | checked-ok | admitted | dead | blocked | failed | deferred | empty | no served tech posting | flagged | remembered | checks | seconds |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    tot = collections.Counter()
    for p, r in rep.items():
        new = r["read"] - r["deduped"]
        lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            p, r["read"], new, r["verified"], r["admit"], r["dead"], r["blocked"],
            r["failed"], r["deferred"], r["empty"], r["no_served_tech_posting"], r["flagged"],
            r["remembered"], r["checked"], r["seconds"]))
        for k, v in (("read", r["read"]), ("new", new), ("admit", r["admit"]),
                     ("dead", r["dead"]), ("blocked", r["blocked"]),
                     ("failed", r["failed"]), ("deferred", r["deferred"]),
                     ("empty", r["empty"]),
                     ("no_served_tech_posting", r["no_served_tech_posting"]), ("flagged", r["flagged"]),
                     ("covered", r["covered"]), ("remembered", r["remembered"])):
            tot[k] += v
    lines += ["", "candidates={read} new={new} admitted={admit}; rejected: dead={dead} "
              "blocked={blocked} failed={failed} deferred={deferred} empty={empty} no_served_tech_posting={no_served_tech_posting} flagged_for_review={flagged} "
              "covered_by_registered_board={covered} remembered={remembered}".format(**tot), ""]
    lines += ["**Platform failed:** {} ({})".format(p, r["crashed"])
              for p, r in rep.items() if r["crashed"]]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def merge_registry(existing, new_entries):
    have = {_key(e) for e in existing}
    out = list(existing)
    for e in new_entries:
        if _key(e) not in have:
            out.append(e)
            have.add(_key(e))
    return out


def merge_review(existing, new_rows):
    have = {(e.get("platform"), e.get("token")) for e in existing}
    out = list(existing)
    for e in new_rows:
        k = (e.get("platform"), e.get("token"))
        if k not in have:
            out.append(e)
            have.add(k)
    return out


def merge_pending(existing, new_rows):
    by_platform = {e.get("platform"): e for e in existing}
    for e in new_rows:
        by_platform[e.get("platform")] = e
    return list(by_platform.values())


def _load_caches():
    caches = {}
    for platform in PLATFORM_POLICY:
        path = os.path.join(_CACHE_DIR, "boards_{}.json".format(platform))
        if os.path.exists(path):
            caches[platform] = _load_json(path, [])
    return caches


def load_extra_candidates(path, caches, hints=None):
    """Merge {platform, token} rows from a jsonl file (e.g. crawler boards) into the
    cache token lists. They then pass through run_admission's normal checks.
    Rows from company lists (a `source` plus `company`/`company_domain`) also fill
    `hints`, keyed by (platform, token)."""
    n = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            plat, tok = row.get("platform"), row.get("token")
            if plat and tok and plat in PLATFORM_POLICY:
                caches.setdefault(plat, []).append(tok)
                n += 1
                if hints is not None and row.get("source"):
                    hints[(plat, tok)] = {k: row[k] for k in (
                        "company", "company_domain", "source", "careers_url", "replaces")
                        if row.get(k)}
    return n


def only_platforms(caches, platforms):
    """The candidate lists of the named platforms only (comma-separated text or a list);
    every platform when none are named."""
    if isinstance(platforms, str):
        platforms = [p.strip() for p in platforms.split(",")]
    wanted = {p for p in (platforms or ()) if p}
    if not wanted:
        return caches
    return {p: toks for p, toks in caches.items() if p in wanted}


def _write_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.write("\n")


clean_token = jobmeta.token_name  # the fallback name an ATS token gives


_TITLE_COMPANY_PATTERNS = (
    r"^Careers at (.+)$",
    r"^Jobs at (.+)$",
    r"^(.+?)\s*[-|–]\s*Careers$",
    r"^Careers\s*[-|–]\s*(.+)$",
    r"^(.+?)\s+Careers$",
)


def _company_from_title_text(text):
    text = (text or "").strip()
    if not text:
        return None
    for pattern in _TITLE_COMPANY_PATTERNS:
        matched = re.match(pattern, text, flags=re.IGNORECASE)
        if matched:
            return matched.group(1).strip()
    return None


def parse_keka_title(html: str) -> Optional[str]:
    """Extract a company name from common Keka careers page <title> text."""
    import html as html_module
    match = re.search(r"<title\b[^>]*>(.*?)</title\s*>", html,
                      flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    return _company_from_title_text(html_module.unescape(match.group(1)))


def parse_keka_og_title(html: str) -> Optional[str]:
    """Extract a company name from the og:title meta tag of a Keka careers page."""
    import html as html_module
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]*content=["\']([^"\']*)["\']',
                  html, flags=re.IGNORECASE)
    if not m:
        m = re.search(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*property=["\']og:title["\']',
                      html, flags=re.IGNORECASE)
    if not m:
        return None
    return _company_from_title_text(html_module.unescape(m.group(1)))


def _fetch_greenhouse_name(token, request_fn):
    url = "https://boards-api.greenhouse.io/v1/boards/{}".format(
        urllib.parse.quote(token)
    )
    status, body, _error = request_fn(url)
    if status == 200 and isinstance(body, dict) and body.get("name"):
        name = jobmeta.real_company(body["name"].strip(), labels=(token,))
        kind = side_board_kind(body["name"]) or "greenhouse-api"
        return (name, kind) if name or kind != "greenhouse-api" else (None, "unresolved")
    return None, "unresolved"


def _fetch_keka_name(token, request_fn):
    url = "https://{}.keka.com/careers/".format(urllib.parse.quote(token))
    status, body, _error = request_fn(url, want_json=False)
    if status == 200 and body:
        name = parse_keka_title(body)
        if name:
            return name, "keka-title"
        name = parse_keka_og_title(body)
        if name:
            return name, "keka-og-title"
        return clean_token(token), "fallback-token"
    return None, "unresolved"


def _fetch_workable_name(token, request_fn):
    url = "https://apply.workable.com/api/v1/widget/accounts/{}?details=true".format(
        urllib.parse.quote(token)
    )
    status, body, _error = request_fn(url)
    if status == 200 and isinstance(body, dict) and body.get("name"):
        return body["name"].strip(), "workable-widget"
    alt = "https://www.workable.com/api/accounts/{}".format(urllib.parse.quote(token))
    status2, body2, _error2 = request_fn(alt)
    if status2 == 200 and isinstance(body2, dict) and body2.get("name"):
        return body2["name"].strip(), "workable-accounts"
    return clean_token(token), "fallback-token"


WORKDAY_NAME_SAMPLE = 3  # posting details read to learn a Workday board's employer


def _fetch_workday_name(token, request_fn):
    """A Workday board's employer: the ``hiringOrganization`` its own postings name (CXS detail, cleaned by
    ``jobmeta.hiring_org_name``). Up to ``WORKDAY_NAME_SAMPLE`` postings are read; the name counts only when
    a strict majority of the names read agree (a board of several legal entities with no majority stays
    unresolved). Never a token-derived fallback: a Workday key is not a name."""
    parts = token.split("|")
    host = parts[0]
    tenant = parts[1] if len(parts) > 1 else host.split(".")[0]
    site = parts[2] if len(parts) > 2 else tenant
    base = "https://{}/wday/cxs/{}/{}".format(host, tenant, site)
    body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}).encode()
    status, data, error = request_fn(base + "/jobs", body=body)
    posts = (data or {}).get("jobPostings") if isinstance(data, dict) and not error else None
    if not posts:
        return None, "unresolved"
    names = []
    for j in posts[:WORKDAY_NAME_SAMPLE]:
        path = (j or {}).get("externalPath") or ""
        if not path.startswith("/"):
            continue
        _s, detail, err = request_fn(base + path)
        org = (detail or {}).get("hiringOrganization") if isinstance(detail, dict) and not err else None
        name = jobmeta.hiring_org_name((org or {}).get("name") if isinstance(org, dict) else None, tenant)
        if name:
            names.append(name)
    if names:
        name, n = collections.Counter(names).most_common(1)[0]
        if n * 2 > len(names):
            return name, "workday-hiring-org"
        return None, "unresolved"  # several legal entities and no majority: no single employer
    name = _workday_site_name(host, tenant, site, request_fn)
    return (name, "workday-site-title") if name else (None, "unresolved")


def _stated_board_name(raw, *keys):
    """A name a board states about itself, cleaned by the one employer-name rule (``jobmeta.real_company``:
    no board key, no board page title such as "Careers" or "External Career Site"), never the board's own
    key, site number or host (``keys``), never a bare host or a sentence. '' when none."""
    import html as html_module
    text = " ".join(html_module.unescape(str(raw or "")).split())
    if not text or len(text) > 80 or text.endswith((".", "!", "?")):
        return ""
    name = jobmeta.real_company(text)
    if not name or name.casefold() in _GENERIC_SITE_NAMES or "." in name.split()[-1] and " " not in name:
        return ""
    key = re.sub(r"[^a-z0-9]", "", name.casefold())
    if any(key == re.sub(r"[^a-z0-9]", "", str(k or "").casefold()) for k in keys):
        return ""
    return name


# Site names a candidate site may carry that name no employer.
_GENERIC_SITE_NAMES = frozenset({"careers", "career site", "external career site", "external careers",
                                 "candidate experience", "job openings", "jobs", "job search", "search jobs",
                                 "home", "external", "internal", "internal career site", "join us", "work with us"})


def _fetch_oracle_name(token, request_fn):
    """An Oracle Recruiting Cloud board's name: the ``SiteName`` its own candidate site states in the public
    ``recruitingCESites`` resource on the same pod host the adapter reads (``IOM`` for CX_1001 on
    fa-evlj-saasfaprod1). Never the host or the site number."""
    host, _, site = str(token or "").partition("|")
    host, site = host.strip().lower(), site.strip()
    if not host or not site:
        return None, "unresolved"
    url = ("https://{}/hcmRestApi/resources/latest/recruitingCESites?onlyData=true&q=SiteNumber={}"
           "&fields=SiteName,SiteNumber".format(host, urllib.parse.quote(site)))
    status, body, _error = request_fn(url)
    items = body.get("items") if status == 200 and isinstance(body, dict) else None
    names = [_stated_board_name(i.get("SiteName"), host, site, host.split(".")[0])
             for i in items or [] if isinstance(i, dict) and str(i.get("SiteNumber") or "") == site]
    names = [n for n in names if n]
    return (names[0], "oracle-site-name") if len(names) == 1 else (None, "unresolved")


def _page_meta(html, prop):
    import html as html_module
    for tag in re.findall(r"<meta\b[^>]*>", html or "", flags=re.IGNORECASE):
        attrs = {k.lower(): v for k, v in re.findall(r'([\w:-]+)\s*=\s*["\']([^"\']*)["\']', tag)}
        if (attrs.get("property") or attrs.get("name") or "").lower() == prop and attrs.get("content"):
            return html_module.unescape(attrs["content"])
    return ""


def _page_title(html):
    import html as html_module
    m = re.search(r"<title\b[^>]*>(.*?)</title\s*>", html or "", flags=re.IGNORECASE | re.DOTALL)
    return " ".join(html_module.unescape(m.group(1)).split()) if m else ""


def _fetch_eightfold_name(token, request_fn):
    """An Eightfold board's employer: the name its own careers page states (``og:site_name``, else a
    "Careers at X" / "X Careers" title), on the tenant host the adapter reads."""
    tenant, _, domain = str(token or "").partition("|")
    tenant = tenant.strip().lower()
    if not tenant:
        return None, "unresolved"
    url = "https://{}.eightfold.ai/careers".format(urllib.parse.quote(tenant))
    if domain:
        url += "?domain=" + urllib.parse.quote(domain.strip())
    status, body, _error = request_fn(url, want_json=False)
    if status != 200 or not isinstance(body, str):
        return None, "unresolved"
    keys = (token, domain)
    name = _stated_board_name(_page_meta(body, "og:site_name"), *keys)
    if name:
        return name, "eightfold-site-name"
    title = _page_title(body)
    name = _stated_board_name(_company_from_title_text(title), *keys) if _company_from_title_text(title) else ""
    return (name, "eightfold-title") if name else (None, "unresolved")


def _workday_site_name(host, tenant, site, request_fn):
    """The name a Workday careers site states as its ``og:title`` when it names the board's tenant ("City of
    Arlington" on arlingtontx); a generic title ("Careers", "Job Openings") or one naming another employer
    gives ''."""
    status, body, _error = request_fn("https://{}/{}/".format(host, site), want_json=False)
    if status != 200 or not isinstance(body, str):
        return ""
    name = _stated_board_name(_page_meta(body, "og:title"), host, site)
    words = [w.casefold() for w in re.findall(r"[^\W_]+", name)]
    return name if name and jobmeta._names_label(words, re.sub(r"[^a-z0-9]", "", tenant.lower())) else ""


def resolve_display_name(platform, token, request_fn=None):
    if request_fn is None:
        from adapters.boards import _request
        request_fn = _request
    if platform == "greenhouse":
        return _fetch_greenhouse_name(token, request_fn)
    if platform == "keka":
        return _fetch_keka_name(token, request_fn)
    if platform == "workable":
        return _fetch_workable_name(token, request_fn)
    if platform == "workday":
        return _fetch_workday_name(token, request_fn)
    if platform == "oracle":
        return _fetch_oracle_name(token, request_fn)
    if platform == "eightfold":
        return _fetch_eightfold_name(token, request_fn)
    if platform in board_names.FETCHERS:
        return board_names.FETCHERS[platform](token, request_fn)
    return None, "unresolved"


NAME_PLATFORMS = ("greenhouse", "keka", "workable", "workday", "oracle", "eightfold",
                  *board_names.FETCHERS)
AUTHORITATIVE_NAME_KINDS = frozenset({"greenhouse-api", "keka-title", "keka-og-title",
                                      "workable-widget", "workable-accounts", "workday-hiring-org",
                                      "workday-site-title", "oracle-site-name", "eightfold-site-name",
                                      "eightfold-title", *board_names.NAME_KINDS})
# A name a person set when the board was reviewed: never replaced by what the board calls itself.
REVIEWED_NAME = "reviewed"
# A confirmed name is re-read monthly; a token-derived fallback weekly.
NAME_RECHECK_DAYS = 30
FALLBACK_RECHECK_DAYS = 7


def _name_due(entry, today, recheck_days, fallback_days):
    """Days since the name was last read when it is due again, else None.
    Never-read names are the most overdue."""
    checked = entry.get("name_checked")
    if not checked:
        return 10 ** 6
    try:
        age = (today - datetime.date.fromisoformat(str(checked)[:10])).days
    except ValueError:
        return 10 ** 6
    limit = (recheck_days if entry.get("name_source") in AUTHORITATIVE_NAME_KINDS
             else fallback_days)
    return age if age >= limit else None


def refresh_display_names(registry, resolve_fn=resolve_display_name, today=None,
                          recheck_days=NAME_RECHECK_DAYS,
                          fallback_days=FALLBACK_RECHECK_DAYS,
                          max_seconds=None, clock=time.monotonic):
    """Re-read display names of discovery boards whose name is due: never read,
    confirmed more than `recheck_days` ago, or token-derived more than
    `fallback_days` ago. Most overdue first; past `max_seconds` the rest are
    reported as "deferred" and wait for the next run. Each read records
    name_source and name_checked on the entry; an unresolved read records
    nothing, so it is tried again next run."""
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    rows = []
    due = []
    for entry in registry:
        if entry.get("source") != "discovery" or entry.get("name_source") == REVIEWED_NAME:
            continue
        platform = entry.get("platform")
        if platform not in NAME_PLATFORMS:
            rows.append({
                "platform": platform,
                "token": entry.get("token"),
                "old_company": entry.get("company"),
                "new_company": entry.get("company"),
                "kind": "unresolved-unsupported",
            })
            continue
        age = _name_due(entry, today, recheck_days, fallback_days)
        if age is not None:
            due.append((age, entry))
    due.sort(key=lambda x: -x[0])
    started = clock()
    for _age, entry in due:
        platform = entry.get("platform")
        token = entry.get("token")
        old_company = entry.get("company")
        if max_seconds is not None and clock() - started >= max_seconds:
            rows.append({"platform": platform, "token": token,
                         "old_company": old_company, "new_company": old_company,
                         "kind": "deferred"})
            continue
        name, kind = resolve_fn(platform, token)
        if name and kind != "unresolved":
            entry["company"] = name
            entry["name_source"] = kind
            entry["name_checked"] = today.isoformat()
            new_company = name
        else:
            kind = "unresolved"
            new_company = old_company
        rows.append({
            "platform": platform,
            "token": token,
            "old_company": old_company,
            "new_company": new_company,
            "kind": kind,
        })
    return rows


def _parse_keys(values):
    keys = []
    for chunk in values or []:
        for item in chunk.split(','):
            item = item.strip()
            if not item:
                continue
            platform, _, token = item.partition(':')
            platform = platform.strip(); token = token.strip()
            if platform and token:
                keys.append((platform, token))
    return keys


def process_review(admit_keys, reject_keys, review, registry, rejected,
                   list_board_fn=list_board, resolve_fn=resolve_display_name):
    admit_keys = list(admit_keys or ())
    reject_keys = list(reject_keys or ())
    admit_set = set(admit_keys)
    reject_set = set(reject_keys)
    existing_reg = {(e["platform"], e["token"]) for e in registry}
    review_by_key = {(r["platform"], r["token"]): r for r in review}
    result = {
        "admitted": [],
        "already_admitted": [],
        "admit_errors": [],
        "rejected_added": [],
        "already_rejected": [],
        "held": [],
    }
    new_entries = []

    for platform, token in admit_keys:
        key = (platform, token)
        if key in existing_reg:
            result["already_admitted"].append(key)
            continue
        try:
            board_result = list_board_fn(platform, token)
            count = getattr(board_result, "count", None)
            if count in (None, 0):
                error = getattr(board_result, "error", None) or "not live"
                result["admit_errors"].append({
                    "platform": platform, "token": token, "error": str(error),
                })
                continue
        except Exception as exc:
            result["admit_errors"].append({
                "platform": platform, "token": token, "error": str(exc),
            })
            continue
        name, _kind = resolve_fn(platform, token)
        if not name:
            name = token
        new_entries.append(build_entry(
            platform, token, name, count, note="approved from review"
        ))
        result["admitted"].append({
            "platform": platform, "token": token,
            "company": name, "count": count,
        })

    new_registry = merge_registry(list(registry), new_entries)
    existing_rej = {(r["platform"], r["token"]) for r in rejected}
    new_rejected = list(rejected)
    for platform, token in reject_keys:
        key = (platform, token)
        if key in existing_rej:
            result["already_rejected"].append(key)
            continue
        if key in review_by_key:
            record = dict(review_by_key[key])
        else:
            record = {
                "platform": platform,
                "token": token,
                "company": token,
                "count": None,
                "reason": "manual_reject",
            }
        new_rejected.append(record)
        existing_rej.add(key)
        result["rejected_added"].append(key)

    new_review = [
        row for row in review
        if (row["platform"], row["token"]) not in admit_set
        and (row["platform"], row["token"]) not in reject_set
    ]
    result["held"] = [
        (row["platform"], row["token"]) for row in new_review
    ]
    result["new_registry"] = new_registry
    result["new_review"] = new_review
    result["new_rejected"] = new_rejected
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="Platform-generic board admission bridge")
    ap.add_argument("--dry-run", dest="dry_run", action="store_true", default=True,
                    help="report only, write nothing (DEFAULT)")
    ap.add_argument("--write", dest="dry_run", action="store_false",
                    help="persist registry/review/pending changes")
    ap.add_argument("--refresh-names", action="store_true",
                    help="refresh company names for discovery entries")
    ap.add_argument("--process-review", dest="process_review", action="store_true")
    ap.add_argument("--max-admit", type=int, default=DEFAULT_MAX_ADMIT,
                    help="stop after admitting N boards this run (default 300)")
    ap.add_argument("--max-seconds-per-platform", type=float, default=None,
                    help="wall-clock budget for checking each platform; the rest are deferred")
    ap.add_argument("--max-seconds", type=float, default=None,
                    help="--refresh-names: wall-clock budget; names not reached wait for the next run")
    ap.add_argument("--max-checks", type=int, default=None,
                    help="verify at most N candidates per platform this run (polite cap)")
    ap.add_argument("--workers", type=int, default=1,
                    help="platforms checked at the same time (boards of one platform stay one at a time)")
    ap.add_argument("--extra-candidates", metavar="JSONL", action="append", default=[],
                    help="jsonl of {platform, token} rows (crawler boards.jsonl) added to "
                         "the cached candidates; same verification applies")
    ap.add_argument("--platforms", default="",
                    help="comma-separated platforms to check (default: every cached platform), "
                         "e.g. greenhouse,lever,ashby,workable for an open-API catch-up run")
    ap.add_argument("--admit", action="append", default=[])
    ap.add_argument("--reject", action="append", default=[])
    args = ap.parse_args(argv)

    if args.refresh_names:
        registry = _load_json(REGISTRY_PATH, [])
        rows = refresh_display_names(registry, max_seconds=args.max_seconds)
        authoritative = sum(row["kind"] in AUTHORITATIVE_NAME_KINDS for row in rows)
        fallback = sum(row["kind"] == "fallback-token" for row in rows)
        unresolved = sum(row["kind"] in ("unresolved", "unresolved-unsupported")
                         for row in rows)
        print("REFRESH_DISPLAY_NAMES (mode: {})".format(
            "DRY-RUN" if args.dry_run else "WRITE"))
        print("authoritative: {}".format(authoritative))
        print("fallback-cleaned: {}".format(fallback))
        print("unresolved: {}".format(unresolved))
        print("deferred (out of time, next run): {}".format(
            sum(row["kind"] == "deferred" for row in rows)))
        from collections import Counter
        by_platform = {}
        for row in rows:
            by_platform.setdefault(row['platform'], Counter())[row['kind']] += 1
        print('by-platform kind breakdown:')
        for _plat in sorted(by_platform):
            print('  {}: {}'.format(_plat, dict(by_platform[_plat])))
        for platform in ("greenhouse", "keka", "workable"):
            print("{} samples:".format(platform))
            for row in [r for r in rows if r["platform"] == platform][:10]:
                print("  {} -> {} [{}]".format(
                    row["token"], row["new_company"], row["kind"]))
        print("unresolved tokens:")
        for row in rows:
            if row["kind"] in ("unresolved", "unresolved-unsupported"):
                print("  {}".format(row["token"]))
        if args.dry_run:
            print("DRY-RUN: nothing written to registry.json.")
        else:
            _write_json(REGISTRY_PATH, registry)
            print("WROTE: registry.json")
        return 0

    if args.process_review:
        registry = _load_json(REGISTRY_PATH, [])
        review = _load_json(REVIEW_PATH, [])
        rejected = _load_json(REJECTED_PATH, [])
        admit_keys = _parse_keys(args.admit)
        reject_keys = _parse_keys(args.reject)
        res = process_review(admit_keys, reject_keys, review, registry, rejected)
        mode = "DRY-RUN" if args.dry_run else "WRITE"
        print("PROCESS_REVIEW (mode: {})".format(mode))
        print("ADMIT requested: {}  |  REJECT requested: {}".format(
            len(admit_keys), len(reject_keys)))
        print("-- ADMITTED (newly, {}):".format(len(res["admitted"])))
        for a in res["admitted"]:
            print("   {}/{} => {} | {} live".format(
                a["platform"], a["token"], a["company"], a["count"]))
        if res["already_admitted"]:
            print("-- already in registry (idempotent skip): {}".format(
                len(res["already_admitted"])))
            for platform, token in res["already_admitted"]:
                print("   {}/{}".format(platform, token))
        if res["admit_errors"]:
            print("-- ADMIT ERRORS / not live (NOT admitted): {}".format(
                len(res["admit_errors"])))
            for error in res["admit_errors"]:
                print("   {}/{} :: {}".format(
                    error["platform"], error["token"], error["error"]))
        print("-- REJECTED (newly, {}):".format(len(res["rejected_added"])))
        for platform, token in res["rejected_added"]:
            print("   {}/{}".format(platform, token))
        if res["already_rejected"]:
            print("-- already rejected (idempotent skip): {}".format(
                len(res["already_rejected"])))
        print("-- HELD in review ({}):".format(len(res["held"])))
        for platform, token in res["held"]:
            print("   {}/{}".format(platform, token))
        print("registry: {} -> {}".format(len(registry), len(res["new_registry"])))
        print("discovery_review: {} -> {}".format(
            len(review), len(res["new_review"])))
        print("discovery_rejected: {} -> {}".format(
            len(rejected), len(res["new_rejected"])))
        if args.dry_run:
            print("DRY-RUN: nothing written")
        else:
            _write_json(REGISTRY_PATH, res["new_registry"])
            _write_json(REVIEW_PATH, res["new_review"])
            _write_json(REJECTED_PATH, res["new_rejected"])
            print("WROTE: registry.json, discovery_review.json, discovery_rejected.json")
        return 0

    caches = _load_caches()
    hints = {}
    for extra in args.extra_candidates:
        print("extra candidates from {}: {}".format(
            extra, load_extra_candidates(extra, caches, hints)))
    caches = only_platforms(caches, args.platforms)
    registry = _load_json(REGISTRY_PATH, [])
    rejected_rows = _load_json(REJECTED_PATH, [])
    rejected_keys = {(r["platform"], r["token"]) for r in rejected_rows}
    from core import board_access
    from pipeline import link_fronts
    access = board_access.by_board(board_access.load())
    memory = board_checks.load(CHECKS_PATH)
    today = datetime.datetime.now(datetime.timezone.utc).date()
    result = run_admission(caches, registry, list_board_fn=list_board,
                           access=access, fronts_fn=link_fronts.front_evidence,
                           rejected=rejected_keys, max_admit=args.max_admit,
                           require_tech_posting=True,
                           max_checks=args.max_checks, workers=args.workers,
                           memory=memory, today=today, name_fn=resolve_display_name,
                           max_seconds_per_platform=args.max_seconds_per_platform,
                           hints=hints)

    rep = result["report"]
    write_step_summary(result, "DRY-RUN" if args.dry_run else "WRITE")
    print("=" * 70)
    print("ADMIT_BOARDS  (mode: {})".format("DRY-RUN" if args.dry_run else "WRITE"))
    print("=" * 70)
    hdr = "{:<12} {:<11} {:>5} {:>5} {:>4} {:>5} {:>4} {:>5} {:>5} {:>5} {:>5} {:>4} {:>4}"
    print(hdr.format("platform", "policy", "read", "dedup", "new", "verif",
                     "emp", "dead", "blkd", "fail", "defer", "adm", "flag"))
    for p, r in rep.items():
        new = r["read"] - r["deduped"]
        print(hdr.format(p, r["policy"], r["read"], r["deduped"], new,
                         r["verified"], r["empty"], r["dead"], r["blocked"],
                         r["failed"], r["deferred"],
                         r["admit"], r["flagged"]))
    print()

    tot = {k: sum(r[k] for r in rep.values())
           for k in ("remembered", "verified", "empty", "dead", "blocked", "failed", "deferred",
                     "no_served_tech_posting", "flagged", "covered", "replaces_blocked",
                     "front_not_clean")}
    print("admission: admitted={} verified={} empty={} dead={} blocked={} failed={} "
          "deferred={} no_served_tech_posting={} flagged={} covered_by_registered_board={} "
          "replaces_blocked_board={} front_not_clean={} remembered={} per_platform={}".format(
              len(result["admit_entries"]), tot["verified"], tot["empty"],
              tot["dead"], tot["blocked"], tot["failed"], tot["deferred"],
              tot["no_served_tech_posting"], tot["flagged"], tot["covered"],
              tot["replaces_blocked"], tot["front_not_clean"], tot["remembered"],
              {p: r["admit"] for p, r in rep.items()}))
    print()

    print("CHECKS PER PLATFORM:")
    for p, r in rep.items():
        print("  {:<16} checks={:<5} seconds={:<7} remembered={}".format(
            p, r["checked"], r["seconds"], r["remembered"]))
    for p, r in rep.items():
        if r["crashed"]:
            print("  PLATFORM FAILED {}: {}".format(p, r["crashed"]))
    print()

    print("FLAGGED FOR MANUAL REVIEW ({}):".format(len(result["review_rows"])))
    for row in result["review_rows"]:
        print("  {platform:<11} {token:<30} count={count:<5} company={company!r} reason={reason}".format(**row))
    print()

    for row in result["admit_rows"]:
        if row.get("replaces"):
            print("  REPLACES BLOCKED {} <- {}:{} ({}, {} live jobs read)".format(
                ", ".join(row["replaces"]), row["platform"], row["token"], row["company"],
                row["count"]))
    print("ADMIT-SET SAMPLE (up to 10 of {}):".format(len(result["admit_rows"])))
    for row in result["admit_rows"][:10]:
        print("  {platform:<11} {token:<30} company={company!r} count={count:<5} loc={location!r}".format(**row))
    print()

    pend_total = sum(r["new_tokens"] for r in result["pending_rows"])
    print("PENDING ENRICHMENT: {} tokens across {} platform(s)".format(
        pend_total, len(result["pending_rows"])))
    for row in result["pending_rows"]:
        print("  {platform}: {new_tokens} new tokens ({note})".format(**row))
    print()

    if args.dry_run:
        print("DRY-RUN: nothing written to registry.json, discovery_review.json, "
              "discovery_pending_enrichment.json or board_checks.json.")
    else:
        new_registry = merge_registry(registry, result["admit_entries"])
        # A career site admitted for blocked boards gives them its employer domain, so
        # their requisitions meet its live rows as twins (pipeline.link_fronts).
        plan = link_fronts.plan_links(new_registry, {
            "{}:{}".format(e["platform"], e["token"]): e["fronts"]
            for e in result["admit_entries"] if e.get("replaces_blocked")})
        print("employer domains linked: {}".format(link_fronts.apply_links(new_registry, plan)))
        _write_json(REGISTRY_PATH, new_registry)
        review = merge_review(_load_json(REVIEW_PATH, []), result["review_rows"])
        _write_json(REVIEW_PATH, review)
        pending = merge_pending(_load_json(PENDING_PATH, []), result["pending_rows"])
        _write_json(PENDING_PATH, pending)
        # Anything now registered (also by hand or from review) is forgotten.
        events = dict(result["checks"])
        events.update({board_checks.key(*_key(e)): board_checks.ADMITTED for e in new_registry})
        board_checks.save(CHECKS_PATH, board_checks.apply(memory, events, today))
        print("WROTE: registry.json (+{} entries), discovery_review.json, "
              "discovery_pending_enrichment.json, board_checks.json".format(len(result["admit_entries"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
