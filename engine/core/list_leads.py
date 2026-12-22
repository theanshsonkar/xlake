"""Official structured lists as programme leads: pure logic (no I/O).

Some organisations publish one official LIST that names many programmes, each with its own page: the DAAD
scholarship database, the Erasmus Mundus Joint Master catalogue, Campus France's CampusBourses directory. A list
entry is a lead: it names a programme and the page that belongs to it. It carries no status and no date we may
serve. Each lead becomes a generated seed (``seed_origin`` ``daad_database`` / ``emjm_catalogue`` /
``campusbourses``); the category collector then reads the programme's own page
and decides open / closed / unverified from the page's own words. ``pipeline/list_leads`` does the fetching and
writes the seeds; this module only parses and judges, so it is tested offline from small fixtures.

Truth rules kept here:
  - The seed link is the organiser's own page (the DAAD entry's "Weblink", the catalogue's programme site, the
    CampusBourses entry's web links). A DAAD programme the DAAD funds itself links its own database page. A list
    host (daad.de, the EC, the CampusBourses directory) is never the link of another organiser's programme, and an
    aggregator link, a bare homepage, a login page or a form is never a seed.
  - Only the programme name, the organiser's name and the link are kept. Contact blocks (addresses, e-mails,
    phones) are never read into a lead.
  - A read that returns nothing, or far fewer leads than the last good read, is a failed read (``drop_is_sharp``).
"""

from __future__ import annotations

import html as html_module
import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from core import aggregators, audience, seed_filters
from core.url_clean import clean_url as strip_trailing_junk

SEED_ORIGIN_DAAD = "daad_database"
SEED_ORIGIN_EMJM = "emjm_catalogue"
SEED_ORIGIN_CAMPUSBOURSES = "campusbourses"

DAAD_BASE = "https://www2.daad.de"
DAAD_DATA_URL = DAAD_BASE + "/bundles/daadstipendiendatenbanklsh/data/a/js/{}.js"
DAAD_DETAIL_URL = (DAAD_BASE + "/deutschland/stipendium/datenbank/en/21148-scholarship-database/"
                   "?status=&origin=&subjectGrps=&daad=&intention=&q=&page=1&lang=en&sd=1&detail={}")
# The URL a DAAD-funded programme's seed carries: the database page of that programme (no search state).
DAAD_OWN_PAGE = DAAD_BASE + "/deutschland/stipendium/datenbank/en/21148-scholarship-database/?detail={}"
EMJM_CATALOGUE_URL = "https://www.eacea.ec.europa.eu/scholarships/erasmus-mundus-catalogue_en"
# Campus France's scholarship directory (campusbourses.campusfrance.org) is an app over this public JSON API:
# one list of every programme, one record per programme with up to three web links of its organisers.
CAMPUSBOURSES_API = "https://bourses-api.campusfrance.org/"
CAMPUSBOURSES_LIST_URL = CAMPUSBOURSES_API + "sgetgrants/en"
CAMPUSBOURSES_DETAIL_URL = CAMPUSBOURSES_API + "sgetgrant/{}/en"

# DAAD database codes (persStatus / persIntentions).
STATUS_UNDERGRAD, STATUS_POSTDOC, STATUS_GRADUATE, STATUS_PHD, STATUS_FACULTY = 1, 2, 3, 4, 5
INTENT_STUDY, INTENT_RESEARCH = 1, 2
# Each list's applicant codes as the shared audience kinds (core.audience): a programme is kept when one of its codes
# is a kind serving shows (students and postdocs since 2026-12-19; faculty stay hidden).
DAAD_STATUS_KINDS = {STATUS_UNDERGRAD: audience.STUDENT, STATUS_GRADUATE: audience.STUDENT,
                     STATUS_PHD: audience.STUDENT, STATUS_POSTDOC: audience.POSTDOC, STATUS_FACULTY: audience.FACULTY}
DAAD_ORGANISER = "DAAD (German Academic Exchange Service)"
MAX_NAME = 150
_TRACKING = re.compile(r"^(utm_|mtm_|pk_|fbclid$|gclid$|mc_|_gl$|_ga$)", re.I)
# Hosts of the lists themselves: an entry whose link is the list's own site is not another organiser's page.
LIST_HOSTS = ("daad.de", "ec.europa.eu")
# CampusBourses links to other lists too (the DAAD database, EC pages); its own directory is never a programme page.
# www.campusfrance.org stays allowed: Campus France runs some programmes itself (Eiffel, PROCOPE).
CAMPUSBOURSES_LIST_HOSTS = LIST_HOSTS + ("campusbourses.campusfrance.org", "bourses-api.campusfrance.org")
# A sign-in, an application portal or a survey form is where one applies, not the page that describes the programme.
NOT_A_PROGRAMME_PAGE = re.compile(
    r"log-?in|sign-?in|/candidature|/apply/?$|sondage|enquete|survey|/forms?/|\bforms?\.", re.I)

# A list sometimes links the hosting provider's private copy of an organiser's site (its robots.txt refuses every
# reader). Copy -> the organiser's public site with the same paths, each pair opened by hand (2026-12-22).
PRIVATE_COPY_HOSTS = {"stage-carlsbergfondet.euwest01.umbraco.io": "www.carlsbergfondet.dk"}


# --------------------------------------------------------------------------- shared helpers
def _text(value: Any) -> str:
    return " ".join(html_module.unescape(str(value or "")).split())


def _host(url: str) -> str:
    host = (urlsplit(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def clean_link(value: Any) -> Optional[str]:
    """An http(s) link without tracking parameters, a fragment or trailing punctuation; None when it is not a
    usable link. A private copy of a site (``PRIVATE_COPY_HOSTS``) becomes the public one."""
    url = html_module.unescape(str(value or "")).strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or "%" in parts.hostname:
        return None
    parts = parts._replace(netloc=PRIVATE_COPY_HOSTS.get(parts.hostname, parts.netloc))
    query = "&".join(p for p in parts.query.split("&") if p and not _TRACKING.match(p.split("=")[0]))
    return strip_trailing_junk(parts._replace(query=query, fragment="").geturl()) or None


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


def on_hosts(url: str, hosts: Iterable[str]) -> bool:
    host = _host(url)
    return any(host == h or host.endswith("." + h) for h in hosts)


def url_key(url: str) -> str:
    """Identity of a page for coverage checks: host (no www) and path, without the query (as the collectors do)."""
    parts = urlsplit(url or "")
    return _host(url) + (parts.path.rstrip("/") or "/")


def slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")


def page_identity(url: str) -> str:
    """The key two seeds share when they read the same page: host and path; a DAAD database page differs only by its
    ``detail`` query, so for it the whole link is the key."""
    return url if "?detail=" in url else url_key(url)


def build_seeds(entries: Iterable[Dict[str, Any]], route: Callable[[Dict[str, Any]], Tuple[Optional[str], str]],
                resolve: Callable[[Dict[str, Any], str], Tuple[Optional[Dict[str, Any]], str]]
                ) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """Seeds per category and a count of every reason an entry was left out, for any list. ``route`` gives an
    entry's category (or None and why); ``resolve`` gives its seed (or None and why). Entries are taken in id order;
    a later entry whose page an earlier seed already reads is left out (``same_page``)."""
    seeds: Dict[str, List[Dict[str, Any]]] = {}
    skipped: Dict[str, int] = {}
    taken = set()
    for entry in sorted(entries, key=lambda e: int(e["id"])):
        category, why = route(entry)
        seed = None
        if category:
            seed, why = resolve(entry, category)
        if seed is not None:
            # The shared seed gate: a name or link that names only a past cycle (stale_year), a news or list
            # page, never becomes a seed, whichever list it came from.
            rejected = seed_filters._merge_seed_filter_reason(category, seed.get("programme_name"), seed["official_url"])
            if rejected:
                seed, why = None, rejected
        if seed is not None:
            key = page_identity(seed["official_url"])
            if key in taken:
                seed, why = None, "same_page"
            else:
                taken.add(key)
        if seed is None:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        seeds.setdefault(category, []).append(seed)
    return seeds, skipped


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
    study -> scholarships, research or doctorate -> fellowships. Postdoc programmes are kept (2026-12-19);
    faculty-only programmes (``core.audience``), language courses, internships and teaching are not this list's job
    here (reason says why)."""
    if re.search(r"important information", entry["name"], re.I):
        return None, "not_a_programme"
    if not served_codes(entry["status"], DAAD_STATUS_KINDS):
        return None, "audience_faculty"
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
    return link if link and not on_hosts(link, LIST_HOSTS) else None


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
    """Seeds per category and a count of every reason an entry was left out (``build_seeds``)."""
    def resolve(entry: Dict[str, Any], category: str) -> Tuple[Optional[Dict[str, Any]], str]:
        detail = details.get(entry["id"])
        if not entry["daad"] and detail is None:
            return None, "detail_unread"
        url = daad_url(entry, detail)
        problem = link_problem(url) if not entry["daad"] else None
        if problem:
            return None, problem
        return daad_seed(entry, category, url, daad_organiser(entry, detail)), "ok"
    return build_seeds(entries, daad_route, resolve)


# --------------------------------------------------------------------------- Campus France CampusBourses
# Directory codes (the app's own lists): grant types and study levels.
CB_TYPE_STUDY, CB_TYPE_RESEARCH = 1, 2
CB_LEVEL_BACHELOR, CB_LEVEL_MASTER, CB_LEVEL_PHD, CB_LEVEL_POSTDOC = 1, 2, 3, 4
CB_LEVEL_KINDS = {CB_LEVEL_BACHELOR: audience.STUDENT, CB_LEVEL_MASTER: audience.STUDENT,
                  CB_LEVEL_PHD: audience.STUDENT, CB_LEVEL_POSTDOC: audience.POSTDOC}


def served_codes(codes: Iterable[Any], kinds: Dict[int, str]) -> bool:
    """One of a list entry's applicant codes is an audience kind serving shows (``core.audience.HIDDEN`` is not)."""
    return any(kinds.get(code) not in (None, *audience.HIDDEN) for code in codes)
_ORG_WORD = re.compile(
    r"universit|école|ecole|school|institut|embass|ambassad|foundation|fondation|fundaci|stiftung|ministr|minist[eè]re|"
    r"government|gouvernement|council|conseil|agency|agence|academ|college|collège|fonds|fund|campus france|daad|"
    r"centre|center|society|société|association|region|région|city of|ville de|bank|banque", re.I)


def _codes(value: Any) -> List[int]:
    return [int(x) for x in str(value or "").split(",") if x.strip().isdigit()]


def campusbourses_entries(text: str) -> List[Dict[str, Any]]:
    """Directory entries as ``{id, name, types, levels, updated}`` ([] when the text is not the list). The summary,
    dates and country lists in the list are not kept."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return []
    rows = data.get("programs") if isinstance(data, dict) else None
    entries = []
    for row in rows if isinstance(rows, list) else []:
        name = _text(row.get("title")) if isinstance(row, dict) else ""
        pid = row.get("bourseId") if isinstance(row, dict) else None
        if name and isinstance(pid, int):
            entries.append({"id": str(pid), "name": name, "types": _codes(row.get("typeListId")),
                            "levels": _codes(row.get("levelListId")), "updated": str(row.get("updatedAt") or "")})
    return entries


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def parse_campusbourses_detail(text: str) -> Optional[Dict[str, Any]]:
    """``{links: [[label, url], ...]}`` of one programme record: its web links in the directory's order, then the
    application link. Only labels and links are read; the contact block (names, e-mails, phones) never is. None when
    the text is not a programme record."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("op") != 1:
        return None
    links = []
    for label_key, url_key_ in (("web1", "url1"), ("web2", "url2"), ("web3", "url3"), ("", "inscriptionUrl")):
        url = clean_link(data.get(url_key_))
        if url:
            label = _text(data.get(label_key))[:MAX_NAME] if label_key else ""
            links.append(["" if _EMAIL.search(label) else label, url])
    return {"links": links}


def campusbourses_route(entry: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """(category, reason). Programmes for students (bachelor, master, PhD) and postdocs (2026-12-19): a study grant ->
    scholarships, a research grant -> fellowships. Internships, travel grants and fee waivers are left out."""
    if not served_codes(entry["levels"], CB_LEVEL_KINDS):
        return None, "no_served_level"
    if CB_TYPE_STUDY in entry["types"]:
        return "scholarships", "ok"
    if CB_TYPE_RESEARCH in entry["types"]:
        return "fellowships", "ok"
    return None, "other_purpose"


def campusbourses_link(detail: Optional[Dict[str, Any]]) -> Tuple[Optional[str], str, str]:
    """(url, label, reason): the first link that is an organiser's programme page. A link to a list (the directory,
    the DAAD database, an EC page), an aggregator, a bare homepage, a login page or a form is passed over."""
    reason = "no_link"
    for label, link in (detail or {}).get("links") or []:
        url = clean_link(link)  # records cached under older cleaning rules are cleaned again
        problem = link_problem(url)
        if not problem and on_hosts(url, CAMPUSBOURSES_LIST_HOSTS):
            problem = "list_host"
        if not problem and NOT_A_PROGRAMME_PAGE.search(urlsplit(url).netloc + urlsplit(url).path):
            problem = "form_or_login"
        if not problem:
            return url, label, "ok"
        reason = reason if reason != "no_link" else problem
    return None, "", reason


def campusbourses_organiser(entry: Dict[str, Any], label: str, detail: Optional[Dict[str, Any]]) -> str:
    """The organiser's name: the part of the title after its last " - " ("... - French Embassy in Israel") or a
    link label that reads as an organisation, else the chosen link's own label, else the title's tail; "" when
    none is a name (the seed then names the page's host)."""
    def plausible(text: str) -> bool:
        return bool(text) and 2 < len(text) <= 90 and "://" not in text and not text.startswith("(")
    head, sep, tail = entry["name"].rpartition(" - ")
    tail = tail.strip() if sep and head.strip() else ""
    labels = [label] + [l for l, _u in (detail or {}).get("links") or [] if l != label]
    for text in [tail] + labels:
        if plausible(text) and _ORG_WORD.search(text):
            return text
    return next((t for t in (label, tail) if plausible(t)), "")


def campusbourses_seed(entry: Dict[str, Any], category: str, url: str, organiser: str) -> Dict[str, Any]:
    return {
        "source_id": "{}-list-cb-{}".format(category, entry["id"]),
        "programme_id": "{}-list-cb-{}".format(category, entry["id"]),
        "programme_name": entry["name"][:MAX_NAME], "organizer": (organiser or _host(url))[:MAX_NAME],
        "official_url": url, "allowed_path_hints": [urlsplit(url).path.strip("/")], "check_cadence": "monthly",
        "region_hint": "Global", "seed_origin": SEED_ORIGIN_CAMPUSBOURSES, "source_kind": "official",
        "discovered_from": "campusbourses:" + entry["id"],
    }


def campusbourses_seeds(entries: Iterable[Dict[str, Any]], details: Dict[str, Dict[str, Any]]
                        ) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """Seeds per category and a count of every reason an entry was left out (``build_seeds``)."""
    def resolve(entry: Dict[str, Any], category: str) -> Tuple[Optional[Dict[str, Any]], str]:
        detail = details.get(entry["id"])
        if detail is None:
            return None, "detail_unread"
        url, label, why = campusbourses_link(detail)
        if not url:
            return None, why
        return campusbourses_seed(entry, category, url, campusbourses_organiser(entry, label, detail)), "ok"
    return build_seeds(entries, campusbourses_route, resolve)


# --------------------------------------------------------------------------- coverage
def uncovered(seeds: Iterable[Dict[str, Any]], known_urls: Iterable[str]) -> Tuple[List[Dict[str, Any]], int]:
    """Seeds whose page no other seed reads yet (``page_identity``), and how many were already covered."""
    seeds = list(seeds)
    known = {page_identity(u) for u in known_urls if u}
    fresh = [seed for seed in seeds if page_identity(seed["official_url"]) not in known]
    return fresh, len(seeds) - len(fresh)
