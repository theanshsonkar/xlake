"""Aggregators and job boards: the one list, and the official-first link rule (pure, no I/O).

Truth rule: aggregators (Unstop, Devpost, Devfolio, Internshala, DoraHacks, job boards, ...) are
discovery sources only. They are recorded as discovery (``source_kind`` / ``listed_on``) and are
never served as an opportunity's official link, apply link, organisation name or logo.

Everything that asks "is this an aggregator?" uses this module:
  * ``AGGREGATOR_HOSTS`` / ``is_aggregator_host`` / ``is_aggregator_url``: link and logo hosts
    (a host matches itself and every subdomain, ``www.`` ignored).
  * ``AGGREGATOR_NAMES`` / ``is_aggregator_name``: organisation names.
  * ``official_first``: the serving rule for ``url`` / ``apply_url`` (used by every projection).
  * ``aggregator_only``: a row whose every link is an aggregator has no official source and is
    not served (it stays in the lake untouched).

ATS hosts (Greenhouse, Lever, Ashby, Workday, Keka, ...) are the employer's own application
system and are never aggregators.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

AGGREGATOR_HOSTS: Tuple[str, ...] = (
    # hackathon and competition platforms
    "devpost.com", "challengepost.com", "devfolio.co", "mlh.io", "hackerearth.com", "dorahacks.io",
    "unstop.com", "dare2compete.com",
    # job and internship boards
    "internshala.com", "naukri.com", "indeed.com", "glassdoor.com", "wellfound.com", "angel.co",
    "linkedin.com", "letsintern.com", "cutshort.io", "instahyre.com", "foundit.in", "monster.com",
    "ziprecruiter.com", "simplyhired.com", "joinhandshake.com", "freshersworld.com", "youthall.com",
    "jooble.org", "apna.co", "hirect.in", "cirkledin.com", "insidesherpa.com", "jobs.ac.uk",
    "academicpositions.com", "findaphd.com",
    # scholarship, fellowship and opportunity directories
    "buddy4study.com", "ioscholarships.com", "unigo.com", "profellow.com", "niche.com",
    "opportunitiesforyouth.org", "bigfuture.collegeboard.org", "pathwaystoscience.org",
    "scholars4dev.com", "opportunitydesk.org", "opportunitiescorners.com", "scholarshipsads.com",
    "fastweb.com", "scholarships.com", "studyportals.com", "scholarshipportal.com", "youthop.com",
    "opportunitiesforafricans.com", "afterschoolafrica.com", "chegg.com", "careers360.com",
    "shiksha.com", "collegedunia.com",
    # news
    "techcrunch.com",
)

# Programmes run by the listing site itself: its own page is the official one.
ORGANISER_RUN_HOSTS: Tuple[str, ...] = ("fellowship.mlh.io", "ghw.mlh.io")

AGGREGATOR_NAMES = frozenset({
    "unstop", "internshala", "devpost", "linkedin", "naukri", "indeed", "glassdoor",
    "wellfound", "angellist", "hackerearth", "devfolio", "dorahacks", "mlh",
    "major league hacking", "letsintern", "cutshort", "instahyre", "foundit",
    "monster", "ziprecruiter", "simplyhired", "handshake", "dare2compete",
    "hirect", "apna", "freshersworld", "youthall",
})

# Serving-exclusion reasons that come from this deterministic rule (counted in sync_d1's stats).
# Like every present-but-unserved row, its removal never counts toward a guard (core/removal_guard).
RULE_WITHHELD_REASONS: Tuple[str, ...] = ("aggregator_only",)

# Raw lake fields that can hold an opportunity link. ``official_site`` (a site found on an
# aggregator listing) is NOT one: it is a candidate until ``core/official_link.confirm`` passes on
# its own page, and only then becomes ``official_url`` (``pipeline/official_links``).
LINK_KEYS: Tuple[str, ...] = ("url", "official_url", "apply_url", "application_url")


def host_of(url: Any) -> str:
    """Lower-case host of a URL (scheme optional), without ``www.``; '' when there is none."""
    if not isinstance(url, str) or not url.strip():
        return ""
    text = url.strip()
    try:
        host = (urlparse(text if "://" in text else "//" + text).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _matches(host: str, hosts: Iterable[str]) -> bool:
    return any(host == h or host.endswith("." + h) for h in hosts)


def is_aggregator_host(host: Any) -> bool:
    """True for an aggregator / job-board host or any of its subdomains (organiser-run hosts excepted)."""
    host = str(host or "").strip().lower().rstrip(".")
    host = host[4:] if host.startswith("www.") else host
    if not host or _matches(host, ORGANISER_RUN_HOSTS):
        return False
    return _matches(host, AGGREGATOR_HOSTS)


def is_aggregator_url(url: Any) -> bool:
    return is_aggregator_host(host_of(url))


def is_aggregator_name(name: Any) -> bool:
    """True when an organisation name is an aggregator / job board (``Unstop``, ``Major League Hacking``)."""
    key = re.sub(r"[^a-z0-9 ]+", "", str(name or "").lower()).strip()
    return bool(key) and key in AGGREGATOR_NAMES


def row_links(row: dict) -> List[str]:
    """Every link stored on a raw lake row (``LINK_KEYS`` order)."""
    return [str(row[k]).strip() for k in LINK_KEYS if isinstance(row.get(k), str) and row[k].strip()]


def aggregator_only(row: dict) -> bool:
    """The row has links and every one is an aggregator: no official source, so it is not served."""
    links = row_links(row)
    return bool(links) and all(is_aggregator_url(u) for u in links)


def official_first(url: Optional[str], apply_url: Optional[str],
                   others: Iterable[Any] = ()) -> Tuple[Optional[str], Optional[str]]:
    """Serving rule for ``url`` / ``apply_url``: never an aggregator.

    An aggregator ``url`` is replaced by the first official link among ``apply_url`` and
    ``others`` (the row's other links); an aggregator ``apply_url`` falls back to the official
    ``url``. ``(None, None)`` when the row has no official link at all (aggregator-only)."""
    pool = [u.strip() for u in (url, apply_url, *others)
            if isinstance(u, str) and u.strip() and not is_aggregator_url(u)]
    if not pool:
        return None, None
    new_url = url.strip() if isinstance(url, str) and url.strip() in pool else pool[0]
    new_apply = apply_url.strip() if isinstance(apply_url, str) and apply_url.strip() in pool else new_url
    return new_url, new_apply
