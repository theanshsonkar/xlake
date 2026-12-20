"""Reference document for one programme (or hackathon) page (pure, no I/O).

``reference_doc(row, today, slug=None)`` turns one lake programme or hackathon row into the
document a reference-site programme page is rendered from; ``slugs_for(rows,
assigned)`` gives every row of a category a stable, unique slug, honouring the
category's slug registry (``update_registry``); ``docs_for(rows, today, assigned)``
does both; ``index_entry`` is a doc's line in the category index. Nothing is
fetched and nothing is written: this is a projection like ``pipeline/rowshape``
(whose mapping it reuses), not an inference step. No new prose is generated; ``summary`` is the row's stored summary.

Which shards get pages, and the D1 DB each lives in: ``CATEGORY_DB``.

Who gets a doc: a programme or hackathon row (``DOC_FACTS``) with at least one
official link (``aggregators.official_first``). An aggregator-only or
platform-only row (``aggregators.withheld_reason``) or a row the single-institution rule leaves unserved
(``publish_supabase.single_institution``) gets no doc (None). Closed, listed and recheck_due programmes get a doc; whether search engines
may index it is ``indexable``.

Document shape::

  slug, id, category (shard name), title, organizer, logo, official_url, apply_url,
  logo         the organiser's http(s) logo (``rowshape.programme_logo``: never an
               aggregator or job-board host; the host's crisp logo from ``core.org_logo``
               first), else None (the site then shows the organiser's name)
  state        open | upcoming | listed | recheck_due | closed (see ``doc_state``;
               the lifecycle states, the same words as the API's status)
  predicted    True when the page is upcoming from a predicted next cycle
  facts        {name: {value, quote, url}} for deadline, opens, eligibility,
               funding, location, level (a hackathon: deadline = registration or
               submission deadline, opens, event_dates {start, end|null}, eligibility,
               prizes, location, level; no funding). A fact is present ONLY when the
               row has an official quote for it (an http(s), non-aggregator evidence
               URL); a value with no quote is omitted, never shown unquoted. A
               platform's source date fields (Devpost, Unstop, Devfolio APIs) are
               never a quote.
  cycles       past cycles, oldest first: {deadline, opens, recorded_on, evidence}.
               ``evidence`` is {quote, url[, archived, captured_at, original_url]}
               only when a stored quote states that cycle's date, else None
               (the date was recorded from the official page without a quote).
  prediction   the engine's served next-cycle prediction (``core.cycles``), else None:
               {expected_opens, expected_deadline, basis, cycles_seen, evidence,
               archive_evidence, expires_after}
  last_checked last official read (``last_checked_at``)
  last_confirmed  day of the last successful read that found it on its official page
               (``lifecycle.last_confirmed``), else None
  recheck_reason  on a recheck_due page, why (``lifecycle.recheck_reason``:
               not_confirmed_recently | blocked | site_unreachable | details_unconfirmed),
               else None
  audience     who it is for (``core.audience`` kind: student | school | postdoc | experienced | unknown)
  experience_required  the official experienced-only sentence (core.audience, at most 300 characters),
               else None; such a programme is ranked after those open to students and freshers
  summary      the row's stored summary, at most 300 characters
  indexable, noindex_reason

Fact rules: the deadline is quoted only when ``deadline_audit`` judges its quote
``ok`` (the quote writes the date out under a deadline label): the row's own
evidence quote, else the deadline the confirmed official page states
(``official_link``) when it is the served date; opens only when ``rowshape`` serves
the opening date (a quote writes it out) and the row is not predicted; level only
for the levels the eligibility quote names. Hackathons: event_dates only when an
official dates quote (``EVENT_DATE_KEYS``, else the confirmed official page's quote)
writes the start date out (end only when it writes that out too); prizes only when
an official prize quote (``PRIZE_KEYS``) states every amount in the prize text;
location also from the dates quote when it writes the place out (the place alone). Location
(every record type) only from a quote that writes the place out.

Indexable gate (first failing reason is ``noindex_reason``):
  job_posting      the official page is one job posting (``serving_quality``)
  withheld         a duplicate, removed source or other owner (``lifecycle.withheld``)
  no_verdict       no lifecycle verdict yet
  no_official_url  ``official_url`` is missing or on an aggregator or application-platform host
  <quality reason> the serving quality gate (``publish_supabase.quality_reason``)
  few_quoted_facts facts backed by fewer than MIN_QUOTED_FACTS distinct quotes
  read_blocked     the last official read was blocked, and no prediction
  stale            not checked within FRESH_DAYS, and no evidence-backed prediction
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional

from core import aggregators, audience, cycles, lifecycle, page_facts, serving_quality, shards, tech_field
from core import levels as levels_rule
from pipeline import deadline_audit, rowshape
from pipeline import publish_supabase as ps

# Reference categories: shard -> the D1 DB (``export_d1.DB_NAMES``) its pages live in, the one
# place that names them. The DB is the one the shard's rows are served from
# (``export_d1.route`` by type): ``internship_programmes`` rows are type internship, so its
# pages sit in the internships DB beside the board sweep's postings (which never get pages).
# ``open_source`` gets pages for its programme rows only (GSoC, Outreachy, LFX ...): its single
# open-source issues are record type contribution, never in ``DOC_FACTS``, so they get no doc and
# stay API-only, beside the programmes in the same DB.
# Each DB holds one reference category, so a slug is unique in its DB's ``programme_ref``.
CATEGORY_DB = {
    "scholarships": "scholarships", "fellowships": "fellowships", "research": "research",
    "grants": "grants", "startup": "startup", "community": "community",
    "internship_programmes": "internships", "hackathons": "hackathons",
    "open_source": "open_source",
}
CATEGORIES = tuple(CATEGORY_DB)
MIN_QUOTED_FACTS = 2
# A closed programme is re-read every 30 days (core.recheck.INTERVAL_CLOSED); 15
# more days cover missed runs before a page counts as stale.
FRESH_DAYS = 45
SLUG_MAX = 80
FACT_NAMES = ("deadline", "opens", "eligibility", "funding", "location", "level")
# A hackathon's prize is its ``prizes`` fact (not funding), and it has event dates.
HACKATHON_FACT_NAMES = ("deadline", "opens", "event_dates", "eligibility", "prizes", "location", "level")
# Record types that get a doc, and their fact names (in doc order).
DOC_FACTS = {"programme": FACT_NAMES, "hackathon": HACKATHON_FACT_NAMES}
# Official evidence keys that quote a hackathon's event dates / prizes (hand verifications
# write ``program_dates`` and ``funding``).
EVENT_DATE_KEYS = ("event_dates", "program_dates", "dates")
PRIZE_KEYS = ("prizes", "prize", "funding")
PRIZE_MAX = 120

# Hub paths under /<category>/ that a programme slug must not take.
_RESERVED = re.compile(r"^(?:open|opening-soon|closing-[a-z]+-\d{4}|in-[a-z]+(?:-[a-z]+)?)$")


# --------------------------------------------------------------------------- #
# Slugs
# --------------------------------------------------------------------------- #
_Y = r"(?:19|20)\d{2}"
# A year or a two-year span ("2026", "2026-27", "2026/2027", "2026–27"), with an
# optional label ("AY 2026-27", "class of 2027", "academic year 2026-27").
_YEAR_LABEL = r"(?:(?:a\.?y\.?|f\.?y\.?|academic\s+year|financial\s+year|fiscal\s+year|session|class\s+of|batch\s+of|intake)\s*)?"
# A season right before the year ("Summer 2027") and an edition word right after
# it ("2027 Cohort") name the cycle too and go with it.
_EDITION_WORDS = r"(?:edition|cohort|batch|cycle|round|season|call|intake)"
_SEASON = r"(?:(?:spring|summer|fall|autumn|winter)\s+)?"
_YEARS = re.compile(r"\(?\b" + _YEAR_LABEL + _SEASON + _Y + r"(?:\s*[-–—/]\s*(?:" + _Y
                    + r"|\d{2}))?(?!\d)(?:\s+" + _EDITION_WORDS + r"\b)?\)?", re.I)
# Edition / cohort numbers: "27th edition", "edition 5", "cohort XII", "XXVII edition".
_ROMAN = r"(?=[ivxlcdm]+\b)m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
_EDITIONS = re.compile(
    r"\b\d{1,3}(?:st|nd|rd|th)\s+" + _EDITION_WORDS + r"\b"
    r"|\b" + _EDITION_WORDS + r"\s*(?:#|no\.?)?\s*(?:\d{1,3}|" + _ROMAN + r")\b"
    r"|\b" + _ROMAN + r"\s+" + _EDITION_WORDS + r"\b", re.I)
_LEAD_STOP = frozenset({"the", "a", "an", "of", "for"})
_TRAIL_STOP = frozenset({"the", "a", "an", "for", "of", "in", "and", "to", "on", "at", "by", "with"})


def _tokens(text: Any) -> List[str]:
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"['’]", "", s.lower())
    return re.findall(r"[a-z0-9]+", s)


def _join(tokens: List[str], limit: int = SLUG_MAX) -> str:
    """Tokens joined by '-', cut at a word boundary within ``limit``, with no
    dangling connective word at the end ("ministry-of-new-and" -> "ministry-of-new")."""
    kept: List[str] = []
    for t in tokens:
        if len("-".join(kept + [t])) > limit:
            break
        kept.append(t)
    if not kept and tokens:
        return tokens[0][:limit]
    while len(kept) > 1 and kept[-1] in _TRAIL_STOP:
        kept.pop()
    return "-".join(kept)


def slug_base(name: Any) -> str:
    """Slug of a programme name with its cycle dropped: years and year spans
    ("2026", "2026-27", "AY 2026-27", "class of 2027", "Summer 2027", "2027 Cohort") and
    edition numbers ("27th edition", "cohort XII", "XXVII edition"). A Roman numeral that is not next to an
    edition word stays ("John Paul II Scholarship"). '' when nothing is left."""
    text = _EDITIONS.sub(" ", _YEARS.sub(" ", str(name or "")))
    toks = _tokens(text)
    while toks and toks[0] in _LEAD_STOP:
        toks.pop(0)
    while toks and toks[-1] in _TRAIL_STOP:
        toks.pop()
    return _join(toks) if toks else ""


def _org_slug(row: dict, base: str) -> str:
    """Organiser part of a disambiguated slug: its acronym in brackets when it has
    one ("... Foundation (USIEF)"), else its name words not already in ``base``."""
    org = str(ps._display_company(row) or "")
    m = re.search(r"\(([A-Za-z][A-Za-z0-9&.\- ]{1,15})\)", org)
    if m:
        org = m.group(1)
    seen = set(base.split("-"))
    toks = [t for t in _tokens(org) if t not in seen]
    if not toks:
        toks = _tokens(str(row.get("organizer_domain") or "").split(".")[0])
    return _join(toks, 40)


def _name(row: dict) -> str:
    return ps._display_title(row, ps.record_type(row)) or ""


def _id_hash(row_id: str) -> str:
    return hashlib.sha1(row_id.encode("utf-8")).hexdigest()[:6]


def _slug_order(row: dict):
    """Who keeps the bare slug: served rows before withheld ones, then the row seen
    first (so a programme added later never moves an existing page), then the id."""
    held = lifecycle.withheld(row) or row.get("is_duplicate") is True
    return (held, str(row.get("first_seen") or "~"), ps.stable_id(row))


def slugs_for(rows: Iterable[dict], assigned: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """{stable id: slug} for every row that gets a doc, unique within the rows given
    (pass one category). ``assigned`` is the slug registry ({id: slug}, every slug
    ever given out in this category): an id in it keeps its slug whatever its name
    is now, and no slug in it is given to another id. Unassigned rows, in
    ``_slug_order``, take the bare name slug, then ``-<organiser>``, then
    ``-<id hash>``. A slug that equals a hub path (``open``,
    ``closing-<month>-<year>``...) is treated as taken."""
    assigned = assigned or {}
    out: Dict[str, str] = {}
    taken = set(assigned.values())
    for r in sorted((r for r in rows if _gets_doc(r)), key=_slug_order):
        rid = ps.stable_id(r)
        if rid in out:
            continue
        if assigned.get(rid):
            out[rid] = assigned[rid]
            continue
        base = slug_base(_name(r)) or _join(_tokens(_name(r))) or _join(_tokens(r.get("programme_id")))
        options = [base]
        org = _org_slug(r, base)
        if org:
            options.append(base + "-" + org)
        options.append(options[-1] + "-" + _id_hash(rid))
        slug = next((s for s in options if s not in taken and not _RESERVED.match(s)), None)
        if slug is None:  # even the hashed slug is taken (a registry slug): count up
            n = 2
            while "%s-%d" % (options[-1], n) in taken:
                n += 1
            slug = "%s-%d" % (options[-1], n)
        taken.add(slug)
        out[rid] = slug
    return out


# --------------------------------------------------------------------------- #
# Slug registry: {"ids": {id: slug}, "retired": {slug: id}}
# --------------------------------------------------------------------------- #
def registry_ids(registry: Any) -> Dict[str, str]:
    """The registry's {id: slug}, cleaned: string pairs only, and a slug held by two
    ids stays with the first id in sorted order (the other id gets a new slug)."""
    ids = registry.get("ids") if isinstance(registry, dict) else None
    out: Dict[str, str] = {}
    held = set()
    for rid, slug in sorted((ids or {}).items()):
        if isinstance(rid, str) and isinstance(slug, str) and slug and slug not in held:
            out[rid] = slug
            held.add(slug)
    return out


def update_registry(registry: Any, slugs: Dict[str, str]) -> dict:
    """The registry after a run that gave ``slugs`` ({id: slug} of the ids with a doc
    now). Assignments are only ever added: an id never loses or changes its slug.
    ``retired`` lists the slugs whose id has no doc now (the row left the lake or
    lost its official link), so the site can still resolve them; an id that
    comes back leaves ``retired`` and keeps its slug."""
    ids = registry_ids(registry)
    for rid, slug in slugs.items():
        ids.setdefault(rid, slug)
    retired = {slug: rid for rid, slug in ids.items() if rid not in slugs}
    return {"ids": dict(sorted(ids.items())), "retired": dict(sorted(retired.items()))}


# --------------------------------------------------------------------------- #
# Evidence helpers
# --------------------------------------------------------------------------- #
def _official(url: Any) -> bool:
    return isinstance(url, str) and url.startswith(("http://", "https://")) and not aggregators.is_aggregator_url(url)


def _evidence(row: dict) -> dict:
    ev = row.get("official_evidence")
    return ev if isinstance(ev, dict) else {}


def _quoted(item: Any, fallback_url: Optional[str]) -> Optional[Dict[str, str]]:
    """{quote, url} from one evidence item when it has a quote on an official URL."""
    if not isinstance(item, dict):
        return None
    quote = rowshape.scrub(item.get("quote"))
    url = item.get("url") or fallback_url
    return {"quote": quote, "url": url} if quote and _official(url) else None


def _fact(value: Any, ev: Optional[Dict[str, str]]) -> Optional[Dict[str, Any]]:
    if value in (None, "", []) or not ev:
        return None
    return {"value": value, "quote": ev["quote"], "url": ev["url"]}


def _states_date(quote: Any, iso: Any) -> bool:
    """The quote writes out this date (``core.page_facts.states_date``)."""
    return page_facts.states_date(quote, rowshape.to_date(iso))


def _deadline_fact(row: dict, std: dict, today: date) -> Optional[dict]:
    """The deadline with the quote the deadline audit judges ``ok``: the row's own evidence
    item, else the deadline the confirmed official page states (``official_link``) when it
    is the same date. Source date fields (a platform's API) are never a quote."""
    if not std.get("deadline"):
        return None
    judged = deadline_audit.classify(row, today)
    if judged.get("cls") == "ok":
        quote = judged.get("quote")
        for item in _evidence(row).values():  # the evidence item the audit read
            if isinstance(item, dict) and str(item.get("quote") or "").strip()[:300] == quote:
                return _fact(std["deadline"], _quoted(item, row.get("official_url")))
    link = _confirmed_link(row)
    stated = link.get("deadline") if isinstance(link.get("deadline"), dict) else {}
    if rowshape.to_date(stated.get("date")) != std["deadline"]:
        return None
    ev = _quoted({"quote": stated.get("quote"), "url": link.get("url")}, None)
    checked = _checked_on(link.get("checked_at")) or today
    if ev and deadline_audit.judge_quote(ev["quote"], std["deadline"], checked)[0] == "ok":
        return _fact(std["deadline"], ev)
    return None


def _confirmed_link(row: dict) -> dict:
    """The row's confirmed official-link record (``pipeline/official_links``) when it is the
    page the row serves, else {}."""
    link = row.get("official_link")
    if isinstance(link, dict) and link.get("outcome") == "confirmed" and link.get("url") == row.get("official_url"):
        return link
    return {}


def _named_levels(quote: str, level_quote: bool = False) -> List[str]:
    """Standard levels a quote names about its applicants (``core.levels.named``, served values):
    "a high school senior or graduate" names high school only, "mentored by PhD researchers" none.
    A level quote may be the programme's name as the page writes it (``core.levels.of_name``)."""
    named = levels_rule.named(quote)
    if not named and level_quote and not levels_rule.is_sentence(quote):
        named = levels_rule.of_name(quote)
    return rowshape._level_of(named)


def _event_dates_fact(row: dict) -> Optional[dict]:
    """{start, end} of a hackathon, quoted only by an official quote that writes the start
    date out; the end is kept only when the same quote states it too."""
    start, end = rowshape.to_date(row.get("start_date")), rowshape.to_date(row.get("end_date"))
    if not start:
        return None
    home = row.get("official_url")
    link = _confirmed_link(row)
    candidates = [_quoted(_evidence(row).get(k), home) for k in EVENT_DATE_KEYS]
    candidates.append(_quoted({"quote": link.get("quote"), "url": link.get("url")}, None) if link else None)
    for ev in candidates:
        if ev and _states_date(ev["quote"], start):
            stated_end = end if end and end != start and _states_date(ev["quote"], end) else None
            return _fact({"start": start, "end": stated_end}, ev)
    return None


def _prizes_fact(row: dict) -> Optional[dict]:
    """The hackathon's prize text, quoted only by an official prize quote that states every
    amount in it (a prize with no amount is not quoted)."""
    value = rowshape.scrub(row.get("prize") or row.get("top_prize"), PRIZE_MAX)
    amounts = page_facts.amounts(value)
    if not value or not amounts:
        return None
    for key in PRIZE_KEYS:
        ev = _quoted(_evidence(row).get(key), row.get("official_url"))
        if ev and set(amounts) <= set(page_facts.amounts(ev["quote"])):
            return _fact(value, ev)
    return None


def _naming(text: Optional[str], *items: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """The first quoted item whose quote writes ``text`` out (case-insensitive)."""
    want = " ".join(str(text or "").casefold().split())
    for ev in items:
        if want and ev and want in " ".join(ev["quote"].casefold().split()):
            return ev
    return None


def _facts(row: dict, std: dict, today: date, predicted: bool) -> Dict[str, dict]:
    ev, home = _evidence(row), row.get("official_url")
    hackathon = ps.record_type(row) == "hackathon"
    facts = {
        "deadline": None if predicted else _deadline_fact(row, std, today),
        "opens": _fact(std.get("opens"), _quoted(ev.get("opening_date"), home)),
        "eligibility": _fact(rowshape.scrub(row.get("eligibility")), _quoted(ev.get("eligibility"), home)),
        "funding": None if hackathon else _fact(std.get("funding"), _quoted(ev.get("funding"), home)),
    }
    # A place is quoted only by a quote that writes it out (a remote programme: "remote").
    place = ", ".join(v for v in (std.get("location"), std.get("workplace")) if v)
    facts["location"] = _fact(place, _naming(std.get("location"), _quoted(ev.get("location"), home),
                                             _quoted(ev.get("remote"), home)))
    if hackathon:
        facts["event_dates"] = _event_dates_fact(row)
        facts["prizes"] = _prizes_fact(row)
        if not facts["location"]:
            # A hackathon's dates line often names its place ("October 16-18, 2026 · Cambridge, MA"):
            # then the place alone is the fact, as that quote states it.
            facts["location"] = _fact(std.get("location"), _naming(
                std.get("location"), *(_quoted(ev.get(k), home) for k in EVENT_DATE_KEYS)))
    # Level: the row's levels its level quote names (the sentence the level was read from), else
    # those the eligibility quote names (hand verifications quote levels there).
    for key in ("level", "eligibility"):
        item = _quoted(ev.get(key), home)
        named = [lv for lv in std.get("level") or [] if item and lv in _named_levels(item["quote"], key == "level")]
        if named:
            facts["level"] = _fact(named, item)
            break
    return {k: facts[k] for k in DOC_FACTS[ps.record_type(row)] if facts.get(k)}


def _cycles(row: dict, today: date) -> List[dict]:
    stored = {c.get("deadline"): c for c in row.get("cycles") or [] if isinstance(c, dict)}
    ev, home = _evidence(row), row.get("official_url")
    out = []
    for d in cycles.past_deadlines(row, today):
        c = stored.get(d) or {}
        opens = rowshape.to_date(c.get("opens"))
        proof = None
        arch = c.get("evidence") if cycles.is_archived(c) else None
        if arch and _states_date(arch.get("quote"), d) and str(arch.get("url") or "").startswith("http"):
            proof = {"quote": rowshape.scrub(arch["quote"]), "url": arch["url"], "archived": True,
                     "captured_at": arch.get("captured_at"), "original_url": arch.get("original_url")}
        if not proof:
            for item in (ev.get("last_deadline"), ev.get("deadline"), ev.get("programme_status"), ev.get("status")):
                q = _quoted(item, home)
                if q and _states_date(q["quote"], d):
                    proof = q
                    break
        if not proof and opens and _states_date(c.get("opens_quote"), opens) and _official(c.get("opens_url")):
            proof = {"quote": rowshape.scrub(c["opens_quote"]), "url": c["opens_url"]}
        out.append({"deadline": d, "opens": opens, "recorded_on": rowshape.to_date(c.get("first_seen")),
                    "evidence": proof})
    return out


def _prediction(row: dict) -> Optional[dict]:
    """The served next-cycle prediction with its official evidence, else None."""
    pred = row.get("cycle_prediction") if lifecycle.is_predicted(row) else None
    if not isinstance(pred, dict) or pred.get("status") != lifecycle.PREDICTED:
        return None
    evidence = _quoted(pred.get("evidence"), None)
    if not evidence:
        return None
    return {
        "expected_opens": rowshape.to_date(pred.get("expected_opens")),
        "expected_deadline": rowshape.to_date(pred.get("expected_deadline")),
        "basis": pred.get("basis"),
        "cycles_seen": pred.get("cycles_seen") or 0,
        "evidence": evidence,
        "archive_evidence": [
            {"quote": rowshape.scrub(e.get("quote")), "url": e.get("url"),
             "original_url": e.get("original_url"), "captured_at": e.get("captured_at")}
            for e in pred.get("archive_evidence") or [] if isinstance(e, dict) and e.get("quote")],
        "expires_after": rowshape.to_date(pred.get("expires_after")),
    }


# --------------------------------------------------------------------------- #
# State and gate
# --------------------------------------------------------------------------- #
def doc_state(row: dict, today: date) -> str:
    """open / upcoming / listed / recheck_due / closed, as the page states it: the
    lifecycle state (``core.lifecycle``), closed once the row's own deadline has passed
    (as serving treats it); a row with no verdict yet is recheck_due (nothing confirmed it)."""
    if not lifecycle.has_verdict(row):
        return lifecycle.RECHECK_DUE
    st = lifecycle.state(row, today)
    if st != lifecycle.CLOSED and lifecycle.deadline_passed(row, today):
        return lifecycle.CLOSED
    return st


def _checked_on(value: Any) -> Optional[date]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return None


def _checked_day(value: Any) -> Optional[str]:
    """The day of the last official read (YYYY-MM-DD). Pages show the day only, and a doc that
    differs only by the time of a re-read must not be rewritten (collectors re-stamp every run)."""
    day = _checked_on(value)
    return day.isoformat() if day else None


def noindex_reason(row: dict, doc: dict, today: date) -> Optional[str]:
    """Why a doc must not be indexed (see the module docstring), else None."""
    if serving_quality.job_posting_gate(row):
        return "job_posting"
    if lifecycle.withheld(row) or row.get("is_duplicate") is True:
        return "withheld"
    if not lifecycle.has_verdict(row):
        return "no_verdict"
    if not _official(row.get("official_url")) or not aggregators.is_official_link(row, row.get("official_url")):
        return "no_official_url"
    why = ps.quality_reason(row)
    if why:
        return why
    # Facts backed by distinct quotes: level reuses the eligibility quote, so it
    # never counts twice.
    if len({(f["quote"], f["url"]) for f in doc["facts"].values()}) < MIN_QUOTED_FACTS:
        return "few_quoted_facts"
    if doc["prediction"]:
        return None
    if row.get("read_blocked"):
        return "read_blocked"
    checked = _checked_on(doc["last_checked"])
    if checked is None or (today - checked).days > FRESH_DAYS:
        return "stale"
    return None


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #
def _gets_doc(row: Any) -> bool:
    if not isinstance(row, dict) or ps.record_type(row) not in DOC_FACTS or aggregators.withheld_reason(row):
        return False
    # A row the single-institution rule leaves unserved (``publish_supabase.single_institution``) gets no page
    # either (a page it already had is withdrawn, noindex, its URL still resolves). Entrance awards get one.
    if ps.single_institution(row):
        return False
    url, _ = aggregators.row_official_first(row, row.get("official_url"), row.get("application_url"))
    return bool(url and _name(row))


def reference_doc(row: dict, today: date, slug: Optional[str] = None) -> Optional[dict]:
    """The reference document for one lake row, or None when the row gets no page
    (not a programme or hackathon, or no official link). ``slug``: from ``slugs_for`` (default:
    the row's own name slug, not checked for collisions)."""
    if not _gets_doc(row):
        return None
    std = rowshape.to_standard(row)
    state = doc_state(row, today)
    # Served from the predicted next cycle: a predicted row whose own deadline has
    # passed reads closed (as serving treats it); its prediction is still shown.
    predicted = lifecycle.is_predicted(row) and state == lifecycle.UPCOMING
    prediction = _prediction(row)
    doc = {
        "slug": slug or slug_base(_name(row)) or _join(_tokens(row.get("programme_id"))),
        "id": std["id"],
        "category": shards.shard_of(row),
        "title": std["title"],
        "organizer": std["org"],
        "logo": std["logo"],
        "official_url": std["url"],
        "apply_url": std["apply_url"],
        "state": state,
        "predicted": predicted,
        "facts": _facts(row, std, today, predicted),
        "cycles": _cycles(row, today),
        "prediction": prediction,
        "last_checked": _checked_day(std["last_checked"]),
        "last_confirmed": _checked_day(std["last_confirmed"]),
        "recheck_reason": (std["recheck_reason"] or lifecycle.NOT_CONFIRMED_RECENTLY)
        if state == lifecycle.RECHECK_DUE else None,
        "audience": std["audience"],
        "experience_required": std["experience_required"],
        "summary": rowshape.scrub(row.get("summary")),
    }
    why = noindex_reason(row, doc, today)
    doc["indexable"] = why is None
    doc["noindex_reason"] = why
    return doc


def docs_for(rows: Iterable[dict], today: date, assigned: Optional[Dict[str, str]] = None) -> List[dict]:
    """Docs for one category's rows, with collision-free slugs (``assigned``: the slug
    registry's {id: slug}, see ``slugs_for``), sorted by slug."""
    rows = [r for r in rows if isinstance(r, dict)]
    slugs = slugs_for(rows, assigned)
    docs, seen = [], set()
    for r in rows:
        rid = ps.stable_id(r)
        if rid in seen or rid not in slugs:
            continue
        seen.add(rid)
        doc = reference_doc(r, today, slugs[rid])
        if doc:
            docs.append(doc)
    return sorted(docs, key=lambda d: d["slug"])


def index_entry(doc: dict, row: dict, lastmod: Optional[str]) -> dict:
    """One ``ref_index`` entry (hubs, sitemap, old-id redirects) for a doc. Dates are
    the quoted facts, or the prediction's expected dates when the page is predicted
    (``predicted`` says which); ``country`` is the standard row's country; ``level``
    only the quoted levels; ``tech`` the serving tech field (core.tech_field); ``withheld`` when the
    doc's noindex reason is ``withheld``."""
    facts = doc.get("facts") or {}
    std = rowshape.to_standard(row)
    pred = doc.get("prediction") if doc.get("predicted") else None
    if pred:
        deadline, opens = pred.get("expected_deadline"), pred.get("expected_opens")
    else:
        deadline = (facts.get("deadline") or {}).get("value")
        opens = (facts.get("opens") or {}).get("value")
    return {
        "slug": doc["slug"], "id": doc["id"], "title": doc.get("title"), "org": doc.get("organizer"),
        "logo": doc.get("logo"),
        "state": doc["state"], "predicted": bool(doc.get("predicted")),
        "last_confirmed": doc.get("last_confirmed"),
        "deadline": deadline, "opens": opens,
        "country": std.get("country"),
        "level": (facts.get("level") or {}).get("value") or [],
        "indexable": bool(doc.get("indexable")), "lastmod": lastmod,
        # Not ours to serve (a duplicate, another category's programme, a removed source): the page
        # still resolves, but listings never show it, not even as "not yet confirmed".
        "withheld": doc.get("noindex_reason") == "withheld",
        # Tech-first default order (core.tech_field, the same rule as opportunities.tech).
        "tech": tech_field.row_tech(row, std),
        "audience": doc.get("audience"),
        "experience_required": doc.get("experience_required"),
    }
