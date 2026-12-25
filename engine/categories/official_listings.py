"""Official listing pages as programme sources (one page, many schemes).

Each listing is data in ``data/official_listings.json`` (rules: ``core/listing_reader``).
``programme_core.collect`` reads the listings of its category (``ProgrammeConfig.listings``)
with the same polite fetch as seeds, and every listing row becomes a programme record that
goes through the same path as a seed record: ``merge_programmes`` and lifecycle
transitions only via ``core/lifecycle``.

Truth rules:
  - A row's facts come only from its own block: name, organiser, the dates its labels
    state (never inferred), a stated "applications are over" and the links it carries. Evidence quotes are verbatim row text
    (at most 300 characters) with the listing URL.
  - ``official_url`` is the scheme's own page when the row links one on the listing's host
    or an ``official_hosts`` host (never an aggregator), else the listing URL. The
    ``programme_id`` is stable: ``<id_prefix>-<slug of the name>`` (no URL anchor).
  - A read that fails, returns too few rows (``min_rows``, never 0) or drops more than
    ``max_drop`` (50%) against the last good read is a FAILED read: it changes nothing.
    A refused read (HTTP 403/429, robots) labels the listing's rows ``read_blocked`` only.
  - Rows carry ``listing_id``; the listing owns them. Seed-wide rules (``retire_orphans``,
    URL-wide withdrawal and close in ``merge_programmes``, same-URL dedupe) skip them. After a
    GOOD read, a row of that listing the page no longer shows is withdrawn
    (``source_removed``), and a withdrawn row that is back is un-hidden.
The last good read is read from the lake: rows stamped with the listing's latest
``listing_read_at``.

A listing spread over pages (``pagination``, ``core.listing_reader.page_urls``) is read page by page with the
same fetch; any page that fails makes the whole read failed. A list with more pages than ``max_pages`` is read in
part: its rows are recorded, but nothing the unread pages might show is withdrawn (``ListingRead.complete``).

University scholarship portals (``core.university_portals``, owner 2026-12-20) are listings too: each confirmed
portal in ``data/university_portals.json`` becomes a spec of its platform's rules. Their rows carry
``source_mechanism`` ``university_portal`` (the provenance the official-first rule reads), the university as
organiser, the award amount as stated and ``scope`` (the university's own students or entrants).

A hand-verification record that describes a listing's scheme (``linked_row``: its
``listing_programme_id``, else the same listing page and the same normalised scheme name,
exactly one row) is applied to the listing's row, never to a row of its own; which evidence
owns the row's dates and status is ``core/date_source``.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from core import aggregators, date_source, lifecycle, listing_reader, university_portals

LISTINGS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "data", "official_listings.json")
CADENCE_DAYS = {"daily": 0, "weekly": 7, "monthly": 30}
_SLUG_MAX = 80


def load_specs(category: Optional[str] = None, path: str = LISTINGS_PATH) -> Tuple[Dict, ...]:
    """Listing specs (optionally of one category). An invalid spec fails loudly."""
    try:
        with open(path, encoding="utf-8") as handle:
            specs = json.load(handle)
    except FileNotFoundError:
        return ()
    if not isinstance(specs, list):
        raise ValueError("official listings file must be a JSON array")
    seen = set()
    for spec in specs:
        problems = listing_reader.validate_spec(spec)
        if spec.get("listing_id") in seen:
            problems.append("duplicate listing_id")
        if problems:
            raise ValueError("listing {}: {}".format(spec.get("listing_id"), "; ".join(problems)))
        seen.add(spec["listing_id"])
    own = tuple(s for s in specs if category in (None, s["category"]))
    portals = university_portals.listing_specs(category or "scholarship")
    for spec in portals:
        problems = listing_reader.validate_spec(spec)
        if spec["listing_id"] in seen or problems:
            raise ValueError("portal listing {}: {}".format(spec["listing_id"], "; ".join(problems) or "duplicate"))
        seen.add(spec["listing_id"])
    return own + portals


def owned(row: Dict) -> bool:
    """True for a row a listing owns (its liveness is the listing's, not a seed's)."""
    return bool(row.get("listing_id"))


def _slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"['’]s\b", "s", text)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:_SLUG_MAX].strip("-")


def programme_ids(spec: Dict, rows: List[Dict]) -> List[str]:
    """Stable ids: prefix + name slug; a name repeated on the page adds the organiser."""
    counts: Dict[str, int] = {}
    for row in rows:
        counts[_slug(row["name"])] = counts.get(_slug(row["name"]), 0) + 1
    ids, taken = [], set()
    for row in rows:
        slug = _slug(row["name"])
        if counts[slug] > 1 and row.get("organiser"):
            slug = (slug + "-" + _slug(row["organiser"]))[:_SLUG_MAX + 40]
        pid = "{}-{}".format(spec["id_prefix"], slug)
        n = 2
        while pid in taken:
            pid = "{}-{}-{}".format(spec["id_prefix"], slug, n)
            n += 1
        taken.add(pid)
        ids.append(pid)
    return ids


def _host(url: str) -> str:
    host = (urlsplit(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def official_link(spec: Dict, url: Optional[str]) -> Optional[str]:
    """The row's own scheme link when it is on the listing's host or an official host."""
    if not url or aggregators.is_aggregator_url(url):
        return None
    host = _host(url)
    allowed = {_host(spec["official_url"])} | {h.lower() for h in spec.get("official_hosts") or ()}
    return url if any(host == h or host.endswith("." + h) for h in allowed) else None


def row_record(spec: Dict, row: Dict, programme_id: str, checked_at: datetime, config) -> Dict:
    """One listing row as a programme record (the shape ``parse_programme`` returns)."""
    from categories import programme_core as core
    checked = checked_at.isoformat(timespec="seconds")
    today = checked_at.date()
    listing_url = spec["official_url"]
    page_url = row.get("page_url") or listing_url  # the list page that showed this row
    official_url = official_link(spec, row.get("scheme_url")) or listing_url
    organiser = row.get("organiser") or spec["organiser"]
    portal = spec.get("university_portal")
    seed = {"source_id": spec["listing_id"], "programme_id": programme_id, "programme_name": row["name"],
            "organizer": organiser, "official_url": official_url, "region_hint": spec.get("region_hint"),
            "source_kind": "official"}

    def ev(quote):
        return {"quote": quote, "url": page_url}
    organiser_ev = ({"quote": spec["organiser_quote"], "url": spec["organiser_url"]}
                    if spec.get("organiser_quote") and spec.get("organiser_url") else ev(organiser))
    evidence = {"programme_name": ev(row["name_quote"]), "organizer": organiser_ev,
                "official_page": ev(row["text"]), "official_url": {"quote": official_url, "url": page_url}}
    record = core._base(seed, checked, evidence, config)
    record.update({"listing_id": spec["listing_id"], "listing_url": listing_url, "listing_read_at": checked,
                   "source_mechanism": university_portals.SOURCE_MECHANISM if portal else "official_listing",
                   date_source.FIELD: date_source.LISTING})
    if portal:
        record["scope"] = university_portals.award_scope(row["name"], row.get("text", ""))
        amount = row.get("amount") or ""
        if re.search(r"\d", amount):  # an amount as stated ("$1,000.00"); "Varies" states none
            record["funding"] = amount
            evidence["funding"] = ev(amount)
    if row.get("guidelines_url"):
        record["guidelines_url"] = row["guidelines_url"]
    if row.get("application_portal"):
        stated = row["application_portal"]
        record["application_url"] = stated["url"]
        evidence["application_url"] = {"quote": stated["quote"], "url": stated["quote_url"]}
    if row.get("opens"):
        record["opening_date"] = row["opens"]
        record["opens_quote_dated"] = programme_id not in core.opening_date_holds()
        evidence["opening_date"] = ev(row["opens_quote"])
    deadline = row.get("deadline")
    window = None
    if deadline and deadline < today.isoformat():
        record.update(programme_status="closed", deadline=None, last_deadline=deadline)
        evidence["programme_status"] = evidence["last_deadline"] = ev(row["deadline_quote"])
        state = lifecycle.CLOSED
    elif deadline:
        upcoming = bool(row.get("opens") and row["opens"] > today.isoformat())
        record.update(programme_status="opening_soon" if upcoming else "open", deadline=deadline)
        evidence["programme_status"] = evidence["deadline"] = ev(row["deadline_quote"])
        window = {"basis": "applicant_deadline"}
        state = lifecycle.OPEN
    elif row.get("closed_quote"):
        record["programme_status"] = "closed"
        evidence["programme_status"] = ev(row["closed_quote"])
        state = lifecycle.CLOSED
    else:
        # The row states no application deadline: listed (the listing read found it), never
        # live, until a read shows one.
        record["programme_status"] = None
        state = lifecycle.LISTED
    lifecycle.initial(record, state)
    core._apply_enrichment(record, evidence, {}, seed, None, None, window)
    return record


def linked_row(verification: Dict, rows: Iterable[Dict]) -> Optional[Dict]:
    """The listing row a hand-verification record describes, or None.

    An explicit ``listing_programme_id`` names it. Otherwise the record's ``official_url`` is
    the row's listing page and the normalised names agree (``programme_name``/``title``/``name``
    against the row's ``programme_name``); a match that is not exactly one row is no link."""
    from categories import programme_core as core
    if not isinstance(verification, dict):
        return None
    owned_rows = [r for r in rows if isinstance(r, dict) and owned(r) and r.get("record_type") == "programme"]
    explicit = verification.get("listing_programme_id")
    if explicit:
        return next((r for r in owned_rows if r.get("programme_id") == explicit), None)
    page = core._normalise_programme_url(verification.get("official_url"))
    name = core._normalised_programme_name(
        verification.get("programme_name") or verification.get("title") or verification.get("name"))
    if not (page and name):
        return None
    hits = [r for r in owned_rows if core._normalise_programme_url(r.get("listing_url")) == page
            and core._row_name_key(r) == name]
    return hits[0] if len(hits) == 1 else None


def evidence_at(row: Dict) -> Optional[str]:
    """Time of the listing's newest word on this row: its last good read showing the row, or
    the good read that no longer showed it (``listing_dropped_at``, stamped by ``settle``)."""
    stamps = [row.get("listing_read_at"), row.get("listing_dropped_at")]
    dated = [(date_source.when(s), s) for s in stamps if date_source.when(s)]
    return max(dated)[1] if dated else None


def spec_of(listing_id: Optional[str], specs: Optional[Iterable[Dict]] = None) -> Optional[Dict]:
    return next((s for s in (load_specs() if specs is None else specs) if s.get("listing_id") == listing_id), None)


def archived_row(html: str, row: Dict, today, specs: Optional[Iterable[Dict]] = None) -> Optional[Dict]:
    """This row's own block on an archived copy of its listing page, read with the listing's
    rules (``listing_reader.parse_listing`` as of the capture date) and matched by the same
    stable ``programme_id``; None when the listing is unknown or the page has no such block.
    A date elsewhere on the page is never this row's."""
    spec = spec_of(row.get("listing_id"), specs)
    if not spec:
        return None
    parsed = listing_reader.parse_listing(html or "", spec, today=today)
    for block, pid in zip(parsed, programme_ids(spec, parsed)):
        if pid == row.get("programme_id"):
            return block
    return None


@dataclass
class ListingRead:
    listing_id: str
    outcome: str  # ok | failed | blocked | not_due
    reason: str = ""
    rows: int = 0
    last_good: int = 0
    pages: int = 0  # list pages read
    page_count: int = 0  # pages the list states (more than ``pages``: a read in part)
    complete: bool = True  # every page of the list was read: only then are missing rows withdrawn
    ids: List[str] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)


@dataclass
class ListingRun:
    records: List[Dict] = field(default_factory=list)
    observations: List[Dict] = field(default_factory=list)
    reads: List[ListingRead] = field(default_factory=list)

    def current_urls(self, lake_rows: Iterable[Dict]) -> List[str]:
        return [s for r in lake_rows if isinstance(r, dict) and owned(r)
                for s in (r.get("official_url"), r.get("listing_url")) if s]


def last_good_read(lake_rows: Iterable[Dict], listing_id: str) -> Tuple[int, Optional[str]]:
    """(rows, timestamp) of the listing's last good read, from the lake's stamps."""
    stamps = [str(r.get("listing_read_at")) for r in lake_rows
              if isinstance(r, dict) and r.get("listing_id") == listing_id and r.get("listing_read_at")]
    if not stamps:
        return 0, None
    latest = max(stamps)
    return stamps.count(latest), latest


def is_due(spec: Dict, last_at: Optional[str], now: datetime) -> bool:
    days = CADENCE_DAYS.get(spec.get("check_cadence") or "daily", 0)
    if not last_at or days == 0 or os.environ.get("XLAKE_RECHECK_ALL", "").strip() == "1":
        return True
    try:
        last = datetime.fromisoformat(last_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return now - last >= timedelta(days=days) - timedelta(hours=6)


def _observation(spec: Dict, checked: str, read: ListingRead) -> Dict:
    ok = read.outcome == "ok"
    return {"source_id": spec["listing_id"], "programme_id": spec["listing_id"], "listing_id": spec["listing_id"],
            "official_url": spec["official_url"], "checked_at": checked,
            "result": "actionable" if ok else "failed", "state": "actionable" if ok else "failed",
            "reason": read.reason or read.outcome, "rows": read.rows}


def stated_portal(spec: Dict, rows: List[Dict], fetch: Callable) -> Optional[Dict]:
    """Where applications go when that is another site than the listing (``application_portal``: url, quote).

    The first row's own page must still say so in the quoted words and name the address; a page that no longer
    does, or cannot be read, gives no application link (never a guessed one)."""
    portal = spec.get("application_portal")
    page = next((u for u in (official_link(spec, r.get("scheme_url")) for r in rows) if u), None)
    if not (portal and page):
        return None
    try:
        html = fetch(page)
    except Exception:  # noqa: BLE001 - an unread page states nothing
        return None
    html = html[0] if isinstance(html, tuple) else html
    text = listing_reader.page_text(html or "")
    if portal["quote"] not in text or urlsplit(portal["url"]).hostname not in text:
        return None
    return {"url": portal["url"], "quote": portal["quote"], "quote_url": page}


def read_listings(specs: Iterable[Dict], config, fetch: Callable, checked_at: datetime,
                  lake_rows: List[Dict]) -> ListingRun:
    """Read each due listing once. Never raises: a failure is a failed read."""
    from categories import programme_core as core
    run = ListingRun()
    checked = checked_at.isoformat(timespec="seconds")
    for spec in specs:
        last_good, last_at = last_good_read(lake_rows, spec["listing_id"])
        read = ListingRead(spec["listing_id"], "failed", last_good=last_good)
        if not is_due(spec, last_at, checked_at):
            read.outcome = "not_due"
            run.reads.append(read)
            continue
        try:
            rows = _read_pages(spec, fetch, checked_at, read)
        except Exception as exc:  # noqa: BLE001 - a failed read changes nothing
            bucket = core._fetch_failure_bucket("{}: {}".format(type(exc).__name__, exc))
            read.outcome = "blocked" if bucket in core.BLOCKED_READS else "failed"
            read.reason = bucket if bucket != "exception" else "{}: {}".format(type(exc).__name__, str(exc)[:120])
        else:
            read.rows = len(rows)
            ok, why = listing_reader.judge_read(len(rows), last_good, spec)
            read.reason = why
            if ok:
                read.outcome = "ok"
                read.ids = programme_ids(spec, rows)
                portal = stated_portal(spec, rows, fetch)
                rows = [dict(row, application_portal=portal) for row in rows] if portal else rows
                for row, pid in zip(rows, read.ids):
                    record = row_record(spec, row, pid, checked_at, config)
                    key = lifecycle.infer(record, checked_at.date())
                    read.counts[key] = read.counts.get(key, 0) + 1
                    run.records.append(record)
        run.reads.append(read)
        run.observations.append(_observation(spec, checked, read))
    return run


def _read_pages(spec: Dict, fetch: Callable, checked_at: datetime, read: ListingRead) -> List[Dict]:
    """Every row of the listing's pages (``max_pages`` at most). Raises when any page fails."""
    def one(url):
        fetched = fetch(url)
        html = fetched[0] if isinstance(fetched, tuple) else fetched
        rows = listing_reader.parse_listing(html or "", spec, today=checked_at.date())
        for row in rows:
            row["page_url"] = url
        return html or "", rows
    html, rows = one(spec["official_url"])
    more, read.page_count = listing_reader.page_urls(html, spec)
    for url in more:
        rows.extend(one(url)[1])
    read.pages = 1 + len(more)
    read.complete = read.pages >= read.page_count
    return rows


def settle(merged: List[Dict], run: ListingRun, now: str) -> Dict[str, int]:
    """After ``merge_programmes``: bookkeeping only the listing can do for its rows.
    Good read: refresh last_checked_at, clear read_blocked, un-hide a row that is back,
    withdraw a row the page no longer shows. Blocked read: label read_blocked. Failed or
    not-due read: nothing."""
    from categories import programme_core as core
    totals = {"withdrawn": 0, "returned": 0, "blocked_labels": 0}
    for read in run.reads:
        rows = [r for r in merged if isinstance(r, dict) and r.get("listing_id") == read.listing_id
                and r.get("record_type") == "programme"]
        if read.outcome == "blocked":
            for row in rows:
                row["read_blocked"] = read.reason
                totals["blocked_labels"] += 1
            continue
        if read.outcome != "ok":
            continue
        seen = set(read.ids)
        if not read.complete:  # pages left unread may still show a row: refresh what was seen, withdraw nothing
            rows = [r for r in rows if r.get("programme_id") in seen]
        for row in rows:
            if row.get("programme_id") in seen:
                core._refresh_last_checked_at(row, now)
                row.pop("read_blocked", None)
                row.pop("listing_dropped_at", None)
                if row.get("hidden_reason") == "source_removed":
                    row["hidden_reason"] = None
                    totals["returned"] += 1
            else:
                row["listing_dropped_at"] = now  # a good read that no longer shows the row
                if row.get("hidden_reason") != "source_removed" and not lifecycle.is_closed(row):
                    lifecycle.transition(row, lifecycle.WITHDRAWN, now, reason="source_removed")
                    totals["withdrawn"] += 1
    return totals


def log_line(category: str, read: ListingRead) -> str:
    counts = " ".join("{}={}".format(k, read.counts[k]) for k in sorted(read.counts))
    pages = " pages={}/{}".format(read.pages, read.page_count) if read.page_count > 1 else ""
    return "official_listing category={} listing={} outcome={} reason={} rows={} last_good={}{}{}".format(
        category, read.listing_id, read.outcome, read.reason or "-", read.rows, read.last_good, pages,
        (" " + counts) if counts else "")
