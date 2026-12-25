"""Aggregators, job boards and application platforms: the lists, and the official-first link rule (pure, no I/O).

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

Application platforms (``PLATFORM_HOSTS``: AcademicWorks, SurveyMonkey Apply, Submittable, ...)
are hosted application-management portals. An organiser may really take applications there (CBCF
on ``cbcfinc.academicworks.com``), so a platform link may be served as the APPLY link; it is never
the official page, the organisation name or the logo host:
  * ``is_platform_host`` / ``is_platform_url``; ``is_official_url`` (neither aggregator nor platform).
  * ``official_first`` never picks a platform link as ``url`` while an official link exists.
  * ``platform_only``: every link is a platform (or aggregator) link and at least one is a
    platform: no official source, not served (reason ``platform_only``).
  * ``withheld_reason``: the one answer for these rules and ``core.no_read`` (``RULE_WITHHELD_REASONS``).
  * ``is_unofficial_org``: an organisation name that is an aggregator or a platform host (an aggregator's own
    name is an organiser only on its organiser-run hosts, ``ORGANISER_RUN_OWNERS``).

One exception, decided per ROW (owner 2026-12-20, ``core.university_portals``): an award read from a confirmed
university portal's own-awards list has that portal's award page as its official page. ``withheld_reason``,
``row_official_first`` and ``is_official_link`` take the row, so only such rows get it; a URL alone never does.

ATS hosts (Greenhouse, Lever, Ashby, Workday, Keka, ...) are the employer's own application
system and are never aggregators or platforms.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from core import no_read, university_portals

AGGREGATOR_HOSTS: Tuple[str, ...] = (
    # hackathon and competition platforms
    "devpost.com", "challengepost.com", "devfolio.co", "mlh.io", "mlh.com", "hackerearth.com", "dorahacks.io",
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
    # US scholarship and grant search directories (linked from university fellowship offices' lists, 2026-12-19)
    "petersons.com", "collegescholarships.com", "collegescholarships.org", "grantforward.com", "oedb.org",
    "scholarship4study.com", "usascholarships.com", "careeronestop.org", "internationalscholarships.com",
    "iefa.org", "scholarshipowl.com", "goingmerry.com", "cappex.com", "bestcolleges.com", "affordablecolleges.com",
    "study.com", "supercollege.com", "collegexpress.com", "goodcall.com", "thebestcolleges.org", "onlinecolleges.net",
    "onlinecolleges.me", "nursejournal.org", "socialworkdegreeguide.com", "teachingdegree.org", "free-4u.com",
    "fatomei.com", "studentawardsearch.com", "collegeview.com", "college-scholarships.com", "princetonreview.com",
    "collegeeducated.com", "globalscholarships.com", "accessscholarships.com", "scholarshipsandgrants.us",
    "campusreel.org",
    # degree-guide and study-directory sites whose pages list other organisers' awards
    "computerscience.org", "edumed.org", "studentum.fi", "ogrants.org",
    # a third-party directory of Chinese Government Scholarship posts, not the China Scholarship Council (csc.edu.cn)
    "chinesescholarshipcouncil.com",
    # EU cascade-funding and open-call platforms (a call listed only here has no organiser page of its own)
    "f6s.com", "fundingbox.com", "grantplatform.com", "goodgrants.com", "sploro.eu", "getonepass.eu",
    "evalato.com", "b2match.com", "b2match.io",
    # news
    "techcrunch.com",
)

# Hosted scholarship / grant application-management platforms (subdomain per customer). Never an
# official page, organisation or logo host; allowed as an apply link. Generic form tools (Google
# Forms, Typeform, Airtable) and broad vendor hosts (blackbaud.com, whose hosting also serves
# organisers' own websites) are not listed.
PLATFORM_HOSTS: Tuple[str, ...] = (
    "academicworks.com",                        # Blackbaud AcademicWorks
    "smapply.io", "smapply.org", "smapply.ca",  # SurveyMonkey Apply
    "fluidreview.com",                          # SurveyMonkey Apply (former name)
    "submittable.com",
    "awardspring.com",
    "scholarshipuniverse.com",
    "mykaleidoscope.com", "kaleidoscope.com",   # Kaleidoscope
    "communityforce.com",
    "wizehive.com", "zengine.com",              # WizeHive / Zengine
    "fluxx.io",
    "slideroom.com",
    "reviewr.com",
    "grantinterface.com",                       # Foundant GLM
)

# Programmes run by the listing site itself: its own page is the official one, and the host's owner (by any of
# its names here) is their organiser. Anywhere else the same name stays an aggregator name: a hackathon merely
# listed on mlh.io is never MLH's (``is_unofficial_org(name, host)``).
_MLH_NAMES: Tuple[str, ...] = ("mlh", "major league hacking")
ORGANISER_RUN_OWNERS: Dict[str, Tuple[str, ...]] = {
    "fellowship.mlh.io": _MLH_NAMES, "ghw.mlh.io": _MLH_NAMES,
    "fellowship.mlh.com": _MLH_NAMES, "ghw.mlh.com": _MLH_NAMES,
}
ORGANISER_RUN_HOSTS: Tuple[str, ...] = tuple(ORGANISER_RUN_OWNERS)

AGGREGATOR_NAMES = frozenset({
    "unstop", "internshala", "devpost", "linkedin", "naukri", "indeed", "glassdoor",
    "wellfound", "angellist", "hackerearth", "devfolio", "dorahacks", "mlh",
    "major league hacking", "letsintern", "cutshort", "instahyre", "foundit",
    "monster", "ziprecruiter", "simplyhired", "handshake", "dare2compete",
    "hirect", "apna", "freshersworld", "youthall",
})

# Serving-exclusion reasons that come from this deterministic rule (counted in sync_d1's stats).
# Like every present-but-unserved row, its removal never counts toward a guard (core/removal_guard).
AGGREGATOR_ONLY, PLATFORM_ONLY = "aggregator_only", "platform_only"
RULE_WITHHELD_REASONS: Tuple[str, ...] = (AGGREGATOR_ONLY, PLATFORM_ONLY, no_read.SOURCE_TERMS)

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


def _norm_host(host: Any) -> str:
    host = str(host or "").strip().lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def is_aggregator_host(host: Any) -> bool:
    """True for an aggregator / job-board host or any of its subdomains (organiser-run hosts excepted)."""
    host = _norm_host(host)
    if not host or _matches(host, ORGANISER_RUN_HOSTS):
        return False
    return _matches(host, AGGREGATOR_HOSTS)


def is_platform_host(host: Any) -> bool:
    """True for an application-platform host or any of its subdomains (``bgsu.academicworks.com``)."""
    host = _norm_host(host)
    return bool(host) and _matches(host, PLATFORM_HOSTS)


def is_platform_url(url: Any) -> bool:
    return is_platform_host(host_of(url))


def is_official_url(url: Any) -> bool:
    """A link that can be an opportunity's official page: neither an aggregator nor a platform."""
    host = host_of(url)
    return not (is_aggregator_host(host) or is_platform_host(host))


def is_aggregator_url(url: Any) -> bool:
    return is_aggregator_host(host_of(url))


def _name_key(name: Any) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", str(name or "").lower()).strip()


def is_aggregator_name(name: Any) -> bool:
    """True when an organisation name is an aggregator / job board (``Unstop``, ``Major League Hacking``)."""
    key = _name_key(name)
    return bool(key) and key in AGGREGATOR_NAMES


def owns_host(name: Any, host: Any) -> bool:
    """``name`` is the owner of organiser-run ``host`` (or of the organiser-run host a URL is on):
    "Major League Hacking" on ``fellowship.mlh.com``. False on every other host."""
    host = host_of(host)
    key = _name_key(name)
    return bool(key and host) and any(
        key in names for h, names in ORGANISER_RUN_OWNERS.items() if host == h or host.endswith("." + h))


def is_unofficial_org(name: Any, host: Any = "") -> bool:
    """An organisation name that is an aggregator / job board, or just a platform host
    (``montana.academicworks.com``): never shown as the organiser. ``host`` is the official page's host (or
    URL) of the row being named: on an organiser-run host its owner's name is the organiser (``owns_host``)."""
    if is_platform_host(name):
        return True
    return is_aggregator_name(name) and not owns_host(name, host)


def row_links(row: dict) -> List[str]:
    """Every link stored on a raw lake row (``LINK_KEYS`` order)."""
    return [str(row[k]).strip() for k in LINK_KEYS if isinstance(row.get(k), str) and row[k].strip()]


def withheld_reason(row: dict) -> Optional[str]:
    """Why a row with links has no official source, else None: ``aggregator_only`` when every link
    is an aggregator; ``platform_only`` when every link is an aggregator or platform link and at
    least one is a platform; ``source_terms`` when its official page is on a site we do not read
    (``core.no_read``). Such a row is not served (it stays in the lake untouched)."""
    if no_read.stopped(row.get("official_url") or row.get("url")):
        return no_read.SOURCE_TERMS
    links = row_links(row)
    if not links or any(is_official_url(u) for u in links) or university_portals.own_award_urls(row, links):
        return None
    return AGGREGATOR_ONLY if all(is_aggregator_url(u) for u in links) else PLATFORM_ONLY


def aggregator_only(row: dict) -> bool:
    """The row has links and every one is an aggregator: no official source, so it is not served."""
    return withheld_reason(row) == AGGREGATOR_ONLY


def platform_only(row: dict) -> bool:
    """The row's links are platform (or platform + aggregator) links only: no official source."""
    return withheld_reason(row) == PLATFORM_ONLY


def is_official_link(row: dict, url: Any) -> bool:
    """``url`` can be this row's official page: an official URL, or its own university portal award page."""
    return is_official_url(url) or (isinstance(url, str) and url.strip() in university_portals.own_award_urls(row, [url]))


def row_official_first(row: dict, url: Optional[str], apply_url: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """``official_first`` for one lake row: its other links are ``row_links`` and its own university portal award
    page (``university_portals.own_award_urls``) counts as official."""
    links = row_links(row)
    return official_first(url, apply_url, links, university_portals.own_award_urls(row, links + [url, apply_url]))


def official_first(url: Optional[str], apply_url: Optional[str],
                   others: Iterable[Any] = (), official: Iterable[str] = ()) -> Tuple[Optional[str], Optional[str]]:
    """Serving rule for ``url`` / ``apply_url``: never an aggregator; ``url`` never a platform.

    An aggregator or platform ``url`` is replaced by the first official link among ``apply_url``
    and ``others`` (the row's other links). ``apply_url`` may be a platform link (the organiser's
    application portal); an aggregator ``apply_url`` falls back to a platform ``url`` that was
    replaced, else to the official ``url``. ``(None, None)`` when the row has no official link at
    all (aggregator-only or platform-only). ``official``: platform links that are official for this row
    (``row_official_first``)."""
    official = frozenset(official)
    links = [u.strip() for u in (url, apply_url, *others) if isinstance(u, str) and u.strip()]
    pool = [u for u in links if is_official_url(u) or u in official]
    if not pool:
        return None, None
    url = url.strip() if isinstance(url, str) else ""
    apply_url = apply_url.strip() if isinstance(apply_url, str) else ""
    new_url = url if url in pool else pool[0]
    if apply_url and not is_aggregator_url(apply_url):
        new_apply = apply_url
    elif is_platform_url(url) and url not in official:
        new_apply = url
    else:
        new_apply = new_url
    return new_url, new_apply
