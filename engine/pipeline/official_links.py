"""Recover official links for aggregator-listed rows (the I/O half of ``core/official_link``).

Runs on every shard at finalise (``pipeline/shard_run.py finalize``), so hackathons, programme
categories and the jobs/internships shards share one rule and one runner:

  1. Carry forward: a row without an ``official_link`` record takes the one the previous shard
     stored for the same aggregator listing URL (collectors rebuild rows; the record survives).
  2. One rule for links lifted from an aggregator listing (``official_site``, the candidate a
     collector found): served only once confirmed. A row whose ``official_url`` is an unconfirmed
     ``official_site`` is demoted back to its listing (it is then ``aggregator_only`` and withheld)
     until the candidate passes ``confirm``. This is a rule, applied to every row without fetching.
  3. A confirmed record is (re)applied without fetching: ``official_url`` = the confirmed page,
     ``source_kind`` = ``official``, the aggregator stays in ``listed_on``.
  4. Every other active row that has an aggregator listing and no official link, or an unconfirmed
     candidate, is checked within the run's fetch cap: never-checked rows before retries, then
     stored candidate first, then nearest deadline; candidates read from the listing page; at most
     ``PER_ROW`` candidate pages per row; robots respected. A hackathon page must pass
     ``event_domains.confirm_event`` (name, own domain or organiser, hackathon cue, this edition).
  5. Fallback for hackathon rows when the listing gives no confirmed link (blocked, failed, no candidate, or its
     candidates did not confirm): the event's own domain guessed from its title, organiser and
     listing slug (``core/event_domains``). Each guessed host is resolved in DNS first (no HTTP
     request for a name that does not exist; at most ``GUESS_DNS_CAP`` lookups per run), at most
     ``GUESS_PER_ROW`` existing hosts are fetched within the same run cap, and a page counts only
     through ``event_domains.confirm_guess`` (``confirm`` plus the parked, host-mention, event-year
     and organiser-or-date guards). The final URL after redirects is what is confirmed and stored.
     A row whose listing is blocked and whose guesses fetched nothing keeps ``host_blocked`` (no
     record); one whose guessed pages were read but did not confirm is ``not_confirmed`` with
     ``reason`` ``listing_host_blocked``.
  6. A site that refuses us (HTTP 429 once, or HTTP 403 twice with no successful read in the run;
     counted per registrable domain) is blocked for the rest of the run, like robots: rows behind
     it are not fetched (``host_blocked``) and keep their record. Nothing is bypassed.

Outcomes (``official_link.outcome``) and when the row is looked at again (``retry_after``):
``confirmed`` (kept; not refetched), ``not_confirmed`` / ``no_candidate`` / ``robots_blocked``
(30 days), ``fetch_failed`` (backoff: 1 day, doubling per consecutive failure up to 30 days;
``fail_count`` and the last ``reason`` are stored). A failed or blocked fetch never changes
liveness (this module never touches lifecycle fields) and never removes an official link.

Env: ``XLAKE_OFFICIAL_LINK_FETCHES`` (fetch cap per run per shard, default 60, shared by listing,
candidate and guessed pages), ``XLAKE_OFFICIAL_LINK_DELAY`` (seconds between fetches, default 1.0).
"""
from __future__ import annotations

import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from core import aggregators, event_domains, lifecycle
from core import official_link as ol

DEFAULT_CAP = 60
PER_ROW = 2
EVENT_RULES = 2          # version of the hackathon page test; a miss under an older one is looked at again
GUESS_PER_ROW = 2        # guessed event-domain pages fetched per row
GUESS_DNS_CAP = 400      # DNS lookups for guessed hosts per run per shard
DNS_TIMEOUT = 3.0
GUESS_KEYS = ("guess_rows", "guess_no_label", "guess_no_dns", "guess_dns", "guess_fetched", "guess_confirmed",
              "guess_not_confirmed")
RETRY_DAYS = {"not_confirmed": 30, "no_candidate": 30, "robots_blocked": 30}
MAX_BACKOFF_DAYS = 30
OUTCOMES = ("confirmed", "not_confirmed", "no_candidate", "fetch_failed", "robots_blocked")
DEFINITE_MISS = (404, 410)
REFUSED = (403, 429)
HOST_REFUSALS = 2        # 403s from one domain (with no successful read) before it is blocked for the run
TOP_FAIL_HOSTS = 3

# (status, final_url, html, error) like core.webfetch.fetch_page
FetchResult = Tuple[Optional[int], str, str, Optional[str]]


def fetch_cap() -> int:
    try:
        return max(0, int(os.environ.get("XLAKE_OFFICIAL_LINK_FETCHES", DEFAULT_CAP)))
    except ValueError:
        return DEFAULT_CAP


def fetch_delay() -> float:
    try:
        return max(0.0, float(os.environ.get("XLAKE_OFFICIAL_LINK_DELAY", "1.0")))
    except ValueError:
        return 1.0


def default_fetch(url: str) -> FetchResult:
    """Rendered-page cache first, else a polite, robots-checked fetch."""
    from core import rendered, webfetch
    cached = rendered.lookup(url)
    if cached:
        return 200, url, cached[0], None
    return webfetch.fetch_page(url)


_DNS_POOL = ThreadPoolExecutor(max_workers=4)


def default_resolve(host: str) -> bool:
    """True when ``host`` resolves in DNS (a timeout or any error is False). No HTTP request."""
    try:
        return bool(_DNS_POOL.submit(socket.getaddrinfo, host, 443).result(timeout=DNS_TIMEOUT))
    except (OSError, FutureTimeout, UnicodeError):
        return False
    except Exception:  # noqa: BLE001 - a lookup error is "does not resolve", never a crash
        return False


# --------------------------------------------------------------------------- row accessors
def listing_url(row: Dict) -> Optional[str]:
    """The aggregator page the row was discovered on (first aggregator link)."""
    return next((u for u in aggregators.row_links(row) if aggregators.is_aggregator_url(u)), None)


def _title_org(row: Dict) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    from pipeline import rowshape
    std = rowshape.to_standard(row)
    org = std.get("org")
    for key in ("organizer", "organiser", "company_display_name", "company_name"):
        if org:
            break
        value = row.get(key)
        org = value if value and not aggregators.is_aggregator_name(value) else None
    return std.get("title") or row.get("title"), org, row.get("organizer_domain") or row.get("company_domain")


def _record(row: Dict) -> Dict:
    rec = row.get("official_link")
    return rec if isinstance(rec, dict) else {}


def is_confirmed(row: Dict) -> bool:
    rec = _record(row)
    return rec.get("outcome") == "confirmed" and bool(ol.clean_url(rec.get("url")))


def _add_listed_on(row: Dict, listing: str) -> None:
    name = ol.registrable(listing).split(".")[0] or aggregators.host_of(listing)
    listed = row.get("listed_on")
    listed = list(listed) if isinstance(listed, list) else []
    names = {(e.get("name") if isinstance(e, dict) else str(e)).casefold() for e in listed if e}
    if name.casefold() in names:
        return
    if listed and all(isinstance(e, str) for e in listed):
        listed.append(name)
    else:
        listed.append({"name": name, "url": listing})
    row["listed_on"] = listed


# --------------------------------------------------------------------------- pure steps
def carry_forward(rows: Iterable[Dict], previous: Iterable[Dict]) -> int:
    """Copy each previous ``official_link`` record onto the current row with the same listing."""
    by_listing = {}
    for old in previous or ():
        rec = _record(old)
        key = (rec.get("listing") or "").rstrip("/")
        if rec.get("outcome") in OUTCOMES and key:
            by_listing[key] = rec
    carried = 0
    for row in rows:
        listing = listing_url(row)
        if not _record(row) and listing and listing.rstrip("/") in by_listing:
            row["official_link"] = dict(by_listing[listing.rstrip("/")])
            carried += 1
    return carried


def demote_unconfirmed(row: Dict) -> bool:
    """One rule: an ``official_url`` that is an unconfirmed aggregator-lifted ``official_site`` goes
    back to the listing (the site stays as the candidate). True when the row changed."""
    site, listing = row.get("official_site"), listing_url(row)
    if not site or not listing or not ol.same_url(row.get("official_url"), site):
        return False
    if is_confirmed(row) and ol.same_url(_record(row).get("url"), site):
        return False
    row["official_url"] = listing
    row["source_kind"] = "aggregator"
    return True


def apply_confirmed(row: Dict) -> bool:
    """Serve a confirmed record: official_url, source_kind official, aggregator kept in listed_on."""
    if not is_confirmed(row):
        return False
    rec = _record(row)
    listing = rec.get("listing") or listing_url(row)
    row["official_url"] = rec["url"]
    row["source_kind"] = "official"
    if listing:
        _add_listed_on(row, listing)
    return True


def needs_check(row: Dict) -> bool:
    """Active, discovered on an aggregator, and without a confirmed official link."""
    if not lifecycle.is_active(row) or is_confirmed(row) or not listing_url(row):
        return False
    return aggregators.aggregator_only(row) or bool(row.get("official_site"))


def due(row: Dict, today: date) -> bool:
    record = _record(row)
    if (event_domains.applies(row) and record.get("outcome") in ("not_confirmed", "no_candidate")
            and record.get("rules") != EVENT_RULES):
        return True
    retry = str(record.get("retry_after") or "")
    return not retry or retry <= today.isoformat()


def backoff_days(fail_count: int) -> int:
    """Days until a ``fetch_failed`` row is looked at again: 1, 2, 4, ... up to 30."""
    return min(MAX_BACKOFF_DAYS, 2 ** max(0, fail_count - 1))


def record_outcome(row: Dict, outcome: str, checked_at: str, today: date, listing: Optional[str],
                   evidence: Optional[Dict] = None, tried: Iterable[str] = (), reason: Optional[str] = None) -> Dict:
    """Store the result. Only ``confirmed`` changes links; failures only set a retry date."""
    prev = _record(row)
    rec: Dict[str, Any] = {"outcome": outcome, "checked_at": checked_at, "listing": listing}
    if event_domains.applies(row):
        rec["rules"] = EVENT_RULES
    tried = [u for u in tried if u][:PER_ROW + GUESS_PER_ROW + 1]
    if tried:
        rec["tried"] = tried
    if outcome == "confirmed" and evidence:
        rec.update({k: evidence[k] for k in ("url", "quote", "deadline", "organiser_basis", "title_tokens",
                                             "candidate_source", "guess_basis") if k in evidence})
    elif outcome == "fetch_failed":
        fails = int(prev.get("fail_count") or 0) + 1 if prev.get("outcome") == "fetch_failed" else 1
        rec["fail_count"] = fails
        if reason:
            rec["reason"] = reason
        rec["retry_after"] = (today + timedelta(days=backoff_days(fails))).isoformat()
    else:
        if reason:
            rec["reason"] = reason
        rec["retry_after"] = (today + timedelta(days=RETRY_DAYS.get(outcome, 30))).isoformat()
    row["official_link"] = rec
    if outcome == "confirmed":
        apply_confirmed(row)
    return rec


# --------------------------------------------------------------------------- runner
def _fetch_kind(result: Any) -> Tuple[str, str, str]:
    """(kind, html, reason): kind 'ok' | 'robots' | 'miss' (definite 404/410) | 'refused' (403/429)
    | 'failed'; reason is the error or ``http_<status>`` for anything but 'ok'."""
    try:
        status, _final, html, err = result
    except (TypeError, ValueError):
        return "failed", "", "bad_result"
    reason = str(err) if err else ("http_%d" % status if status else "no_status")
    if err and str(err).startswith("robots_disallow"):
        return "robots", "", "robots"
    if status in DEFINITE_MISS:
        return "miss", "", reason
    if status in REFUSED:
        return "refused", "", "http_%d" % status
    if err or status is None or status >= 400:
        return "failed", "", reason
    if not (html or "").strip():
        return "failed", "", "empty"
    return "ok", html, ""


class Fetcher:
    """One run's fetches: the cap, polite delay, and per-domain refusals (a refusing domain is
    blocked for the rest of the run and never fetched again in it)."""

    def __init__(self, fetch: Callable[[str], FetchResult], cap: int, delay: float,
                 sleep: Callable[[float], None], resolve: Callable[[str], bool] = default_resolve,
                 dns_cap: Optional[int] = None):
        self.fetch, self.cap, self.delay, self.sleep = fetch, cap, delay, sleep
        self.resolve, self.dns_cap = resolve, GUESS_DNS_CAP if dns_cap is None else dns_cap
        self.dns_lookups = 0
        self.final_url = ""      # final URL (after redirects) of the last successful read
        self.fetches = 0
        self.refusals: Dict[str, int] = {}
        self.read_ok: set = set()
        self.blocked: List[str] = []
        self.failures: Dict[str, Dict[str, int]] = {}  # domain -> reason -> count

    @staticmethod
    def domain(url: str) -> str:
        return ol.registrable(url) or aggregators.host_of(url)

    def budget(self) -> bool:
        return self.fetches < self.cap

    def is_blocked(self, url: Optional[str]) -> bool:
        return bool(url) and self.domain(url) in self.blocked

    def resolves(self, host: str) -> Optional[bool]:
        """DNS check for a guessed host; None when the run's lookup cap is spent."""
        if self.dns_lookups >= self.dns_cap:
            return None
        self.dns_lookups += 1
        try:
            return bool(self.resolve(host))
        except Exception:  # noqa: BLE001 - a lookup error is "does not resolve"
            return False

    def get(self, url: str) -> Tuple[str, str, str]:
        dom = self.domain(url)
        if dom in self.blocked:
            return "host_blocked", "", "host_blocked"
        if self.fetches:
            self.sleep(self.delay)
        self.fetches += 1
        self.final_url = ""
        try:
            result = self.fetch(url)
            kind, html, reason = _fetch_kind(result)
            if kind == "ok":
                self.final_url = ol.clean_url(result[1]) or url
        except Exception:  # noqa: BLE001 - a fetch error is a failed read, never a crash
            kind, html, reason = "failed", "", "exception"
        if kind == "ok":
            self.read_ok.add(dom)
        elif kind in ("failed", "refused"):
            by = self.failures.setdefault(dom, {})
            by[reason] = by.get(reason, 0) + 1
        if kind == "refused":
            self.refusals[dom] = self.refusals.get(dom, 0) + 1
            if reason == "http_429" or (self.refusals[dom] >= HOST_REFUSALS and dom not in self.read_ok):
                self.blocked.append(dom)
        return kind, html, reason

    def top_failures(self, n: int = TOP_FAIL_HOSTS) -> List[Tuple[str, int, str]]:
        """[(domain, failures, most common reason)], most failures first."""
        rows = [(d, sum(by.values()), max(by, key=lambda k: (by[k], k))) for d, by in self.failures.items()]
        rows.sort(key=lambda r: (-r[1], r[0]))
        return rows[:n]


def _priority(row: Dict) -> Tuple:
    """Never-checked rows before retries; then a stored candidate (one fetch); then nearest deadline."""
    return (bool(_record(row)), not row.get("official_site"),
            str(row.get("deadline") or row.get("registration_deadline") or "9999"))


def recover(rows: List[Dict], category: str = "", fetch: Optional[Callable[[str], FetchResult]] = None,
            cap: Optional[int] = None, delay: Optional[float] = None, now: Optional[datetime] = None,
            previous: Iterable[Dict] = (), sleep: Callable[[float], None] = time.sleep,
            resolve: Callable[[str], bool] = default_resolve) -> Dict[str, Any]:
    """Find and confirm official links for ``rows`` in place; returns the run's counts (ints) plus
    ``fail_hosts`` (top failing domains) and ``blocked_hosts`` (domains blocked for this run)."""
    fetch = fetch or default_fetch
    cap = fetch_cap() if cap is None else cap
    delay = fetch_delay() if delay is None else delay
    now = now or datetime.now(timezone.utc)
    today, checked_at = now.date(), now.isoformat(timespec="seconds")
    counts: Dict[str, Any] = {k: 0 for k in ("candidates", *OUTCOMES, "skipped_until", "retry_backoff", "deferred",
                                             "host_blocked", "reapplied", "demoted", "carried", "fetches",
                                             *GUESS_KEYS)}
    counts["carried"] = carry_forward(rows, previous)
    todo = []
    for row in rows:
        if demote_unconfirmed(row):
            counts["demoted"] += 1
        if apply_confirmed(row):
            counts["reapplied"] += 1
        elif needs_check(row):
            if due(row, today):
                todo.append(row)
            elif _record(row).get("outcome") == "fetch_failed":
                counts["retry_backoff"] += 1
            else:
                counts["skipped_until"] += 1
    todo.sort(key=_priority)
    fetcher = Fetcher(fetch, cap, delay, sleep, resolve)
    for row in todo:
        if not fetcher.budget():
            counts["deferred"] += 1
            continue
        outcome = _check_row(row, fetcher, today, checked_at, counts)
        counts[outcome or "deferred"] += 1
    counts["fetches"] = fetcher.fetches
    counts["guess_dns"] = fetcher.dns_lookups
    counts["fail_hosts"] = fetcher.top_failures()
    counts["blocked_hosts"] = list(fetcher.blocked)
    return counts


def _row_dates(row: Dict) -> List[Any]:
    """Start, end, deadline (the order ``event_domains.states_edition`` reads)."""
    return [row.get("start_date"), row.get("end_date"), row.get("deadline") or row.get("registration_deadline")]


def _check_row(row: Dict, fetcher: "Fetcher", today: date, checked_at: str,
               counts: Dict[str, Any]) -> Optional[str]:
    """Check one row; returns its outcome, ``host_blocked`` when every page it needs sits on a
    domain blocked this run (record kept, nothing fetched), or None when the cap ran out first.
    The listing's candidates come first; guessed event domains are the fallback (step 5)."""
    title, org, org_domain = _title_org(row)
    listing = listing_url(row)
    queue: List[str] = []
    for value in [row.get("official_site")] + list(row.get("official_candidates") or []):
        stored = ol.clean_url(value)
        if stored and not ol.is_excluded_host(aggregators.host_of(stored)) \
                and not any(ol.same_url(stored, u) for u in queue):
            queue.append(stored)
    listing_read = False
    listing_blocked = False
    tried: List[str] = []
    results: List[str] = []
    reason: Optional[str] = None
    while True:
        if not queue and not listing_read:
            if fetcher.is_blocked(listing) and not tried:
                listing_blocked = True
                break
            if not fetcher.budget():
                break
            listing_read = True
            kind, html, why = fetcher.get(listing)
            if kind != "ok":
                if kind == "robots":
                    results.append("robots")
                else:
                    results.append("listing_failed")
                    reason = why
                break
            ranked = ol.rank_candidates(ol.extract_candidates(html), org, org_domain, title)
            queue.extend(c["url"] for c in ranked if not any(ol.same_url(c["url"], t) for t in tried + queue))
        if not queue or len(tried) >= PER_ROW or not fetcher.budget():
            break
        url = queue.pop(0)
        if fetcher.is_blocked(url):
            results.append("failed")  # not read this run: incomplete, looked at again after backoff
            reason = "host_blocked"
            continue
        tried.append(url)
        counts["candidates"] += 1
        kind, html, why = fetcher.get(url)
        if kind == "ok":
            if event_domains.applies(row):
                evidence = event_domains.confirm_event(html, title, org, url, _row_dates(row), org_domain, today)
            else:
                evidence = ol.confirm(html, title, org, url, org_domain, today)
            if evidence:
                record_outcome(row, "confirmed", checked_at, today, listing, evidence, tried)
                return "confirmed"
            results.append("not_confirmed")
        elif kind in ("robots", "miss"):
            results.append("robots" if kind == "robots" else "not_confirmed")
        else:
            results.append("failed")
            reason = why
    guessed = _check_guesses(row, title, org, org_domain, fetcher, today, counts, tried)
    if guessed and guessed[0] == "confirmed":
        record_outcome(row, "confirmed", checked_at, today, listing, guessed[1], tried)
        return "confirmed"
    if listing_blocked:
        if not guessed:
            return "host_blocked"
        record_outcome(row, guessed[0], checked_at, today, listing, tried=tried, reason="listing_host_blocked")
        return guessed[0]
    if guessed and guessed[0] == "not_confirmed":
        results.append("not_confirmed")
    if not results and not tried:
        if listing_read:
            outcome = "no_candidate"
        else:
            return None
    elif "failed" in results or "listing_failed" in results:
        outcome = "fetch_failed"  # an incomplete read: look again after the backoff
    elif "not_confirmed" in results:
        outcome = "not_confirmed"
    elif "robots" in results:
        outcome = "robots_blocked"
    else:
        outcome = "no_candidate"
    record_outcome(row, outcome, checked_at, today, listing, tried=tried, reason=reason)
    return outcome


def _check_guesses(row: Dict, title: Any, org: Any, org_domain: Any, fetcher: "Fetcher", today: date,
                   counts: Dict[str, Any], tried: List[str]) -> Optional[Tuple[str, Optional[Dict]]]:
    """Fallback candidates: the event's own domain guessed from its name (``core/event_domains``).

    Hosts are resolved in DNS before any request; at most ``GUESS_PER_ROW`` existing hosts are
    fetched (run cap shared). Returns ("confirmed", evidence); ("not_confirmed", None) when a
    guessed page was read and did not confirm; ("no_candidate", None) when every guessed host was
    looked up and none exists; None when there is nothing to guess or the stage is incomplete
    (lookups or fetches spent, or every read failed). Tried URLs are appended to ``tried``."""
    if not event_domains.applies(row):
        return None
    hosts = event_domains.candidate_hosts(title, org, org_domain, listing_url(row))
    if not hosts:
        counts["guess_no_label"] += 1
        return None
    counts["guess_rows"] += 1
    dates = _row_dates(row)
    fetched = read = 0
    for host in hosts:
        if fetched >= GUESS_PER_ROW:
            break
        if not fetcher.budget():
            return None
        url = "https://%s/" % host
        if fetcher.is_blocked(url) or any(ol.same_url(url, t) for t in tried):
            continue
        exists = fetcher.resolves(host)
        if exists is None:
            return None
        if not exists:
            continue
        fetched += 1
        counts["guess_fetched"] += 1
        tried.append(url)
        kind, html, _why = fetcher.get(url)
        if kind != "ok":
            continue
        read += 1
        evidence = event_domains.confirm_guess(html, title, org, fetcher.final_url or url, dates, org_domain, today)
        if evidence:
            counts["guess_confirmed"] += 1
            return "confirmed", evidence
    if not fetched:
        counts["guess_no_dns"] += 1
        return "no_candidate", None
    if read:
        counts["guess_not_confirmed"] += 1
        return "not_confirmed", None
    return None


SUMMARY_KEYS = ("candidates", "confirmed", "not_confirmed", "no_candidate", "fetch_failed", "robots_blocked",
                "skipped_until", "retry_backoff", "deferred", "host_blocked", "reapplied", "demoted", "carried",
                "fetches") + GUESS_KEYS


def summary_line(category: str, counts: Dict[str, Any]) -> str:
    """One readable log line: the counts, then the top failing domains and the domains blocked this run."""
    fails = ",".join("%s:%d(%s)" % f for f in counts.get("fail_hosts") or ()) or "-"
    blocked = ",".join(counts.get("blocked_hosts") or ()) or "-"
    return ("official_link category=%s " % category
            + " ".join("%s=%d" % (k, counts.get(k, 0)) for k in SUMMARY_KEYS)
            + " fail_hosts=%s blocked_hosts=%s" % (fails, blocked))
