"""Publish the lake's serving rows into Supabase (PostgREST).

This is a READ-ONLY consumer of the lake. It never touches the collectors or
the merge logic (AGENTS.md guardrail): it only reads
``engine/data/lake/opportunities.json`` and writes to the Supabase
``opportunities`` serving table.

Serving set
-----------
A row is *serving* when ``lifecycle.servable`` (live on a recorded verdict, or
listed / recheck_due) and no serving rule withholds it (``is_serving``).
Dead/hidden rows are retained in the lake only for the collector's internal
dedup and are never published.

Stable id strategy (collision-free across the whole serving set)
----------------------------------------------------------------
* job / internship: ``job:<sha1(url)[:20]>`` — the posting URL is the stable
  source identity (it embeds the immutable ATS requisition id). It is used
  instead of ``job_id`` because some boards (e.g. Workday) emit a placeholder
  ``job_id`` like ``"Spotlight Job"`` for many distinct postings. The URL hash
  is also stable across ``is_internship`` flips, so a job that is later
  reclassified as an internship keeps the same id (no duplicate + no false
  removal). Fallback ``job:<platform>:<token>:<job_id>`` only if a URL is
  missing (currently 0 rows).
* programme:    ``programme:<programme_id>``
* contribution: ``contribution:<contribution_id>``
* hackathon:    ``hackathon:<hackathon_id>``

Removal handling (no hard delete)
---------------------------------
Any id currently present in Supabase but NOT in the freshly-built serving set
is *soft-retired*: we PATCH ``is_live=false`` for those ids (batched
``id=in.(...)`` filters). We never DELETE — retention is a project rule.

Usage (run from engine/)::

    python3 -m pipeline.publish_supabase            # DRY-RUN (default): writes nothing
    python3 -m pipeline.publish_supabase --execute  # perform upsert + soft-retire

Environment: ``SUPABASE_URL``, ``SUPABASE_SERVICE_KEY``.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from core import aggregators, audience, cycles, job_scope, jobmeta, lifecycle, linkcheck, org_names, page_subject, removal_guard, roles, serving_quality, shards, webfetch
from core import university_portals
from categories.programme_enrich import clean_location

LAKE_PATH = Path("data/lake/opportunities.json")
# Programmes run by the listing site itself (its own page is the official one). Alias of core.aggregators.
ORGANISER_RUN_HOSTS = aggregators.ORGANISER_RUN_HOSTS
TABLE = "opportunities"
UPSERT_BATCH = 500
UPSERT_MIN_BATCH = 50
RETIRE_BATCH = 200
# Some Supabase edges sit behind Cloudflare which rejects the default urllib
# UA with HTTP 403 code 1010; send the Chrome-compatible UA that still names XlakeBot.
UA = webfetch.BOT_UA

# Hackathon-only extra keys: never published for jobs/internships/other types.
HACKATHON_ONLY_KEYS = {
    "logo_url", "status", "themes", "participants", "mode", "region",
    "organizer_domain", "deadline_basis",
}
# Placeholders that must publish as NULL for hackathons.
HACKATHON_PLACEHOLDERS = {"not_stated", "needs_confirmation", "unknown", "n/a", "none"}
HACKATHON_DESCRIPTION_MAX = 300
# Hackathon-only keys that programmes also publish.
PROGRAMME_SHARED_KEYS = {"logo_url", "region", "organizer_domain", "deadline_basis"}
# Programme-only keys (never published for jobs/internships/hackathons).
PROGRAMME_ONLY_KEYS = {"funding_amount_usd", "intl_eligible", "levels", "requirements", "duration",
                       "covers", "gender", "age_limit", "underrepresented", "funding_currency",
                       "funding_amount", "funding_period", "summary", "next_cycle_hint",
                       "last_deadline", "source_kind"}
# Programmes and hackathons share the placeholder->NULL rules.
PLACEHOLDER_NULL_TYPES = {"hackathon", "programme", "contribution", "job", "internship"}
DESCRIPTION_MAX_TYPES = {"hackathon", "programme", "contribution", "job", "internship"}
RETRY_DELAYS = (1, 3)  # GET / idempotent-upsert retry backoff (seconds)
JOB_TYPES = {"job", "internship"}
# Hackathon-style keys that job/internship rows also publish.
JOB_SHARED_KEYS = {"logo_url", "region", "participants"}
# Job/internship-only keys (never published for other types).
JOB_ONLY_KEYS = {
    "employment_type", "workplace", "salary_min", "salary_max", "salary_currency",
    "salary_text", "salary_interval", "posted_at", "level", "team",
    "company_display_name",
}
JOB_DESCRIPTION_MAX = 300
# Hackathon keys that contributions also publish.
CONTRIBUTION_SHARED_KEYS = {"logo_url", "region", "mode"}
# Contribution-only keys (never published for other types).
CONTRIBUTION_ONLY_KEYS = {"repo_description", "updated_at"}

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Fields surfaced into the `extra` jsonb, by relevance. Null/empty are dropped.
EXTRA_KEYS = [
    # jobs / internships
    "platform", "token", "job_id", "company_domain", "discipline", "skills", "salary",
    "season", "sponsorship", "program", "segment", "posting_age_days",
    "employment_type", "workplace", "salary_min", "salary_max", "salary_currency",
    "salary_text", "salary_interval", "posted_at", "level", "team",
    "company_display_name", "openings", "views", "registration_start", "festival", "prizes",
    # contributions
    "repo", "labels", "language", "difficulty", "difficulty_signal",
    "issue_number", "repo_stars", "discovery_source", "repo_description", "updated_at",
    # hackathons
    "prize", "tags", "start_date", "end_date", "is_online",
    "registration_deadline", "source", "logo_url", "status", "themes",
    "participants", "mode", "region", "organizer_domain", "deadline_basis",
    "source_kind", "listed_on", "team_min", "team_max", "tracks", "timezone",
    "prize_pool_usd", "top_prize", "rounds", "perks", "stipend",
    # programmes
    "organizer", "programme_status", "opening_date", "opportunity_type",
    "international_eligibility", "funding_amount_usd", "intl_eligible", "levels",
    "requirements", "duration", "covers", "gender", "age_limit", "underrepresented",
    "funding_currency", "funding_amount", "funding_period", "summary", "next_cycle_hint",
    "last_deadline", "source_kind",
    # provenance (all types)
    "source_mechanism", "source_confirmation", "official_url",
    "application_url",
]


# --------------------------------------------------------------------------- #
# Classification + id
# --------------------------------------------------------------------------- #
def record_type(r: dict) -> str:
    if r.get("record_type"):
        return r["record_type"]
    if r.get("is_internship"):
        return "internship"
    return "job"




def is_senior_job(r: dict) -> bool:
    """A job (never an internship) whose title/experience marks it senior.
    Senior is the sweep's verdict (``level``/``stage_resolved``) or the seniority the row is served with
    (``core.roles.level_of``: "Princ Engr", "Member of Technical Staff", "Staff Engineer", a people manager,
    a director), so a row is never served with a level the scope excludes."""
    if record_type(r) != "job" or r.get("is_internship"):
        return False
    if r.get("level") == "senior" or r.get("stage_resolved") == "senior":
        return True
    return roles.row_level(r, "job") in roles.SENIOR_LEVELS


def rollout_job(r: dict) -> bool:
    """A job that is served only through the job-level rollout (core.job_scope): a senior one,
    or one the sweep kept only because the rollout serves its title (``title_senior``)."""
    return record_type(r) == "job" and not r.get("is_internship") and (
        bool(r.get("title_senior")) or is_senior_job(r))


def _senior_job(r: dict) -> bool:
    """The serving rule: a rollout job the rollout does not serve (all of them while it is off)."""
    return rollout_job(r) and not job_scope.admits(r)


NON_TECH = "non_tech"  # serving-rule reason (core.removal_guard: a rule removal, always applied)


def _non_tech_job(r: dict) -> bool:
    """A posting whose role family is not served (core.roles.served_family): a non-tech
    full-time job (owner decision 2026-12-13), or a non-tech "internship" that is no internship.
    Internships of every field are served (owner decision 2026-12-22). The row stays in the
    lake (hidden, not deleted)."""
    rtype = record_type(r)
    if rtype not in JOB_TYPES:
        return False
    return not roles.served_family(roles.row_family(r), rtype == "internship", r.get("title"))


SINGLE_INSTITUTION = "single_institution"  # serving-rule reason (core.removal_guard: a rule removal, always applied)


def single_institution(r: dict) -> bool:
    """A row the single-institution rule leaves unserved (owner decision 2026-12-20; the row stays in the lake):
    its scope is not served (``audience.served_scope``: one institution's own current students; entrance awards
    are served), or it was read from a university portal while the portals are off
    (``university_portals.served_source``), whatever scope its list text gave it."""
    return not audience.served_scope(r) or not university_portals.served_source(r)


def _closed_and_past(r: dict) -> bool:
    """Programme whose status is closed and whose deadline is already past."""
    if r.get("record_type") != "programme" or r.get("programme_status") != "closed":
        return False
    deadline = r.get("deadline")
    return bool(isinstance(deadline, str) and DATE_RE.match(deadline)
                and deadline < _today())


def _today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _past_deadline_open(r: dict) -> bool:
    """Row (jobs and internships included) whose deadline is strictly before today (UTC) and that is not an upcoming (next-cycle) programme.
    Rows with no deadline are unaffected.

    Hackathons: registration is closed once the deadline passes, so they stop serving
    (event end >= today alone is not enough). Programmes with a past deadline are closed
    (collection turns recurring ones into upcoming with deadline=None).
    Applies to live and needs_confirmation rows alike; verified records included.
    """
    if r.get("programme_status") == "upcoming" or r.get("status") == "upcoming":
        return False
    deadline = _as_date(_first(r.get("deadline"), r.get("registration_deadline")))
    return bool(deadline and deadline < _today())


def is_serving(r: dict) -> bool:
    if _closed_and_past(r) or _past_deadline_open(r):
        return False
    if _senior_job(r):  # product scope: students and early-career people
        return False
    if _non_tech_job(r):  # product scope: tech jobs; internships in every field
        return False
    if single_institution(r):  # product scope: programmes open beyond one institution
        return False
    if lifecycle.withheld(r):  # orphaned seed, duplicate or other owner: never served, whatever its flags
        return False
    if r.get("is_duplicate") is True:  # a fresher twin is serving instead
        return False
    return lifecycle.servable(r)


def stable_id(r: dict) -> str:
    t = record_type(r)
    if t in ("job", "internship"):
        url = r.get("url") or ""
        if url:
            return "job:" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
        return "job:{}:{}:{}".format(
            r.get("platform") or "na", r.get("token") or "na",
            r.get("job_id") or "na")
    if t == "programme":
        return "programme:{}".format(r.get("programme_id"))
    if t == "contribution":
        return "contribution:{}".format(r.get("contribution_id"))
    if t == "hackathon":
        return "hackathon:{}".format(r.get("hackathon_id"))
    return "unknown:{}".format(r.get("job_id") or r.get("url"))


# --------------------------------------------------------------------------- #
# Mapping
# --------------------------------------------------------------------------- #
def _first(*vals):
    for v in vals:
        if v not in (None, "", []):
            return v
    return None


def _as_date(v):
    """Return v if it is a YYYY-MM-DD date string, else None (column is date)."""
    if isinstance(v, str) and DATE_RE.match(v):
        return v
    return None


def _truncate(v, n=200):
    if not v:
        return None
    s = str(v)
    return s[:n]


# Programme kinds whose title must name the programme, not only its organisation
# (startup, community and open-source programmes are often named after their organiser:
# "Techstars", "Outreachy").
ORG_TITLE_KINDS = frozenset(("fellowship", "scholarship", "grant", "research", "research_programme",
                             "internship", "internship_programme"))


def _org_title_kind(r: dict) -> bool:
    return r.get("category") in ORG_TITLE_KINDS or r.get("opportunity_type") in ORG_TITLE_KINDS


def _org_url(r: dict):
    return _first(r.get("official_url"), r.get("url"), r.get("application_url"))


def recovered_title(r: dict):
    """Programme name recovered from a scraped table-row title, or, for a title that names no
    programme (generic link text, or only the organisation's name: "Cornell"), from the
    headings of the official page the row's last good read stored (core.page_subject);
    else None (the serving gate then withholds the row)."""
    if record_type(r) != "programme":
        return None
    title = _first(r.get("title"), r.get("programme_name"), r.get("organizer"))
    if title and serving_quality.title_gate(title) == "scrape_junk_title":
        return serving_quality.recover_table_title(title)
    if title and (page_subject.name_is_link_text(title)
                  or (_org_title_kind(r) and serving_quality.org_name_title(title, r.get("organizer"), _org_url(r)))):
        return page_subject.stored_name(r)
    return None


def _display_title(r: dict, t: str):
    title = _first(r.get("title"), r.get("programme_name"), r.get("organizer"), r.get("repo"))
    if t == "programme" and title:
        return recovered_title(r) or serving_quality.clean_title(title)
    return title


_looks_like_hostname = org_names.is_hostname  # the one hostname rule (core/org_names)


def _display_company(r: dict):
    """Org name for ``company``. Programmes whose company is a bare hostname
    (``cis.mpg.de``) prefer a real organiser/source name when one exists."""
    company = _first(r.get("company_name"), r.get("company"), r.get("organizer"))
    if record_type(r) == "programme" and _looks_like_hostname(company):
        for alt in (r.get("organizer"), r.get("organizer_name"), r.get("source_name")):
            if alt and not _looks_like_hostname(alt) and str(alt).strip().casefold() not in HACKATHON_PLACEHOLDERS:
                return alt
    return company


def map_row(r: dict) -> dict:
    t = record_type(r)
    verified = bool(r.get("manually_verified")) or bool(r.get("verified_by"))
    columns = lifecycle.legacy_columns(r)  # legacy Supabase liveness columns, derived from the state
    deadline = _as_date(_first(r.get("deadline"), r.get("registration_deadline")))

    extra = {}
    for k in EXTRA_KEYS:
        if k in HACKATHON_ONLY_KEYS and t != "hackathon" and not (
                t == "programme" and k in PROGRAMME_SHARED_KEYS) and not (
                t == "contribution" and k in CONTRIBUTION_SHARED_KEYS) and not (
                t in JOB_TYPES and k in JOB_SHARED_KEYS):
            continue
        if k in JOB_ONLY_KEYS and t not in JOB_TYPES:
            continue
        if k in CONTRIBUTION_ONLY_KEYS and t != "contribution":
            continue
        if k in PROGRAMME_ONLY_KEYS and t != "programme" and not (
                t in JOB_TYPES and k in ("gender", "source_kind")):
            continue
        v = r.get(k)
        if v not in (None, "", []):
            if t in PLACEHOLDER_NULL_TYPES and isinstance(v, str) and v.strip().casefold() in HACKATHON_PLACEHOLDERS:
                continue
            extra[k] = v
    for k in ("official_url", "application_url"):  # official-first: aggregator links are discovery only
        if aggregators.is_aggregator_url(extra.get(k)):
            del extra[k]
    if (aggregators.is_platform_url(extra.get("official_url"))  # a platform is an apply link only
            and not aggregators.is_official_link(r, extra.get("official_url"))):
        del extra["official_url"]
    if t in JOB_TYPES and not extra.get("logo_url"):
        logo = jobmeta.favicon_logo(extra.get("company_domain"))
        if logo:
            extra["logo_url"] = logo
    if t == "programme":
        extra["programme_status"] = r.get("programme_status") or "unknown"
        extra.setdefault("deadline_basis", "unknown")
        if lifecycle.is_predicted(r):
            # Served from a predicted next cycle (core.cycles): say so, never "closed".
            extra["programme_status"] = "upcoming"
            extra["deadline_basis"] = "predicted_cycle"
            extra["next_cycle_hint"] = cycles.prediction_text(r)

    eligibility = _first(r.get("eligibility"), r.get("international_eligibility"))
    funding = r.get("funding")
    location = r.get("location")
    if t == "programme":
        # Real eligibility text only: placeholders and the bare "confirmed"
        # international flag are not eligibility.
        eligibility = _first(r.get("eligibility"))
        location = clean_location(location)
    if t in PLACEHOLDER_NULL_TYPES:
        if str(eligibility or "").strip().casefold() in HACKATHON_PLACEHOLDERS:
            eligibility = None
        if str(funding or "").strip().casefold() in HACKATHON_PLACEHOLDERS:
            funding = None

    return {
        "id": stable_id(r),
        "type": t,
        "category": r.get("category"),
        "title": _display_title(r, t),
        "company": _display_company(r),
        "location": location,
        "location_bucket": r.get("location_bucket"),
        "url": aggregators.row_official_first(
            r, _first(r.get("url"), r.get("official_url"), r.get("application_url")), None)[0],
        "is_live": columns.is_live,
        "surfaced": bool(r.get("surfaced", True)),
        "is_internship": bool(r.get("is_internship", False)),
        "technical": r.get("technical"),
        "needs_confirmation": columns.needs_confirmation,
        "last_checked": _first(r.get("last_checked_at"), r.get("last_seen")),
        "verified": verified,
        "description": (
            jobmeta.snippet(r.get("description"), JOB_DESCRIPTION_MAX)
            if t in JOB_TYPES else
            _truncate(r.get("description"),
                      HACKATHON_DESCRIPTION_MAX if t in DESCRIPTION_MAX_TYPES else 200)),
        "deadline": deadline,
        "eligibility": eligibility,
        "funding": funding,
        "extra": extra,
    }


_LINK_KEYS = aggregators.LINK_KEYS


def _links(r: dict) -> list:
    return aggregators.row_links(r)


def aggregator_only(r: dict) -> bool:
    """Every link on the row is an aggregator/job board (official-first: discovery only)."""
    return aggregators.aggregator_only(r)


# A programme id a hub gave ("open_source-hub-www-..."), not a hand-listed one.
_HUB_ID = re.compile(r"^[a-z_]+-hub-")
# Categories where a hub's programme must name its kind to be served, not only to be read: a seed refused at
# collection is never read again, so without this its old row would stay.
_NAME_SAYS_KIND = ("open-source-programmes",)


def unnamed_kind(r: dict) -> bool:
    from categories.programme_core import _programme_has_noun  # the collectors' own gate (no I/O)
    category = r.get("category")
    return bool(category in _NAME_SAYS_KIND and _HUB_ID.match(str(r.get("programme_id") or ""))
                and not _programme_has_noun(_first(r.get("programme_name"), r.get("title")), category))


def quality_reason(r: dict):
    """Why a (serving-eligible) non-job row must not be served, else None."""
    t = record_type(r)
    if t != "contribution":
        links = _links(r)
        if links and all(serving_quality.is_auth_url(u) for u in links):
            return "link_login"
        why = aggregators.withheld_reason(r)  # no official source: never served (the row stays in the lake)
        if why:
            return why
    if t in JOB_TYPES or t == "contribution":
        return None
    if "link_dead" in (r.get("link_quality") or ()):
        return "link_dead"
    host = linkcheck._split(str(r.get("official_url") or ""))[0]
    if t == "programme" and aggregators.is_aggregator_host(host):
        return "link_aggregator"
    title = _first(r.get("title"), r.get("programme_name"), r.get("organizer"))
    if t == "programme" and unnamed_kind(r):
        return "missing_programme_noun"
    if t == "programme" and serving_quality.event_gate(_first(r.get("programme_name"), r.get("title")), r.get("category")):
        return "event_not_programme"
    url = _first(r.get("url"), r.get("official_url"), r.get("application_url"))
    eligibility = _first(r.get("eligibility"))
    if t == "programme":
        title = recovered_title(r) or title
    if t == "hackathon":
        return (serving_quality.hackathon_gate(title, _first(r.get("organizer"), r.get("company")), eligibility)
                or serving_quality.audience_gate(r, title, eligibility, stable_id(r)))
    if t == "programme":
        return (serving_quality.job_posting_gate(r, serving_quality.clean_title(title))
                or serving_quality.title_gate(title, url)
                or (serving_quality.ORG_NAME_TITLE if _org_title_kind(r) and serving_quality.org_name_title(
                    title, r.get("organizer"), _org_url(r)) else None)
                or page_subject.gone(r)
                or page_subject.taken_over(r)
                or page_subject.mismatch(r)
                or serving_quality.audience_gate(r, serving_quality.clean_title(title), eligibility, stable_id(r)))
    return None


def build_serving(lake: list, category: str = None, foreign=(), report=None) -> list:
    """Rows to publish. ``foreign``: live rows of other programme categories
    (see serving_quality.candidate) used only for cross-category dedupe.
    ``report`` (dict) collects {row_id: reason} for dropped rows."""
    report = report if report is not None else {}
    kept = []
    for r in lake:
        if not (is_serving(r) and (category is None or shards.shard_of(r) == category)):
            continue
        why = quality_reason(r)
        if why:
            report[stable_id(r)] = why
            continue
        rt = recovered_title(r)
        if rt:
            print("title recovered: {} -> {}".format(
                _first(r.get("title"), r.get("programme_name"))[:80], rt))
        kept.append(r)
    cands, by_id = [], {}
    for r in kept:
        if record_type(r) != "programme":
            continue
        m = map_row(r)
        cands.append(serving_quality.candidate(r, m["id"], m["title"], m["company"], m["url"]))
    losers = serving_quality.dedupe(cands, foreign)
    for lid, wid in losers.items():
        report[lid] = "duplicate_of:" + wid
    return _one_per_id([map_row(r) for r in kept if stable_id(r) not in losers], report)


def _one_per_id(rows: list, report: dict) -> list:
    """One row per id, the last one winning, as the D1 sync keys them (sync_d1 plan: {id: rec}).
    Postgres rejects an upsert batch that names an id twice (ON CONFLICT ... a second time)."""
    out = {}
    for m in rows:
        if m["id"] in out:
            report[m["id"]] = "same_id_rows"
        out[m["id"]] = m
    return list(out.values())


RETIRE_GUARD_RATIO = 0.5
RETIRE_GUARD_MIN = 20
# Stored columns the retire guard reads (core.removal_guard.already_hidden_supabase).
GUARD_COLS = "is_live,needs_confirmation,deadline"


def unserved_reason(r: dict):
    """Why a lake row is not served, or None if it is. Mirrors is_serving + quality_reason.
    Serving-rule reasons (senior_job, non_tech, single_institution, duplicate, quality-gate reasons) and liveness reasons
    (withheld hidden_reason, deadline_passed, the lifecycle state) are told apart by
    core.removal_guard.classify."""
    if _senior_job(r):
        return "senior_job"
    if _non_tech_job(r):
        return NON_TECH
    if single_institution(r):
        return SINGLE_INSTITUTION
    if r.get("is_duplicate") is True:
        return "duplicate"
    if lifecycle.withheld(r):
        return r.get("hidden_reason")
    if _closed_and_past(r) or _past_deadline_open(r):
        return lifecycle.DEADLINE_PASSED
    if not lifecycle.servable(r):
        return lifecycle.state(r)
    return quality_reason(r)


def explain_unserved(lake: list, category: str = None, serving_ids=(), dropped=None) -> dict:
    """{id: reason} for rows still in the lake (in ``category``) but not served: a decided state,
    so retiring them is not a bad read (core.removal_guard). ``dropped``: build_serving's report
    (quality reasons and duplicates)."""
    dropped, serving_ids, out = dropped or {}, set(serving_ids), {}
    for r in lake:
        if not isinstance(r, dict) or (category is not None and shards.shard_of(r) != category):
            continue
        sid = stable_id(r)
        if sid in serving_ids:
            continue
        why = dropped.get(sid) or unserved_reason(r)
        if why:
            out[sid] = why
    return out


_SCOPE_ID_PREFIX = {"hackathon": "hackathon:", "contribution": "contribution:",
                    "programme": "programme:"}


def _classify_retire(existing, to_retire, explained, today=None):
    """-> (removal_guard.Split, guard base) for soft-retiring ``to_retire``."""
    if not isinstance(explained, dict):
        explained = {i: "explained" for i in explained}
    stored = existing if isinstance(existing, dict) else {i: {} for i in existing}
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    sp = removal_guard.split(sorted(to_retire), explained, stored, removal_guard.already_hidden_supabase, today)
    return sp, removal_guard.guard_base(stored.values(), removal_guard.already_hidden_supabase, today, sp)


def retire_split(existing, to_retire, explained, tripped: bool = False, today=None) -> str:
    """The removal split line of a retire plan (guarded = the guarded count when the guard trips)."""
    sp, _ = _classify_retire(existing, to_retire, explained, today)
    return sp.format(len(sp.guarded_ids) if tripped else 0)


def plan_retire(existing, serving_ids, category: str = None,
                force: bool = False, explained=(), today=None):
    """Return (ids_to_retire, error). With ``category`` only ids that belong
    to that category's record types (by id prefix) can ever be retired, so a
    scoped run cannot touch another category even if ``existing`` leaked.
    ``existing``: ids, or {id: stored row} with is_live / needs_confirmation / deadline.
    ``explained``: {id: reason} still in the lake but not served (explain_unserved).
    Rule removals and liveness removals of rows the store already hides never count
    toward the guard; newly unserved and missing rows do (core.removal_guard)."""
    to_retire = set(existing) - set(serving_ids)
    if category is not None and shards.is_job_shard(category):
        prefixes = ("job:",)
        to_retire = {i for i in to_retire if i.startswith(prefixes)}
    elif category is not None:
        prefixes = tuple(_SCOPE_ID_PREFIX[t] for t, _ in shards.SHARD_SCOPES[category])
        to_retire = {i for i in to_retire if i.startswith(prefixes)}
    sp, base = _classify_retire(existing, to_retire, explained, today)
    guarded = sp.guarded_ids
    err = None
    if (not force and len(existing) >= RETIRE_GUARD_MIN
            and len(guarded) > base * RETIRE_GUARD_RATIO):
        err = ("would soft-retire %d guarded rows (newly unserved or missing from the lake) vs %d "
               "served (>%d%%); pass --force-retire if intended [%s]"
               % (len(guarded), base, int(RETIRE_GUARD_RATIO * 100), sp.format(len(guarded))))
    return sorted(to_retire), err


# --------------------------------------------------------------------------- #
# Supabase / PostgREST client
# --------------------------------------------------------------------------- #
class Supabase:
    def __init__(self, url: str, key: str):
        self.base = url.rstrip("/") + "/rest/v1"
        self.key = key

    def _headers(self, extra=None):
        h = {
            "apikey": self.key,
            "Authorization": "Bearer " + self.key,
            "Content-Type": "application/json",
            "User-Agent": UA,
            "Accept": "application/json",
        }
        if extra:
            h.update(extra)
        return h

    def _request(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers=self._headers(headers))
        # GET and idempotent upserts (POST ... on_conflict merge) are safe to retry.
        attempts = 3 if method == "GET" or (method == "POST" and "on_conflict=" in path) else 1
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req) as resp:
                    raw = resp.read().decode()
                    return resp.status, resp.headers, raw
            except urllib.error.HTTPError as e:
                e.body_text = e.read().decode(errors="replace")[:300]
                if e.code < 500 or attempt == attempts - 1:
                    raise
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == attempts - 1:
                    raise
            time.sleep(RETRY_DELAYS[attempt])

    def fetch_all_ids(self, scopes=None):
        """Return {id: stored guard columns} of the serving rows in the table (paginated).

        ``scopes`` = [(type, category|None)] restricts the query server-side
        (used by --category so other categories' ids are never even listed).
        """
        if scopes is None:
            return self._fetch_ids("")
        ids = {}
        for t, c in scopes:
            f = "&type=eq.%s" % urllib.parse.quote(t, safe="")
            if c:
                f += "&category=eq.%s" % urllib.parse.quote(c, safe="")
            ids.update(self._fetch_ids(f))
        return ids

    def fetch_foreign_programmes(self, categories):
        """Read-only: live programme rows in categories OTHER than ``categories``,
        as serving_quality candidates (cross-category dedupe for scoped runs)."""
        out, offset, page = [], 0, 1000
        while True:
            status, hdrs, raw = self._request(
                "GET", "/%s?select=id,category,title,company,url,verified,"
                       "source_kind:extra->>source_kind&type=eq.programme&or=(is_live.eq.true,needs_confirmation.eq.true)"
                       "&limit=%d&offset=%d" % (TABLE, page, offset),
                headers={"Range-Unit": "items"})
            rows = json.loads(raw) if raw else []
            for x in rows:
                if x.get("category") in categories:
                    continue
                out.append(serving_quality.candidate(
                    {"category": x.get("category"), "source_kind": x.get("source_kind"),
                     "verified": x.get("verified")},
                    x["id"], x.get("title"), x.get("company"), x.get("url")))
            if len(rows) < page:
                break
            offset += page
        return out

    def fetch_job_ids(self, shard: str):
        """{id: stored guard columns} of SERVING rows (live or needs_confirmation; retired rows are excluded so they are neither
        counted nor re-patched) of job/internship rows whose extra.platform
        belongs to ``shard``
        (filtered client-side so the catch-all shard needs no platform list)."""
        ids, offset, page = {}, 0, 1000
        while True:
            status, hdrs, raw = self._request(
                "GET", "/%s?select=id,platform:extra->>platform,%s&type=in.(job,internship)"
                       "&or=(is_live.eq.true,needs_confirmation.eq.true)&limit=%d&offset=%d"
                       % (TABLE, GUARD_COLS, page, offset),
                headers={"Range-Unit": "items"})
            rows = json.loads(raw) if raw else []
            for row in rows:
                if shards.job_shard_of_platform(row.get("platform")) == shard:
                    ids[row["id"]] = row
            if len(rows) < page:
                break
            offset += page
        return ids

    def _fetch_ids(self, flt):
        ids, offset, page = {}, 0, 1000
        while True:
            status, hdrs, raw = self._request(
                "GET", "/%s?select=id,%s%s&or=(is_live.eq.true,needs_confirmation.eq.true)&limit=%d&offset=%d"
                       % (TABLE, GUARD_COLS, flt, page, offset),
                headers={"Range-Unit": "items"})
            rows = json.loads(raw) if raw else []
            ids.update((row["id"], row) for row in rows)
            if len(rows) < page:
                break
            offset += page
        return ids

    def upsert(self, rows):
        """Upsert (on conflict id) a batch via merge-duplicates. A batch that
        still fails with a server error after retries is split in half (down
        to UPSERT_MIN_BATCH) so one slow or bad chunk cannot sink the run."""
        try:
            self._request(
                "POST", "/%s?on_conflict=id" % TABLE, body=rows,
                headers={"Prefer": "resolution=merge-duplicates,return=minimal"})
        except urllib.error.HTTPError as e:
            if e.code < 500 or len(rows) <= UPSERT_MIN_BATCH:
                raise
            mid = len(rows) // 2
            print("upsert: HTTP %d on %d rows, splitting" % (e.code, len(rows)), flush=True)
            self.upsert(rows[:mid])
            self.upsert(rows[mid:])

    def retire(self, ids):
        """Soft-retire: set is_live=false for the given ids (batched).

        Ids may embed URLs (contributions/hackathons), so each value is
        double-quoted (handles commas) and percent-encoded for the query
        string.
        """
        def retire_chunk(chunk):
            in_list = ",".join(
                '"%s"' % urllib.parse.quote(
                    x.replace("\\", "\\\\").replace('"', ''), safe="")
                for x in chunk)
            try:
                self._request(
                    "PATCH", "/%s?id=in.(%s)" % (TABLE, in_list),
                    body=dict(lifecycle.RETIRED_COLUMNS),
                    headers={"Prefer": "return=minimal"})
                return 0
            except urllib.error.HTTPError as e:
                if e.code not in (400, 414):
                    raise
                if len(chunk) > 1:
                    middle = len(chunk) // 2
                    return (retire_chunk(chunk[:middle]) +
                            retire_chunk(chunk[middle:]))
                print("RETIRE SKIP id=%s http=%s body=%s" % (
                    repr(chunk[0])[:200], e.code,
                    getattr(e, "body_text", "")))
                return 1

        skipped = 0
        for i in range(0, len(ids), RETIRE_BATCH):
            skipped += retire_chunk(ids[i:i + RETIRE_BATCH])
        return skipped


# --------------------------------------------------------------------------- #
# Report helpers
# --------------------------------------------------------------------------- #
def summarize(mapped: list):
    by_type, dups = {}, {}
    seen = {}
    nc = 0
    for m in mapped:
        by_type[m["type"]] = by_type.get(m["type"], 0) + 1
        if lifecycle.is_pending_projection(m):
            nc += 1
        seen[m["id"]] = seen.get(m["id"], 0) + 1
    dups = {k: v for k, v in seen.items() if v > 1}
    return by_type, nc, len(seen), dups


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true",
                    help="perform writes (default: dry-run, writes nothing)")
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--category", choices=list(shards.ALL_SHARDS),
                    help="publish and soft-retire ONLY this category's rows")
    ap.add_argument("--force-retire", action="store_true",
                    help="bypass the >50%% soft-retire guard")
    args = ap.parse_args()
    dry = not args.execute
    cat = args.category
    job_shard = bool(cat) and shards.is_job_shard(cat)
    scopes = shards.SHARD_SCOPES[cat] if cat and not job_shard else None

    if not LAKE_PATH.exists():
        print("ERROR: lake not found at %s — restore it from S3 first "
              "(aws s3 cp s3://$AWS_S3_BUCKET/lake/opportunities.json %s)"
              % (LAKE_PATH, LAKE_PATH), file=sys.stderr)
        return 2

    if cat:
        lake = shards.read_rows(str(LAKE_PATH))
    else:
        # whole lake = main + any local shards (shards override main copies)
        lake = shards.load_whole_lake(str(LAKE_PATH))
    foreign = []
    url0, key0 = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_KEY")
    if cat and not job_shard and url0 and key0 and any(t == "programme" for t, _ in scopes):
        try:  # read-only; failure just skips cross-category dedupe
            foreign = Supabase(url0, key0).fetch_foreign_programmes(
                {c for t, c in scopes if t == "programme"})
        except Exception as e:  # noqa: BLE001
            print("cross-category dedupe skipped: %s" % e)
    dropped = {}
    mapped = build_serving(lake, cat, foreign, dropped)
    by_type, nc, uniq, dups = summarize(mapped)

    print("=" * 64)
    print("MODE: %s%s" % ("DRY-RUN (nothing written)" if dry else "EXECUTE",
                         " [category=%s]" % cat if cat else ""))
    print("lake rows total        : %d" % len(lake))
    print("serving rows to publish: %d" % len(mapped))
    print("quality-gate drops     : %d" % len(dropped))
    for rid, why in sorted(dropped.items())[:40]:
        print("  DROP %s  (%s)" % (rid, why))
    print("-" * 64)
    print("count by type:")
    for t in sorted(by_type, key=lambda k: -by_type[k]):
        print("  %-13s %d" % (t, by_type[t]))
    print("needs_confirmation rows: %d" % nc)
    print("-" * 64)
    print("id uniqueness: %d ids, %d unique, %d colliding"
          % (len(mapped), uniq, len(dups)))
    if dups:
        for k, v in list(dups.items())[:10]:
            print("  COLLISION %s x%d" % (k, v))

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY")

    if dry:
        print("-" * 64)
        print("SAMPLE MAPPED ROWS (one per type where available):")
        shown = set()
        for want in ("job", "programme", "contribution", "hackathon",
                     "internship"):
            for m in mapped:
                if m["type"] == want and want not in shown:
                    shown.add(want)
                    print("\n--- %s ---" % want)
                    print(json.dumps(m, indent=2, ensure_ascii=False,
                                     default=str))
                    break
            if len(shown) >= args.samples and want == "contribution":
                break
        # read-only connectivity + removal preview (no writes)
        print("-" * 64)
        if url and key:
            try:
                client = Supabase(url, key)
                existing = (client.fetch_job_ids(cat) if job_shard
                            else client.fetch_all_ids(scopes))
                serving_ids = {m["id"] for m in mapped}
                to_retire, _ = plan_retire(existing, serving_ids, cat, True,
                                           explain_unserved(lake, cat, serving_ids, dropped))
                print("Supabase reachable (read-only). existing rows: %d"
                      % len(existing))
                print("would upsert: %d ; would soft-retire (is_live=false): %d"
                      % (len(mapped), len(to_retire)))
            except urllib.error.HTTPError as e:
                print("Supabase read check failed: HTTP %s %s"
                      % (e.code, e.read().decode()[:200]))
            except Exception as e:  # noqa: BLE001
                print("Supabase read check skipped: %s" % e)
        else:
            print("SUPABASE_URL / SUPABASE_SERVICE_KEY not set — skipping "
                  "read-only connectivity check.")
        print("=" * 64)
        print("DRY-RUN complete. Nothing was written to Supabase.")
        return 0

    # --- EXECUTE path ---
    if not (url and key):
        print("ERROR: SUPABASE_URL / SUPABASE_SERVICE_KEY required for --execute",
              file=sys.stderr)
        return 2
    client = Supabase(url, key)
    existing = (client.fetch_job_ids(cat) if job_shard
                else client.fetch_all_ids(scopes))
    serving_ids = {m["id"] for m in mapped}
    to_retire, guard_err = plan_retire(existing, serving_ids, cat, args.force_retire,
                                       explain_unserved(lake, cat, serving_ids, dropped))
    if guard_err:
        print("ERROR: " + guard_err, file=sys.stderr)
        return 3
    for i in range(0, len(mapped), UPSERT_BATCH):
        try:
            client.upsert(mapped[i:i + UPSERT_BATCH])
        except urllib.error.HTTPError as e:
            ids = [m["id"] for m in mapped[i:i + UPSERT_BATCH]]
            print("ERROR: upsert batch %d failed: HTTP %s %s (first ids: %s)" % (
                i // UPSERT_BATCH, e.code, getattr(e, "body_text", ""), ids[:3]), file=sys.stderr)
            raise
        print("upserted %d/%d" % (min(i + UPSERT_BATCH, len(mapped)), len(mapped)))
    skipped = client.retire(to_retire) if to_retire else 0
    print("retire skipped: %d" % skipped)
    print("done. upserted=%d soft_retired=%d" % (len(mapped), len(to_retire)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
