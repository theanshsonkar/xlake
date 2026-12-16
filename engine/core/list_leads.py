"""Official structured lists as programme leads: pure logic (no I/O).

Some organisations publish one official LIST that names many programmes, each with its own page: the DAAD
scholarship database, the Erasmus Mundus Joint Master catalogue. A list entry is a lead: it names a programme and
the page that belongs to it. It carries no status and no date we may serve. Each lead becomes a generated seed
(``seed_origin`` ``daad_database`` / ``emjm_catalogue``); the category collector then reads the programme's own page
and decides open / closed / unverified from the page's own words. ``pipeline/list_leads`` does the fetching and
writes the seeds; this module only parses and judges, so it is tested offline from small fixtures.

Truth rules kept here:
  - The seed link is the organiser's own page (the DAAD entry's "Weblink", the catalogue's programme site). A DAAD
    programme the DAAD funds itself links its own database page. A list host (daad.de, the EC) is never the link
    of another organiser's programme, and an aggregator link or a bare homepage is never a seed.
  - Only the programme name, the organiser's name and the link are kept. Contact blocks (addresses, e-mails,
    phones) are never read into a lead.
  - A read that returns nothing, or far fewer leads than the last good read, is a failed read (``drop_is_sharp``).
"""

from __future__ import annotations

import html as html_module
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from core import aggregators

SEED_ORIGIN_DAAD = "daad_database"
SEED_ORIGIN_EMJM = "emjm_catalogue"

DAAD_BASE = "https://www2.daad.de"
DAAD_DATA_URL = DAAD_BASE + "/bundles/daadstipendiendatenbanklsh/data/a/js/{}.js"
DAAD_DETAIL_URL = (DAAD_BASE + "/deutschland/stipendium/datenbank/en/21148-scholarship-database/"
                   "?status=&origin=&subjectGrps=&daad=&intention=&q=&page=1&lang=en&sd=1&detail={}")
# The URL a DAAD-funded programme's seed carries: the database page of that programme (no search state).
DAAD_OWN_PAGE = DAAD_BASE + "/deutschland/stipendium/datenbank/en/21148-scholarship-database/?detail={}"
EMJM_CATALOGUE_URL = "https://www.eacea.ec.europa.eu/scholarships/erasmus-mundus-catalogue_en"

# DAAD database codes (persStatus / persIntentions).
STATUS_UNDERGRAD, STATUS_POSTDOC, STATUS_GRADUATE, STATUS_PHD, STATUS_FACULTY = 1, 2, 3, 4, 5
INTENT_STUDY, INTENT_RESEARCH = 1, 2
STUDENT_STATUSES = (STATUS_UNDERGRAD, STATUS_GRADUATE, STATUS_PHD)
DAAD_ORGANISER = "DAAD (German Academic Exchange Service)"
MAX_NAME = 150
_TRACKING = re.compile(r"^(utm_|mtm_|pk_|fbclid$|gclid$|mc_)", re.I)
# Hosts of the lists themselves: an entry whose link is the list's own site is not another organiser's page.
LIST_HOSTS = ("daad.de", "ec.europa.eu")


# --------------------------------------------------------------------------- shared helpers
def _text(value: Any) -> str:
    return " ".join(html_module.unescape(str(value or "")).split())


def _host(url: str) -> str:
    host = (urlsplit(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def clean_link(value: Any) -> Optional[str]:
    """An http(s) link without tracking parameters or a fragment; None when it is not a usable link."""
    url = html_module.unescape(str(value or "")).strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or "%" in parts.hostname:
        return None
    query = "&".join(p for p in parts.query.split("&") if p and not _TRACKING.match(p.split("=")[0]))
    return parts._replace(query=query, fragment="").geturl()


def is_bare_homepage(url: str) -> bool:
    """Only a site's front page (no path, or one language segment): a page about the organiser, not a programme."""
    parts = urlsplit(url)
    path = parts.path.strip("/")
    return not parts.query and (not path or re.fullmatch(r"[a-z]{2}(?:[-_][a-z]{2})?", path, re.I) is not None)


def link_problem(url: Optional[str], homepage_ok: bool = False) -> Optional[str]:
    """Why a lead's link cannot be a seed, or None. ``homepage_ok``: the list's entries are programmes with a site of
    their own (a catalogue of joint masters), so a front page is the programme's page."""
    if not url:
        return "no_link"
    if aggregators.is_aggregator_url(url):
        return "aggregator"
    if is_bare_homepage(url) and not homepage_ok:
        return "bare_homepage"
    return None


def url_key(url: str) -> str:
    """Identity of a page for coverage checks: host (no www) and path, without the query (as the collectors do)."""
    parts = urlsplit(url or "")
    return _host(url) + (parts.path.rstrip("/") or "/")


def slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")


def drop_is_sharp(previous: int, fresh: int, ratio: float = 0.5) -> bool:
    """A read of 0 leads, or one that lost more than ``ratio`` of the last good read, is a failed read."""
    if fresh <= 0:
        return True
    return previous > 0 and fresh < previous * (1 - ratio)


# --------------------------------------------------------------------------- Erasmus Mundus catalogue
_CARD = re.compile(
    r'<div class="ecl-content-block__title"><a\s+href="(?P<url>[^"]+)"[^>]*>\s*'
    r'<span\s+class="ecl-link__label">(?P<title>[^<]+)</span>.*?<p>(?P<desc>[^<]*)<br\s*/?>\s*'
    r'(?:<a href="[^"]*?/projects/search/details/(?P<project>[\w-]+)")?', re.S)
_PAGE_PARAM = re.compile(r'href="\?page=(\d+)"')


def emjm_last_page(html: str) -> int:
    """Highest ``?page=N`` the catalogue links to (pages count from 0); 0 when it links none."""
    return max([int(n) for n in _PAGE_PARAM.findall(html or "")] or [0])


def parse_emjm_catalogue(html: str) -> List[Dict[str, Any]]:
    """Leads of one catalogue page: ``{key, name, acronym, url}`` per programme card."""
    leads = []
    for chunk in (html or "").split("<article")[1:]:
        match = _CARD.search(chunk)
        if not match:
            continue
        acronym = _text(match.group("desc")).split(" -")[0].split(" - ")[0].strip()
        title = _text(match.group("title"))
        url = clean_link(match.group("url"))
        if title and url:
            leads.append({"key": "emjm-" + (match.group("project") or slug(title)).lower(), "name": title[:MAX_NAME],
                          "acronym": acronym if 1 < len(acronym) <= 30 else "", "url": url})
    return leads


def emjm_seed(lead: Dict[str, Any]) -> Dict[str, Any]:
    label = "{} ({})".format(lead["name"], lead["acronym"]) if lead["acronym"] else lead["name"]
    return {
        "source_id": "scholarships-list-" + lead["key"], "programme_id": "scholarships-list-" + lead["key"],
        "programme_name": "Erasmus Mundus scholarships: " + label,
        "organizer": "{} (Erasmus Mundus Joint Master, European Commission)".format(
            (lead["acronym"] + " consortium") if lead["acronym"] else "Programme consortium"),
        "official_url": lead["url"], "allowed_path_hints": [urlsplit(lead["url"]).path.strip("/")],
        "check_cadence": "monthly", "region_hint": "Europe", "seed_origin": SEED_ORIGIN_EMJM,
        "source_kind": "official", "discovered_from": "emjm_catalogue:" + lead["key"].split("-", 1)[1],
    }


# --------------------------------------------------------------------------- DAAD scholarship database
def parse_taffy(js: str) -> List[Dict[str, Any]]:
    """The array inside ``var x = TAFFY([...]);`` of a DAAD database data file ([] when it is not one)."""
    start = (js or "").find("TAFFY(")
    if start < 0:
        return []
    begin = js.find("[", start)
    try:
        data, _end = json.JSONDecoder().raw_decode(js[begin:])
    except (ValueError, TypeError):
        return []
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def daad_entries(js: str) -> List[Dict[str, Any]]:
    """Database entries as ``{id, name, daad, status, intentions, origin}``; ``id`` is the programme id of the
    detail page. The long descriptions and country lists in the file are not kept."""
    entries = []
    for row in parse_taffy(js):
        name = _text(row.get("nameEn") or row.get("programmnameEn"))
        pid = row.get("sapProgid")
        if not (name and isinstance(pid, int)):
            continue
        entries.append({"id": str(pid), "name": name, "daad": bool(row.get("isDaad")),
                        "status": [s for s in row.get("status") or [] if isinstance(s, int)],
                        "intentions": [i for i in row.get("intentions") or [] if isinstance(i, int)],
                        "origin": row.get("origin") if isinstance(row.get("origin"), list) else []})
    return entries


def india_origin_id(origin_js: str) -> Optional[int]:
    for row in parse_taffy(origin_js):
        if row.get("nameEn") == "India" and isinstance(row.get("id"), int):
            return row["id"]
    return None


_WEBLINK = re.compile(r'<a\s+href="([^"]+)"[^>]*>\s*Weblink\s*</a>', re.I)
_CONTACT_ORG = re.compile(r"<h3>\s*Contact\s*</h3>\s*<p>\s*(.*?)<br", re.S | re.I)


def parse_daad_detail(html: str) -> Dict[str, Optional[str]]:
    """``{weblink, contact_org}`` of one database page: the organiser's link and the first line of the contact block
    (the organisation's name). The rest of the contact block (address, e-mail, phone) is never read."""
    start = (html or "").find('id="ifa-stipendien-detail"')
    segment = html[start:] if start >= 0 else ""
    link = _WEBLINK.search(segment)
    org = _CONTACT_ORG.search(segment)
    return {"weblink": clean_link(link.group(1)) if link else None,
            "contact_org": _text(re.sub(r"<[^>]+>", " ", org.group(1))) if org else None}


def daad_route(entry: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """(category, reason). Programmes for students (undergraduate, graduate, PhD) that fund study or research:
    study -> scholarships, research or doctorate -> fellowships. Postdoc- and faculty-only programmes, language
    courses, internships and teaching are not this list's job here (reason says why)."""
    if re.search(r"important information", entry["name"], re.I):
        return None, "not_a_programme"
    if not set(entry["status"]) & set(STUDENT_STATUSES):
        return None, "not_for_students"
    if INTENT_STUDY in entry["intentions"]:
        return "scholarships", "ok"
    if INTENT_RESEARCH in entry["intentions"]:
        return "fellowships", "ok"
    return None, "other_purpose"


def daad_organiser(entry: Dict[str, Any], detail: Optional[Dict[str, Optional[str]]]) -> str:
    """The funder's name: the part of the programme name before the colon ("Gerda Henkel Foundation: Research
    Scholarships"), else the contact block's first line when it reads as a name, else the DAAD."""
    if entry["daad"]:
        return DAAD_ORGANISER
    head, sep, _rest = entry["name"].partition(": ")
    if sep and 2 < len(head) <= 90:
        return head
    org = (detail or {}).get("contact_org") or ""
    return org if org and not re.search(r"\d", org) and len(org) <= 90 else DAAD_ORGANISER


def daad_url(entry: Dict[str, Any], detail: Optional[Dict[str, Optional[str]]]) -> Optional[str]:
    """The seed link: the database page for a DAAD-funded programme, else the organiser's own Weblink (never the
    DAAD's own site: a Weblink on a list host is another page of the DAAD, not the funder's)."""
    if entry["daad"]:
        return DAAD_OWN_PAGE.format(entry["id"])
    link = (detail or {}).get("weblink")
    return link if link and not any(_host(link) == h or _host(link).endswith("." + h) for h in LIST_HOSTS) else None


def daad_seed(entry: Dict[str, Any], category: str, url: str, organiser: str) -> Dict[str, Any]:
    return {
        "source_id": "{}-list-daad-{}".format(category, entry["id"]),
        "programme_id": "{}-list-daad-{}".format(category, entry["id"]),
        "programme_name": entry["name"][:MAX_NAME], "organizer": organiser[:MAX_NAME], "official_url": url,
        "allowed_path_hints": [urlsplit(url).path.strip("/")], "check_cadence": "monthly",
        "region_hint": "Global", "seed_origin": SEED_ORIGIN_DAAD, "source_kind": "official",
        "discovered_from": "daad_database:" + entry["id"],
    }


def daad_seeds(entries: Iterable[Dict[str, Any]], details: Dict[str, Dict[str, Optional[str]]]
               ) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """Seeds per category and a count of every reason an entry was left out. Entries are taken in id order; a
    second entry that shares a link with an earlier one is the same page and is left out (``same_page``)."""
    seeds: Dict[str, List[Dict[str, Any]]] = {}
    skipped: Dict[str, int] = {}
    taken = set()

    def skip(why: str) -> None:
        skipped[why] = skipped.get(why, 0) + 1
    for entry in sorted(entries, key=lambda e: int(e["id"])):
        category, why = daad_route(entry)
        if not category:
            skip(why)
            continue
        detail = details.get(entry["id"])
        if not entry["daad"] and detail is None:
            skip("detail_unread")
            continue
        url = daad_url(entry, detail)
        problem = link_problem(url) if not entry["daad"] else None
        if problem:
            skip(problem)
            continue
        key = url_key(url) if not entry["daad"] else url
        if key in taken:
            skip("same_page")
            continue
        taken.add(key)
        seeds.setdefault(category, []).append(daad_seed(entry, category, url, daad_organiser(entry, detail)))
    return seeds, skipped


# --------------------------------------------------------------------------- coverage
def uncovered(seeds: Iterable[Dict[str, Any]], known_urls: Iterable[str]) -> Tuple[List[Dict[str, Any]], int]:
    """Seeds whose page no other seed reads yet, and how many were already covered. A page is the same page by host
    and path (the collectors' identity); a DAAD database page differs only by its ``detail`` query, so it is the
    same page only with the same query."""
    known = list(known_urls)
    keys = {url_key(u) for u in known if u and "?detail=" not in u}
    exact = {u for u in known if u and "?detail=" in u}
    fresh = []
    for seed in seeds:
        url = seed["official_url"]
        if (url in exact) if "?detail=" in url else (url_key(url) in keys):
            continue
        fresh.append(seed)
    return fresh, len(list(seeds)) - len(fresh)
