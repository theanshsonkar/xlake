"""A university's own scholarship portal on a hosted platform: the one rule (pure, no network I/O).

Owner decision 2026-12-20: a university's own scholarship portal (AcademicWorks and similar platforms) is official
for THAT university's own awards. Awards from other organisers listed there stay discovery-only. Awards limited to
the university's own students are labelled with a ``scope`` (``core.audience``) so they can be ranked after
programmes open to everyone. Everywhere else the 12-13 platform rule stands (``core.aggregators``: a platform link
is an apply link only; a row with only platform links is ``platform_only``).

Two tables, no per-university code:
  * ``PLATFORMS``: one entry per platform: how its public list of the tenant's OWN awards is read (rules for
    ``core.listing_reader``, its pagination), the path of one award's page, and the path of the platform's
    separate list of other organisers' awards (``external_path``: never read as the university's own).
  * ``data/university_portals.json``: the confirmed portals. Each names its platform, its host, the university as
    the portal or the university's own site states it (``stated`` + ``stated_url``, verbatim), and the
    university page that links to the portal (``evidence_url``). A tenant is never mapped to a university by
    guessing from its host name: an entry is hand-listed from those pages.

The rule (``own_award_urls``): a platform link on a row is the official page only when the row was read from a
confirmed portal's own-awards list (its ``listing_id`` is that portal's, written by
``categories.official_listings``), the link is on that portal's host and it is one award's page. AcademicWorks
gives external awards the same ``/opportunities/<id>`` page shape, so the URL alone never proves an award is the
university's: only the list it was read from does. A hub seed or any other row with the same link stays
``platform_only``. The organiser is the university (the registry's name), never the platform host.

Scope (``award_scope``): an award on a university's own portal is for that university's students by default
(``institution_students``); one whose list text names incoming / entering students is ``institution_entrants``.
"""
from __future__ import annotations

import copy
import json
import os
import re
from functools import lru_cache
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from core import audience

REGISTRY_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "data", "university_portals.json")
SOURCE_MECHANISM = "university_portal"
# Owner decision 2026-12-20: the portals are not read and the awards read from them are not served (they are for the
# university's current students). One switch: ``listing_specs`` is empty and ``served_source`` is false for their
# rows (``publish_supabase.single_institution``) while it is off.
ENABLED = False
DEFAULT_MAX_PAGES = 40  # list pages read per portal per run (50 awards a page on AcademicWorks)
DEFAULT_CADENCE = "weekly"  # a full list re-read per week keeps Turso touches small (see the module of the reader)

# --------------------------------------------------------------------------- platforms
# ``listing``: the ``core.listing_reader`` rules of the platform's own-awards list (row, fields, pagination).
# ``award_path``: one award's page. ``own_path`` / ``external_path``: the lists of the tenant's own awards and of
# other organisers' awards. A portal entry's list URL must be the platform's own-awards list.
PLATFORMS: Dict[str, Dict[str, Any]] = {
    "academicworks": {
        "domain": "academicworks.com",
        "own_path": "/opportunities",
        "external_path": "/opportunities/external",
        "award_path": r"^/opportunities/\d+/?$",
        "listing": {
            "row": {"tag": "tr", "within": {"tag": "table", "class": ["striped-table"]}},
            "fields": {
                "name": {"tag": "a"},
                "deadline": {"tag": "span", "class": ["clr", "block"], "label_before": "Deadline"},
                "amount": {"tag": "td", "class": ["strong", "h4"]},
                "scheme_link": {"first_link": True},
            },
            "pagination": {"page_url": "/?page={n}", "count_regex": r"data-direct-url=\"/\?page=(\d+)\""},
            "date_order": "mdy",
            "min_rows": 20,
            "max_drop": 0.5,
        },
    },
}

_REQUIRED = ("platform", "host", "university", "stated", "stated_url", "evidence_url", "country", "region")


def _host(url: Any) -> str:
    text = str(url or "").strip()
    try:
        host = (urlsplit(text if "://" in text else "//" + text).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def validate_registry(data: Any) -> List[Dict[str, Any]]:
    """The portals of a registry document, each checked; raises ValueError on a bad entry."""
    if not isinstance(data, list):
        raise ValueError("university portals registry must be a JSON array")
    seen = set()
    for entry in data:
        missing = [k for k in _REQUIRED if not entry.get(k)]
        if missing:
            raise ValueError("portal {}: missing {}".format(entry.get("host"), ", ".join(missing)))
        platform = PLATFORMS.get(entry["platform"])
        if platform is None:
            raise ValueError("portal {}: unknown platform {}".format(entry["host"], entry["platform"]))
        host = _host(entry["host"])
        if host != entry["host"] or not host.endswith("." + platform["domain"]):
            raise ValueError("portal {}: not a tenant host of {}".format(entry["host"], platform["domain"]))
        if host in seen:
            raise ValueError("portal {}: listed twice".format(host))
        for key in ("stated_url", "evidence_url"):
            if urlsplit(entry[key]).scheme not in ("http", "https"):
                raise ValueError("portal {}: {} must be a web link".format(host, key))
        seen.add(host)
    return data


@lru_cache(maxsize=4)
def _load(path: str) -> Tuple[Dict[str, Any], ...]:
    try:
        with open(path, encoding="utf-8") as handle:
            return tuple(validate_registry(json.load(handle)))
    except FileNotFoundError:
        return ()


def portals(path: Optional[str] = None) -> Tuple[Dict[str, Any], ...]:
    """The confirmed portals (``data/university_portals.json``)."""
    return _load(path or REGISTRY_PATH)


def listing_id(entry: Dict[str, Any]) -> str:
    return "portal-" + _slug(entry["host"].split(".")[0] + "-" + entry["platform"])


def listing_spec(entry: Dict[str, Any], category: str = "scholarship") -> Dict[str, Any]:
    """One confirmed portal as a ``categories.official_listings`` spec: the platform's list rules plus the
    portal's own facts. The list URL is always the platform's own-awards list, never its external list."""
    platform = PLATFORMS[entry["platform"]]
    spec = copy.deepcopy(platform["listing"])
    spec.update({
        "listing_id": listing_id(entry),
        "category": category,
        "official_url": "https://{}{}".format(entry["host"], platform["own_path"]),
        "organiser": entry["university"],
        "organiser_quote": entry["stated"],
        "organiser_url": entry["stated_url"],
        "region_hint": entry["region"],
        "check_cadence": entry.get("check_cadence") or DEFAULT_CADENCE,
        "id_prefix": "{}-{}".format(category, listing_id(entry)),
        "max_pages": int(entry.get("max_pages") or DEFAULT_MAX_PAGES),
        "platform": entry["platform"],
        "university_portal": entry["host"],
        "note": "{} own awards on its {} portal (evidence: {})".format(
            entry["university"], entry["platform"], entry["evidence_url"]),
    })
    return spec


def listing_specs(category: str = "scholarship", path: Optional[str] = None) -> Tuple[Dict[str, Any], ...]:
    """The confirmed portals as listing specs. None while the portals are off (``ENABLED``): not read at all. Their
    rows already in the lake keep their last state and are unserved (``served_source``)."""
    if not ENABLED:
        return ()
    return tuple(listing_spec(e, category) for e in portals(path))


def served_source(row: Dict[str, Any]) -> bool:
    """False for a row read from a university portal while the portals are off (``ENABLED``), whatever its scope."""
    return ENABLED or row.get("source_mechanism") != SOURCE_MECHANISM


def portal_of_host(host: Any, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    host = _host(host)
    return next((e for e in portals(path) if e["host"] == host), None) if host else None


def is_award_url(url: Any, entry: Dict[str, Any]) -> bool:
    """``url`` is one award's page on this portal (not a list, sign-in or external list page)."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if _host(url) != entry["host"] or parts.scheme not in ("http", "https"):
        return False
    return bool(re.match(PLATFORMS[entry["platform"]]["award_path"], parts.path or ""))


def own_award_urls(row: Dict[str, Any], links: Iterable[Any] = (), path: Optional[str] = None) -> FrozenSet[str]:
    """The platform links of ``row`` (or ``links``) that are its official page under the rule: the row was read
    from a confirmed portal's own-awards list and the link is one award's page on that portal. Empty for every
    other row (hub seeds, external awards, rows whose portal was removed from the registry)."""
    if not isinstance(row, dict):
        return frozenset()
    lid = row.get("listing_id")
    if not lid or row.get("source_mechanism") != SOURCE_MECHANISM:
        return frozenset()
    entry = next((e for e in portals(path) if listing_id(e) == lid), None)
    if entry is None:
        return frozenset()
    pool = list(links) or [row.get(k) for k in ("url", "official_url", "apply_url", "application_url")]
    return frozenset(u.strip() for u in pool if isinstance(u, str) and is_award_url(u.strip(), entry))


def award_scope(name: str, text: str) -> str:
    """Who may apply to an award on a university's own portal: its entrants when the list text names incoming
    or entering students (``award_db.incoming_verdict``), else the university's own students."""
    from core import award_db
    incoming, _rule, _quote = award_db.incoming_verdict(name or "", text or "")
    return audience.SCOPE_INSTITUTION_ENTRANTS if incoming else audience.SCOPE_INSTITUTION_STUDENTS
