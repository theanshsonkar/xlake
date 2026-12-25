"""Standard row shape: one fixed 28-field view of any lake row (pure, no I/O).

``to_standard(row)`` maps a raw per-category row (job, internship, programme,
hackathon, open-source contribution) onto ``FIELDS``. Every key is always
present; unknown values are ``None`` / ``[]`` / ``{}``. Nothing is invented:
this is a mapping, not an inference engine, and it never emits descriptions.

Rules enforced here:
  * ``org`` / ``logo`` are never a job board, aggregator or application platform (``core.aggregators``).
  * ``url`` / ``apply_url`` are never an aggregator link and ``url`` is never an application
    platform (``aggregators.official_first``); an aggregator-only or platform-only row maps to
    ``url=None`` and is never served.
  * Email addresses and phone numbers are scrubbed from every text value.
  * Dates are ``YYYY-MM-DD`` or ``None``.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from categories import programme_enrich
from categories.programme_enrich import clean_location, is_placeholder
from core.opportunity_text import numeric_date_order, quote_has_date
from core.opportunity_text import final_date
from core import aggregators, audience as audience_rules, applicant_countries, apply_label, cycles, deadline_proof, fact_quotes, filters, jobmeta, lifecycle, logos, org_logo, org_names, roles, serving_quality, stated_close, work_auth
from pipeline import publish_supabase as ps

FIELDS = (
    "id", "type", "title", "org", "logo", "url", "apply_url",
    "status", "deadline", "opens", "posted_at", "last_deadline", "next_cycle",
    "eligibility", "level", "skills",
    "location", "country", "workplace", "family", "city",
    "funding", "funding_amount", "currency", "duration", "cost_to_apply",
    "proof", "last_checked", "last_confirmed", "recheck_reason",
    "audience", "experience_required",
)
REQUIRED = ("id", "type", "title", "org", "url", "proof", "last_checked")

TEXT_MAX = 300
_EXTRA_PLACEHOLDERS = {"nill", "nil", "null", "tbd", "not specified", "not_specified", "na", "-", "--"}

# programme `category` -> standard type
_PROGRAMME_TYPES = {
    "fellowship": "fellowship", "scholarship": "scholarship", "grant": "grant",
    "research": "research", "open-source-programmes": "open_source",
    "startup-founder": "startup", "community": "community", "internship": "internship",
}
_OPPORTUNITY_TYPES = {
    "fellowship": "fellowship", "scholarship": "scholarship", "grant": "grant",
    "research": "research", "open_source_programme": "open_source",
    "startup": "startup", "community": "community", "internship_programme": "internship",
}

# Country name / region label -> ISO 3166-1 alpha-2 (only unambiguous names).
_COUNTRIES = {
    "india": "IN", "united states": "US", "usa": "US", "us": "US", "united states of america": "US",
    "united kingdom": "GB", "uk": "GB", "canada": "CA", "germany": "DE", "france": "FR",
    "australia": "AU", "singapore": "SG", "ireland": "IE", "netherlands": "NL", "japan": "JP",
    "switzerland": "CH", "spain": "ES", "italy": "IT", "brazil": "BR", "mexico": "MX",
    "china": "CN", "israel": "IL", "sweden": "SE", "norway": "NO", "denmark": "DK",
    "finland": "FI", "poland": "PL", "south africa": "ZA", "nigeria": "NG", "kenya": "KE",
    "united arab emirates": "AE", "uae": "AE", "new zealand": "NZ", "south korea": "KR",
    "portugal": "PT", "belgium": "BE", "austria": "AT", "indonesia": "ID", "philippines": "PH",
    "pakistan": "PK", "bangladesh": "BD", "sri lanka": "LK", "nepal": "NP", "egypt": "EG",
}

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


# Row types whose deadline is served only with a quote that proves it (jobs state theirs as a field).
PROVEN_TYPES = frozenset(("programme", "hackathon", "contribution"))


# --------------------------------------------------------------------------- #
# Generic helpers
# --------------------------------------------------------------------------- #
# A written date, which a long run of digits may hold ("02.02.2027 17:00"): never a phone number.
_HOLDS_DATE = re.compile(r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]20\d\d)(?!\d)")


def _phone_sub(m: "re.Match") -> str:
    digits = sum(c.isdigit() for c in m.group(0))
    return "" if digits >= 9 and not _HOLDS_DATE.search(m.group(0)) else m.group(0)


def scrub(value: Any, limit: int = TEXT_MAX) -> Optional[str]:
    """Clean text: collapse whitespace, drop emails/phones and placeholders, cap length."""
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    text = _EMAIL_RE.sub("", text)
    text = _PHONE_RE.sub(_phone_sub, text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ,;")
    if not text or text.casefold() in ps.HACKATHON_PLACEHOLDERS or text.casefold() in _EXTRA_PLACEHOLDERS:
        return None
    return text[:limit].rstrip()


def _dated_opens(row: dict):
    """Opening date for D1, only when a quote on the page writes that date out
    (``opens_quote_dated``; older rows without the flag are judged from their
    stored opening_date quote)."""
    opens = to_date(row.get("opening_date"))
    if not opens:
        return None
    from categories.programme_core import numeric_date_order, official_opening_quote, opening_date_holds
    if row.get("programme_id") in opening_date_holds():
        return None
    dated = row.get("opens_quote_dated")
    item = (row.get("official_evidence") or {}).get("opening_date") or {}
    q = item.get("quote")
    if dated is None or (dated and q):
        # The stored quote is judged with today's rule: a flag set under an older rule
        # ("By Google Open Source, Mar 16, 2026" read as an opening) does not outlive it.
        dated = bool(official_opening_quote(q, opens, numeric_date_order(item.get("url") or page_url(row), q)))
    return opens if dated else None


def _today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _hackathon_opens(row: dict):
    """Registration-open date for a hackathon, only from an explicit source:
    a platform registration-start field (Unstop ``start_regn_dt``) or an official
    page quote that writes the date out as an opening statement. Never the event start."""
    ev = row.get("official_evidence") or {}
    reg = to_date(row.get("registration_start"))
    if reg and to_date(ev.get("start_regn_dt")) == reg:
        return reg
    opens = to_date(row.get("opening_date"))
    if not opens:
        return None
    from categories.programme_core import official_opening_quote
    q = (ev.get("opening_date") or {}).get("quote")
    return opens if official_opening_quote(q, opens) else None


def to_date(value: Any) -> Optional[str]:
    """YYYY-MM-DD from an ISO date/datetime string, else None."""
    if isinstance(value, str) and _DATE_RE.match(value.strip()):
        return value.strip()[:10]
    iso = jobmeta.to_iso(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    return iso[:10] if iso else None


def _first(*vals):
    return ps._first(*vals)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _currency(value: Any) -> Optional[str]:
    v = str(value or "").strip().upper()
    return v if _CURRENCY_RE.match(v) else None


def real_org(name: Any, host: str = "", labels=()) -> Optional[str]:
    """Organisation name, or None when empty/placeholder/aggregator/application-platform host, a board key, or
    a board's page title with no name in it (``jobmeta.real_company``; "Rubrik Job Board" gives "Rubrik").
    ``host``: the row's official page host (an aggregator's own name stands on its organiser-run hosts);
    ``labels``: the board tenant / employer domain label of a job row."""
    text = scrub(name, 120)
    return (jobmeta.real_company(text, host, labels) or None) if text else None


def named_org(name: Any, host: str = "") -> Optional[str]:
    """``real_org``, never a bare host name ("hearstfellowships.com"): an organiser named only by a host is
    served with no organiser (the site shows none rather than a hostname)."""
    text = real_org(name, host)
    return None if text and org_names.is_hostname(text) else text


def real_org_name(*candidates: Any, host: str = "") -> Optional[str]:
    """First candidate that is an organisation name; a bare hostname only when nothing better exists (the
    host ``pipeline.org_names`` asks for a name; never served: ``programme_org``)."""
    names = [n for n in (real_org(c, host) for c in candidates) if n]
    return next((n for n in names if not ps._looks_like_hostname(n)), names[0] if names else None)


def programme_org_or_host(row: dict) -> Optional[str]:
    """A programme's organiser from its stored fields, else the bare host it is known by
    (``pipeline.org_names`` reads that host's homepage for its name)."""
    stated = row.get("organizer_name") if isinstance(row.get("organizer_name"), dict) else {}
    host = aggregators.host_of(page_url(row) or "")
    return real_org_name(ps._display_company(row), row.get("organiser"), stated.get("name"),
                         org_names.site_name(row.get("site_name"), host),
                         org_names.site_name(row.get("og_site_name"), host), host=host)


def programme_org(row: dict) -> Optional[str]:
    """A programme's organiser as served: its stored name, else the name its own site states
    (``organizer_name``, set by ``pipeline.org_names`` from ``core.org_names``), never a bare host: a
    programme known only by a host is served with no organiser until its site states a name."""
    org = programme_org_or_host(row)
    return None if org and org_names.is_hostname(org) else org


def pick_url(*urls: Any) -> Optional[str]:
    """First url that is not a login/auth page (falls back to the first url)."""
    urls = [u for u in urls if u]
    return next((u for u in urls if not serving_quality.is_auth_url(u)), urls[0] if urls else None)


_PDF_URL = re.compile(r"\.pdf(?:$|[?#])", re.I)


def programme_apply_url(application_url: Any, url: Optional[str], label: Any = None,
                        name: Any = None, org: Any = None) -> Optional[str]:
    """A programme's apply link: its application URL unless that is a PDF other than the official
    page itself (a stored label-matched PDF is a document, not an application: holiday notices,
    guidebooks, a city's poster) or is not this programme's application (``core.apply_label.foreign``:
    its stored label names another programme, or it is the site's general admissions page),
    else the official page."""
    if isinstance(application_url, str) and _PDF_URL.search(application_url) and application_url != url:
        application_url = None
    if isinstance(application_url, str) and application_url != url and name and apply_label.foreign(
            label, application_url, url, name, org):
        application_url = None
    return pick_url(application_url, url)


def _apply_label(row: dict) -> Any:
    """The stored label of a programme's application link (its evidence quote), if any."""
    ev = row.get("official_evidence")
    ev = ev.get("application_url") if isinstance(ev, dict) else None
    return ev.get("quote") if isinstance(ev, dict) else None


def clean_logo(url: Any) -> Optional[str]:
    """Logo URL unless it is hosted by a job board / aggregator / application platform or is a page share banner."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    if aggregators.is_aggregator_url(url) or aggregators.is_platform_url(url) or logos.is_share_banner(url):
        return None
    return url


def programme_logo(row: dict, url: Optional[str]) -> Optional[str]:
    """A programme's logo (never a job board's), by the one serving rule ``core.org_logo.serve``: the stored logo
    when it is the host's crisp logo, then the host's crisp logo (``host_logo``, set by ``pipeline.org_names``), then
    a stored logo not known to be bad; a host never checked keeps its stored logo, else its s2 site icon. A host
    checked with no crisp logo serves none (the site shows the organiser's name). A stored logo on another
    organisation's site than the served page is never served."""
    return org_logo.serve(clean_logo(row.get("logo_url")), row.get("host_logo"),
                          jobmeta.favicon_logo(urlparse(url or "").hostname), aggregators.host_of(url or ""))


def page_url(row: dict) -> Optional[str]:
    """The official page a non-job row is served with (its ``url``), by record type."""
    t = row.get("record_type")
    if t == "hackathon":
        return pick_url(row.get("official_url"), row.get("application_url"))
    if t == "contribution":
        return _first(row.get("official_url"), row.get("application_url"))
    return pick_url(row.get("official_url"), row.get("url"), row.get("application_url"))


def _country(*texts: Any) -> Optional[str]:
    for text in texts:
        if not isinstance(text, str):
            continue
        key = text.split(",")[-1].strip().casefold()
        if key in _COUNTRIES:
            return _COUNTRIES[key]
    return None


# Region bases (``programme_enrich.infer_region_basis`` / ``programme_core``) that are guesses from words on
# the page or the last-resort fallback, never a statement.
_GUESSED_REGION_BASES = ("text", "eligibility", "fallback")


def programme_country(row: dict) -> Optional[str]:
    """ISO-2 country a programme takes place in, from the row's stored evidence only (no new read):
      1. the place its official page states (``location``);
      2. the country its ``region`` names; a region guessed from page words (``_GUESSED_REGION_BASES``) gives
         way to the national domain of the programme's own official site (``programme_enrich.country_from_host``);
      3. a continent region ("Europe", "Asia" ...) that the official site's national domain gave or agrees
         with: that domain's country (``daad.de`` -> DE). A .org, .com, .eu or .edu site gives none.
    None otherwise (open to all, online, or not known: ``eligibility.countries_mode`` and ``workplace`` say which)."""
    located = _country(clean_location(row.get("location")))
    if located:
        return located
    region = row.get("region")
    official = row.get("official_url") or ""
    host = programme_enrich.country_from_host(official)
    named = _country(region)
    if named:
        return host if host and row.get("region_basis") in _GUESSED_REGION_BASES else named
    if host and region and region == programme_enrich.region_from_host(official):
        return host
    return None


def _workplace(*values: Any) -> Optional[str]:
    for v in values:
        if v in (None, "", False):
            continue
        s = str(v).lower().replace("_", "-")
        if "in-person" in s or "onsite" in s or "on-site" in s:
            return "onsite"
        found = jobmeta.norm_workplace(v)
        if found:
            return found
    return None


# The programme level vocabulary. ``high_school`` is what the API calls "school" (it accepts both words and
# prints "School"); ``postdoc`` is its own level, so a postdoctoral scheme is never shown as ``grad``.
_LEVEL_ORDER = ("high_school", "undergrad", "grad", "postdoc", "early_career")


def _one_level(raw: Any) -> Optional[str]:
    s = str(raw or "").lower().replace("_", " ").replace("-", " ")
    if "high school" in s or s == "school":
        return "high_school"
    if "postdoc" in s or "post doc" in s:
        return "postdoc"
    if "undergrad" in s or "bachelor" in s or s == "student":
        return "undergrad"
    if any(w in s for w in ("graduate", "master", "phd", "doctor")):
        return "grad"
    if any(w in s for w in ("early career", "professional", "entry")):
        return "early_career"
    return None


def _level_of(values: Any) -> List[str]:
    """Every recognisable level in a programme's ``levels`` (a programme can
    accept several, e.g. undergrad + grad), in a fixed order."""
    found = {_one_level(v) for v in (values if isinstance(values, list) else [values])}
    return [lv for lv in _LEVEL_ORDER if lv in found]


# A title that names a PhD-level award: a doctorate being studied for, never a postdoc ("PhD Award", "Junior
# Research Fellowship"). A title that also says postdoc, post-doctoral or post-PhD is not one.
_PHD_TITLE = re.compile(r"\b(?:ph\.?\s?d\b|doctoral\b|junior research fellow)", re.I)
_POSTDOC_TITLE = re.compile(r"\bpost[- ]?(?:docs?\b|doctoral|ph\.?\s?d)", re.I)


def _audience_level(level: List[str], kind: Optional[str], title: Optional[str] = None) -> List[str]:
    """``level`` made to agree with the programme's audience kind (``core.audience``): a school programme
    carries ``high_school``; a postdoc programme carries ``postdoc`` instead of ``grad`` or ``undergrad`` (a degree
    word in its text, "a bachelor's and a PhD", names the applicants' past degrees, not their level). A title naming
    a PhD-level award (``_PHD_TITLE``) is ``grad``, whatever else the page's text mentions."""
    found = set(level)
    if _PHD_TITLE.search(title or "") and not _POSTDOC_TITLE.search(title or ""):
        return [lv for lv in _LEVEL_ORDER if lv in (found - {"postdoc"}) | {"grad"}]
    if kind == audience_rules.SCHOOL:
        found.add("high_school")
    elif kind == audience_rules.POSTDOC:
        found -= {"grad", "undergrad"}
        found.add("postdoc")
    return [lv for lv in _LEVEL_ORDER if lv in found]


def audience_fields(row: dict, record_type: Optional[str], title: Optional[str] = None) -> Dict[str, Optional[str]]:
    """``audience`` (the ``core.audience`` kind) and ``experience_required`` (the quoted official experienced-only
    sentence, ``core.audience.experience_statement``, at most TEXT_MAX characters) of a programme or hackathon
    row; None for jobs, internship postings and open-source contributions (tech and early-career by serving
    scope, never classified)."""
    if record_type not in ("programme", "hackathon"):
        return {"audience": None, "experience_required": None}
    verdict = audience_rules.classify_row(row, title)
    return {"audience": verdict.kind,
            "experience_required": scrub(verdict.experience, TEXT_MAX) if verdict.experience else None}


_APPLY_EVIDENCE = ("application", "application_url")


def _evidence_proof(row: dict, url: Optional[str], apply_url: Optional[str] = None,
                    dates: tuple = ()) -> Dict[str, Any]:
    """Stored evidence quote+url (status/deadline first), else only the url. With the served
    ``apply_url``, an application quote for a link that is no longer served (``programme_apply_url``
    refused it) is not proof. With served ``dates`` (deadline, opening), the first quote that writes
    one of them out (in that order) is the proof: a status sentence with no date ("The timeline can
    shift a bit each year") never stands as the proof of a served date while one that states it exists."""
    ev = row.get("official_evidence")
    if isinstance(ev, dict):
        keys = ["status", "programme_status", "deadline", "application", "official_page"]
        ordered = [(k, ev[k]) for k in keys if k in ev] + [(k, v) for k, v in ev.items() if k not in keys]
        served = {u for u in (url, apply_url) if u}
        usable = [(k, item) for k, item in ordered if isinstance(item, dict) and scrub(item.get("quote"))
                  and not (apply_url and k in _APPLY_EVIDENCE and item.get("url") not in served)]
        for day in (d for d in dates if d):
            for key, item in usable:
                if quote_has_date(item["quote"], day, numeric_date_order(item.get("url") or url, item["quote"])):
                    return {"quote": scrub(item["quote"]), "url": item.get("url") or url}
        for key, item in ordered:
            if apply_url and key in _APPLY_EVIDENCE and isinstance(item, dict) and item.get("url") not in served:
                continue
            if isinstance(item, dict) and scrub(item.get("quote")):
                return {"quote": scrub(item["quote"]), "url": item.get("url") or url}
        for k, v in ev.items():  # flat evidence (hackathons): dates text
            if k.endswith("dates") and scrub(v):
                return {"quote": scrub(v), "url": url}
    return {"quote": None, "url": url}


def _event_span(row: dict):
    """A hackathon's own first and last day (None for anything that is not an event)."""
    if ps.record_type(row) != "hackathon":
        return None
    start, end = to_date(row.get("start_date")), to_date(row.get("end_date"))
    if not (start or end):
        return None
    return date.fromisoformat(start or end), date.fromisoformat(end or start)


# A date with no written year this far ahead was rolled over from a day that passed within about two months.
ROLLED_AHEAD_DAYS = 305
# A submission period no longer than this is the event itself (a sprint), not a window to apply in.
SPRINT_DAYS = 4


def _field_quotes(row: dict, url: Optional[str]) -> List[dict]:
    """Quotes built from the source's own labelled date fields: registration end, or a submission
    window longer than a sprint."""
    ev = row.get("official_evidence")
    if not isinstance(ev, dict):
        return []
    out = []
    for key, label in (("reg_ends_at", "Registration ends"), ("end_regn_dt", "Registration ends"),
                       ("submission_period_dates", "Submission period")):
        value = ev.get(key)
        if not (isinstance(value, str) and value.strip()):
            continue
        span = _event_span(row)
        if key == "submission_period_dates" and span and (span[1] - span[0]).days <= SPRINT_DAYS:
            continue
        out.append({"quote": "{}: {}".format(label, value.strip()), "url": url, "kind": "source_fields"})
    return out


def _deadline_quote(value: Any, day: date, url: Optional[str]) -> Optional[str]:
    """A stored quote ready to serve: scrubbed, and when it is too long, the part that writes the date."""
    full = scrub(value, limit=4000)
    return deadline_proof.excerpt(day, full, url, TEXT_MAX) if full else None


def _deadline_items(row: dict, day: date, url: Optional[str], apply_url: Optional[str]) -> List[dict]:
    """Every quote that may prove the deadline, the deadline's own evidence first."""
    ev = row.get("official_evidence")
    if not isinstance(ev, dict):
        return []
    keys = ["deadline", "application_window", "status", "programme_status"]
    ordered = [(k, ev[k]) for k in keys if k in ev] + [(k, v) for k, v in ev.items() if k not in keys]
    served = {u for u in (url, apply_url) if u}
    items = [{"quote": _deadline_quote(item["quote"], day, item.get("url") or url), "url": item.get("url") or url}
             for key, item in ordered if isinstance(item, dict) and scrub(item.get("quote"))
             and not (apply_url and key in _APPLY_EVIDENCE and item.get("url") not in served)]
    link = row.get("official_link") if isinstance(row.get("official_link"), dict) else {}
    found = link.get("deadline") if link.get("outcome") == "confirmed" else None
    if isinstance(found, dict) and scrub(found.get("quote")):  # the date the confirmed official page states
        items.append({"quote": _deadline_quote(found["quote"], day, link.get("url")), "url": link.get("url")})
    return items + _field_quotes(row, url)


def prove_deadline(row: dict, deadline: Optional[str], url: Optional[str],
                   apply_url: Optional[str]) -> Tuple[Optional[str], Optional[dict], str]:
    """``(deadline, proof, state)``: the date with the quote that proves it, else no date
    (``core.deadline_proof``)."""
    if not deadline:
        return None, None, ""
    day = date.fromisoformat(deadline)
    item, state = deadline_proof.choose(day, _deadline_items(row, day, url, apply_url), _event_span(row),
                                        date.today(), (row.get("programme_name") or row.get("title"), url))
    if not item:
        return None, None, state
    for stored in _deadline_items(row, day, url, apply_url):  # a priority or extended date never wins
        later = final_date(stored["quote"], day, stored.get("url"), date.today())
        if later:
            return later[0].isoformat(), dict(stored), state
    return deadline, {k: v for k, v in item.items()}, state


_STATUS_EVIDENCE = ("programme_status", "status", "deadline", "application", "application_window")


def _status_quotes(row: dict, proof_quote: Optional[str]) -> List[str]:
    ev = row.get("official_evidence") if isinstance(row.get("official_evidence"), dict) else {}
    quotes = [ev[k].get("quote") for k in _STATUS_EVIDENCE if isinstance(ev.get(k), dict)]
    return [q for q in quotes + [proof_quote] if q]


def _rolled_year(row: dict, deadline: str, quote: str, today: date) -> bool:
    """The served year is not in the quote, the date is most of a year off and the same day has just passed."""
    day = date.fromisoformat(deadline)
    ahead = (day - today).days
    return (ROLLED_AHEAD_DAYS <= ahead <= 366 and str(day.year) not in quote and not _dated_opens(row)
            and not stated_close.text_rules.states_rolling(quote))


def _old_dates(row: dict, out: Dict[str, Any], today: date) -> bool:
    """The newest date the row has is more than a whole cycle old and no quoted recurring statement or
    next opening carries it forward."""
    if any(isinstance(row.get(k), dict) and row[k].get("quote") for k in ("opens_pattern", "deadline_pattern")):
        return False
    history = [to_date(row.get("opening_date")), to_date(out["last_deadline"])]
    for cycle in row.get("cycles") or []:
        if isinstance(cycle, dict):
            history += [to_date(cycle.get("deadline")), to_date(cycle.get("opens"))]
    history = [d for d in history if d]
    if not history:
        return False  # a stored date no quote proved says nothing by itself; it can only be the newer one
    stored = to_date(_first(row.get("deadline"), row.get("registration_deadline")))
    newest = max(history + ([stored] if stored else []))
    return (today - date.fromisoformat(newest)).days > cycles.PREDICT_HORIZON_DAYS


def _status_evidence(row: dict, out: Dict[str, Any], kind: str, today: date) -> Tuple[str, Optional[str]]:
    """``(evidence, the opening day it states)`` for ``core.lifecycle.served``."""
    opens, deadline = out["opens"], out["deadline"]
    if opens and opens > today.isoformat():
        return lifecycle.OPENS_AHEAD, opens
    if kind not in ("programme", "hackathon"):
        return lifecycle.NOTHING_AGAINST, None
    quote = out["proof"].get("quote") or ""
    quotes = _status_quotes(row, quote)
    said = stated_close.not_yet_open(quotes, out["url"], today)
    day = said[0].isoformat() if said and said[0] else None
    if deadline:
        opening = stated_close.range_opening(quote, date.fromisoformat(deadline))
        if opening and opening > today:
            day = opening.isoformat()
    if day and (not deadline or day < deadline):
        return lifecycle.OPENS_AHEAD, day
    if not deadline and _old_dates(row, out, today):
        return lifecycle.OLD_DATES, None
    opened = _dated_opens(row)
    if not deadline and stated_close.shows_closed(quotes, out["url"], today,
                                                  date.fromisoformat(opened) if opened else None):
        return lifecycle.SAYS_CLOSED, None
    if said and not said[0] and not deadline:
        return lifecycle.NOT_YET_OPEN, None
    if deadline and _rolled_year(row, deadline, quote, today):
        return lifecycle.ROLLED_YEAR, None
    return lifecycle.NOTHING_AGAINST, None


def _source_fields_proof(row: dict, url: Optional[str]) -> Optional[Dict[str, Any]]:
    """Hackathon proof built from verbatim source date fields (not page text)."""
    ev = row.get("official_evidence")
    if not isinstance(ev, dict) or not url:
        return None

    def get(k):
        v = ev.get(k)
        return v.strip() if isinstance(v, str) and v.strip() else None

    quote = None
    if get("start_regn_dt") and get("end_regn_dt"):
        quote = "Registration: {} \u2013 {}".format(get("start_regn_dt"), get("end_regn_dt"))
    elif get("starts_at") and get("reg_ends_at"):
        quote = "Starts: {}; registration ends: {}".format(get("starts_at"), get("reg_ends_at"))
    elif get("start") and get("end"):
        quote = "Event: {} \u2013 {}".format(get("start"), get("end"))
    return {"quote": quote, "url": url, "kind": "source_fields"} if quote else None


def _list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [s for s in (scrub(v, 60) for v in value) if s]


def _work_auth(row: dict, record_type: Optional[str]) -> Optional[str]:
    return work_auth.stated(row.get("description")) if record_type in ("job", "internship") else None


def _job_applicants(row: dict, record_type: Optional[str]) -> Dict[str, Any]:
    """A posting that asks for U.S. persons (``core.work_auth``) is open to the US only; nothing else is claimed."""
    us_only = _work_auth(row, record_type) == work_auth.US_PERSONS
    return {"countries": ["US"] if us_only else [], "countries_mode": "only" if us_only else "unknown",
            "countries_except": [], "country_groups": [], "countries_proof": None}


def _applicants(row: dict, record_type: Optional[str]) -> Dict[str, Any]:
    """Who may apply by citizenship/residence (``core.applicant_countries``; programmes only).

    ``countries`` lists ISO-2 codes only when ``countries_mode`` is ``only``; ``open``
    means any nationality (minus ``countries_except``); ``unknown`` means no official
    statement either way. ``countries_proof`` is the official quote behind the verdict."""
    if record_type != "programme":
        return _job_applicants(row, record_type)
    v = applicant_countries.applicant_countries(row)
    proof = v.get("evidence")
    return {
        "countries": list(v["countries"]),
        "countries_mode": v["mode"],
        "countries_except": list(v["except"]),
        "country_groups": list(v["groups"]),
        "countries_proof": {"quote": scrub(proof["quote"]), "url": proof["url"], "kind": proof["kind"]} if proof else None,
    }


def _eligibility(row: dict, level: List[str], record_type: Optional[str] = None) -> Dict[str, Any]:
    other = [scrub(row.get("eligibility"))]
    if row.get("gender"):
        other.append("Gender: {}".format(scrub(row["gender"], 40)))
    if row.get("citizenship"):
        other.append("Citizenship: {}".format(scrub(row["citizenship"], 60)))
    other.append(work_auth.STATEMENT.get(_work_auth(row, record_type)))
    if record_type in ("job", "internship"):
        other.append(filters.experience_statement(row.get("description"), record_type == "internship"))
    other = [o for o in other if o]
    return {
        **_applicants(row, record_type),
        "age": scrub(row.get("age_limit"), 60),
        "level": level,
        "other": scrub("; ".join(other)) if other else None,
    }


# --------------------------------------------------------------------------- #
# Per-family mapping
# --------------------------------------------------------------------------- #
def _type_of(row: dict) -> Optional[str]:
    t = ps.record_type(row)
    if t == "contribution":
        return "open_source"
    if t == "programme":
        return _PROGRAMME_TYPES.get(row.get("category")) or _OPPORTUNITY_TYPES.get(row.get("opportunity_type"))
    return t if t in ("job", "internship", "hackathon") else None


def _job_level(row: dict, seniority: Optional[str]) -> List[str]:
    """A job's level list: its one seniority (``core.roles.LEVELS``), plus the audience
    tags programmes use. ``early_career`` keeps its old, narrower rule (the adapter's
    ``jobmeta.detect_level`` said junior/entry/new_grad) and now also needs the seniority
    ``entry``, so it is never looser than before and always agrees with ``entry``.
    ``undergrad``: an internship that needs current enrolment."""
    out = [seniority] if seniority else []
    if seniority == "entry" and row.get("level") in ("junior", "entry", "new_grad"):
        out.append("early_career")
    if seniority == "intern" and row.get("enrolled_required") is True:
        out.append("undergrad")
    return out


def _board_labels(row: dict) -> tuple:
    """A job row's board tenant and employer domain label: a name that is one of them is the employer's own."""
    token = str(row.get("token") or "").split("|")[0]
    return (token.split(".")[0] if "." in token else token, org_names.host_label(row.get("company_domain") or ""))


def map_job(row: dict) -> Dict[str, Any]:
    """Jobs and internships (ATS boards, Unstop/internship lists)."""
    url = row.get("url")
    title = scrub(row.get("title"), 200)
    org = real_org(row.get("company_display_name"), labels=_board_labels(row)) or real_org(
        row.get("company_name"), labels=_board_labels(row))
    if org:
        org = jobmeta.shown_name(org, row.get("token"))
    logo = clean_logo(_first(row.get("logo_url"), jobmeta.favicon_logo(row.get("company_domain"))))
    amount = _number(_first(row.get("salary_min"), row.get("salary_max")))
    country = roles.job_country(row)
    role = roles.facts(row, country, ps.record_type(row))
    funding = _first(row.get("salary_text"), row.get("funding"))
    currency = _currency(row.get("salary_currency")) if amount is not None else None
    if funding and jobmeta.bare_dollar(row, country):
        funding, currency = str(funding).replace("USD ", "$"), None
    return {
        "org": org, "logo": logo, "url": url, "apply_url": url,
        "opens": to_date(row.get("registration_start")),
        "posted_at": jobmeta.posted_date(row),
        "level": _job_level(row, role["level"]),
        "skills": _list(row.get("skills")),
        "location": scrub(row.get("location"), 120),
        "country": country,
        "workplace": role["workplace"],
        "family": role["family"], "city": role["city"],
        "funding": scrub(funding, 120),
        "funding_amount": amount, "currency": currency,
        "proof": {"quote": title, "url": url},
    }


def map_programme(row: dict) -> Dict[str, Any]:
    """Fellowships, scholarships, grants, research, startup, community, open-source programmes."""
    url = page_url(row)
    apply_url = programme_apply_url(row.get("application_url"), url, _apply_label(row),
                                    row.get("programme_name") or row.get("title"), ps._display_company(row))
    funding = scrub(row.get("funding"), 120)
    amount, currency = _programme_amount(row, funding)
    today = date.today()
    own_last, dropped_last = last_cycle_deadline(row, today)
    predicted = lifecycle.is_predicted(row)  # served from a predicted next cycle (core.cycles)
    if predicted:
        next_cycle = scrub(cycles.prediction_text(row), 120)
    else:
        next_cycle = scrub(row.get("next_cycle_hint"), 120) or scrub(
            cycles.next_cycle_text(cycles.predict_next(row, today)), 120)
        if dropped_last and next_cycle and dropped_last in next_cycle:
            next_cycle = None  # "Last deadline <date>; next cycle expected ..." built on that date
    return {
        "org": programme_org(row),
        "logo": programme_logo(row, url),
        "url": url, "apply_url": apply_url,
        "opens": None if predicted else _dated_opens(row),  # last cycle's opening is history
        "last_deadline": own_last,
        "next_cycle": next_cycle,
        "level": _level_of(row.get("levels")),
        "location": scrub(clean_location(row.get("location")), 120),
        "country": programme_country(row),
        "workplace": _workplace(row.get("mode"), "remote" if row.get("remote") is True else None),
        "funding": funding,
        "funding_amount": amount, "currency": currency,
        "duration": scrub(programme_enrich.plausible_duration(row.get("duration")), 60),
        "cost_to_apply": row.get("application_cost") if row.get("application_cost") in ("free", "fee") else None,
        "proof": _prediction_proof(row, url) if predicted else _evidence_proof(
            row, url, apply_url, dates=(to_date(_first(row.get("deadline"), row.get("registration_deadline"))),
                                       _dated_opens(row))),
    }


def last_cycle_deadline(row: dict, today: date):
    """(served ``last_deadline``, the stored date refused or None). The closed cycle's deadline: the
    row's ``last_deadline``, else the latest past ``cycles`` deadline. A date is not a past cycle's
    deadline when:
      * it is the row's opening date, or a cycle's own opening (one parsed date written to both
        fields: "By Google Open Source, Mar 16, 2026" stored as opening and deadline);
      * the row is open and the date falls on or after its current window's opening (an earlier
        round or an extended deadline of this cycle, not the last cycle's);
      * the row has a current deadline less than ``cycles.MIN_CYCLE_DAYS`` after it (one cycle a year).
    """
    iso = today.isoformat()
    own = to_date(row.get("last_deadline"))
    if not own:
        past = [c["deadline"] for c in (row.get("cycles") or [])
                if isinstance(c, dict) and to_date(c.get("deadline")) and c["deadline"] < iso
                and to_date(c.get("opens")) != c["deadline"][:10]]
        own = max(past)[:10] if past else None
    if not own:
        return None, None
    opening = to_date(row.get("opening_date"))
    current = to_date(_first(row.get("deadline"), row.get("registration_deadline")))
    if opening and (own == opening or (own > opening and lifecycle.state(row, today) == lifecycle.OPEN)):
        return None, own
    if current and current > own and (date.fromisoformat(current) - date.fromisoformat(own)).days < cycles.MIN_CYCLE_DAYS:
        return None, own
    return own, None


def _programme_amount(row: dict, funding: Optional[str]):
    """(amount, currency) one recipient gets, or (None, None). The amount is served only
    with the funding text that states it, never when its quote is a programme's total or
    budget (``fact_quotes.is_org_total``), and never above a per-person cap for the type
    (``fact_quotes.implausible_award``). Older lake rows can still carry an amount whose
    text or quote a later read dropped; the text may stay, the number does not."""
    amount = _number(_first(row.get("funding_amount"), row.get("funding_amount_usd")))
    if amount is None or not funding:
        return None, None
    currency = _currency(row.get("funding_currency")) or ("USD" if row.get("funding_amount") is None else None)
    ev = row.get("official_evidence")
    stated = ev.get("funding") if isinstance(ev, dict) else None
    quote = stated.get("quote") if isinstance(stated, dict) else None
    if isinstance(quote, str) and fact_quotes.is_org_total(quote):
        return None, None
    if fact_quotes.implausible_award(amount, currency, _type_of(row)):
        return None, None
    return amount, currency


def _prediction_proof(row: dict, url: Optional[str]) -> Dict[str, Any]:
    """The official evidence behind a predicted next cycle, marked as a prediction."""
    ev = (row.get("cycle_prediction") or {}).get("evidence") or {}
    return {"quote": scrub(ev.get("quote")), "url": ev.get("url") or url, "kind": "next_cycle_prediction"}


def hackathon_org(row: dict) -> Optional[str]:
    """A hackathon's organiser: the one its source states, else the name its own official site states
    (``organizer_name``, set by ``pipeline.org_names``); never an aggregator, never a bare host."""
    stated = row.get("organizer_name") if isinstance(row.get("organizer_name"), dict) else {}
    host = aggregators.host_of(page_url(row) or "")
    names = [n for n in (real_org(row.get("organizer"), host), real_org(stated.get("name"), host))
             if n and not ps._looks_like_hostname(n)]
    return names[0] if names else None


def map_hackathon(row: dict) -> Dict[str, Any]:
    url = page_url(row)
    pool = _number(row.get("prize_pool_usd"))
    return {
        "org": hackathon_org(row),
        "logo": programme_logo(row, url),
        "url": url, "apply_url": _first(row.get("application_url"), url),
        "opens": _hackathon_opens(row),
        "skills": _list(row.get("skills")),
        "level": _level_of(row.get("levels")),  # only as an official quote names them (official_facts)
        "location": scrub(row.get("location"), 120),
        "country": _hackathon_country(row),
        "workplace": _workplace(row.get("mode"), "remote" if row.get("is_online") is True else None),
        "funding": scrub(_first(row.get("funding"), row.get("top_prize")), 120),
        "funding_amount": pool, "currency": "USD" if pool is not None else None,
        "proof": _hackathon_proof(row, url),
    }


def _hackathon_country(row: dict) -> Optional[str]:
    """ISO-2 country of an in-person or hybrid event: the one its source states, else the one its
    stated location names (``roles.country_of``). An online event has none (open to everyone)."""
    if row.get("is_online") is True or row.get("mode") == "online":
        return None
    stated = row.get("country")
    if isinstance(stated, str) and re.fullmatch(r"[A-Z]{2}", stated):
        return stated
    return roles.country_of(row.get("location"))


def _hackathon_proof(row: dict, url: Optional[str]) -> Dict[str, Any]:
    proof = _evidence_proof(row, url)
    if not proof.get("quote"):
        proof = _source_fields_proof(row, url) or proof
    return proof


def map_contribution(row: dict) -> Dict[str, Any]:
    url = page_url(row)
    return {
        "org": real_org(row.get("organizer")),
        "logo": programme_logo(row, url),
        "url": url, "apply_url": _first(row.get("application_url"), url),
        "posted_at": to_date(_first(row.get("created_at"), row.get("posted_on"))),
        "skills": _list([row.get("language")] if row.get("language") else []),
        "workplace": _workplace(row.get("mode")),
        "proof": _evidence_proof(row, url),
    }


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def to_standard(row: dict) -> Dict[str, Any]:
    t = ps.record_type(row)
    if t == "programme":
        part = map_programme(row)
    elif t == "hackathon":
        part = map_hackathon(row)
    elif t == "contribution":
        part = map_contribution(row)
    else:
        part = map_job(row)

    title = scrub(ps._display_title(row, t) or row.get("repo"), 200)
    out: Dict[str, Any] = {k: None for k in FIELDS}
    out["skills"] = []
    out["level"] = []
    out["proof"] = {"quote": None, "url": None}
    out.update(part)
    out["url"], out["apply_url"] = aggregators.row_official_first(row, out["url"], out["apply_url"])
    link = row.get("official_link") if isinstance(row.get("official_link"), dict) else {}
    if (link.get("outcome") == "confirmed" and link.get("url") == out["url"] and scrub(link.get("quote"))
            and (not out["proof"].get("quote") or aggregators.is_aggregator_url(out["proof"].get("url")))):
        # Recovered from an aggregator listing: the proof is the confirmed official page.
        out["proof"] = {"quote": scrub(link["quote"]), "url": link["url"]}
    out["id"] = ps.stable_id(row)
    out["type"] = _type_of(row)
    out["title"] = title
    out["status"] = lifecycle.state(row, date.today())
    out["deadline"] = to_date(_first(row.get("deadline"), row.get("registration_deadline")))
    if t in PROVEN_TYPES and not lifecycle.is_predicted(row):
        out["deadline"], proof, _ = prove_deadline(row, out["deadline"], out["url"], out["apply_url"])
        out["proof"] = proof or out["proof"]
    if t == "programme" and out["opens"] and out["opens"] < date.today().isoformat() and out["status"] != "open":
        # A passed opening on a row that is not open is the last cycle's, history: never served
        # as an opening (the next one is ``expected_opens``, from core.cycles, when known).
        out["opens"] = None
    out.update(audience_fields(row, t, title))
    if out["audience"]:
        out["level"] = _audience_level(out["level"], out["audience"], title)
    out["eligibility"] = _eligibility(row, out["level"], t)
    # The one served status: the stored state read against what the row's dates and words say today.
    today = date.fromisoformat(_today_utc())
    evidence, opening = _status_evidence(row, out, t, today)
    stored = out["status"]
    out["status"] = lifecycle.served(stored, evidence)
    unconfirmed = out["status"] == lifecycle.RECHECK_DUE and stored != out["status"]
    if evidence == lifecycle.OPENS_AHEAD and out["status"] == lifecycle.UPCOMING:
        out["opens"] = opening
        if out["deadline"] and out["deadline"] <= opening:
            out["deadline"] = None  # not after the opening: stale
    elif unconfirmed and evidence == lifecycle.ROLLED_YEAR:
        out["deadline"] = None
    elif unconfirmed and evidence == lifecycle.OLD_DATES:
        out["next_cycle"] = None  # an expected month built on a cycle long gone
    out["last_checked"] = _first(row.get("last_checked_at"), row.get("last_seen"), row.get("checked_at"))
    # The last successful read that found the row (core.lifecycle.last_confirmed) and, on a
    # recheck_due row only, why a recheck is due (lifecycle.RECHECK_REASONS).
    out["last_confirmed"] = lifecycle.last_confirmed(row)
    out["recheck_reason"] = lifecycle.DETAILS_UNCONFIRMED if unconfirmed else lifecycle.recheck_reason(row)
    return {k: out[k] for k in FIELDS}
