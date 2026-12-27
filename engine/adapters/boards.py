"""Board listing adapters.

One job: given a platform and a token, return EVERY open posting on that board.

Design rules:
  - Full enumeration, always. A truncated board is worse than a failed board,
    because a truncated board looks like a working one. Every paginating
    platform loops until the API says it is done, not until a fixed page count.
  - Errors are returned, never raised and never swallowed. A board that fails
    must be recorded as failed so the run report can show it.
  - HTTP 200 with zero jobs is NOT an error. It is a real and different state
    from a 404, and conflating the two is the mistake this whole registry
    exists to prevent.
  - One request at a time per host, with a delay THE SITE CHOOSES. The delay
    comes from `robots.crawl_delay`, so Lever's `Crawl-delay: 1` is obeyed
    instead of being overridden by our own 0.3.
  - robots.txt is checked before every request, by `robots.py`. The previous
    version of this file claimed compliance and never fetched a robots.txt.
  - 429 is a hard stop for that host, never something to retry through —
    except on a paced shared service (Workday clusters, `core/pacing.py`), where
    a plain 429 is waited out (Retry-After, else exponential) within the run's
    budget and the cluster is then read more slowly. A bot challenge is never
    waited out on any host.
  - Every response is recorded to `raw/` by `cache.py` on first fetch.

No AI anywhere in this file.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, FrozenSet, List, Optional, Tuple

from core import (bot_challenge, filters, unstop_facts, cache, jobmeta, pacing, read_scope, read_state, roles,
                  robots, webfetch)

# One identity for the whole engine, defined in robots.py so that the name we
# match robots.txt groups against and the name we send in the header cannot
# drift apart.
UA = robots.UA

TIMEOUT = 30

PLATFORMS = (
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "workday",
    "personio",
    "recruitee",
    "keka",
    "successfactors",
    "eightfold",
    "zohorecruit",
    "darwinbox",
    "amazon",
    "phenom",
    "kula",
    "oracle",
    "gem",
    "breezy",
    "teamtailor",
    "careersite",
    "employerfeed",
)

# Platforms whose public API robots.txt forbids. Measured live 2026-07-31 —
# see SMARTRECRUITERS_NOTE below. Kept as data so the sweep can report "skipped,
# robots" rather than silently omitting a platform.
ROBOTS_FORBIDDEN = frozenset({"smartrecruiters"})

SMARTRECRUITERS_NOTE = """
api.smartrecruiters.com/robots.txt, fetched 2026-07-31:

    User-agent: LinkedInBot
    Allow: /v1/companies/
    User-agent: *
    Disallow: /

SmartRecruiters opens its postings API to LinkedIn's crawler and to nobody else.
The endpoint still answers 200, which is how the old engine swept ~640 boards
from it while the README claimed robots.txt was respected. It was not.

The adapter is kept because the code is correct and the situation may change,
but `list_board` refuses it unless LAKE_IGNORE_ROBOTS=1 is set by hand. The
public HTML board at jobs.smartrecruiters.com/{token} is NOT disallowed, so
SmartRecruiters is a mechanism-2 (page reader) target, not a mechanism-1 one.
"""


# --------------------------------------------------------------------------- #
# Politeness: serialise requests per host, at the site's own pace
# --------------------------------------------------------------------------- #
_host_locks: Dict[str, threading.Lock] = {}
_host_last: Dict[str, float] = {}
_locks_guard = threading.Lock()


def _host_of(url: str) -> str:
    """Politeness key: the host, or its shared service cluster (robots.politeness_key)."""
    return robots.politeness_key(url)


def _throttle(url: str) -> threading.Lock:
    host = _host_of(url)
    with _locks_guard:
        lock = _host_locks.setdefault(host, threading.Lock())
    lock.acquire()
    # The delay is whatever robots.txt asks for, falling back to our own default,
    # raised to a paced service's own interval (core.pacing; slower after a 429).
    # This is the line that makes the politeness claim true.
    delay = max(robots.crawl_delay(url), pacing.PACER.interval(host))
    gap = time.monotonic() - _host_last.get(host, 0.0)
    if gap < delay:
        time.sleep(delay - gap)
    return lock


def _release(url: str, lock: threading.Lock) -> None:
    _host_last[_host_of(url)] = time.monotonic()
    lock.release()


# Kept for callers that still read it (resolve.py imported it). It is now only a
# floor — robots.crawl_delay decides the real number per host.
DELAY_PER_HOST = robots.DEFAULT_DELAY


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _request(
    url: str,
    *,
    body: Optional[bytes] = None,
    want_json: bool = True,
    retries: int = 3,
    user_agent: Optional[str] = None,
    wait_for_cooldown: bool = False,
    max_bytes: Optional[int] = None,
) -> Tuple[Optional[int], object, Optional[str]]:
    """Return (http_status, parsed_body_or_text, error_string).

    error_string is None on success. A non-2xx status is an error.

    Order of gates, each of which returns a NAMED error rather than a generic
    failure, because "we chose not to fetch this" and "this is broken" must never
    look the same in a run report:

      1. cache      — a fresh recording is used if reading is enabled
      2. robots     — disallowed paths are not fetched at all
      3. rate limit — a host that answered 429 is left alone until its clock runs;
                      a paced service asks its cluster state (core.pacing) instead,
                      re-checked after waiting for the host lock
      4. offline    — LAKE_OFFLINE=1 forbids the network entirely

    Retries cover genuinely transient failures (timeouts, resets, 502/503/504).
    ``max_bytes``: a larger response is the error ``response_too_large``, never a
    cut-off body.

    429 is NOT among them: it is consent being withdrawn, so the host goes into
    back-off and the call returns immediately. On a paced service with
    ``wait_for_cooldown`` (a board's listing pages) a plain 429 instead cools the
    cluster down and the same request is asked again after the cooldown, if the
    run's pacer allows waiting (only the sweep enables it). A bot challenge
    (Cloudflare ``cf-mitigated: challenge`` or a challenge page) is never retried.
    """
    # 1. Cache. Reading is opt-in (LAKE_MAX_AGE / LAKE_OFFLINE); a normal sweep
    #    skips this and fetches live so the liveness diff means something.
    hit = cache.get(url, body)
    if hit is not None:
        status, text, _age = hit
        if status and 200 <= status < 300:
            if not want_json:
                return status, text, None
            try:
                return status, json.loads(text), None
            except Exception:  # noqa: BLE001
                return status, None, "non_json_response"
        return status, None, "http_{}".format(status)

    # 2. robots.txt.
    may, why = robots.allowed(url)
    if not may:
        return None, None, why

    # 3. A host that has already said 429 is not asked again this run. A paced
    #    service is gated per request below (core.pacing owns its 429 state).
    key = _host_of(url)
    paced = pacing.is_paced(key)
    if not paced and robots.is_rate_limited(url):
        return None, None, "rate_limited_backoff"

    # 4. Offline mode: cache or nothing.
    if cache.OFFLINE:
        return None, None, "offline_cache_miss"

    headers = {
        "User-Agent": user_agent or UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"

    last: Tuple[Optional[int], object, Optional[str]] = (None, None, "no_attempt")
    attempt, pause = 0, 0.0
    while attempt < retries:
        if pause:
            time.sleep(pause)  # before a transient retry, outside the host lock
            pause = 0.0
        if paced:
            verdict, arg = pacing.PACER.gate(key, wait=wait_for_cooldown)
            if verdict == pacing.REFUSE:
                return None, None, arg
            if verdict == pacing.WAIT:
                # Waiting out a cooldown the site asked for, outside the host
                # lock, so optional reads of the cluster are refused meanwhile
                # instead of queueing behind us.
                time.sleep(arg)
                pacing.PACER.note_waited(key, arg)
                continue

        lock = _throttle(url)
        try:
            if paced and pacing.PACER.state(key) != pacing.OK:
                continue  # it turned while we waited for the lock: decide again
            req = urllib.request.Request(url, data=body, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                    status = resp.getcode()
                    data = resp.read() if max_bytes is None else resp.read(max_bytes + 1)
                if max_bytes is not None and len(data) > max_bytes:
                    return status, None, "response_too_large"
                raw = data.decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    if paced:
                        challenge = _is_challenge(e)
                        state = pacing.PACER.on_429(key, retry_after, challenge=challenge)
                        if challenge:
                            return e.code, None, "bot_challenge_429"
                        if state == pacing.COOLING and wait_for_cooldown:
                            continue  # the gate waits out the cooldown, then asks again
                        return e.code, None, "rate_limited_429"
                    # Hard back-off. No retry, no exponential creep back in.
                    # 522 of 1,755 Workable boards returned 429 on one sweep;
                    # retrying through that is hammering a service that has
                    # explicitly asked us to stop.
                    robots.note_rate_limited(url, retry_after)
                    return e.code, None, "rate_limited_429"
                attempt += 1
                last = (e.code, None, "http_{}".format(e.code))
                if e.code in (502, 503, 504):
                    pause = 2.0 * attempt
                    continue  # transient, retry
                return last  # 404/422 etc: a real answer, do not retry
            except Exception as e:  # noqa: BLE001
                attempt += 1
                last = (None, None, "{}: {}".format(type(e).__name__, str(e)[:160]))
                pause = 2.0 * attempt
                continue  # timeout / reset, retry
        finally:
            _release(url, lock)

        if paced:
            pacing.PACER.on_success(key)
        # Record before parsing. A response that fails to parse is exactly the
        # one worth having on disk — the Keka Angular shell that got mistaken for
        # "no public JSON" would have been one file away from being read.
        cache.put(url, status, raw, body)

        if not want_json:
            return status, raw, None
        try:
            return status, json.loads(raw), None
        except Exception:
            return status, None, "non_json_response"

    return last


def _is_challenge(e: urllib.error.HTTPError) -> bool:
    """A 429 that is a bot challenge, not a rate limit: Cloudflare marks it with
    ``cf-mitigated: challenge``; other vendors are recognised from the page."""
    mitigated = (e.headers.get("cf-mitigated") if e.headers else None) or ""
    if mitigated.strip().lower() == "challenge":
        return True
    try:
        page = e.read(200_000).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return False
    return bot_challenge.detect(page) is not None


def board_lane(platform: str, token: str) -> Optional[str]:
    """The paced cluster a board's requests go to (its sweep lane), or None when
    the board is paced on its own. Workday: the cluster of the token's host."""
    if platform == "workday" and token:
        key = robots.politeness_key("https://{}/".format(token.split("|", 1)[0]))
        if pacing.is_paced(key):
            return key
    return None


def is_deferred(r: "BoardResult") -> bool:
    """True when the pacer refused the board's first request: never read, not failed."""
    return not r.postings and pacing.is_deferred_error(r.error)


def strip_html(s: Optional[str], limit: Optional[int] = None) -> str:
    if not s:
        return ""
    import html as _html

    s = _html.unescape(s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = _html.unescape(s)
    s = " ".join(s.split())
    return s[:limit] if limit else s


# --------------------------------------------------------------------------- #
# Result types
# --------------------------------------------------------------------------- #
@dataclass
class Posting:
    platform: str
    token: str
    job_id: str
    title: str
    location: str = ""
    url: str = ""
    posted_on: str = ""
    description: str | None = None
    locations: list | None = None
    company: str = ""
    # Structured ATS fields (employment_type, workplace, salary_*, posted_at,
    # deadline, team, company_display_name, company_domain, ...). Empty values
    # are dropped by `_meta`; consumers read it via `.get`.
    meta: Dict = field(default_factory=dict)

    def key(self) -> str:
        return "{}:{}:{}".format(self.platform, self.token, self.job_id)


@dataclass
class BoardResult:
    platform: str
    token: str
    status: Optional[int] = None
    postings: List[Posting] = field(default_factory=list)
    error: Optional[str] = None
    reported_total: Optional[int] = None  # what the API claims, if it says
    extra: Dict = field(default_factory=dict)  # platform-native fields worth keeping
    # A read that covered only part of the board on purpose (a country-filtered career
    # site): scope (ISO-2 country) -> core.read_scope state. None = the whole board.
    scopes: Optional[Dict[str, str]] = None
    _truncated: bool = field(default=False, init=False, repr=False)

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def count(self) -> int:
        return len(self.postings)

    @property
    def truncated(self) -> bool:
        """True if the API claimed more postings than we actually collected."""
        return (self._truncated or
                (self.reported_total is not None and
                 self.count < self.reported_total))

    @truncated.setter
    def truncated(self, value: bool) -> None:
        self._truncated = bool(value)

    def coverage(self) -> FrozenSet[str]:
        """What this read covered (core.read_scope): the whole board for a clean,
        untruncated whole-board read, the complete scopes of a scoped read, else nothing.
        A clean read that found no input (no_jobs_input) covers nothing."""
        whole_clean = not (self.error or self.truncated
                           or (self.count == 0 and self.extra.get("no_jobs_input")))
        return read_scope.coverage(self.scopes, whole_clean)


# --------------------------------------------------------------------------- #
# Adapters
# --------------------------------------------------------------------------- #
DESC_LAKE_MAX = 6000  # fuller description kept in the lake; publish cuts to 300


def _meta(**kw) -> Dict:
    return {k: v for k, v in kw.items() if v not in (None, "", [], {})}


def _lake_text(text: Optional[str]) -> Optional[str]:
    """The part of a posting's plain text the lake keeps."""
    return (text or "")[:DESC_LAKE_MAX] or None


def _finish_meta(m: Dict, title: str, description: Optional[str], location: str) -> Dict:
    """Fill employment_type / workplace / salary / level from text when the
    ATS did not give them structurally. Structured values always win.
    ``description``: the posting's whole text, not the lake's cut copy (pay is stated late)."""
    et = jobmeta.employment_from_title(title)
    if et in ("internship", "apprenticeship"):
        # Title evidence beats a generic ATS "Full time" on programme postings.
        m["employment_type"] = et
    elif et and not m.get("employment_type"):
        m["employment_type"] = et
    if not m.get("workplace"):
        wp = roles.workplace_of(location, title) or jobmeta.stated_workplace(description)
        if wp:
            m["workplace"] = wp
    if "salary_min" not in m and description:
        m.update(jobmeta.parse_salary_text(description))
    lvl = jobmeta.detect_level(title, m.get("employment_type"))
    if lvl:
        m["level"] = lvl
    return m


def _greenhouse(token: str) -> BoardResult:
    r = BoardResult("greenhouse", token)
    url = "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true".format(
        urllib.parse.quote(token)
    )
    r.status, data, r.error = _request(url)
    if r.error:
        return r
    jobs = (data or {}).get("jobs")
    if jobs is None:
        r.error = "unexpected_shape"
        return r
    for j in jobs:
        title = j.get("title") or ""
        location = (j.get("location") or {}).get("name") or ""
        text = strip_html(j.get("content"))
        md = {}
        for item in j.get("metadata") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").lower()
            if "employment" in name or "job type" in name or "commitment" in name:
                v = item.get("value")
                v = v[0] if isinstance(v, list) and v else v
                md["employment_type"] = jobmeta.norm_employment_type(v)
            elif "workplace" in name or "work type" in name or "remote" in name:
                v = item.get("value")
                v = v[0] if isinstance(v, list) and v else v
                md["workplace"] = jobmeta.norm_workplace(v)
        depts = [d.get("name") for d in (j.get("departments") or []) if isinstance(d, dict) and d.get("name")]
        md = _meta(
            employment_type=md.get("employment_type"),
            workplace=md.get("workplace"),
            posted_at=jobmeta.to_iso(j.get("first_published") or j.get("updated_at")),
            deadline=(str(j["application_deadline"])[:10] if j.get("application_deadline") else None),
            team=depts[0] if depts else None,
            company_display_name=(j.get("company_name") or "").strip(),
            company_domain=jobmeta.domain_from_url(j.get("absolute_url")),
        )
        r.postings.append(
            Posting(
                "greenhouse",
                token,
                str(j.get("id")),
                title,
                location,
                j.get("absolute_url") or "",
                j.get("updated_at") or "",
                description=_lake_text(text),
                meta=_finish_meta(md, title, text, location),
            )
        )
    # Greenhouse returns the whole board in one response and reports meta.total.
    meta = (data or {}).get("meta") or {}
    if isinstance(meta.get("total"), int):
        r.reported_total = meta["total"]
    return r


# --------------------------------------------------------------------------- #
# Unstop public opportunities API
# --------------------------------------------------------------------------- #
UNSTOP_SEARCH_URL = "https://unstop.com/api/public/opportunity/search-result"
UNSTOP_PAGE_SIZE = 20
UNSTOP_MAX_PAGES = 60
UNSTOP_QUERY = {"opportunity": "internships", "oppstatus": "open"}
UNSTOP_MIN_DELAY = 2.0


def _unstop_json_value(value):
    """Decode a JSON-encoded Unstop field without letting bad data escape."""
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _unstop_company(record):
    """Real organizing company from an Unstop record (organisation.name);
    never an aggregator name."""
    if not isinstance(record, dict):
        return ""
    org = record.get("organisation")
    if isinstance(org, dict):
        return jobmeta.real_company(org.get("name"))
    return ""


_UNSTOP_CURRENCY = {"fa-rupee": "INR", "fa-inr": "INR", "fa-dollar": "USD",
                    "fa-usd": "USD", "fa-euro": "EUR", "fa-eur": "EUR",
                    "fa-gbp": "GBP"}
_UNSTOP_SYMBOL = {"INR": "\u20b9", "USD": "$", "EUR": "\u20ac", "GBP": "\u00a3"}


def _unstop_logo(record: dict) -> str:
    org = record.get("organisation") if isinstance(record.get("organisation"), dict) else {}
    for value in (org.get("logoUrl2"), org.get("logoUrl"), record.get("logoUrl2")):
        if isinstance(value, str) and value.strip().startswith("https://"):
            return value.strip()
    return ""


def _unstop_company_domain(record: dict) -> str:
    org = record.get("organisation") if isinstance(record.get("organisation"), dict) else {}
    cands = [org.get("website"), org.get("url")]
    emails = org.get("official_email_domains")
    if isinstance(emails, str):
        emails = [e for e in re.split(r"[,\s]+", emails) if e]
    if isinstance(emails, list):
        cands.extend(str(e) for e in emails)
    free = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "rediffmail.com"}
    for c in cands:
        d = jobmeta.domain_from_url(c) if isinstance(c, str) else None
        if d and d not in free and d != "unstop.com":
            return d
    return ""


def _unstop_funding(detail: dict) -> dict:
    if not isinstance(detail, dict) or detail.get("paid_unpaid") == "unpaid":
        return {}
    lo, hi = detail.get("min_salary"), detail.get("max_salary")
    if not isinstance(lo, (int, float)) and not isinstance(hi, (int, float)):
        return {}
    if detail.get("not_disclosed") or not (lo or hi):
        return {}
    cur = _UNSTOP_CURRENCY.get(str(detail.get("currency") or "").lower(), "INR")
    interval = jobmeta.norm_interval(detail.get("pay_in")) or ""
    out = jobmeta.salary_fields(lo or None, hi or None, cur, interval or None)
    lo, hi = lo or hi, hi or lo
    sym = _UNSTOP_SYMBOL.get(cur, cur + " ")
    text = "{}{:,.0f}".format(sym, lo) if lo == hi else "{}{:,.0f}\u2013{:,.0f}".format(sym, lo, hi)
    if interval:
        text += "/" + interval
    out["funding"] = text
    return out


def _unstop_gender(record: dict) -> str:
    names = [str(f.get("name") or "") for f in (record.get("filters") or [])
             if isinstance(f, dict) and str(f.get("type") or "").lower() == "gender"]
    blob = " ".join(names).lower()
    for key, label in (("female", "Female"), ("women", "Female"), ("male", "Male")):
        if key in blob:
            return label
    return ""


def _unstop_job_meta(record: dict, eligibility: dict, official: str, deadline) -> dict:
    """Structured internship fields from an Unstop search-result item."""
    detail = record.get("jobDetail") if isinstance(record.get("jobDetail"), dict) else {}
    skills = []
    for s in record.get("required_skills") or []:
        name = str((s.get("skill_name") or s.get("skill") or "") if isinstance(s, dict) else s).strip()
        if name and name not in skills:
            skills.append(name)
    groups = [str(f.get("name") or "").strip() for f in (record.get("filters") or [])
              if isinstance(f, dict) and f.get("type") == "eligible"]
    wp = jobmeta.norm_workplace({"wfh": "remote", "in_office": "in office"}.get(
        str(detail.get("type") or ""), detail.get("type")))
    openings = record.get("openings") or detail.get("openings") or detail.get("vacancies")
    m = _meta(
        employment_type="internship", level="intern", workplace=wp,
        company_display_name=_unstop_company(record),
        company_domain=_unstop_company_domain(record),
        logo_url=_unstop_logo(record),
        deadline=str(deadline or "")[:10],
        skills=skills[:12],
        gender=_unstop_gender(record),
        eligibility=", ".join(g for g in groups if g and g != "All") or None,
        openings=openings if isinstance(openings, int) and openings > 0 else None,
        source_kind="aggregator", listed_on=["unstop"],
        official_url=official or None,
    )
    m.update(_unstop_funding(detail))
    m["views"] = unstop_facts.public_count(record, "viewsCount")
    m["participants"] = unstop_facts.public_count(record, "registerCount")
    m["registration_start"] = _unstop_date(
        (record.get("regnRequirements") or {}).get("start_regn_dt"))
    m["festival"] = unstop_facts.festival_name(record)
    locs = [str(l.get("city") or "") for l in (record.get("locations") or []) if isinstance(l, dict)]
    mode = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "In office"}.get(wp or "", "")
    m["description"] = unstop_facts.summary(
        "internship", record.get("title"), _unstop_company(record), mode=mode,
        location=", ".join(dict.fromkeys(l for l in locs if l))[:60],
        pay=m.get("funding") or "", deadline=m.get("deadline") or "",
        audience=(m.get("eligibility") or ""), skills=skills, openings=m.get("openings"))
    return {k: v for k, v in m.items() if v not in (None, "", [], {})}


def _unstop_date(value) -> str:
    m = re.match(r"\d{4}-\d{2}-\d{2}", str(value or ""))
    return m.group(0) if m else ""


def _unstop_years(value) -> List[int]:
    """Extract years and inclusive year ranges from Unstop's mixed values."""
    found = []
    if isinstance(value, bool):
        return found
    if isinstance(value, int):
        candidates = [value]
    elif isinstance(value, (list, tuple, set)):
        candidates = []
        for item in value:
            candidates.extend(_unstop_years(item))
    elif isinstance(value, str):
        candidates = []
        # `all` is an explicit absence of a year constraint, not a year.
        for match in re.finditer(r"\b(19\d{2}|20\d{2}|21\d{2})\s*[-–—]\s*"
                                 r"(19\d{2}|20\d{2}|21\d{2})\b", value):
            start, end = int(match.group(1)), int(match.group(2))
            if start <= end and end - start <= 20:
                candidates.extend(range(start, end + 1))
        remainder = re.sub(r"\b(?:19\d{2}|20\d{2}|21\d{2})\s*[-–—]\s*"
                           r"(?:19\d{2}|20\d{2}|21\d{2})\b", "", value)
        candidates.extend(int(x) for x in re.findall(
            r"\b(?:19\d{2}|20\d{2}|21\d{2})\b", remainder))
    else:
        candidates = []
    for year in candidates:
        try:
            year = int(year)
        except (TypeError, ValueError):
            continue
        if 1900 <= year <= 2100 and year not in found:
            found.append(year)
    return found


def _unstop_nested_values(value, keys):
    """Return values under selected keys from a decoded eligibility object."""
    values = []
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in keys:
                values.append(item)
            values.extend(_unstop_nested_values(item, keys))
    elif isinstance(value, list):
        for item in value:
            values.extend(_unstop_nested_values(item, keys))
    return values


def _unstop_display_degree(value: str) -> str:
    key = re.sub(r"[^a-z0-9]", "", value.lower())
    return {
        "btech": "B.Tech", "bacheloroftechnology": "B.Tech",
        "be": "B.E.", "bachelorofengineering": "B.E.",
        "bca": "BCA", "mtech": "M.Tech", "mca": "MCA",
        "bsc": "B.Sc", "msc": "M.Sc", "mba": "MBA",
        "bba": "BBA", "bcom": "B.Com", "mcom": "M.Com",
        "ba": "BA", "ma": "MA", "phd": "PhD", "diploma": "Diploma",
        "bpharma": "B.Pharm", "mpharma": "M.Pharm", "barch": "B.Arch",
        "bdes": "B.Des", "mdes": "M.Des", "bftech": "B.F.Tech",
    }.get(key, "")


def _unstop_eligibility(record: dict) -> dict:
    """Normalise Unstop eligibility while retaining source wording as evidence."""
    requirements = record.get("regnRequirements") or {}
    if not isinstance(requirements, dict):
        requirements = {}
    raw_eligibility = requirements.get("eligibility")
    eligibility = _unstop_json_value(raw_eligibility)

    year_values = []
    year_evidence = []
    for source, value in (
        ("passoutYear", record.get("passoutYear")),
        ("fresherPassoutYearsSelected", record.get("fresherPassoutYearsSelected")),
        ("studentPassoutYearsSelected", record.get("studentPassoutYearsSelected")),
    ):
        if value is None and isinstance(eligibility, (dict, list)):
            nested = _unstop_nested_values(eligibility, {source.lower()})
            value = nested[0] if nested else None
        if value is not None:
            years = _unstop_years(value)
            for year in years:
                if year not in year_values:
                    year_values.append(year)
            if years or value not in (None, "", [], {}):
                year_evidence.append('{}={}'.format(
                    source, json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                    if not isinstance(value, str) else value))

    degree_values = []
    degree_evidence = []
    for key in ("course", "degree"):
        for value in _unstop_nested_values(eligibility, {key}):
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, dict):
                    item = item.get("name") or item.get("value") or ""
                if not isinstance(item, str) or not item.strip():
                    continue
                shown = _unstop_display_degree(item)
                if shown and shown not in degree_values:
                    degree_values.append(shown)
                degree_evidence.append('{}={}'.format(key, item))

    # Students/final-year signals are explicit eligibility data; `fresher` alone
    # is not silently treated as enrollment.
    enrolled = False
    enrolled_evidence = []
    student_values = _unstop_nested_values(
        eligibility, {"studentpassoutyearsselected", "students", "enrolled", "enrollment"})
    if student_values:
        enrolled = True
        enrolled_evidence.append("student eligibility fields present")
    sectors = _unstop_nested_values(eligibility, {"sector"})
    for sector in sectors:
        values = sector if isinstance(sector, list) else [sector]
        if any(str(x).lower() in {"student", "students", "final_year"} for x in values):
            enrolled = True
            enrolled_evidence.append("sector=" + json.dumps(sector, ensure_ascii=False))

    evidence = {}
    if year_evidence:
        evidence["batch_years"] = "; ".join(year_evidence)
    if degree_evidence:
        evidence["degree"] = "; ".join(degree_evidence)
    if enrolled_evidence:
        evidence["enrolled"] = "; ".join(enrolled_evidence)
    fresher = any(str(x).lower() == "fresher" for x in sectors for x in (
        x if isinstance(x, list) else [x]))
    if fresher:
        evidence["fresher"] = "sector=fresher"

    gates = []
    if year_values:
        gates.append("batch_years")
    if degree_values:
        gates.append("degree")
    if enrolled:
        gates.append("enrolled")
    if fresher:
        gates.append("fresher")
    return {
        "batch_years": sorted(year_values),
        "degree_required": degree_values,
        "enrolled_required": True if enrolled else None,
        "evidence": evidence,
        "gates_found": gates,
        "gates_missing": [x for x in (
            "experience", "fresher", "stage_early", "batch_years", "degree", "enrolled"
        ) if x not in gates],
        "eligibility_raw": raw_eligibility,
        "eligibility_parseable": isinstance(eligibility, (dict, list)),
    }


def _unstop_kind(record: dict) -> Tuple[str, str]:
    """Map only the observed opportunity taxonomy; retain the raw discriminator."""
    subtype = record.get("subtype")
    kind_type = record.get("type")
    path = urllib.parse.urlsplit(str(record.get("public_url") or "")).path.lower()
    candidates = [x for x in (subtype, kind_type) if x not in (None, "")]
    for candidate in candidates:
        raw = str(candidate).strip()
        key = raw.lower().replace("-", "_").replace(" ", "_")
        if key in {"scholarship", "scholarships", "grant", "grants"}:
            return "scholarship", raw
        if key in {"internship", "internships"}:
            return "internship", raw
        if key in {"hackathon", "hackathons", "competition", "competitions",
                   "online_coding_challenge", "coding_challenge"}:
            return "competition", raw
        if key in {"programme", "programmes", "program", "programs", "fellowship",
                   "fellowships", "workshop", "workshops", "webinar", "webinars",
                   "event", "events", "cultural"}:
            return "programme", raw
        if key in {"job", "jobs"}:
            return "job", raw
    if "/scholarship" in path or "/grant" in path:
        return "scholarship", str(subtype or kind_type or "")
    if "/internship" in path:
        return "internship", str(subtype or kind_type or "")
    if "/hackathon" in path or "/competition" in path:
        return "competition", str(subtype or kind_type or "")
    if "/workshop" in path or "/event" in path or "/program" in path:
        return "programme", str(subtype or kind_type or "")
    # Unknown is deliberately closest to a job, never a guessed scholarship.
    return "job", str(subtype if subtype is not None else kind_type or "")


def _unstop_http_url(value) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return value
    return ""


def _unstop_location(record: dict, requirements: dict) -> str:
    value = record.get("location")
    if not value:
        value = record.get("locations")
    if isinstance(value, dict):
        value = ", ".join(str(value.get(k) or "") for k in (
            "name", "city", "state", "country") if value.get(k))
    elif isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                text = ", ".join(str(item.get(k) or "") for k in (
                    "name", "city", "state", "country") if item.get(k))
            else:
                text = str(item)
            if text:
                parts.append(text)
        value = "; ".join(parts)
    location = str(value or record.get("region") or "").strip()
    allowed = _unstop_json_value(requirements.get("allowed_countries"))
    if isinstance(allowed, str):
        allowed = [allowed]
    if isinstance(allowed, list) and any(str(x).strip().lower() == "india" for x in allowed):
        if not re.search(r"\bindia\b", location, re.I):
            location = (location + ", India").strip(", ")
    work_type = str(requirements.get("work_location_type") or "").lower()
    if "pan_india" in work_type and not re.search(r"\bindia\b", location, re.I):
        location = (location + ", India").strip(", ")
    return location


def _unstop_eligibility_text(eligibility: dict) -> str:
    """A short filter input, never a copied job description."""
    parts = []
    years = eligibility.get("batch_years") or []
    if years:
        parts.append("{}, batch".format(", ".join(str(x) for x in years)))
    parts.extend(eligibility.get("degree_required") or [])
    if eligibility.get("enrolled_required"):
        parts.append("currently enrolled")
    if "fresher" in eligibility.get("gates_found", []):
        parts.append("freshers")
    return "Eligibility: " + "; ".join(parts) if parts else ""


def _unstop_page(data, requested_page: int):
    """Return (records, current_page, per_page, last_page, total)."""
    if not isinstance(data, dict):
        return None
    payload = data.get("data")
    meta = data
    if isinstance(payload, dict):
        meta = payload
        records = (payload.get("data") or payload.get("opportunities") or
                   payload.get("results") or payload.get("items"))
    else:
        records = payload
    if not isinstance(records, list):
        return None
    def integer(name):
        value = data.get(name)
        if value is None and isinstance(payload, dict):
            value = payload.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    current = integer("current_page")
    per_page = integer("per_page")
    last_page = integer("last_page")
    total = integer("total")
    if current is None:
        current = requested_page
    return records, current, per_page, last_page, total


def _unstop(token: str) -> BoardResult:
    """Unstop's public opportunity search, paginated by the API's last_page."""
    r = BoardResult("unstop", token)
    # LAKE_LIMIT is an intentional local-test cap. Production (LAKE_LIMIT=0)
    # must read every page or return an error; the cap is recorded explicitly.
    test_limit = int(os.environ.get("LAKE_LIMIT", "0") or 0)
    collected = 0
    page = 1
    latest_last_page = latest_total = None
    requests = 0
    seen_ids = set()
    while True:
        # robots.py supplies the site's delay; Unstop has no measured
        # Crawl-delay, so this adapter keeps the project's stricter 2s floor.
        time.sleep(UNSTOP_MIN_DELAY)
        params = urllib.parse.urlencode({**UNSTOP_QUERY,
                                         "page": page,
                                         "per_page": UNSTOP_PAGE_SIZE})
        url = UNSTOP_SEARCH_URL + "?" + params
        status, data, err = _request(url)
        requests += 1
        r.status = status
        if err:
            r.error = "unstop_{}{}".format(
                err, "_partial_at_{}".format(collected) if collected else "")
            r.extra["requests"] = requests
            return r
        parsed = _unstop_page(data, page)
        if parsed is None:
            r.error = "unstop_unexpected_shape{}".format(
                "_partial_at_{}".format(collected) if collected else "")
            r.extra["requests"] = requests
            return r
        records, current, per_page, last_page, total = parsed
        if current != page or per_page != UNSTOP_PAGE_SIZE or last_page is None or total is None:
            r.error = "unstop_pagination_unconfirmed"
            r.extra["requests"] = requests
            return r
        if r.reported_total is None:
            r.reported_total = total
        latest_last_page, latest_total = last_page, total
        if not records and total > collected:
            r.error = "unstop_empty_page_partial_at_{}".format(collected)
            r.extra["requests"] = requests
            return r

        for record in records:
            if not isinstance(record, dict):
                r.error = "unstop_bad_record_partial_at_{}".format(collected)
                r.extra["requests"] = requests
                return r
            kind, raw_kind = _unstop_kind(record)
            requirements = record.get("regnRequirements")
            if not isinstance(requirements, dict):
                requirements = {}
            eligibility = _unstop_eligibility(record)
            official = _unstop_http_url(record.get("web_url"))
            public = (_unstop_http_url(record.get("public_url")) or
                      _unstop_http_url(record.get("seo_url")))
            canonical = official or public
            origin = "official_company_url" if official else "unstop"
            if not canonical:
                # No URL is fabricated when an incomplete record omits both.
                canonical = ""
            deadline = (record.get("end_date") or requirements.get("end_regn_dt") or "")
            location = _unstop_location(record, requirements)
            jid = str(record.get("id") or "")
            if not jid:
                r.error = "unstop_missing_id_partial_at_{}".format(collected)
                r.extra["requests"] = requests
                return r
            description = _unstop_eligibility_text(eligibility)
            posting = Posting(
                "unstop", token, jid, str(record.get("title") or ""), location,
                canonical, str(record.get("approved_date") or record.get("start_date") or ""),
                description=description or None,
                company=_unstop_company(record),
                meta=_unstop_job_meta(record, eligibility, official, deadline),
            )
            # These attributes extend the compatibility Posting without changing
            # the return type used by the established adapters.
            posting.kind = kind
            posting.raw_kind = raw_kind
            posting.deadline = str(deadline or "")
            posting.eligibility = eligibility
            posting.url_origin = origin
            posting.official_url = official
            posting.unstop_url = public
            if jid in seen_ids:  # the API repeats a record across pages
                continue
            seen_ids.add(jid)
            r.postings.append(posting)
            r.extra.setdefault("records", {})[jid] = {
                "kind": kind, "raw_kind": raw_kind,
                "eligibility": eligibility, "deadline": str(deadline or ""),
                "official_url": official, "unstop_url": public,
                "url_origin": origin,
            }
            collected += 1
            if test_limit and collected >= test_limit:
                r.error = "unstop_test_limit_partial_at_{}".format(collected)
                r.extra.update({"requests": requests, "test_limited": True,
                                "pages_read": page})
                return r

        if page >= latest_last_page or page >= UNSTOP_MAX_PAGES:
            if page < latest_last_page:
                r.truncated = True
            else:
                # last_page reached = complete enumeration. The API's `total`
                # counts a few hidden/removed records that pages never return
                # (574 reported vs 548 returned), so it must not mark a clean
                # read as truncated; keep it for the record.
                r.extra["api_total"] = latest_total
                r.reported_total = r.count
            r.extra.update({"requests": requests, "pages_read": page,
                            "last_page": latest_last_page,
                            "total": latest_total})
            return r
        if not records:
            r.error = "unstop_short_page_partial_at_{}".format(collected)
            r.extra["requests"] = requests
            return r
        page += 1


def _lever(token: str) -> BoardResult:
    r = BoardResult("lever", token)
    url = "https://api.lever.co/v0/postings/{}?mode=json".format(
        urllib.parse.quote(token)
    )
    r.status, data, r.error = _request(url)
    if r.error:
        return r
    if not isinstance(data, list):
        r.error = "unexpected_shape"
        return r
    for j in data:
        cat = j.get("categories") or {}
        title = j.get("text") or ""
        location = cat.get("location") or ""
        text = jobmeta.clean_text(" ".join(str(x or "") for x in (
            j.get("descriptionPlain") or j.get("description"),
            " ".join("{} {}".format(b.get("text") or "", b.get("content") or "")
                     for b in j.get("lists") or [] if isinstance(b, dict)),
            j.get("additionalPlain") or j.get("additional"))))
        md = _meta(
            employment_type=jobmeta.norm_employment_type(cat.get("commitment")),
            workplace=jobmeta.norm_workplace(j.get("workplaceType")),
            posted_at=jobmeta.to_iso(j.get("createdAt")),
            team=cat.get("team") or cat.get("department"),
        )
        sr = j.get("salaryRange")
        if isinstance(sr, dict):
            md.update(jobmeta.salary_fields(
                sr.get("min"), sr.get("max"), sr.get("currency"),
                jobmeta.norm_interval(sr.get("interval"))))
        r.postings.append(
            Posting(
                "lever",
                token,
                str(j.get("id") or ""),
                title,
                location,
                j.get("hostedUrl") or j.get("applyUrl") or "",
                str(j.get("createdAt") or ""),
                description=_lake_text(text),
                meta=_finish_meta(md, title, text, location),
            )
        )
    return r


def _ashby(token: str) -> BoardResult:
    r = BoardResult("ashby", token)
    url = "https://api.ashbyhq.com/posting-api/job-board/{}?includeCompensation=true".format(
        urllib.parse.quote(token)
    )
    r.status, data, r.error = _request(url)
    if r.error:
        return r
    jobs = (data or {}).get("jobs")
    if jobs is None:
        r.error = "unexpected_shape"
        return r
    for j in jobs:
        if j.get("isListed") is False:
            continue
        title = j.get("title") or ""
        location = j.get("location") or ""
        text = jobmeta.clean_text(j.get("descriptionPlain") or j.get("descriptionHtml"))
        workplace = jobmeta.norm_workplace(j.get("workplaceType"))
        if not workplace and j.get("isRemote") is True:
            workplace = "remote"
        md = _meta(
            employment_type=jobmeta.norm_employment_type(j.get("employmentType")),
            workplace=workplace,
            posted_at=jobmeta.to_iso(j.get("publishedAt")),
            team=j.get("team") or j.get("department"),
        )
        comp = j.get("compensation")
        if isinstance(comp, dict):
            sal = [c for c in (comp.get("summaryComponents") or [])
                   if isinstance(c, dict) and c.get("compensationType") == "Salary"]
            if sal:
                c = sal[0]
                md.update(jobmeta.salary_fields(
                    c.get("minValue"), c.get("maxValue"), c.get("currencyCode"),
                    jobmeta.norm_interval(c.get("interval"))))
            if comp.get("compensationTierSummary") and "salary_text" not in md:
                md["salary_text"] = str(comp["compensationTierSummary"])[:160]
        r.postings.append(
            Posting(
                "ashby",
                token,
                str(j.get("id") or ""),
                title,
                location,
                j.get("jobUrl") or j.get("applyUrl") or "",
                j.get("publishedAt") or "",
                description=_lake_text(text),
                meta=_finish_meta(md, title, text, location),
            )
        )
    return r


def _smartrecruiters(token: str) -> BoardResult:
    r = BoardResult("smartrecruiters", token)
    offset, page_size = 0, 100
    while True:
        url = (
            "https://api.smartrecruiters.com/v1/companies/{}/postings"
            "?limit={}&offset={}".format(urllib.parse.quote(token), page_size, offset)
        )
        status, data, err = _request(url)
        r.status = status
        if err:
            r.error = "{}{}".format(
                err, "_partial_at_{}".format(len(r.postings)) if r.postings else ""
            )
            return r
        content = (data or {}).get("content")
        if content is None:
            if not r.postings:
                r.error = "unexpected_shape"
            return r
        if r.reported_total is None and isinstance((data or {}).get("totalFound"), int):
            r.reported_total = data["totalFound"]
        for j in content:
            loc = j.get("location") or {}
            city = loc.get("city") or ""
            country = loc.get("country") or ""
            title = j.get("name") or ""
            location = ", ".join(x for x in (city, country) if x)
            workplace = ("remote" if loc.get("remote") is True
                         else "hybrid" if loc.get("hybrid") is True else None)
            lvl = (j.get("experienceLevel") or {}).get("label")
            md = _meta(
                employment_type=jobmeta.norm_employment_type(
                    (j.get("typeOfEmployment") or {}).get("label")),
                workplace=workplace,
                posted_at=jobmeta.to_iso(j.get("releasedDate")),
                team=(j.get("department") or {}).get("label"),
                company_display_name=(j.get("company") or {}).get("name"),
            )
            m2 = _finish_meta(md, title, None, location)
            if not m2.get("level") and lvl:
                hint = jobmeta.detect_level(title, None, lvl)
                if hint:
                    m2["level"] = hint
            r.postings.append(
                Posting(
                    "smartrecruiters",
                    token,
                    str(j.get("id") or ""),
                    title,
                    location,
                    (j.get("ref") or "")
                    or "https://jobs.smartrecruiters.com/{}/{}".format(
                        token, j.get("id")
                    ),
                    j.get("releasedDate") or "",
                    meta=m2,
                )
            )
        offset += page_size
        if len(content) < page_size:
            return r
        if r.reported_total is not None and offset >= r.reported_total:
            return r
        if offset > 20000:  # runaway guard
            r.error = "pagination_runaway"
            return r


def _workable(token: str) -> BoardResult:
    r = BoardResult("workable", token)
    url = "https://apply.workable.com/api/v1/widget/accounts/{}?details=true".format(
        urllib.parse.quote(token)
    )
    r.status, data, r.error = _request(url)
    if r.error:
        return r
    jobs = (data or {}).get("jobs")
    if jobs is None:
        r.error = "unexpected_shape"
        return r
    account_name = (data or {}).get("name") or ""
    account_domain = jobmeta.domain_from_text((data or {}).get("description"),
                                              account_name, token)
    account_logo = None
    # One extra request per board: the careers-page account record carries the
    # company's own website and logo (the widget does not).
    _s, acct, aerr = _request(
        "https://apply.workable.com/api/v1/accounts/{}".format(urllib.parse.quote(token)))
    if not aerr and isinstance(acct, dict):
        account_domain = jobmeta.domain_from_url(acct.get("url")) or account_domain
        if isinstance(acct.get("logo"), str) and acct["logo"].startswith("https://"):
            account_logo = acct["logo"]
        account_name = account_name or acct.get("name") or ""
    if account_logo:
        r.extra["logo_url"] = account_logo
    if account_domain:
        r.extra["company_domain"] = account_domain
    if account_name:
        r.extra["company_display_name"] = account_name.strip()
    for j in jobs:
        bits = [j.get("city") or "", j.get("country") or ""]
        location = ", ".join(x for x in bits if x)
        if not location:
            for entry in (j.get("locations") or []):
                if isinstance(entry, dict) and not entry.get("hidden"):
                    parts = [entry.get("city") or "", entry.get("country") or ""]
                    location = ", ".join(x for x in parts if x)
                    if location:
                        break
        if not location and j.get("telecommuting"):
            location = "Remote"
        title = j.get("title") or ""
        text = jobmeta.clean_text(j.get("description"))
        # The feed only says whether a job is remote: onsite or hybrid is never assumed.
        workplace = "remote" if j.get("telecommuting") else None
        md = _meta(
            employment_type=jobmeta.norm_employment_type(j.get("employment_type")),
            workplace=workplace,
            posted_at=jobmeta.to_iso(j.get("published_on") or j.get("created_at")),
            team=j.get("department"),
            company_display_name=account_name.strip(),
            company_domain=account_domain,
            logo_url=account_logo,
        )
        r.postings.append(
            Posting(
                "workable",
                token,
                str(j.get("shortcode") or j.get("id") or ""),
                title,
                location,
                j.get("url") or j.get("application_url") or "",
                j.get("published_on") or "",
                description=_lake_text(text),
                meta=_finish_meta(md, title, text, location),
            )
        )
    return r


def workday_public_base(host: str, tenant: str, site: str) -> str:
    """The board's public address. A myworkdaysite.com host is shared, so the tenant
    is in the path (wd1.myworkdaysite.com/recruiting/<tenant>/<site>)."""
    if host.lower().endswith(".myworkdaysite.com"):
        return "https://{}/recruiting/{}/{}".format(host, tenant, site)
    return "https://{}/{}".format(host, site)


def _workday(token: str) -> BoardResult:
    """Workday CXS. Token is 'host|tenant|site'.

    THE PAGINATION FIX. The previous implementation looped
    `for _page in range(10)` at limit 20, a hard cap of 200 postings. Nvidia
    reports 2,000 and Adobe 839, so five big-company boards were being read at
    10% and reported as complete. This loops until `total` is reached.
    """
    r = BoardResult("workday", token)
    parts = token.split("|")
    host = parts[0]
    tenant = parts[1] if len(parts) > 1 else host.split(".")[0]
    site = parts[2] if len(parts) > 2 else tenant
    url = "https://{}/wday/cxs/{}/{}/jobs".format(host, tenant, site)

    offset, page_size = 0, 20  # Workday caps limit at 20
    while True:
        body = json.dumps(
            {"appliedFacets": {}, "limit": page_size, "offset": offset, "searchText": ""}
        ).encode()
        # Listing pages wait out a cluster cooldown (core.pacing); detail reads do not.
        status, data, err = _request(url, body=body, wait_for_cooldown=True)
        r.status = status
        if err:
            # A failure partway through pagination is NOT a success with fewer
            # jobs. Record it either way, or a half-read board looks complete.
            r.error = "workday_{}{}".format(
                err, "_partial_at_{}".format(len(r.postings)) if r.postings else ""
            )
            return r
        posts = (data or {}).get("jobPostings")
        if posts is None:
            if not r.postings:
                r.error = "unexpected_shape"
            return r
        if r.reported_total is None and isinstance((data or {}).get("total"), int):
            r.reported_total = data["total"]
        for j in posts:
            path = j.get("externalPath") or ""
            bullets = j.get("bulletFields") or []
            title = j.get("title") or ""
            location = j.get("locationsText") or ""
            md = _meta(
                posted_at=jobmeta.to_iso(j.get("postedOn")),
                company_domain=jobmeta.domain_from_url(host),
                _path=path,
            )
            r.postings.append(
                Posting(
                    "workday",
                    token,
                    str((bullets[0] if bullets else None) or path.rsplit("/", 1)[-1]),
                    title,
                    location,
                    workday_public_base(host, tenant, site) + path,
                    j.get("postedOn") or "",
                    meta=_finish_meta(md, title, None, location),
                )
            )
        offset += page_size
        if len(posts) < page_size:
            return r
        if r.reported_total is not None and offset >= r.reported_total:
            return r
        if offset > 20000:
            r.error = "pagination_runaway"
            return r


def refinish_meta(p: "Posting") -> None:
    """Re-derive text-based fields after a posting gained a description."""
    p.meta = _finish_meta(p.meta, p.title, p.description, p.location)


def workday_detail(token: str, external_path: str) -> Dict:
    """One Workday CXS posting detail -> {'description', ...meta}. {} on any failure.

    Called by the sweep only for postings that survived the title filter, never
    for the whole board, so a 2,000-posting tenant costs a handful of requests.
    """
    parts = token.split("|")
    host = parts[0]
    tenant = parts[1] if len(parts) > 1 else host.split(".")[0]
    site = parts[2] if len(parts) > 2 else tenant
    if not external_path.startswith("/"):
        return {}
    url = "https://{}/wday/cxs/{}/{}{}".format(host, tenant, site, external_path)
    status, data, err = _request(url)
    if err or not isinstance(data, dict):
        return {}
    info = data.get("jobPostingInfo") or {}
    text = jobmeta.clean_text(info.get("jobDescription"))
    desc = _lake_text(text)
    remote = info.get("remoteType")
    out = _meta(
        description=desc,
        employment_type=jobmeta.norm_employment_type(info.get("timeType")),
        workplace=jobmeta.norm_workplace(remote),
        posted_at=jobmeta.to_iso(info.get("startDate")),
        deadline=(str(info["endDate"])[:10] if info.get("endDate") else None),
        # The employer the posting itself names (never the board key): core.jobmeta.hiring_org_name.
        company_display_name=jobmeta.hiring_org_name(
            ((data.get("hiringOrganization") or {}) if isinstance(data.get("hiringOrganization"), dict)
             else {}).get("name"), tenant) or None,
    )
    if desc:
        for k, v in jobmeta.parse_salary_text(text).items():
            out.setdefault(k, v)
    return out


def _personio(token: str) -> BoardResult:
    r = BoardResult("personio", token)
    url = "https://{}.jobs.personio.de/search.json".format(urllib.parse.quote(token))
    r.status, data, r.error = _request(url)
    if r.error:
        return r
    if not isinstance(data, list):
        r.error = "unexpected_shape"
        return r
    for j in data:
        r.postings.append(
            Posting(
                "personio",
                token,
                str(j.get("id") or ""),
                j.get("name") or "",
                j.get("office") or "",
                "https://{}.jobs.personio.de/job/{}".format(token, j.get("id")),
                str(j.get("createdAt") or ""),
            )
        )
    return r


def _recruitee(token: str) -> BoardResult:
    r = BoardResult("recruitee", token)
    url = "https://{}.recruitee.com/api/offers/".format(urllib.parse.quote(token))
    r.status, data, r.error = _request(url)
    if r.error:
        return r
    offers = (data or {}).get("offers")
    if offers is None:
        r.error = "unexpected_shape"
        return r
    for j in offers:
        places = [", ".join(x for x in (p.get("city"), p.get("country")) if x)
                  for p in (j.get("locations") or []) if isinstance(p, dict)]
        location = "; ".join(dict.fromkeys(x for x in places if x)) or ", ".join(
            x for x in (j.get("city"), j.get("country")) if x)
        title = j.get("title") or ""
        text = jobmeta.clean_text("{} {}".format(j.get("description") or "", j.get("requirements") or ""))
        md = _meta(
            employment_type=jobmeta.norm_employment_type(j.get("employment_type_code")),
            workplace=_recruitee_workplace(j),
            posted_at=jobmeta.to_iso(j.get("published_at")),
            team=j.get("department"),
        )
        pay = j.get("salary") or {}
        amounts = [float(x) if re.fullmatch(r"\d+(?:\.\d+)?", str(x)) else None
                   for x in (pay.get("min"), pay.get("max"))]
        md.update(jobmeta.salary_fields(*amounts, pay.get("currency"), pay.get("period")))
        r.postings.append(
            Posting(
                "recruitee",
                token,
                str(j.get("id") or ""),
                title,
                location,
                j.get("careers_url") or j.get("careers_apply_url") or "",
                j.get("published_at") or "",
                description=_lake_text(text),
                meta=_finish_meta(md, title, text, location),
            )
        )
    return r


def _recruitee_workplace(job: dict) -> Optional[str]:
    """The workplace Recruitee's own flags name; None when they name none or both ends."""
    if job.get("hybrid"):
        return "hybrid"
    remote, on_site = bool(job.get("remote")), bool(job.get("on_site"))
    if remote == on_site:
        return None
    return "remote" if remote else "onsite"


KEKA_GUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                          r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# Keka's page for a careers site the company made private (Content/403.html).
KEKA_PRIVATE_RE = re.compile(r"<title>\s*Forbidden Access\s*</title>", re.I)
_KEKA_PORTAL_RE = re.compile(
    r"<meta\s+name=[\"']portalName[\"']\s+content=[\"']([A-Za-z0-9_-]+)[\"']", re.I)


def keka_job_urls(host: str, token: str, shell: str) -> List[str]:
    """Jobs-JSON URLs to try, in order, for one Keka careers shell ([] if none).

    Keka serves two careers templates on the same /careers/ URL:
      - the older Angular shell carries the board GUID; its jobs are at
        /careers/api/embedjobs/{portal}/active/{guid} (portal "default" or the token)
      - the 2026 template (cdn.keka.com/careers/v/2026) has no GUID; its script
        reads /careers/api/jobs/{portal}/active, the portal being the page's
        portalName meta ("" means "default")
    A shell with both signs gets both, GUID first (the long-proven endpoint).
    """
    urls: List[str] = []
    m = re.search(r"/ats/documents/([0-9a-fA-F-]{36})/", shell)
    if not m:
        m = re.search(r"embedjobs/js/([0-9a-fA-F-]{36})", shell)
    guid = m.group(1) if m else None
    if not guid:
        g = KEKA_GUID_RE.search(shell)
        guid = g.group(0) if g else None
    if guid:
        urls += ["{}/careers/api/embedjobs/{}/active/{}".format(host, portal, guid)
                 for portal in ("default", token)]
    if re.search(r"""name=["']portalName["']""", shell, re.I):
        pm = _KEKA_PORTAL_RE.search(shell)
        urls.append("{}/careers/api/jobs/{}/active".format(
            host, urllib.parse.quote(pm.group(1) if pm else "default")))
    return urls


def _keka_location(loc) -> str:
    """Flatten Keka's jobLocations (list of dicts, dict or text) for display."""
    if isinstance(loc, dict):
        loc = [loc]
    if not isinstance(loc, list):
        return str(loc or "").strip()
    bits: List[str] = []
    for x in loc:
        if isinstance(x, dict):
            vals = [str(x.get(k) or "").strip()
                    for k in ("name", "city", "state", "country", "countryName")]
        else:
            vals = [str(x or "").strip()]
        for v in vals:
            if v and v not in bits:
                bits.append(v)
    return " ".join(bits)


def _keka(token: str) -> BoardResult:
    """Keka (India). Two requests: careers shell -> jobs JSON.

    Keka was recorded in the old docs as "no public JSON". That was wrong. The
    old adapter guessed /careers/api/embedjobs and /api/careers/jobs and got the
    Angular shell back, and the conclusion was written down as impossible. The
    real endpoint has two extra path segments:

        /careers/api/embedjobs/{portalName}/active/{board_guid}

    portalName is "default" unless the company configured one. The response
    includes the FULL job description inline, so unlike Greenhouse this is one
    request for both the listing and the text.

    Boards moved to Keka's 2026 careers template carry no GUID (they were read as
    "no_board_guid"); that template's own script reads

        /careers/api/jobs/{portalName}/active

    (robots.txt on every Keka host allows /careers and disallows the rest), with
    the same job fields. keka_job_urls tells the two apart.

    This is the single best source of India early-career roles found so far.
    """
    r = BoardResult("keka", token)
    host = "https://{}.keka.com".format(urllib.parse.quote(token))

    status, shell, err = _request(host + "/careers/", want_json=False)
    r.status = status
    if err:
        r.error = "shell_{}".format(err)
        return r
    if not isinstance(shell, str):
        r.error = "shell_not_text"
        return r

    if KEKA_PRIVATE_RE.search(shell):
        # The company switched its careers page off or made it private: Keka
        # redirects /careers/ to /careers/Content/403.html (served 200). That is
        # a refusal, so it is reported as one (blocked, 403), never read around.
        r.status = 403
        r.error = "careers_private"
        return r
    urls = keka_job_urls(host, token, shell)
    if not urls:
        r.error = "no_board_guid"
        return r

    data = None
    for url in urls:
        status, body, err = _request(url)
        r.status = status
        if not err and isinstance(body, list) and body:
            data = body
            break
        if not err and isinstance(body, list):
            data = data if data is not None else []
    if data is None:
        r.error = "jobs_unreadable"
        return r

    for j in data:
        if not isinstance(j, dict):
            continue
        loc = _keka_location(j.get("jobLocations") or j.get("location") or "")
        jid = str(j.get("id") or "")
        posted = j.get("createdOn") or j.get("postedOn") or j.get("publishedOn")
        r.postings.append(
            Posting(
                "keka",
                token,
                jid,
                j.get("title") or "",
                loc,
                "{}/careers/jobdetails/{}".format(host, jid),
                str(posted or ""),
                description=(
                    strip_html(j.get("description") or j.get("jobDescription")) or None
                ),
                meta=_finish_meta(
                    _meta(posted_at=jobmeta.to_iso(posted)),
                    j.get("title") or "", None, loc),
            )
        )
    return r


AMAZON_SEARCH_COUNTRIES = frozenset({
    "IND", "USA", "CAN", "GBR", "DEU", "FRA", "ITA", "ESP", "IRL",
    "LUX", "AUS", "SGP",
})
AMAZON_SEARCH_URL = "https://www.amazon.jobs/search.json"


def _amazon_posted(value) -> Optional[str]:
    """The API writes dates as "September  9, 2026"."""
    try:
        return datetime.strptime(" ".join(str(value or "").split()), "%B %d, %Y").date().isoformat()
    except ValueError:
        return None


def _amazon_text(job: dict) -> Optional[str]:
    """Basic qualifications first: they state the years of experience the job asks for, and
    the description alone does not."""
    parts = (strip_html(job.get(key)) for key in ("basic_qualifications", "description"))
    return "\n".join(p for p in parts if p) or None


def _amazon(token: str) -> BoardResult:
    """Amazon Jobs search API. Token is ``COUNTRY`` or ``COUNTRY|query``.

    The API's ``hits`` value is mandatory: without it, a partial response must
    be an error rather than a successful-looking board. ``locations`` is kept
    separately while ``location`` remains the compatibility string used by the
    existing filters.

    Known limitation: job 10488368 (SDE I Intern, Amazon University Talent
    Acquisition) is a fully public page but does not appear in search.json under
    any query tried; country=IND with base_query=intern returned only 13 hits.
    Campus and university requisitions therefore still require the Phase 2 URL
    reader and this adapter must not be assumed complete for them.
    """
    r = BoardResult("amazon", token)
    parts = token.split("|", 1)
    country = (parts[0] or "").strip().upper()
    query = parts[1] if len(parts) == 2 else ""
    if country not in AMAZON_SEARCH_COUNTRIES:
        r.error = "invalid_token"
        return r

    def _location_text(value) -> str:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("{") and text.endswith("}"):
                try:
                    return _location_text(json.loads(text))
                except (TypeError, ValueError):
                    pass
            return text
        if isinstance(value, dict):
            city = value.get("normalizedCityName") or value.get("city")
            state = value.get("normalizedStateName") or value.get("state")
            country_name = value.get("normalizedCountryName") or value.get("country")
            parts = [str(x).strip() for x in (city, state, country_name) if x]
            if parts:
                return ", ".join(parts)
            return str(value.get("normalizedLocation") or value.get("location") or
                       value.get("name") or "").strip()
        if isinstance(value, list):
            return "; ".join(
                text for text in (_location_text(item) for item in value) if text
            )
        return ""

    offset, page_size = 0, 20
    while True:
        params = urllib.parse.urlencode({
            "base_query": query,
            "country": country,
            "result_limit": page_size,
            "offset": offset,
        })
        url = AMAZON_SEARCH_URL + "?" + params
        status, data, err = _request(url)
        r.status = status
        if err:
            r.error = "amazon_{}{}".format(
                err, "_partial_at_{}".format(len(r.postings))
                if r.postings else ""
            )
            return r
        if not isinstance(data, dict):
            r.error = "unexpected_shape"
            return r

        jobs = data.get("jobs")
        total = data.get("hits")
        if not isinstance(jobs, list):
            r.error = "amazon_unexpected_shape{}".format(
                "_partial_at_{}".format(len(r.postings)) if r.postings else ""
            )
            return r
        # `hits` is the API's total count. Never infer completeness from a short
        # page or from the number collected; missing/non-integer totals fail.
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            r.error = "amazon_total_unconfirmed{}".format(
                "_partial_at_{}".format(len(r.postings)) if r.postings else ""
            )
            return r
        if r.reported_total is None:
            r.reported_total = total
        elif total != r.reported_total:
            r.error = "amazon_total_changed"
            return r

        if offset + len(jobs) > total:
            r.error = "amazon_total_underreported"
            return r
        for job in jobs:
            if not isinstance(job, dict):
                r.error = "amazon_bad_job{}".format(
                    "_partial_at_{}".format(len(r.postings))
                    if r.postings else ""
                )
                return r
            path = str(job.get("job_path") or "").strip()
            if not path:
                r.error = "amazon_missing_job_path{}".format(
                    "_partial_at_{}".format(len(r.postings))
                    if r.postings else ""
                )
                return r
            public_url = path if path.startswith("http") else (
                "https://www.amazon.jobs/" + path.lstrip("/")
            )
            raw_locations = job.get("locations")
            locations = (
                [_location_text(item) for item in raw_locations]
                if isinstance(raw_locations, list) else None
            )
            # "Bengaluru, Karnataka, IND" names its country; "IN, PB, Virtual" may not.
            location = (_location_text(job.get("normalized_location"))
                        or _location_text(job.get("location")))
            if not location and locations:
                location = _location_text(locations[0])
            text = _amazon_text(job)
            r.postings.append(
                Posting(
                    "amazon",
                    token,
                    str(job.get("id_icims") or job.get("id") or ""),
                    job.get("title") or "",
                    location,
                    public_url,
                    job.get("posted_date") or "",
                    description=text,
                    locations=locations,
                    meta=_finish_meta(_meta(posted_at=_amazon_posted(job.get("posted_date"))),
                                      job.get("title") or "", text, location),
                )
            )

        offset += len(jobs)
        if offset >= total:
            return r
        # A short page while the confirmed total says more rows exist is a
        # partial fetch and must never be recorded as success.
        if not jobs or len(jobs) < page_size:
            r.error = "amazon_short_page_partial_at_{}".format(len(r.postings))
            return r
        if offset > 100000:
            r.error = "pagination_runaway"
            return r


# --------------------------------------------------------------------------- #
# Eightfold AI. Where Nvidia is, and nine of the ten adapters above cannot see.
# --------------------------------------------------------------------------- #
# Token format: "tenant|domain", e.g. "nvidia|nvidia.com".
#
# Verified live 2026-07-31. The obvious endpoint is a decoy:
#
#   /api/apply/v2/jobs?domain=nvidia.com   ->  403 {"message": "Not authorized
#                                               for PCSX"}
#   /api/pcsx/search?domain=nvidia.com     ->  200, data.positions, count 2604
#
# The 403 names the API you are supposed to be using. Guessing once and writing
# "Eightfold needs auth" in a doc is exactly how Keka got recorded as having no
# public JSON for a month.
#
# robots.txt on nvidia.eightfold.ai is the same longest-match shape as Keka's,
# and it opens the path we need explicitly:
#
#   Disallow: /
#   Allow: /$        Allow: /careers      Allow: /api/apply
#   Allow: /api/pcsx      <- the one we use
#   Allow: /careerhub/explore/jobs  ...
#
# Fields it gives free, no AI: department (technical classification, like Keka's
# departmentName), postedTs and creationTs as real epochs, locations[] and
# standardizedLocations[] already split into a list rather than Keka's blob, and
# workLocationOption (onsite/remote) which feeds the remote tier directly.
EIGHTFOLD_PAGE = 10  # hard server-side cap; num=50/100/200 all return 10

# Nvidia alone reports 2,604 openings. At 10 per request and a 1s crawl-delay
# that is 261 requests and ~4.5 minutes for ONE board, which does not fit a
# 12-hourly CI budget. The API takes a server-side location filter that cuts
# Nvidia to 212, so the 12h loop filters and the weekly loop takes everything.
# A filtered read is recorded as filtered in `extra`, and reported_total is set
# to the filtered count, so `truncated` keeps meaning "we failed to finish".
EIGHTFOLD_LOCATION = os.environ.get("LAKE_EIGHTFOLD_LOCATION", "").strip()


def _eightfold(token: str) -> BoardResult:
    r = BoardResult("eightfold", token)
    parts = token.split("|")
    tenant = parts[0]
    domain = parts[1] if len(parts) > 1 else "{}.com".format(tenant)
    # A careers site on the employer's own host serves the same API there.
    host = ("https://{}".format(tenant) if "." in tenant
            else "https://{}.eightfold.ai".format(urllib.parse.quote(tenant)))

    # Eightfold tenants are configured one of two ways and there is no way to
    # tell from outside which. Measured: nvidia answers on /api/pcsx/search and
    # 403s on /api/apply/v2/jobs with "Not authorized for PCSX"; mlp does the
    # reverse. Trying only one endpoint marked working boards as dead, so both
    # are tried and the shape of the response says which one answered.
    # robots.txt on eightfold tenants Allows both paths explicitly.
    endpoints = (
        ("pcsx", "{}/api/pcsx/search?domain={}".format(
            host, urllib.parse.quote(domain))),
        ("apply", "{}/api/apply/v2/jobs?domain={}".format(
            host, urllib.parse.quote(domain))),
    )

    last_err = None
    for flavour, base in endpoints:
        r = BoardResult("eightfold", token)
        ok = _eightfold_collect(r, flavour, base)
        if ok:
            if not r.postings:
                r.extra["no_jobs_input"] = True  # an empty answer closes nothing
            r.extra["endpoint"] = flavour
            return r
        if r.postings or "rate_limited" in (r.error or ""):
            # A read cut off part way keeps what it listed, and a site that said stop is
            # not asked again through the other endpoint.
            return r
        last_err = r.error
    r = BoardResult("eightfold", token, error=last_err or "eightfold_unreadable")
    return r


def _eightfold_collect(r: BoardResult, flavour: str, base: str) -> bool:
    """Page one Eightfold endpoint into `r`. True if it answered."""
    start = 0
    # The list can shift while it is paged: a repeated posting means another was skipped,
    # so it is counted once and the read comes out short of the site's count (truncated).
    seen: set = set()
    while True:
        url = "{}&start={}&num={}".format(base, start, EIGHTFOLD_PAGE)
        if EIGHTFOLD_LOCATION:
            url += "&location=" + urllib.parse.quote(EIGHTFOLD_LOCATION)
            r.extra["location_filter"] = EIGHTFOLD_LOCATION

        status, data, err = _request(url)
        r.status = status
        if err:
            r.error = "eightfold_{}{}".format(
                err, "_partial_at_{}".format(len(r.postings)) if r.postings else ""
            )
            # A failure partway through is still a partial read, and a partial
            # read must never look complete — so it is reported as an error even
            # though we already have rows.
            return bool(r.postings) and "partial" not in r.error

        # pcsx wraps everything in `data`; apply returns it at the top level.
        payload = (data or {}).get("data") if flavour == "pcsx" else (data or {})
        if not isinstance(payload, dict):
            if not r.postings:
                r.error = "unexpected_shape"
            return False
        posts = payload.get("positions")
        if posts is None:
            if not r.postings:
                r.error = "unexpected_shape"
            return False
        if r.reported_total is None and isinstance(payload.get("count"), int):
            r.reported_total = payload["count"]

        for j in posts:
            locs = j.get("locations") or j.get("standardizedLocations") or []
            if isinstance(locs, list):
                loc = "; ".join(str(x) for x in locs if x)
            else:
                loc = str(locs or "")
            jid = str(j.get("id") or j.get("atsJobId") or "")
            if jid and jid in seen:
                continue
            seen.add(jid)
            # postedTs is a real epoch, so the posting age is a fact here rather
            # than an inference. Emitted as ISO for consistency with the others.
            posted = ""
            ts = j.get("postedTs") or j.get("creationTs")
            if isinstance(ts, (int, float)) and ts > 0:
                posted = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
            ef_parts = r.token.split("|")
            ef_domain = (ef_parts[1] if len(ef_parts) > 1
                         else "{}.com".format(ef_parts[0]))
            ef_title = j.get("name") or ""
            r.postings.append(
                Posting(
                    "eightfold",
                    r.token,
                    jid,
                    ef_title,
                    loc,
                    "{}/careers/job/{}".format(base.split("/api/")[0], jid),
                    posted,
                    meta=_finish_meta(_meta(
                        posted_at=jobmeta.to_iso(posted),
                        workplace=jobmeta.norm_workplace(j.get("workLocationOption")),
                        team=j.get("department"),
                        company_domain=jobmeta.registrable_domain(ef_domain),
                        # The employer's own requisition number (Micron "JR103802", the
                        # same as on its Workday board): core.dedupe matches twins on it.
                        requisition=str(j.get("atsJobId") or j.get("displayJobId")
                                        or j.get("ats_job_id") or j.get("display_job_id")
                                        or "").strip() or None,
                    ), ef_title, None, loc),
                )
            )
            # Kept for the free technical classification and the remote tier.
            if j.get("department"):
                r.extra.setdefault("departments", {})[jid] = j["department"]
            if j.get("workLocationOption"):
                r.extra.setdefault("work_location", {})[jid] = j["workLocationOption"]

        start += EIGHTFOLD_PAGE
        if len(posts) < EIGHTFOLD_PAGE:
            return True
        if r.reported_total is not None and start >= r.reported_total:
            return True
        if start > 20000:
            r.error = "pagination_runaway"
            return False


# --------------------------------------------------------------------------- #
# SAP SuccessFactors. Where Wipro is: 4,419 open postings, one request.
# --------------------------------------------------------------------------- #
# Token format: the careers host, e.g. "careers.wipro.com".
#
# Verified live 2026-07-31 against careers.wipro.com. What does NOT work, so
# nobody retries it:
#
#   /search/?q=            200, but zero job rows — the results are rendered
#                          client-side, so there is nothing to parse
#   /api/jobs, /api/apply/v2/jobs      302 to the shell
#   job detail pages       ZERO schema.org JobPosting blocks. This extends the
#                          project's existing "no JSON-LD on Indian careers
#                          landing pages" finding to SF *detail* pages too.
#
# What does work is the sitemap, which is the route a site publishes precisely
# so that crawlers use it instead of hammering search:
#
#   GET https://careers.wipro.com/sitemap.xml   ->  4,419 <url> entries,
#                                                   100% of them job URLs
#
# Confirmed to generalise: jobs.mahindracareers.com/sitemap.xml gives 731.
# robots.txt disallows /services/, /applybutton/, /talentcommunity/ and friends
# but not /sitemap.xml or /job/.
#
# One honesty constraint: every <lastmod> in Wipro's sitemap was the same date
# (2026-07-25), i.e. the sitemap's own regeneration date, NOT when each job was
# posted. So it is recorded in `extra` and `posted_on` is left EMPTY. Treating a
# sitemap timestamp as a posting date would invent a freshness signal, and
# freshness is what this product sorts on.
SF_JOB_RE = re.compile(r"<loc>\s*([^<\s]*?/job/[^<\s]+?)\s*</loc>"
                       r"(?:\s*<lastmod>\s*([^<\s]+)\s*</lastmod>)?", re.I)
SF_SLUG_RE = re.compile(r"/job/([^/]+)/(\d+)/?$")
# Trailing "-IND-570016": ISO-3-ish country then a postcode.
SF_TAIL_RE = re.compile(r"^(.*?)-([A-Za-z]{2,3})-([A-Za-z0-9]{3,10})$")
SF_TAIL_ONLY_RE = re.compile(r"^(.*?)-([A-Za-z]{3})$")

# How many child sitemaps to read from a <sitemapindex>. A cap exists because
# a large corporate site can list hundreds and we only need the job ones.
SF_MAX_CHILD_SITEMAPS = int(os.environ.get("LAKE_SF_MAX_SITEMAPS", "12"))

# Only the codes that appear in the target company set. An unknown code is
# passed through unchanged rather than guessed at.
SF_COUNTRY = {
    "ind": "India", "usa": "United States", "gbr": "United Kingdom",
    "deu": "Germany", "fra": "France", "can": "Canada", "aus": "Australia",
    "sgp": "Singapore", "jpn": "Japan", "che": "Switzerland", "irl": "Ireland",
    "nld": "Netherlands", "pol": "Poland", "rou": "Romania", "bra": "Brazil",
    "mex": "Mexico", "phl": "Philippines", "chn": "China", "are": "UAE",
    "esp": "Spain", "ita": "Italy", "swe": "Sweden", "mys": "Malaysia",
}


def _sf_split_slug(slug: str) -> Tuple[str, str]:
    """A SuccessFactors job slug -> (title, location).

    The slug is "{City}-{TITLE}-{COUNTRY}-{postcode}", hyphen-joined, so the
    city/title boundary is genuinely ambiguous — cities have hyphens too. The
    country code and postcode at the end ARE unambiguous, so those are taken
    first, and the leading city is only removed when it matches the measured
    city vocabulary in quality.py. When it does not match, the city stays in the
    title as harmless noise rather than being guessed at and cut wrongly.
    """
    import html as _html

    text = _html.unescape(urllib.parse.unquote(slug)).strip()
    country = postcode = ""
    m = SF_TAIL_RE.match(text)
    if m:
        text, code, postcode = m.group(1), m.group(2), m.group(3)
        country = SF_COUNTRY.get(code.lower(), code.upper())
    else:
        # Not every slug carries a postcode: "...-Executive-with-Dutch-ROU" ends
        # at the country code. Only accept a bare trailing code when it is one we
        # actually know, or every job whose title ends in a three-letter word
        # ("...-Lead-SAP") would lose it to a fake country.
        m = SF_TAIL_ONLY_RE.match(text)
        if m and m.group(2).lower() in SF_COUNTRY:
            text, country = m.group(1), SF_COUNTRY[m.group(2).lower()]

    words = [w for w in text.replace("-", " ").split() if w]
    city = ""
    # Reuse the alias table rather than duplicating a city list. Longest first,
    # so "Greater Noida" and "Navi Mumbai" beat "Noida" and "Mumbai".
    try:
        from core.quality import CITY_ALIASES
    except Exception:  # noqa: BLE001
        CITY_ALIASES = {}
    for n in (3, 2, 1):
        # `continue`, not `break`: a two-word slug like "Bengaluru-Analyst" must
        # still get a chance at the 1-word match after 3 and 2 are skipped.
        if len(words) <= n:
            continue
        head = " ".join(words[:n]).lower()
        if head in CITY_ALIASES:
            city = CITY_ALIASES[head]
            words = words[n:]
            break

    title = " ".join(words)
    location = ", ".join(x for x in (city, country) if x)
    if postcode and location:
        location += " " + postcode
    return title, location


SF_ITEM_RE = re.compile(r"<item\b[^>]*>(.*?)</item>", re.S | re.I)


def _sf_tag(chunk: str, tag: str) -> str:
    """First value of one XML tag, CDATA unwrapped, entities decoded."""
    import html as _html

    m = re.search(r"<{}\b[^>]*>(.*?)</{}>".format(re.escape(tag), re.escape(tag)),
                  chunk, re.S | re.I)
    if not m:
        return ""
    v = m.group(1).strip()
    cd = re.match(r"^<!\[CDATA\[(.*)\]\]>$", v, re.S)
    if cd:
        v = cd.group(1)
    return " ".join(_html.unescape(v).split())


def _sf_from_rss(r: BoardResult, xml: str) -> BoardResult:
    """Parse a SuccessFactors Google-Jobs RSS feed.

    Better than the <urlset> path in every way: the title, location and job
    function are real fields rather than guesses off a URL slug.

    `g:expiration_date` is an EXPIRY, not a posting date, so it goes to `extra`
    as a deadline candidate and `posted_on` stays empty. The feed carries no
    posting date at all, and inventing one from an expiry would be exactly the
    freshness lie the sitemap <lastmod> note warns about.
    """
    for chunk in SF_ITEM_RE.findall(xml):
        jid = _sf_tag(chunk, "g:id") or _sf_tag(chunk, "guid")
        title = _sf_tag(chunk, "title")
        link = _sf_tag(chunk, "link")
        location = _sf_tag(chunk, "g:location")
        if not (title or link):
            continue
        # Titles in this feed carry a trailing "(City, CC)". Strip it into the
        # location only when location is otherwise empty, so the title reads
        # cleanly for the filters either way.
        m = re.match(r"^(.*?)\s*\(([^()]{2,60})\)\s*$", title)
        if m:
            title = m.group(1).strip()
            location = location or m.group(2).strip()
        r.postings.append(
            Posting(
                "successfactors", r.token, str(jid), title, location, link, "",
                description=(strip_html(_sf_tag(chunk, "description")) or None),
            )
        )
        fn = _sf_tag(chunk, "g:job_function")
        if fn:
            r.extra.setdefault("job_functions", {})[str(jid)] = fn
        exp = _sf_tag(chunk, "g:expiration_date")
        if exp:
            r.extra.setdefault("expires", {})[str(jid)] = exp
    r.extra["feed_format"] = "rss_google_jobs"
    r.reported_total = len(r.postings)
    if not r.postings:
        r.extra["rss_had_no_items"] = True
    return r


def _successfactors(token: str) -> BoardResult:
    r = BoardResult("successfactors", token)
    host = token.strip().rstrip("/")
    if "://" in host:
        host = urllib.parse.urlsplit(host).netloc
    url = "https://{}/sitemap.xml".format(host)

    status, xml, err = _request(url, want_json=False)
    r.status = status
    if err:
        r.error = "sitemap_{}".format(err)
        return r
    if not isinstance(xml, str):
        r.error = "sitemap_not_text"
        return r

    # SuccessFactors serves /sitemap.xml in one of THREE shapes. Measured:
    #   <urlset>       careers.wipro.com, jobs.mahindracareers.com — job URLs
    #                  only, so title and location come from the slug
    #   <sitemapindex> a sitemap of sitemaps; follow the children
    #   <rss>          jobs.sap.com — a Google Jobs feed with REAL fields
    #                  (g:location, g:job_function, g:expiration_date) and the
    #                  full description inline. Strictly better than the slug.
    # Assuming one shape is why SAP first reported as a dead board.
    low = xml.lower()
    if "<rss" in low and "<item" in low:
        return _sf_from_rss(r, xml)
    if "<loc" not in low:
        r.error = "sitemap_not_xml"
        return r

    if "<sitemapindex" in low:
        children = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml, re.I)
        jobbish = [c for c in children if re.search(r"job|requisition|position", c, re.I)]
        chosen = (jobbish or children)[:SF_MAX_CHILD_SITEMAPS]
        r.extra["sitemap_index_children"] = len(children)
        r.extra["sitemap_children_read"] = len(chosen)
        parts = []
        for child in chosen:
            cstatus, cxml, cerr = _request(child, want_json=False)
            if cerr or not isinstance(cxml, str):
                # A child sitemap we could not read means the enumeration is
                # incomplete. Recorded as an error so a partial board is never
                # mistaken for a complete one.
                r.error = "sitemap_child_{}".format(cerr or "unreadable")
                return r
            parts.append(cxml)
        xml = "\n".join(parts)

    seen = set()
    lastmods = set()
    for job_url, lastmod in SF_JOB_RE.findall(xml):
        m = SF_SLUG_RE.search(job_url)
        if not m:
            continue
        jid = m.group(2)
        if jid in seen:
            continue
        seen.add(jid)
        if lastmod:
            lastmods.add(lastmod)
        title, location = _sf_split_slug(m.group(1))
        r.postings.append(
            Posting(
                "successfactors",
                token,
                jid,
                title,
                location,
                job_url,
                "",  # deliberately empty — see the note above about <lastmod>
                # A slug is no title: the job page states it (successfactors_detail).
                meta={"_slug": True},
            )
        )
    if not r.postings:
        # A sitemap that parses but holds no /job/ URLs is a real answer: this
        # host is not a SuccessFactors career site. Not an error, just empty.
        r.extra["sitemap_had_no_job_urls"] = True
    if lastmods:
        r.extra["sitemap_lastmod"] = sorted(lastmods)[-1]
    r.reported_total = len(r.postings)  # the sitemap IS the full list
    return r


# A SuccessFactors job page states its own facts as schema.org microdata.
_SF_META_RE = re.compile(r'<meta itemprop="(\w+)" content="([^"]*)"')
_SF_TITLE_RE = re.compile(r'itemprop="title"[^>]*>([^<]+)<|<meta property="og:title" content="([^"]*)"')
_SF_DESC_RE = re.compile(r'<(\w+)[^>]*itemprop="description"[^>]*>')
_SF_ISO2 = {"IN": "India", "US": "United States"}  # "IN" and "US" also read as state codes beside others


def _sf_address(chunk: str) -> str:
    """"City, Region, Country" of one PostalAddress block ("" when it states none)."""
    import html as _html

    f = {k: " ".join(_html.unescape(v).split()) for k, v in _SF_META_RE.findall(chunk)}
    if f.get("streetAddress") and not f.get("addressLocality"):
        # "Glasgow, GB, G2 1DY": the parts up to the country code, never the postcode.
        parts = [x.strip() for x in f["streetAddress"].split(",") if x.strip()]
        code = next((i for i in range(len(parts) - 1, 0, -1) if re.fullmatch("[A-Z]{2}", parts[i])), None)
        if code is not None:
            parts = parts[:code] + [_SF_ISO2.get(parts[code], parts[code])]
    else:
        country = f.get("addressCountry", "")
        parts = [f.get("addressLocality"), f.get("addressRegion"), _SF_ISO2.get(country, country)]
    return ", ".join(x for x in parts if x)


# The plain text fields of a page laid out without microdata places, in page order.
_SF_FIELD_RE = re.compile(r'<span([^>]*\bclass="rtltextaligneligible"[^>]*)>([^<]*)</span>')


def _sf_heading_place(page: str) -> str:
    """The place a page prints right under its title when it carries no address microdata: a
    country's name alone, and "City, Region" under the title's repeat. "" unless a country
    is named there, so no other field is ever taken for a place."""
    import html as _html

    under: List[str] = []
    after_title = False
    for attrs, text in _SF_FIELD_RE.findall(page):
        text = " ".join(_html.unescape(text).split())
        if "itemprop=" in attrs:
            after_title = 'itemprop="title"' in attrs
        elif after_title and text:
            under.append(text)
            after_title = False
    country = next((t for t in under if roles.is_country_name(t)), "")
    if not country:
        return ""
    city = next((t for t in under if "," in t and len(t) <= 80), "")
    if city.rsplit(",", 1)[-1].strip() == country:
        return city
    return ", ".join(x for x in (city, country) if x)


def _sf_element(page: str, start: int, tag: str) -> str:
    """The inner HTML of the element opened just before ``start``."""
    depth = 1
    for m in re.finditer(r"<(/?){}\b[^>]*?(/?)>".format(tag), page[start:]):
        depth += -1 if m.group(1) else 0 if m.group(2) else 1
        if not depth:
            return page[start:start + m.start()]
    return ""


def successfactors_page(page: str) -> Dict:
    """One job page -> {'title', 'location', 'posted_at', 'description'}; {} when the
    page states no job title (an expired or redirected page)."""
    import html as _html

    m = _SF_TITLE_RE.search(page)
    title = " ".join(_html.unescape(m.group(1) or m.group(2) or "").split()) if m else ""
    if not title or 'itemprop="description"' not in page:
        return {}
    places = [_sf_address(c[:600]) for c in page.split('itemprop="address"')[1:]]
    posted = None
    for key, value in _SF_META_RE.findall(page):
        if key == "datePosted":
            try:
                posted = datetime.strptime(value, "%a %b %d %H:%M:%S UTC %Y").date().isoformat()
            except ValueError:
                pass
    text = " ".join(_sf_element(page, d.end(), d.group(1)) for d in _SF_DESC_RE.finditer(page))
    location = "; ".join(dict.fromkeys(x for x in places if x)) or _sf_heading_place(page)
    return _meta(title=title, location=location, posted_at=posted, place_read=True,
                 description=jobmeta.clean_text(text) or None)


def successfactors_detail(url: str) -> Dict:
    """``successfactors_page`` of one job URL. {} on any failure."""
    status, page, err = _request(url, want_json=False)
    if err or not isinstance(page, str) or bot_challenge.detect(page):
        return {}
    out = successfactors_page(page)
    if out.get("description"):
        for k, v in jobmeta.parse_salary_text(out["description"]).items():
            out.setdefault(k, v)
        out["description"] = _lake_text(out["description"])
    return out


# --------------------------------------------------------------------------- #
# Phenom (Phenom People) career sites: large employers' own careers hosts.
# --------------------------------------------------------------------------- #
# Token: "host|locale", e.g. "careers.statestreet.com|global/en". The locale is
# the site's path prefix ({country}/{lang}). A bare host reads the default site.
#
# Measured live 2026-12-13 on State Street, HPE, GE HealthCare, Thermo Fisher,
# Siemens Healthineers, Cisco, Lowe's, Danaher, Mastercard and GE Aerospace:
#
#   robots.txt   One Phenom template everywhere. It disallows */apply, */jobcart,
#                */px-widgets, */chatbot ... but not search-results or /job/, and
#                lists one `Sitemap:` per locale site (talent.lowes.com/in/en/...).
#   search page  GET /{locale}/search-results?qcountry=India is the site's own
#                search page. It is server-rendered with the first 10 results in
#                `phApp.ddo.eagerLoadRefineSearch` (totalHits; per job title,
#                location, country, postedDate, jobSeqNo, applyUrl). The country
#                filter runs on the server, so India costs ceil(india/10) reads,
#                not one read per job worldwide.
#   ordering     Without a fixed sort the result order changes between requests
#                and paging skips and repeats jobs. sortBy=Most recent fixes most
#                of it; jobs posted at the same moment can still swap places
#                across page boundaries (10-job pages: 125-126 of 127 per pass).
#                The page takes size=N: 100-job pages mean few boundaries and few
#                requests (State Street India 179 -> 2 reads). A site that ignores
#                size still pages correctly, by 10. Anything still short of
#                totalHits after a second pass is reported as truncated.
#   locale       Some employers run India as its own locale site: Lowe's us/en
#                has 0 India jobs, in/en has 40. A country's own site listed in
#                robots.txt (in/*, us/*) is preferred for that country.
#   countries    (2026-12-18) The site is read once per configured country, in
#                order (LAKE_PHENOM_COUNTRIES, ISO-2, default "US,IN"). Each country
#                is a read scope (core.read_scope): the sweep closes a missing job
#                only when every country it was listed under was read completely.
#                The country filter takes the site's own label ("United States of
#                America" on Adobe; "United States" answers 0). The first page's
#                country facet names the labels the site knows: an empty answer is a
#                complete read only when the facet confirms the site has no job there;
#                without a facet it is partial. A refusal or challenge ends the board
#                for the run (no further country is asked).
#   sitemaps     Job URLs carry only a title slug (no location), so India cannot
#                be told from a sitemap URL. Job pages carry a JobPosting JSON-LD.
#                The sitemap is the fallback for a site whose search page is not
#                server-rendered or is robots-disallowed: a capped number of job
#                pages per run, rotating, the rest recorded as deferred.
#   fronts       9 of the 10 sites front a Workday board (applyUrl is a
#                myworkdayjobs.com link). A sample of apply URLs is kept in
#                extra["apply_url_sample"] so admission can tell which board a
#                site fronts and never admit the same jobs twice.
#
# The posting URL is the job page on the employer's own careers host.
# Countries read on every Phenom site, in order (config: ISO-2 codes).
PHENOM_COUNTRIES = tuple(c.strip().upper() for c in os.environ.get(
    "LAKE_PHENOM_COUNTRIES", "US,IN").split(",") if c.strip())
# Per supported ISO-2 country: the search filter labels Phenom sites use (most common
# first; the site's country facet picks among them) and the other names a JSON-LD
# addressCountry or a location may use. A country site's locale prefix is the
# lower-case ISO code (us/en, in/en).
PHENOM_COUNTRY_LABELS = {
    "US": ("United States of America", "United States", "USA"),
    "IN": ("India",),
}
PHENOM_COUNTRY_CODES = {"US": ("us", "usa"), "IN": ("in", "ind")}
PHENOM_SORT = "Most recent"
# Jobs asked for per search page (about 1 MB of HTML at 100), and search pages
# per board per run.
PHENOM_PAGE_SIZE = 100
# The cap is ours, not the site's: it starts at PHENOM_MAX_PAGES and grows to what a
# read of the site's count needs (see _phenom_grow_budget), never past the hard ceiling.
PHENOM_MAX_PAGES = int(os.environ.get("LAKE_PHENOM_MAX_PAGES", "30"))
PHENOM_HARD_MAX_PAGES = int(os.environ.get("LAKE_PHENOM_HARD_MAX_PAGES", "150"))
# Plain passes over the search pages when the first returns fewer jobs than totalHits
# (a second only when the shortage is small), then the set is split by the site's facets.
PHENOM_PASSES = 2
PHENOM_SMALL_SHORTAGE = 3
PHENOM_PARTITION_DEPTH = 2
# (facet field, URL filter parameter) a set may be split by, in order of preference.
PHENOM_PARTITION_FACETS = (("category", "category"), ("city", "qcity"), ("state", "qstate"))
# Jobs added or removed while a read runs move the site's count; a read is still complete
# when it moved by at most this (absolute, or fraction of the count, whichever is larger).
PHENOM_MOVE_ABS = 2
PHENOM_MOVE_FRACTION = 0.005
# Sitemap fallback: job pages read per board per run, and child sitemaps followed.
PHENOM_MAX_JOB_PAGES = int(os.environ.get("LAKE_PHENOM_MAX_JOB_PAGES", "30"))
PHENOM_MAX_SITEMAPS = 6
PHENOM_APPLY_SAMPLE = 5

_PHENOM_LOCALE_RE = re.compile(r"^/([a-z]{2,8})/([a-z]{2,3})(?:/|$)", re.I)
_PHENOM_DDO_RE = re.compile(r"phApp\.ddo\s*=\s*")
_PHENOM_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)


def phenom_parts(token: str) -> Tuple[str, str]:
    """(host, locale) of a Phenom token; locale "" when the token has none."""
    host, _, locale = (token or "").strip().partition("|")
    host = host.strip().lower()
    if "://" in host:
        host = urllib.parse.urlsplit(host).netloc
    locale = locale.strip().strip("/").lower()
    if locale and not _PHENOM_LOCALE_RE.match("/" + locale):
        locale = ""
    return host.rstrip("/"), locale


def phenom_locale_of(url: str) -> str:
    """The {country}/{lang} locale prefix of a Phenom URL path, else ""."""
    m = _PHENOM_LOCALE_RE.match(urllib.parse.urlsplit(url or "").path or "")
    return "{}/{}".format(m.group(1).lower(), m.group(2).lower()) if m else ""


def phenom_site_url(token: str) -> str:
    host, locale = phenom_parts(token)
    return "https://{}/{}".format(host, locale) if locale else "https://{}/".format(host)


def _phenom_sitemaps(host: str) -> List[str]:
    """`Sitemap:` URLs in the host's robots.txt (the cached copy robots uses)."""
    return robots.sitemaps("https://{}/".format(host))


def _country_names(country: str) -> Tuple[str, ...]:
    """Lower-case names and codes that mean ISO-2 ``country`` in Phenom data."""
    c = (country or "").upper()
    return tuple(x.lower() for x in PHENOM_COUNTRY_LABELS.get(c, ())) + PHENOM_COUNTRY_CODES.get(c, ())


def phenom_choose_locale(token_locale: str, sitemap_urls: List[str], country: str = "IN") -> str:
    """Which locale site to read for ISO-2 ``country``. That country's own site
    listed in robots.txt (in/en for IN) first, then the token's own locale, then
    global/en, then the first English site robots lists. "" when nothing is known."""
    listed = []
    for u in sitemap_urls or []:
        loc = phenom_locale_of(u)
        if loc and loc not in listed:
            listed.append(loc)
    codes = PHENOM_COUNTRY_CODES.get((country or "").upper(), ())
    own_country = [l for l in listed if l.split("/")[0] in codes]
    own_country.sort(key=lambda l: l.split("/")[1] != "en")
    for loc in own_country + [token_locale] + (["global/en"] if "global/en" in listed else []):
        if loc:
            return loc
    english = [l for l in listed if l.endswith("/en")]
    return (english or listed or [""])[0]


def phenom_ddo(page: Optional[str]) -> Optional[dict]:
    """The `phApp.ddo = {...}` object a Phenom page renders, else None."""
    m = _PHENOM_DDO_RE.search(page or "")
    if not m:
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(page, m.end())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _in_country(value, country: str) -> bool:
    if isinstance(value, dict):
        value = value.get("name") or value.get("@id") or ""
    v = str(value or "").strip().lower()
    return bool(v) and v in _country_names(country)


def _phenom_location(j: dict, country: str) -> str:
    """Display location of a search result, the ``country`` one first when a
    multi-location job's primary location is elsewhere."""
    primary_country = str(j.get("country") or "").strip()
    primary = str(j.get("location") or j.get("cityStateCountry") or "").strip()
    names = PHENOM_COUNTRY_LABELS.get(country, ())
    if not _in_country(primary_country, country):
        here = [str(x) for x in (j.get("multi_location") or [])
                if any(n.lower() in str(x).lower() for n in names)]
        if here:
            return here[0]
    if primary_country and primary and primary_country.lower() not in primary.lower():
        primary = "{}, {}".format(primary, primary_country)
    return primary or primary_country


def _phenom_search_posting(token: str, origin: str, locale: str, j: dict,
                           country: str) -> Optional[Posting]:
    seq = str(j.get("jobSeqNo") or "").strip()
    title = strip_html(j.get("title"))
    if not (seq and title):
        return None
    jid = str(j.get("jobId") or j.get("reqId") or seq)
    location = _phenom_location(j, country)
    posted = jobmeta.to_iso(j.get("postedDate")) or ""
    md = _meta(
        posted_at=posted or None,
        employment_type=jobmeta.norm_employment_type(j.get("type")),
        team=strip_html(j.get("category")) or None,
        company_domain=jobmeta.registrable_domain(urllib.parse.urlsplit(origin).netloc),
        requisition=str(j.get("reqId") or "").strip() or None,
        read_scopes=[country],
    )
    return Posting(
        "phenom", token, jid, title, location,
        "{}/{}/job/{}".format(origin, locale, urllib.parse.quote(seq)),
        posted,
        meta=_finish_meta(md, title, None, location),
    )


def _phenom_note_apply(r: BoardResult, apply_url) -> None:
    """Keep one apply URL per apply host (a few hosts at most)."""
    u = str(apply_url or "").strip()
    host = urllib.parse.urlsplit(u).netloc.lower()
    if not host:
        return
    sample = r.extra.setdefault("apply_url_sample", [])
    if len(sample) < PHENOM_APPLY_SAMPLE and not any(
            urllib.parse.urlsplit(s).netloc.lower() == host for s in sample):
        sample.append(u)


def _country_facet(ers: dict) -> Optional[Dict[str, int]]:
    """The site's country facet on a search page ({label: jobs}), None when absent."""
    data = ers.get("data") if isinstance(ers, dict) else None
    for agg in (data.get("aggregations") if isinstance(data, dict) else None) or []:
        if isinstance(agg, dict) and agg.get("field") == "country" and isinstance(agg.get("value"), dict):
            return {str(k): v for k, v in agg["value"].items()}
    return None


@dataclass
class _PhenomRead:
    """State of one country read of a Phenom site (all its labels, passes and cells)."""
    r: BoardResult
    base: str
    origin: str
    locale: str
    country: str
    budget: int
    pages: int = 0
    passes: int = 1
    capped: bool = False
    sized: bool = False
    seen: set = field(default_factory=set)


@dataclass
class _SetRead:
    """One filtered result set (the country label, or one facet cell of it)."""
    status: str = "ok"            # ok | fallback (no server-rendered search) | final (refused) | capped | unfiltered
    ids: set = field(default_factory=set)
    first_ers: Optional[dict] = None
    first_total: Optional[int] = None
    last_total: Optional[int] = None
    complete: bool = False
    cells: int = 0


def _phenom_total_steady(first: Optional[int], last: Optional[int]) -> bool:
    """The site's count did not move during a read, or moved by no more than the
    tolerance (jobs added or removed while the pages were read)."""
    if first is None or last is None:
        return False
    return abs(last - first) <= max(PHENOM_MOVE_ABS, int(first * PHENOM_MOVE_FRACTION))


def _phenom_reached(ids: set, pass_ids: set, first_total: Optional[int],
                    pass_first: Optional[int], total: Optional[int]) -> bool:
    """The site's count ``total`` is reached: by the jobs listed over the whole read when
    the count held (within the tolerance) from the first page of the read to now, or by
    the jobs of this one pass alone when the count held during the pass. A count that
    moved in between is never matched against jobs listed under an earlier count."""
    if total is None:
        return False
    return ((len(ids) >= total and _phenom_total_steady(first_total, total))
            or (len(pass_ids) >= total and _phenom_total_steady(pass_first, total)))


def _phenom_page(st: _PhenomRead, filt: List[Tuple[str, str]], offset: int):
    """One search page of a filtered result set -> (status, search data). status: ok |
    fallback (the caller may use the sitemap) | final (a refusal or a bad shape: recorded
    in the result, no other route is tried)."""
    r = st.r
    params = list(filt)
    if offset:
        params.append(("from", str(offset)))
    params += [("sortBy", PHENOM_SORT), ("size", str(PHENOM_PAGE_SIZE))]
    url = "{}?{}".format(st.base, urllib.parse.urlencode(params, quote_via=urllib.parse.quote))
    status, page, err = _request(url, want_json=False)
    st.pages += 1
    r.status = status
    if err == "robots_disallow" and not r.postings:
        r.extra["search_robots_disallowed"] = True
        return "fallback", None
    if not err and isinstance(page, str):
        vendor = bot_challenge.detect(page)
        if vendor:
            err = "{}_{}".format(bot_challenge.REASON, vendor)
    if err:
        # A refusal is final: the site said no, so no other route is tried.
        r.error = "phenom_search_{}{}".format(
            err, "_partial_at_{}".format(r.count) if r.postings else "")
        return "final", None
    ers = (phenom_ddo(page) or {}).get("eagerLoadRefineSearch")
    data = ers.get("data") if isinstance(ers, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        if st.pages == 1:
            r.extra["search_not_server_rendered"] = True
            return "fallback", None
        r.error = "phenom_unexpected_shape_partial_at_{}".format(r.count)
        return "final", None
    return "ok", ers


def _phenom_grow_budget(st: _PhenomRead, total: int, page_len: int) -> None:
    """The page cap is ours: once the site's count and page length are known, allow what
    the read needs (a plain pass, a second pass, a partitioned re-read) up to the hard
    ceiling. Per-request politeness (delays, robots) is unchanged."""
    if st.sized or total <= 0 or page_len <= 0:
        return
    st.sized = True
    need = -(-total // page_len)
    st.budget = min(PHENOM_HARD_MAX_PAGES, max(st.budget, st.pages + need * 4 + 10))


def _phenom_cells(ers: dict, filt: List[Tuple[str, str]]):
    """Facets a result set can be partitioned by: [(url param, [(value, jobs)])], the
    site's own facet counts, biggest cell first. Facets already filtered on are left out."""
    used = {k for k, _ in filt}
    data = ers.get("data") if isinstance(ers, dict) else None
    aggs = {a.get("field"): a.get("value")
            for a in (data.get("aggregations") if isinstance(data, dict) else None) or []
            if isinstance(a, dict)}
    out = []
    for field_name, param in PHENOM_PARTITION_FACETS:
        value = aggs.get(field_name)
        if param in used or not isinstance(value, dict):
            continue
        cells = sorted(((str(k), n) for k, n in value.items() if isinstance(n, int) and n > 0),
                       key=lambda kv: (-kv[1], kv[0]))
        if len(cells) >= 2:
            out.append((param, cells))
    return out


def _phenom_read_set(st: _PhenomRead, filt: List[Tuple[str, str]], depth: int = 0,
                     below: Optional[int] = None) -> _SetRead:
    """Read one filtered result set completely, or say honestly that it was not.

    The set is COMPLETE when its distinct jobs number at least the site's count and the
    count did not move during the read beyond the tolerance (jobs added or removed while
    reading), or, on a site that states no count, when the pages ran to their end. Never
    "close enough": a count that is not reached is partial.

    Reads: a plain pass over the pages; a second pass when the shortage is small (jobs
    posted at the same moment swap places across page boundaries, so a page repeats or
    skips one); otherwise the set is split by the site's own facets (category, city,
    state) into cells small enough to page without that drift, read the same way, and
    their union is compared with the count. ``below``: a cell must be smaller than its
    parent, else the site ignored the filter (status ``unfiltered``)."""
    r = st.r
    out = _SetRead()
    ids = out.ids
    for pass_no in range(1, PHENOM_PASSES + 1):
        st.passes = max(st.passes, pass_no)
        before = len(ids)
        pass_first = pass_last = None
        pass_ids = set()
        off = 0
        while True:
            if st.pages >= st.budget:
                st.capped = True
                out.status = "capped"
                return out
            status, ers = _phenom_page(st, filt, off)
            if status != "ok":
                out.status = status
                return out
            jobs = ers["data"]["jobs"]
            total = ers.get("totalHits") if isinstance(ers.get("totalHits"), int) else None
            if out.first_ers is None:
                out.first_ers = ers
                out.first_total = total
                if below is not None and total is not None and total >= below:
                    out.status = "unfiltered"
                    return out
                if depth == 0 and total and jobs:
                    _phenom_grow_budget(st, total, len(jobs))
            if pass_first is None:
                pass_first = total
            if total is not None:
                pass_last = out.last_total = total
            for j in jobs:
                if not isinstance(j, dict):
                    continue
                p = _phenom_search_posting(r.token, st.origin, st.locale, j, st.country)
                if p is None:
                    continue
                ids.add(p.job_id)
                pass_ids.add(p.job_id)
                if p.job_id not in st.seen:
                    st.seen.add(p.job_id)
                    r.postings.append(p)
                _phenom_note_apply(r, j.get("applyUrl"))
            off += len(jobs)
            if not jobs or total is None or off >= total:
                break
            if _phenom_reached(ids, pass_ids, out.first_total, pass_first, total):
                break
        if out.last_total is None:
            out.complete = True          # no count stated: the pages ran to their end
            return out
        if _phenom_reached(ids, pass_ids, out.first_total, pass_first, pass_last):
            out.complete = True
            moved = (out.first_total, out.last_total) if out.first_total != out.last_total else None
            if moved or pass_first != pass_last:
                r.extra["search_total_moved"] = list(moved or (pass_first, pass_last))
            return out
        shortage = out.last_total - len(ids)
        if (shortage > max(PHENOM_SMALL_SHORTAGE, out.last_total // 500)
                or len(ids) == before):
            break                        # a bigger gap, or nothing gained: no more plain passes
    if depth < PHENOM_PARTITION_DEPTH and out.first_ers is not None and not st.capped:
        _phenom_partition(st, filt, out, depth)
    return out


def _phenom_partition(st: _PhenomRead, filt, out: _SetRead, depth: int) -> None:
    """Read the unfinished set ``out`` cell by cell (see ``_phenom_read_set``) and judge
    it again by the site's count as it stands after the cells."""
    for param, cells in _phenom_cells(out.first_ers, filt):
        worked = False
        for value, _n in cells:
            sub = _phenom_read_set(st, filt + [(param, value)], depth + 1, below=out.first_total)
            if sub.status == "unfiltered":
                break                    # the site ignored this filter: try the next facet
            worked = True
            out.cells += 1
            out.ids |= sub.ids
            if sub.status in ("fallback", "final"):
                out.status = sub.status
                return
            if st.capped:
                return
        if worked:
            break
    if not out.cells:
        return
    st.r.extra["partitioned_cells"] = st.r.extra.get("partitioned_cells", 0) + out.cells
    # The count as it stands now (one more page): jobs added or removed during the read.
    status, ers = _phenom_page(st, filt, 0)
    if status != "ok":
        out.status = status
        return
    now = ers.get("totalHits") if isinstance(ers.get("totalHits"), int) else None
    if now is not None:
        first = out.first_total
        out.last_total = now
        if len(out.ids) >= now and _phenom_total_steady(first, now):
            out.complete = True
            if first != now:
                st.r.extra["search_total_moved"] = [first, now]


def _phenom_search(r: BoardResult, origin: str, locale: str, country: str = "IN") -> bool:
    """Read the site's search pages for ISO-2 ``country`` into `r`.

    Returns False only when the first page shows no server-rendered results (or
    robots.txt disallows it), so the caller may use the sitemap instead. Every
    other outcome, including a refusal, is final and recorded in `r`. An empty
    answer is confirmed (``r.extra["empty_confirmed"]``) only by the site's country
    facet; a label the facet does not know is swapped for one it does. A country may
    be named by more than one label on one site ("United States of America" 2,216 jobs
    and "United States" 15 on University of Miami): every label the facet shows with
    jobs is read, and the country is complete only when each of them is.
    """
    base = "{}/{}/search-results".format(origin, locale) if locale else "{}/search-results".format(origin)
    labels = list(PHENOM_COUNTRY_LABELS.get(country, ())) or [country]
    st = _PhenomRead(r, base, origin, locale, country, min(PHENOM_HARD_MAX_PAGES, PHENOM_MAX_PAGES))
    queue, tried = [labels[0]], {labels[0].lower()}
    totals: List[int] = []
    label_with_jobs = None
    first_label = True
    all_complete = True
    while queue:
        label = queue.pop(0)
        out = _phenom_read_set(st, [("qcountry", label)])
        if out.status == "fallback":
            return False
        if out.last_total is not None:
            totals.append(out.last_total)
        if out.status == "final":
            break
        if out.last_total and label_with_jobs is None:
            label_with_jobs = label
        facet = _country_facet(out.first_ers) if out.first_ers is not None else None
        if facet is not None:
            names = {k.lower(): k for k in facet}
            having = [names[l.lower()] for l in labels
                      if isinstance(facet.get(names.get(l.lower(), "")), int)
                      and facet[names[l.lower()]] > 0]
            if out.first_total == 0 and first_label:
                # The facet keeps the asked label (with 0) beside the site's own one
                # ("United States": 175 on Conduent), so labels with jobs are what count.
                r.extra["empty_confirmed"] = not having
            for h in having:
                if h.lower() not in tried:
                    tried.add(h.lower())
                    queue.append(h)
        first_label = False
        all_complete = all_complete and out.complete
        if out.status == "capped":
            break
    r.reported_total = sum(totals) if totals else r.reported_total
    if st.capped:
        r.truncated = True
        r.extra["deferred"] = max(0, (r.reported_total or 0) - r.count)
        r.extra["deferred_reason"] = "page_cap"
    r.extra["search_pages_read"] = st.pages
    r.extra["search_passes"] = st.passes
    r.extra["country_label"] = label_with_jobs or labels[0]
    if len(tried) > 1:
        r.extra["country_labels_read"] = sorted(tried)
    if (not r.error and r.reported_total is not None and r.count < r.reported_total
            and "deferred" not in r.extra):
        # Paging returned fewer distinct jobs than the site counts: partial, so
        # the sweep never treats an unseen job as closed.
        r.extra["deferred"] = r.reported_total - r.count
        r.extra["deferred_reason"] = "paging_short"
    elif not r.error and not all_complete and "deferred" not in r.extra:
        # Every job the site counts was listed, but the count kept moving while the pages
        # were read (more than the tolerance), so nothing is proven: partial.
        r.truncated = True
        r.extra["deferred"] = 0
        r.extra["deferred_reason"] = "count_moved"
    return True


def _phenom_jsonld_posting(token: str, page_url: str, jp: dict,
                           countries: Tuple[str, ...]) -> Optional[Posting]:
    """A Posting from one JSON-LD JobPosting on a job page; places in ``countries``
    first, and those countries as the posting's read scopes."""
    title = strip_html(jp.get("title"))
    if not title:
        return None
    rank = {c: i for i, c in enumerate(countries)}
    locs = []
    for country, text in _jsonld_places(jp):
        hit = [c for c in countries if _in_country(country, c)]
        locs.append((rank[hit[0]] if hit else len(rank), text))
    # Configured countries first (stable sort), at most three places.
    location = "; ".join(text for _rank, text in sorted(locs, key=lambda x: x[0])[:3])
    ident = jp.get("identifier")
    jid = str((ident.get("value") if isinstance(ident, dict) else ident) or "").strip()
    head, _, tail = page_url.partition("/job/")
    seq = tail.split("/", 1)[0]
    md = jobmeta.jsonld_meta(jp)
    text = jobmeta.clean_text(jp.get("description"))
    meta = {k: v for k, v in md.items() if k != "company_display_name"}
    meta["read_scopes"] = _jsonld_countries(jp, countries)
    return Posting(
        # The same URL form as the search listing (/job/{jobSeqNo}, no title
        # slug), so a board reads under one identity whichever route ran.
        "phenom", token, jid or seq, title, location, "{}/job/{}".format(head, seq),
        md.get("posted_at") or "", description=_lake_text(text),
        meta=_finish_meta(_meta(**meta), title, text, location),
    )


def _jsonld_places(jp: dict) -> List[Tuple[object, str]]:
    """(addressCountry, "City, Region, Country") of each place of a JobPosting."""
    places = jp.get("jobLocation")
    out = []
    for pl in places if isinstance(places, list) else [places]:
        addr = pl.get("address") if isinstance(pl, dict) else None
        if not isinstance(addr, dict):
            continue
        country = addr.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        parts = [str(x).strip() for x in (addr.get("addressLocality"),
                                          addr.get("addressRegion"), country) if x]
        if parts:
            out.append((country, ", ".join(parts)))
    return out


def _jsonld_countries(jp: dict, countries: Tuple[str, ...]) -> List[str]:
    """The configured countries a JobPosting is placed in."""
    places = [c for c, _t in _jsonld_places(jp)]
    return [c for c in countries if any(_in_country(x, c) for x in places)]


def _phenom_day() -> int:
    return int(time.time() // 86400)


def _phenom_job_urls(r: BoardResult, origin: str, locale: str) -> Optional[List[str]]:
    """Job page URLs from the locale's sitemap (index followed, capped). None
    after recording an error in `r`."""
    prefix = "{}/{}/".format(origin, locale) if locale else origin + "/"
    listed = [u for u in _phenom_sitemaps(urllib.parse.urlsplit(origin).netloc)
              if u.startswith(prefix)]
    candidates = listed or [prefix + "sitemap_index.xml", prefix + "sitemap.xml"]
    xml, last_err = None, None
    for u in candidates:
        status, body, err = _request(u, want_json=False)
        r.status = status
        if not err and isinstance(body, str) and "<loc" in body.lower():
            xml = body
            break
        last_err = err or "sitemap_not_xml"
        if status in (401, 403, 429) or (err or "").startswith(("robots_", "rate_limited")):
            break  # refused: no other route
    if xml is None:
        r.error = "phenom_sitemap_{}".format(last_err)
        return None
    if "<sitemapindex" in xml.lower():
        children = _PHENOM_LOC_RE.findall(xml)
        r.extra["sitemap_index_children"] = len(children)
        parts = []
        for child in children[:PHENOM_MAX_SITEMAPS]:
            _s, cxml, cerr = _request(child, want_json=False)
            if cerr or not isinstance(cxml, str):
                r.error = "phenom_sitemap_child_{}".format(cerr or "unreadable")
                return None
            parts.append(cxml)
        if len(children) > PHENOM_MAX_SITEMAPS:
            r.truncated = True
        xml = "\n".join(parts)
    out, seen = [], set()
    for u in _PHENOM_LOC_RE.findall(xml):
        if "/job/" not in u:
            continue
        seq = u.split("/job/", 1)[1].split("/", 1)[0]
        if seq and seq not in seen:
            seen.add(seq)
            out.append(u)
    return out


def _phenom_sitemap(r: BoardResult, origin: str, locale: str,
                    countries: Tuple[str, ...] = ("IN",)) -> None:
    """Fallback listing: sitemap job URLs, then at most PHENOM_MAX_JOB_PAGES job
    pages per run (window rotating by day), kept when the JSON-LD places the job
    in one of ``countries``. Unread URLs are deferred: the read is marked truncated,
    so the sweep never retires a job it did not reach."""
    r.extra["listing"] = "sitemap"
    urls = _phenom_job_urls(r, origin, locale)
    if urls is None:
        return
    n = len(urls)
    r.extra["sitemap_job_urls"] = n
    if not n:
        r.extra["sitemap_had_no_job_urls"] = True
        return
    cap = min(PHENOM_MAX_JOB_PAGES, n)
    start = (_phenom_day() * cap) % n if n > cap else 0
    window = (urls + urls)[start:start + cap]
    read = off_country = no_ld = skipped = 0
    for u in window:
        status, page, err = _request(u, want_json=False)
        if err == "robots_disallow":
            skipped += 1
            continue
        vendor = bot_challenge.detect(page) if not err and isinstance(page, str) else None
        if vendor:
            err = "{}_{}".format(bot_challenge.REASON, vendor)
        if err:
            r.status = status
            r.error = "phenom_job_page_{}{}".format(
                err, "_partial_at_{}".format(r.count) if r.postings else "")
            break
        read += 1
        jobs = jobmeta.jsonld_jobs(page)
        if not jobs:
            no_ld += 1
            continue
        if not _jsonld_countries(jobs[0], countries):
            off_country += 1
            continue
        p = _phenom_jsonld_posting(r.token, u, jobs[0], countries)
        if p is not None:
            r.postings.append(p)
    r.extra.update(job_pages_read=read, off_country=off_country,
                   no_jsonld=no_ld, robots_skipped=skipped,
                   deferred=n - read - skipped, deferred_reason="page_cap")
    if n - read - skipped > 0:
        r.truncated = True


def _refused(error: Optional[str]) -> bool:
    """The site refused us (HTTP 401/403/429, robots, a bot challenge)."""
    # Adapter prefixes ("phenom_search_http_403") would hide the status from the classifier.
    return bool(error) and read_state.classify_reason(
        str(error).replace("_", " ")) == read_state.BLOCKED


def _phenom_absorb(r: BoardResult, sub: BoardResult, countries: Tuple[str, ...]) -> None:
    """Fold one country read (or one sitemap read for several countries) into the board
    result: postings once per URL with every country that listed them, and one
    core.read_scope state per country."""
    by_url = {p.url: p for p in r.postings}
    for p in sub.postings:
        have = by_url.get(p.url)
        if have is None:
            r.postings.append(p)
            by_url[p.url] = p
        else:
            have.meta["read_scopes"] = read_scope.merge(have.meta.get("read_scopes"),
                                                        p.meta.get("read_scopes"))
    r.extra.update({k: v for k, v in sub.extra.items() if k != "apply_url_sample"})
    for u in sub.extra.get("apply_url_sample") or []:
        _phenom_note_apply(r, u)
    sitemap = sub.extra.get("listing") == "sitemap"
    for c in countries:
        listed = sum(1 for p in sub.postings if c in (p.meta.get("read_scopes") or ()))
        confirmed = True if sitemap else bool(sub.extra.get("empty_confirmed"))
        state = read_scope.scope_state(sub.error, sub.truncated, listed, confirmed)
        r.scopes[c] = state
        r.extra.setdefault("scope_reads", {})[c] = {
            "state": state, "listed": listed, "site_total": None if sitemap else sub.reported_total,
            "locale": sub.extra.get("locale"), "error": sub.error}
    if sub.error and not r.error:
        r.error = sub.error
    if sub.truncated:
        r.truncated = True
    if sub.status is not None:
        r.status = sub.status


def _phenom(token: str) -> BoardResult:
    r = BoardResult("phenom", token)
    host, token_locale = phenom_parts(token)
    if not host or "." not in host:
        r.error = "invalid_token"
        return r
    origin = "https://" + host
    countries = tuple(c for c in PHENOM_COUNTRIES if c in PHENOM_COUNTRY_LABELS)
    sitemaps = _phenom_sitemaps(host)
    r.scopes = {}
    r.extra["country_filter"] = list(countries)
    pending = list(countries)
    while pending:
        country = pending.pop(0)
        locale = phenom_choose_locale(token_locale, sitemaps, country)
        sub = BoardResult("phenom", token)
        sub.extra["locale"] = locale
        if _phenom_search(sub, origin, locale, country):
            sub.extra.setdefault("listing", "search")
            group = (country,)
        else:
            # No server-rendered search: one sitemap read serves every country whose
            # site is this locale.
            group = (country,) + tuple(c for c in pending
                                       if phenom_choose_locale(token_locale, sitemaps, c) == locale)
            pending = [c for c in pending if c not in group]
            _phenom_sitemap(sub, origin, locale, group)
        _phenom_absorb(r, sub, group)
        if _refused(sub.error):
            # The site refused us: no further country is asked this run.
            for c in pending:
                r.scopes[c] = read_scope.FAILED
            r.extra["not_asked_after_refusal"] = list(pending)
            break
    first = (r.extra.get("scope_reads") or {}).get(countries[0]) if countries else None
    r.extra["locale"] = (first or {}).get("locale") or ""
    return r


def phenom_detail(url: str) -> Dict:
    """One Phenom job page -> {'description', ...meta} from its JSON-LD. {} on any
    failure (refused, challenged, no JobPosting)."""
    status, page, err = _request(url, want_json=False)
    if err or not isinstance(page, str) or bot_challenge.detect(page):
        return {}
    jobs = jobmeta.jsonld_jobs(page)
    if not jobs:
        return {}
    out = {k: v for k, v in jobmeta.jsonld_meta(jobs[0]).items()
           if k not in ("company_display_name", "company_domain")}
    text = jobmeta.clean_text(jobs[0].get("description"))
    if text:
        out["description"] = _lake_text(text)
        for k, v in jobmeta.parse_salary_text(text).items():
            out.setdefault(k, v)
    return out


# Per-posting detail reads the sweep may spend a budget on (title-filter
# survivors only): one platform -> one reader.
DETAIL_PLATFORMS = frozenset({"workday", "phenom", "successfactors", "oracle"})


def wants_detail(p: "Posting") -> bool:
    """True when a detail read could add this posting's description."""
    if p.platform == "oracle":  # the listing's short summary is no description
        return bool(p.url) and not p.meta.get("detail_read")
    if p.platform == "successfactors":  # read again only when no read has looked for the place
        return bool(p.url and p.meta.get("_slug")
                    and (not p.description or not (p.location or p.meta.get("place_read"))))
    if p.description:
        return False
    if p.platform == "workday":
        return bool(p.meta.get("_path"))
    if p.platform == "phenom":
        return bool(p.url)
    return False


def posting_detail(p: "Posting") -> Dict:
    """{'description', ...meta} for one posting from its platform's detail read."""
    if p.platform == "workday":
        return workday_detail(p.token, p.meta.get("_path") or "")
    if p.platform == "phenom":
        return phenom_detail(p.url)
    if p.platform == "successfactors":
        return successfactors_detail(p.url)
    if p.platform == "oracle":
        return oracle_detail(p.token, p.url)
    return {}


# --------------------------------------------------------------------------- #
# Zoho Recruit: public Careers HTML with an embedded jobs JSON input.
# --------------------------------------------------------------------------- #
ZOHO_UA = webfetch.BOT_UA  # Chrome-compatible, still names XlakeBot


def _zoho_openings(data):
    """Return the openings list from Zoho's array or wrapped JSON shape."""
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return None
    for key in ("jobs", "openings", "job_openings", "records", "results", "data"):
        if key in data:
            found = _zoho_openings(data[key])
            if found is not None:
                return found
    for value in data.values():
        if isinstance(value, (dict, list)):
            found = _zoho_openings(value)
            if found is not None:
                return found
    return None


def _zoho_explicit_false(value) -> bool:
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        return value.strip().lower() in {"false", "0", "no", "off"}
    return False


def _zoho_truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "on"}
    return bool(value)


def zoho_host(token: str) -> str:
    """Board host for a Zoho Recruit token. A bare token is a zohorecruit.com
    board; a full host (acme.zohorecruit.in, Zoho's India data centre) is kept."""
    t = (token or "").strip().lower()
    if re.fullmatch(r"[a-z0-9_-]+\.zohorecruit\.(?:com|in)", t):
        return t
    return "{}.zohorecruit.com".format(urllib.parse.quote(token, safe=""))


def _zoho(token: str) -> BoardResult:
    r = BoardResult("zohorecruit", token)
    host = zoho_host(token)
    url = "https://{}/jobs/Careers".format(host)
    r.status, page, r.error = _request(
        url, want_json=False, user_agent=ZOHO_UA
    )
    if r.error:
        return r
    if not isinstance(page, str):
        r.error = "unexpected_shape"
        return r

    import html as _html

    id_match = re.search(
        r"\bid\s*=\s*([\"'])jobs\1", page, flags=re.IGNORECASE
    )
    if not id_match:
        # A 200 careers page with no jobs input is a board with no openings
        # (empty, not an error). The sweep's empty-board guard still decides
        # whether anything may be retired. Flagged so the sweep never treats
        # this unverified zero as a complete read (no retirement).
        r.extra["no_jobs_input"] = True
        return r
    input_start = page.rfind("<input", 0, id_match.start())
    if input_start < 0:
        r.error = "missing_jobs_input"
        return r
    input_end = page.find("<input", id_match.end())
    if input_end < 0:
        input_end = len(page)
    value_match = re.search(
        r"\bvalue\s*=\s*([\"'])(.*?)\1",
        page[input_start:input_end],
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not value_match:
        r.error = "missing_jobs_value"
        return r
    try:
        data = json.loads(_html.unescape(value_match.group(2)))
    except (TypeError, ValueError, json.JSONDecodeError):
        r.error = "invalid_jobs_json"
        return r

    openings = _zoho_openings(data)
    if openings is None:
        r.error = "unexpected_shape"
        return r
    for opening in openings:
        if not isinstance(opening, dict):
            continue
        # Keep_on_Career_Site is NOT a visibility flag: it is Zoho's "retain
        # closed jobs on the career site" toggle, false on ordinary open
        # openings (94% of published openings on the leads, 2026-12-14).
        if _zoho_explicit_false(opening.get("Publish")):
            continue
        if _zoho_truthy(opening.get("Is_Locked")):
            continue

        raw_id = opening.get("id")
        if raw_id is None:
            raw_id = opening.get("ID", "")
        job_id = str(raw_id)
        title = opening.get("Posting_Title") or opening.get("Job_Opening_Name") or ""
        if not isinstance(title, str):
            title = str(title)
        if _zoho_truthy(opening.get("Remote_Job")):
            location = "Remote"
        else:
            location = ", ".join(
                str(opening.get(field)).strip()
                for field in ("City", "State", "Country")
                if opening.get(field) not in (None, "")
                and str(opening.get(field)).strip()
            )
        description = opening.get("Job_Description")
        if description is not None and not isinstance(description, str):
            description = str(description)
        r.postings.append(
            Posting(
                "zohorecruit",
                token,
                job_id,
                title,
                location,
                "https://{}/jobs/Careers/{}".format(
                    host,
                    urllib.parse.quote(job_id, safe=""),
                ),
                str(opening.get("Date_Opened") or ""),
                description=strip_html(description) or None,
            )
        )
    return r


# --------------------------------------------------------------------------- #
# Darwinbox: public all-jobs JSON endpoint.
# --------------------------------------------------------------------------- #
def _darwinbox_openings(data):
    """Return Darwinbox openings from its wrapped or direct JSON shape."""
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return None
    for key in ("data", "jobs", "openings", "job_openings", "results"):
        if key in data:
            found = _darwinbox_openings(data[key])
            if found is not None:
                return found
    return None


def _darwinbox_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _darwinbox_location(value) -> str:
    """Flatten Darwinbox's string/list/dict location fields for display."""
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("name", "location_name", "location", "label", "value"):
            if value.get(key) not in (None, ""):
                return _darwinbox_location(value[key])
        return ""
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            text = _darwinbox_location(item)
            if text and text not in parts:
                parts.append(text)
        return ", ".join(parts)
    return _darwinbox_text(value)


DARWINBOX_PAGE_SIZE = 100


def _darwinbox(token: str) -> BoardResult:
    r = BoardResult("darwinbox", token)
    url = (
        "https://{}.darwinbox.in/ms/candidateapi/job/alljobs?companyId=main"
        .format(urllib.parse.quote(token, safe=""))
    )
    page = 1
    while True:
        body = json.dumps(
            {"page": page, "limit": DARWINBOX_PAGE_SIZE},
            separators=(",", ":"),
        ).encode("utf-8")
        status, data, error = _request(url, body=body)
        if page == 1:
            r.status = status
        if error:
            r.error = error
            return r

        openings = _darwinbox_openings(data)
        if openings is None:
            r.error = "unexpected_shape"
            return r
        if page == 1 and isinstance(data, dict):
            total = data.get("job_counts")
            if isinstance(total, int):
                r.reported_total = total

        for opening in openings:
            if not isinstance(opening, dict):
                continue
            raw_id = opening.get("id")
            if raw_id is None:
                raw_id = opening.get("job_id", "")
            job_id = _darwinbox_text(raw_id)
            title = _darwinbox_text(
                opening.get("designation_name") or opening.get("title")
            )
            raw_locations = opening.get("officelocation_show_arr")
            if raw_locations in (None, ""):
                raw_locations = opening.get("locations")
            location = _darwinbox_location(raw_locations)
            description = opening.get("jd_summary")
            if description in (None, ""):
                description = opening.get("jd")
            posted_on = _darwinbox_text(
                opening.get("posted_on") or opening.get("created_on")
            )
            r.postings.append(
                Posting(
                    "darwinbox",
                    token,
                    job_id,
                    title,
                    location,
                    "https://{}.darwinbox.in/ms/candidatev2/main/careers/jobDetails/{}".format(
                        urllib.parse.quote(token, safe=""),
                        urllib.parse.quote(job_id, safe=""),
                    ),
                    posted_on,
                    description=strip_html(_darwinbox_text(description)) or None,
                )
            )

        if not openings or len(openings) < DARWINBOX_PAGE_SIZE:
            return r
        if r.reported_total is not None and r.count >= r.reported_total:
            return r
        page += 1


# --------------------------------------------------------------------------- #
# Kula: the employer's server-rendered careers page on careers.kula.ai.
# --------------------------------------------------------------------------- #
# careers.kula.ai/robots.txt allows the careers pages and disallows /api/, so the
# board is read from the page itself, never from the API. The page is a Next.js
# app router page: its server payload (self.__next_f.push chunks, the React
# Server Components "flight" stream) carries the job list as JSON ("jobs":[...])
# and each job description as a separate text row the job points to ("$1e").
KULA_HOST = "careers.kula.ai"
_KULA_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', re.S)
_KULA_ROW_RE = re.compile(rb"([0-9a-f]+):")
_KULA_PUBLIC_KINDS = frozenset({"external", "internal_and_external"})


def kula_flight(page: str) -> str:
    """The page's RSC flight stream: every pushed string chunk, decoded, in order."""
    out = []
    for chunk in _KULA_PUSH_RE.findall(page or ""):
        try:
            out.append(json.loads('"{}"'.format(chunk)))
        except ValueError:
            continue
    return "".join(out)


def kula_text_rows(flight: str) -> Dict[str, str]:
    """Text rows of a flight stream: id -> text, from rows written "id:T<hexlen>,<text>".

    A text row is length-prefixed in UTF-8 bytes and is NOT newline-terminated
    (the next row starts right after it), so the stream is walked row by row;
    every other row runs to the end of its line."""
    b = (flight or "").encode("utf-8")
    rows: Dict[str, str] = {}
    pos, n = 0, len(b)
    while pos < n:
        m = _KULA_ROW_RE.match(b, pos)
        if not m:
            nl = b.find(b"\n", pos)
            if nl < 0:
                break
            pos = nl + 1
            continue
        pos = m.end()
        if b[pos:pos + 1] == b"T":
            comma = b.find(b",", pos)
            try:
                size = int(b[pos + 1:comma], 16)
            except ValueError:
                break
            rows[m.group(1).decode()] = b[comma + 1:comma + 1 + size].decode(
                "utf-8", errors="replace")
            pos = comma + 1 + size
        else:
            nl = b.find(b"\n", pos)
            pos = n if nl < 0 else nl + 1
    return rows


def kula_jobs(flight: str) -> Optional[list]:
    """The job list of a flight stream (the first "jobs" array of job objects),
    [] for a board page with an empty list, None when there is no job list."""
    decoder = json.JSONDecoder()
    found = None
    for m in re.finditer(r'"jobs":\[', flight or ""):
        try:
            jobs, _end = decoder.raw_decode(flight, m.end() - 1)
        except ValueError:
            continue
        if not isinstance(jobs, list):
            continue
        if any(isinstance(j, dict) and "ats_job" in j for j in jobs):
            return jobs
        if not jobs and found is None:
            found = jobs
    return found


_KULA_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)


def kula_employer(page: str) -> Dict:
    """The board's employer from the page's schema.org Organization: display
    name, own domain (never an ATS host) and the logo the employer uploaded."""
    for block in _KULA_JSONLD_RE.findall(page or ""):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "Organization":
            continue
        return _meta(
            company_display_name=str(data.get("name") or "").strip(),
            company_domain=jobmeta.domain_from_url(data.get("url")),
            logo_url=str(data.get("logo") or "").strip(),
        )
    return {}


def _kula_location(offices) -> Tuple[str, List[str]]:
    locs: List[str] = []
    for o in offices if isinstance(offices, list) else []:
        if not isinstance(o, dict):
            continue
        text = str(o.get("location") or "").strip() or ", ".join(
            str(o.get(k)).strip() for k in ("city", "state", "country")
            if str(o.get(k) or "").strip())
        if text and text not in locs:
            locs.append(text)
    return "; ".join(locs), locs


def _kula_amount(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _kula(token: str) -> BoardResult:
    r = BoardResult("kula", token)
    board = "https://{}/{}".format(KULA_HOST, urllib.parse.quote(token, safe=""))
    r.status, page, r.error = _request(board, want_json=False)
    if r.error:
        return r
    if not isinstance(page, str):
        r.error = "unexpected_shape"
        return r
    flight = kula_flight(page)
    jobs = kula_jobs(flight)
    if jobs is None:
        r.error = "no_job_list"
        return r
    r.extra.update(kula_employer(page))
    texts = kula_text_rows(flight)
    for j in jobs:
        if not isinstance(j, dict):
            continue
        if j.get("listed") is False or j.get("on_career_page") is False:
            continue
        if j.get("is_confidential") is True:
            continue
        if j.get("kind") and j.get("kind") not in _KULA_PUBLIC_KINDS:
            continue  # internal-only openings are not on the public board
        job_id = str(j.get("id") or "").strip()
        title = str(j.get("title") or "").strip()
        if not job_id or not title:
            continue
        ats = j.get("ats_job") if isinstance(j.get("ats_job"), dict) else {}
        location, locations = _kula_location(ats.get("offices"))
        desc = ats.get("job_description")
        if isinstance(desc, str) and desc.startswith("$"):
            desc = texts.get(desc[1:])
        text = jobmeta.clean_text(desc)
        dept = ats.get("ats_department")
        md = _meta(
            employment_type=jobmeta.norm_employment_type(
                ats.get("employment_type") or ats.get("work_type_name")),
            workplace=jobmeta.norm_workplace(ats.get("workplace")),
            posted_at=jobmeta.to_iso(j.get("launch_at")),
            deadline=jobmeta.to_iso(j.get("end_at")),
            team=dept.get("name") if isinstance(dept, dict) else None,
        )
        comp = ats.get("compensation")
        base = comp.get("base_salary") if isinstance(comp, dict) else None
        if isinstance(base, dict):
            md.update(jobmeta.salary_fields(
                _kula_amount(base.get("min_amount")), _kula_amount(base.get("max_amount")),
                base.get("currency"), jobmeta.norm_interval(base.get("interval"))))
        r.postings.append(
            Posting(
                "kula",
                token,
                job_id,
                title,
                location,
                "{}/{}".format(board, urllib.parse.quote(job_id, safe="")),
                str(j.get("launch_at") or ""),
                description=_lake_text(text),
                locations=locations or None,
                meta=_finish_meta(md, title, text, location),
            )
        )
    return r


# --------------------------------------------------------------------------- #
# Oracle Recruiting Cloud (Oracle Fusion HCM "Candidate Experience" sites).
# --------------------------------------------------------------------------- #
# Each employer has its own pod host (jpmc.fa.oraclecloud.com,
# xxxx.fa.us2.oraclecloud.com) and one or more candidate sites named by a site
# number (CX_1, CX_1001). Token: "host|siteNumber". The public site
# (/hcmUI/CandidateExperience/en/sites/<site>/) is a JavaScript app that reads
# the anonymous REST finder below; the same finder is read here, paged with
# limit/offset until the site's own TotalJobsCount is reached.
ORACLE_PAGE_SIZE = 200  # the finder accepts 200 per page (measured 2026-12-14)
ORACLE_MAX_PAGES = int(os.environ.get("LAKE_ORACLE_MAX_PAGES", "100"))
ORACLE_HOST_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.oraclecloud\.com$")
ORACLE_SITE_RE = re.compile(r"^[A-Za-z0-9_]+$")


def oracle_parts(token: str) -> Tuple[str, str]:
    """(host, siteNumber) of an Oracle token "host|siteNumber"; ("", "") if malformed."""
    host, _, site = (token or "").partition("|")
    host, site = host.strip().lower(), site.strip()
    if not ORACLE_HOST_RE.match(host) or not ORACLE_SITE_RE.match(site):
        return "", ""
    return host, site


def oracle_site_url(token: str) -> str:
    """The board's public candidate site (the official page people browse)."""
    host, site = oracle_parts(token)
    if not host:
        return ""
    return "https://{}/hcmUI/CandidateExperience/en/sites/{}/".format(host, site)


def oracle_listing_url(host: str, site: str, offset: int) -> str:
    finder = "findReqs;siteNumber={},limit={},offset={},sortBy=POSTING_DATES_DESC".format(
        site, ORACLE_PAGE_SIZE, offset)
    return ("https://{}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
            "?onlyData=true&expand=requisitionList.secondaryLocations&finder={}"
            .format(host, finder))


def _oracle_place(name, country_code) -> str:
    """One location name; an India location the site names without its country
    gets ", India" from its own country code, so the India filter sees it."""
    text = " ".join(str(name or "").split())
    if text and str(country_code or "").upper() == "IN" and "india" not in text.lower():
        text += ", India"
    return text


def _oracle_locations(req: dict) -> List[str]:
    locs: List[str] = []
    first = _oracle_place(req.get("PrimaryLocation"), req.get("PrimaryLocationCountry"))
    if first:
        locs.append(first)
    for sec in req.get("secondaryLocations") or []:
        if not isinstance(sec, dict):
            continue
        text = _oracle_place(sec.get("Name"), sec.get("CountryCode"))
        if text and text not in locs:
            locs.append(text)
    return locs


def _oracle_posting(token: str, host: str, site: str, req: dict) -> Optional[Posting]:
    job_id = str(req.get("Id") or "").strip()
    title = " ".join(str(req.get("Title") or "").split())
    if not job_id or not title:
        return None
    locations = _oracle_locations(req)
    location = "; ".join(locations)
    desc = jobmeta.clean_text(req.get("ShortDescriptionStr"), DESC_LAKE_MAX) or None
    posted = str(req.get("PostedDate") or "")
    md = _meta(
        employment_type=jobmeta.norm_employment_type(
            req.get("JobType") or req.get("ContractType") or req.get("WorkerType")),
        workplace=jobmeta.norm_workplace(req.get("WorkplaceTypeCode") or req.get("WorkplaceType")),
        posted_at=jobmeta.to_iso(posted),
        deadline=jobmeta.to_iso(req.get("PostingEndDate")),
        team=str(req.get("JobFamily") or req.get("JobFunction") or "").strip(),
    )
    return Posting(
        "oracle",
        token,
        job_id,
        title,
        location,
        "https://{}/hcmUI/CandidateExperience/en/sites/{}/job/{}".format(
            host, site, urllib.parse.quote(job_id, safe="")),
        posted,
        description=desc,
        locations=locations or None,
        meta=_finish_meta(md, title, desc, location),
    )


# Candidate-site fields a tenant adds to a requisition that state facts the text may not.
_ORACLE_FLEX_RE = re.compile(r"salary|\bpay\b|experience|compensation", re.I)


def oracle_detail(token: str, url: str) -> Dict:
    """One Oracle requisition's full text and the pay and experience fields its page shows,
    as {'description', ...meta}. {} on any failure: the listing holds only a short summary."""
    host, site = oracle_parts(token)
    job_id = url.rstrip("/").rsplit("/", 1)[-1]
    api = ("https://{}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
           "&finder=ById;Id=%22{}%22,siteNumber={}").format(host, urllib.parse.quote(job_id), site)
    status, data, err = _request(api)
    items = data.get("items") if not err and isinstance(data, dict) else None
    if not items or not isinstance(items[0], dict):
        return {}
    item = items[0]
    parts = [item.get(k) for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                   "ExternalQualificationsStr")]
    for f in item.get("requisitionFlexFields") or []:
        if isinstance(f, dict) and f.get("Value") and _ORACLE_FLEX_RE.search(str(f.get("Prompt") or "")):
            parts.append("{}: {}.".format(f["Prompt"], f["Value"]))
    text = jobmeta.clean_text(" ".join(str(x) for x in parts if x))
    if not text:
        return {}
    out = _meta(description=_lake_text(text), detail_read=True)
    for k, v in jobmeta.parse_salary_text(text).items():
        out.setdefault(k, v)
    return out


def _oracle(token: str) -> BoardResult:
    """Every posting the candidate site's finder serves, page by page.

    The site's TotalJobsCount can exceed the rows its finder serves (measured
    2026-12-14: DTCC 410 vs 409, Honeywell 1261 vs 1260, stable across reads):
    a requisition counted but not listed. So a read is complete when the list
    ends on its own (a short page) with the count unchanged from first page to
    last and no posting seen twice; the site's count is kept in
    extra["site_total"]. A count that moved, or a repeated posting, means the
    list shifted under the read: the site's count is then reported_total, so a
    shortfall marks the read truncated and nothing is retired from it."""
    r = BoardResult("oracle", token)
    host, site = oracle_parts(token)
    if not host:
        r.error = "invalid_token"
        return r
    seen = set()
    totals = set()
    shifted = False
    ended = False
    offset = 0
    for _page in range(ORACLE_MAX_PAGES):
        status, data, err = _request(oracle_listing_url(host, site, offset))
        r.status = status
        if err:
            # A failure partway through is never a smaller complete board.
            r.error = "{}{}".format(err, "_partial_at_{}".format(r.count) if r.postings else "")
            return r
        items = data.get("items") if isinstance(data, dict) else None
        search = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
        reqs = search.get("requisitionList") if search else None
        if not isinstance(reqs, list):
            r.error = "unexpected_shape{}".format(
                "_partial_at_{}".format(r.count) if r.postings else "")
            return r
        total = search.get("TotalJobsCount")
        if isinstance(total, int) and total >= 0:
            totals.add(total)
            r.extra["site_total"] = total
        for req in reqs:
            if not isinstance(req, dict):
                continue
            p = _oracle_posting(token, host, site, req)
            if p is None:
                continue
            if p.job_id in seen:
                shifted = True  # postings moved between pages while we read
                continue
            seen.add(p.job_id)
            r.postings.append(p)
        offset += len(reqs)
        if not reqs or len(reqs) < ORACLE_PAGE_SIZE:
            ended = True
            break
        if totals and offset >= max(totals):
            ended = True
            break
    if not ended:
        # Page cap reached with more pages to go: what was read is kept, and
        # the board is marked truncated so nothing is retired from it.
        r.truncated = True
    if shifted or len(totals) > 1:
        r.reported_total = max(totals) if totals else None
    site_total = r.extra.get("site_total")
    if not r.postings and site_total:
        # The site says it has jobs and gave none: a broken read, not an empty board.
        r.error = "zero_of_reported_{}".format(site_total)
    return r


# --------------------------------------------------------------------------- #
# Gem, Breezy and Teamtailor: each employer's own board feed. Job texts can carry
# recruiter contacts, so no text is kept: the description is only the stated
# experience requirement (filters.experience_facts), and pay is parsed to numbers.
# --------------------------------------------------------------------------- #
GEM_API = "https://api.gem.com/job_board/v0/{}/job_posts/"
BREEZY_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# A Teamtailor board is named by its careers host: acme.teamtailor.com,
# acme.na.teamtailor.com or the employer's own careers.acme.com.
TEAMTAILOR_HOST_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}$")
TEAMTAILOR_PAGE_SIZE = 100
TEAMTAILOR_MAX_PAGES = 30
_COUNTRY_NAMES = {
    "US": "United States", "IN": "India", "GB": "United Kingdom", "CA": "Canada",
    "DE": "Germany", "FR": "France", "NL": "Netherlands", "IE": "Ireland", "ES": "Spain",
    "IT": "Italy", "SE": "Sweden", "NO": "Norway", "DK": "Denmark", "FI": "Finland",
    "PL": "Poland", "PT": "Portugal", "BE": "Belgium", "AT": "Austria", "CH": "Switzerland",
    "RO": "Romania", "CZ": "Czechia", "GR": "Greece", "EE": "Estonia", "LT": "Lithuania",
    "AU": "Australia", "NZ": "New Zealand", "SG": "Singapore", "JP": "Japan", "CN": "China",
    "BR": "Brazil", "MX": "Mexico", "CO": "Colombia", "AR": "Argentina", "CL": "Chile",
    "IL": "Israel", "AE": "UAE", "ZA": "South Africa", "PH": "Philippines", "MY": "Malaysia",
    "ID": "Indonesia", "HK": "Hong Kong", "KR": "South Korea", "TW": "Taiwan", "VN": "Vietnam",
    "TH": "Thailand", "PK": "Pakistan", "BD": "Bangladesh", "EG": "Egypt", "SA": "Saudi Arabia",
    "TR": "Turkey", "UA": "Ukraine", "RS": "Serbia", "BG": "Bulgaria", "HR": "Croatia",
    "SK": "Slovakia", "SI": "Slovenia", "LV": "Latvia", "HU": "Hungary", "LU": "Luxembourg",
}


def _place(*parts) -> str:
    """"City, Region, Country" from the parts given, repeats and blanks dropped."""
    out: List[str] = []
    for part in parts:
        text = " ".join(str(part or "").split())
        if text and text.lower() not in (x.lower() for x in out):
            out.append(text)
    return ", ".join(out)


def _https(url) -> str:
    text = str(url or "").strip()
    return text if text.startswith("https://") else ""


# A board's own sample posts ("***DEMO JOB POST***"): the text says so in its first line.
_SAMPLE_POST = re.compile(r"^\W*(?:demo|sample|test|example)\s+(?:job\s+)?(?:post(?:ing)?|job|listing)\b", re.I)


def _feed_posting(platform: str, token: str, job_id, title, url, locations: List[str],
                  posted, text: str, **meta) -> Optional[Posting]:
    """One posting of a Gem, Breezy or Teamtailor feed; None without id, title or link."""
    job_id, title, url = str(job_id or "").strip(), " ".join(str(title or "").split()), _https(url)
    if not (job_id and title and url):
        return None
    locations = [x for x in dict.fromkeys(locations) if x]
    location = "; ".join(locations)
    if meta.get("workplace") == "remote" and "remote" not in location.lower():
        location = "Remote" + (", " + location if location else "")
    pay = jobmeta.parse_salary_text(text)
    md = _meta(posted_at=jobmeta.to_iso(posted), **meta)
    for key, value in pay.items():
        md.setdefault(key, value)
    facts = filters.experience_facts(text)
    return Posting(platform, token, job_id, title, location, url, str(posted or ""),
                   description=facts, locations=locations or None,
                   meta=_finish_meta(md, title, None, location))


def _feed_read(r: BoardResult, url: str):
    """The parsed JSON at ``url`` (r.status / r.error set), read as XlakeBot."""
    r.status, data, r.error = _request(url, user_agent=webfetch.BOT_UA)
    return data


def _feed_done(r: BoardResult, listed: int) -> BoardResult:
    """Close a feed read: an empty feed covers nothing (never closes a job), and rows
    the feed listed but we could not use make the read partial."""
    if not r.error and listed == 0:
        r.extra["no_jobs_input"] = True
    elif not r.error and r.count < listed:
        r.truncated = True
    return r


def _gem(token: str) -> BoardResult:
    r = BoardResult("gem", token)
    data = _feed_read(r, GEM_API.format(urllib.parse.quote(token, safe="")))
    if r.error:
        return r
    if not isinstance(data, list):
        r.error = "unexpected_shape"
        return r
    seen, samples = set(), 0
    for j in data:
        if not isinstance(j, dict) or j.get("id") in seen:
            continue
        seen.add(j.get("id"))
        places = [(o.get("location") or {}).get("name") or o.get("name")
                  for o in j.get("offices") or [] if isinstance(o, dict)]
        first = (j.get("location") or {}).get("name")
        depts = [d.get("name") for d in j.get("departments") or [] if isinstance(d, dict)]
        text = strip_html(j.get("content_plain") or j.get("content"))
        if _SAMPLE_POST.match(text or ""):
            samples += 1
            continue
        p = _feed_posting(
            "gem", token, j.get("id"), j.get("title"), j.get("absolute_url"),
            [_place(x) for x in [first] + places if x],
            j.get("first_published_at"),
            text,
            employment_type=jobmeta.norm_employment_type(j.get("employment_type")),
            workplace=jobmeta.norm_workplace(j.get("location_type")),
            team=depts[0] if depts else None,
        )
        if p:
            r.postings.append(p)
    if samples and not r.postings:
        return r  # a whole read of a board that only holds samples: nothing here is a job
    return _feed_done(r, len(seen) - samples)


def _breezy_location(loc) -> str:
    if not isinstance(loc, dict):
        return ""
    name = lambda v: v.get("name") if isinstance(v, dict) else v
    country = loc.get("country")
    code = str((country or {}).get("id") or "").upper() if isinstance(country, dict) else ""
    return _place(loc.get("city"), name(loc.get("state")),
                  _COUNTRY_NAMES.get(code) or name(country)) or _place(loc.get("name"))


def _breezy(token: str) -> BoardResult:
    r = BoardResult("breezy", token)
    if not BREEZY_TOKEN_RE.match(token or ""):
        r.error = "invalid_token"
        return r
    data = _feed_read(r, "https://{}.breezy.hr/json".format(token))
    if r.error:
        return r
    if not isinstance(data, list):
        r.error = "unexpected_shape"
        return r
    seen = set()
    for j in data:
        if not isinstance(j, dict) or j.get("id") in seen:
            continue
        seen.add(j.get("id"))
        company = j.get("company") if isinstance(j.get("company"), dict) else {}
        if company.get("name"):
            r.extra.setdefault("company_display_name", str(company["name"]).strip())
        if _https(company.get("logo_url")):
            r.extra.setdefault("logo_url", company["logo_url"])
        main = j.get("location") if isinstance(j.get("location"), dict) else {}
        places = j.get("locations") or [main]
        kind = j.get("type") if isinstance(j.get("type"), dict) else {}
        p = _feed_posting(
            "breezy", token, j.get("id"), j.get("name"), j.get("url"),
            [_breezy_location(x) for x in places],
            None,  # the feed's published_date moves when an old post is published again; the page keeps the first date
            str(j.get("salary") or ""),
            employment_type=jobmeta.norm_employment_type(kind.get("name")),
            workplace="remote" if main.get("is_remote") else None,
            team=str(j.get("department") or "").strip() or None,
        )
        if p:
            r.postings.append(p)
    return _feed_done(r, len(seen))


def _teamtailor_location(place) -> str:
    """City and country. addressRegion is often the employer's own grouping
    ("Latam", "Oceania"), so it is used only when no country code is given."""
    address = place.get("address") if isinstance(place, dict) else None
    if not isinstance(address, dict):
        return ""
    code = str(address.get("addressCountry") or "").strip()
    country = _COUNTRY_NAMES.get(code.upper()) or code or address.get("addressRegion")
    return _place(address.get("addressLocality"), country)


def _teamtailor(token: str) -> BoardResult:
    """The careers site's own JSON feed (/jobs.json), followed page by page to the
    end: a page that fails leaves a partial read."""
    r = BoardResult("teamtailor", token)
    host = (token or "").lower()
    if not TEAMTAILOR_HOST_RE.match(host):
        r.error = "invalid_token"
        return r
    url = "https://{}/jobs.json?per_page={}".format(host, TEAMTAILOR_PAGE_SIZE)
    seen: set = set()
    for page in range(TEAMTAILOR_MAX_PAGES):
        if page:
            time.sleep(1.0)  # an employer's own host: never faster than 1 request a second
        data = _feed_read(r, url)
        if r.error:
            return r
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            r.error = "unexpected_shape"
            return r
        fresh = 0
        for item in items:
            if not isinstance(item, dict) or item.get("id") in seen:
                continue
            seen.add(item.get("id"))
            fresh += 1
            jp = item.get("_jobposting") if isinstance(item.get("_jobposting"), dict) else {}
            org = jp.get("hiringOrganization")
            if isinstance(org, dict):
                if str(org.get("name") or "").strip():
                    r.extra.setdefault("company_display_name", str(org["name"]).strip())
                if _https(org.get("logo")):
                    r.extra.setdefault("logo_url", org["logo"])
            places = jp.get("jobLocation") or []
            places = places if isinstance(places, list) else [places]
            p = _feed_posting(
                "teamtailor", host, item.get("id"), item.get("title"), item.get("url"),
                [_teamtailor_location(x) for x in places],
                item.get("date_published") or jp.get("datePosted"),
                strip_html(jp.get("description") or item.get("content_html")),
                employment_type=jobmeta.norm_employment_type(jp.get("employmentType")),
                workplace="remote" if jp.get("jobLocationType") == "TELECOMMUTE" else None,
                deadline=str(jp.get("validThrough") or "")[:10] or None,
                **_teamtailor_pay(jp.get("baseSalary")),
            )
            if p:
                r.postings.append(p)
        url = str(data.get("next_url") or "")
        if not url or not fresh:
            break
        if urllib.parse.urlsplit(url).netloc.lower() != host:
            r.truncated = True
            break
    else:
        r.truncated = True
    return _feed_done(r, len(seen))


def _teamtailor_pay(salary) -> Dict:
    """schema.org baseSalary -> the salary_* fields ({} when no amount is stated)."""
    if not isinstance(salary, dict):
        return {}
    value = salary.get("value") if isinstance(salary.get("value"), dict) else {}
    number = lambda v: v if isinstance(v, (int, float)) else None
    return jobmeta.salary_fields(
        number(value.get("minValue", value.get("value"))), number(value.get("maxValue")),
        salary.get("currency"), jobmeta.norm_interval(value.get("unitText")))


def _employerfeed(token: str) -> BoardResult:
    """An employer's own JSON or XML job list (adapters.employer_feed)."""
    from adapters.employer_feed import list_employer_feed
    return list_employer_feed(token)


def _careersite(token: str) -> BoardResult:
    """An employer's own careers site read from its sitemap (adapters.careersite)."""
    from adapters.careersite import list_careersite
    return list_careersite(token)


_ADAPTERS = {
    "careersite": _careersite,
    "employerfeed": _employerfeed,
    "greenhouse": _greenhouse,
    "lever": _lever,
    "ashby": _ashby,
    "smartrecruiters": _smartrecruiters,
    "workable": _workable,
    "workday": _workday,
    "personio": _personio,
    "recruitee": _recruitee,
    "keka": _keka,
    "eightfold": _eightfold,
    "successfactors": _successfactors,
    "zohorecruit": _zoho,
    "darwinbox": _darwinbox,
    "amazon": _amazon,
    "phenom": _phenom,
    "kula": _kula,
    "oracle": _oracle,
    "gem": _gem,
    "breezy": _breezy,
    "teamtailor": _teamtailor,
}


# Unstop is a public opportunity feed rather than a company board; token is
# retained for the common list_board(platform, token) interface.
_ADAPTERS["unstop"] = _unstop
if "unstop" not in PLATFORMS:
    PLATFORMS += ("unstop",)


def list_board(platform: str, token: str) -> BoardResult:
    """Return every open posting on one board."""
    fn = _ADAPTERS.get(platform)
    if fn is None:
        return BoardResult(platform, token, error="unsupported_platform")
    if platform in ROBOTS_FORBIDDEN and os.environ.get("LAKE_IGNORE_ROBOTS") != "1":
        # Refused here rather than inside the adapter, so the reason is the same
        # whether or not the adapter would have worked.
        return BoardResult(platform, token, error="platform_robots_disallowed")
    return fn(token)


# --------------------------------------------------------------------------- #
# CLI: python3 fetch.py greenhouse vercel
# --------------------------------------------------------------------------- #
def main(argv=None) -> None:
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2:
        print("usage: python3 fetch.py <platform> <token>")
        print("platforms: {}".format(", ".join(PLATFORMS)))
        raise SystemExit(2)

    res = list_board(argv[0], argv[1])
    print(
        "{}:{}  status={}  jobs={}  reported_total={}  error={}".format(
            res.platform,
            res.token,
            res.status,
            res.count,
            res.reported_total,
            res.error,
        )
    )
    if res.truncated:
        print("!! TRUNCATED — collected {} of {}".format(res.count, res.reported_total))
    for p in res.postings[:15]:
        print("   {:<60} | {}".format(p.title[:60], p.location))
    if res.count > 15:
        print("   ... and {} more".format(res.count - 15))


if __name__ == "__main__":
    main()
