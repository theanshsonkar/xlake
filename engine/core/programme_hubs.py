"""Official programme hubs as startup and grant leads: pure logic (no I/O).

Tech organisers publish their own founder and funding programmes on one hub: a programmes page or a sitemap that
links one official page per programme (Google for Startups: every regional accelerator, academy and fund; a
research lab's academic programmes; an open-source fund's open calls). One reader covers them all, configured by a
small registry (``data/operations/programme_hubs.json``), never a crawler per site. Per hub the registry gives the
organiser, the category the programmes belong to (``startup_founder`` or ``grants``), the listing (a page or a
sitemap, read with the award-database listing rules: ``core.award_db.listing_pages`` / ``parse_listing``) and the
regex of programme links on it (field reference in ``validate_registry``).

Per programme page this module takes the programme's name from the page (its title or h1, as the registry orders
them; with ``brand`` set, a name that does not name the organiser is shown as "<brand>: <name>") and keeps only
pages that
  (a) are a programme one applies to (``programme_verdict``: the page speaks of applying, registering interest,
      eligibility or a call for proposals; a report, a recipients or winners list, a news or blog page is not), and
  (b) are tech (``core.tech_field.tech_evidence`` on the name, the organiser and the page's own text: the same rule
      the serving order uses, so a seed admitted here counts as tech when served).
Every kept page becomes a seed (``seed_origin`` ``programme_hub``) through the shared ``list_leads.build_seeds``
gate; the category collector reads the page and decides open / closed / unverified from its own words.

Truth rules kept here: the organiser runs the hub, so the seed link is always the organiser's own programme page
(never an aggregator); the name comes from that page; only the name, the verdict and the word that decided it are
kept, never the page's text.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from core import award_db as ad
from core import list_leads as ll
from core import tech_field

SEED_ORIGIN = "programme_hub"
CATEGORIES = ("startup_founder", "grants")
# Bump when a classifier rule changes: cached verdicts of an older version are read again.
RULES_VERSION = 1

# --------------------------------------------------------------------------- registry
_REQUIRED = ("id", "organiser", "category", "region", "listing", "link")


def validate_registry(data: Any) -> List[Dict[str, Any]]:
    """The hubs of a registry document, each checked; raises ValueError on a bad entry.

    Entry fields: ``id`` (slug), ``organiser`` (the organisation that runs every programme on the hub),
    ``category`` (``startup_founder`` or ``grants``), ``region`` (default seed ``region_hint``), ``listing`` =
    ``{"urls": [...], "first_page": 0, "max_pages": N}`` (as in ``core.award_db``: a page or a sitemap, ``{page}``
    for paging), ``link`` (regex with a named group ``url`` and optionally ``name``), optional ``url_must`` (regex
    every programme URL must match), ``url_skip`` (regex of URLs that are not programmes: reports, directories,
    past programmes), ``name`` (preference order of ``h1`` / ``title`` / ``link``), ``brand`` (the organiser's
    short name, put before a page name that does not carry it), ``content`` (where the programme text starts and
    ends, as in ``core.award_db``) and ``enabled``."""
    if not isinstance(data, dict) or not isinstance(data.get("hubs"), list):
        raise ValueError("registry: expected {\"hubs\": [...]}")
    seen = set()
    out = []
    for entry in data["hubs"]:
        missing = [k for k in _REQUIRED if not entry.get(k)]
        if missing:
            raise ValueError("hub {}: missing {}".format(entry.get("id"), missing))
        if entry["id"] in seen or not re.fullmatch(r"[a-z0-9-]+", entry["id"]):
            raise ValueError("hub {}: id must be a unique slug".format(entry["id"]))
        seen.add(entry["id"])
        if entry["category"] not in CATEGORIES:
            raise ValueError("hub {}: category must be one of {}".format(entry["id"], CATEGORIES))
        urls = entry["listing"].get("urls")
        if not urls or not all(isinstance(u, str) and u.startswith("https://") for u in urls):
            raise ValueError("hub {}: listing.urls must be https URLs".format(entry["id"]))
        if "url" not in re.compile(entry["link"], re.S | re.I).groupindex:
            raise ValueError("hub {}: link regex needs a (?P<url>...) group".format(entry["id"]))
        for key in ("url_must", "url_skip"):
            if entry.get(key):
                re.compile(entry[key])
        if any(src not in ad.NAME_SOURCES for src in entry.get("name") or ()):
            raise ValueError("hub {}: name sources are {}".format(entry["id"], ad.NAME_SOURCES))
        out.append(entry)
    return out


def _page_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """The hub as the award-database page helpers read it (the organiser is the "institution" whose name is
    never a programme's name)."""
    return dict(entry, institution=entry["organiser"])


def listing_pages(entry: Dict[str, Any]) -> List[List[str]]:
    return ad.listing_pages(entry)


def parse_listing(html: str, entry: Dict[str, Any], page_url: str) -> List[Dict[str, str]]:
    """Programme links of one listing page or sitemap (``core.award_db.parse_listing``), without ``url_skip``."""
    skip = re.compile(entry["url_skip"], re.I) if entry.get("url_skip") else None
    return [lead for lead in ad.parse_listing(html, entry, page_url) if not (skip and skip.search(lead["url"]))]


# --------------------------------------------------------------------------- one programme page
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)


def _family_title(html: str, brand: str) -> str:
    """A title "<part> - <programme family>" whose tail names the brand and more than the brand ("Japan - Google for
    Startups Accelerator") read as "<family>: <part>"; "" for any other title."""
    match = _TITLE.search(html or "")
    title = ad.clean_name(match.group(1)) if match else ""
    split = re.match(r"(.+?)\s[–—-]\s(.+)$", title.split(" | ")[0])
    if not (brand and split):
        return ""
    head, tail = split.group(1).strip(), split.group(2).strip()
    if brand.casefold() in tail.casefold() and tail.casefold() != brand.casefold() and ad.is_usable_name(head):
        return "{}: {}".format(tail, head)
    return ""


def programme_name(html: str, entry: Dict[str, Any], listing_name: str) -> str:
    """The programme's name from its page (``core.award_db.award_name``), with the organiser's ``brand`` put
    before it when the page's own name does not carry it ("CodeSupply" on NLnet's site -> "NLnet: CodeSupply").
    With a brand, a title whose dash tail names a programme family of the brand gives the name (``_family_title``)."""
    brand = (entry.get("brand") or "").strip()
    name = _family_title(html, brand) if (entry.get("name") or ["h1"])[0] == "title" else ""
    name = name or ad.award_name(html, _page_entry(entry), listing_name)
    if name and brand and brand.casefold() not in name.casefold():
        name = "{}: {}".format(brand, name)
    return name[:ll.MAX_NAME]


# A page about a programme's past or its people, not one to apply to.
_NOT_PROGRAMME_NAME = re.compile(
    r"\b(?:reports?|recipients?|winners?|awardees|grantees|shortlist(?:ed)?|selected\s+(?:startups|teams)|"
    r"alumni|cohorts?\s+\d|portfolio|news|blog|press(?:\s+release)?|faqs?|frequently\s+asked|thank\s+you|"
    r"directory|past\s+programs?|webinars?|terms|privacy)\b", re.I)
# The page speaks of taking part: applying, registering interest, eligibility, a call for proposals.
_APPLY = re.compile(
    r"\bappl(?:y|ying|ications?|icants?)\b|\bregister\s+(?:your\s+)?interest\b|\bnominat(?:e|ions?)\b|"
    r"\beligib(?:le|ility)\b|\b(?:call|request)s?\s+for\s+(?:proposals|applications|startups)\b|"
    r"\bsubmit\s+(?:your\s+|a\s+)?(?:proposals?|applications?|ideas?)\b|\bopen\s+call\b", re.I)


def programme_verdict(name: str, text: str) -> Tuple[bool, str]:
    """(a programme one applies to, the rule that decided)."""
    if _NOT_PROGRAMME_NAME.search(name or ""):
        return False, "not_a_programme"
    if not _APPLY.search(text or ""):
        return False, "no_apply_signal"
    return True, "apply"


# Region words in a programme's name or URL path; else the hub's own region.
_REGIONS = (
    ("India", re.compile(r"\bindia\b", re.I)),
    ("US", re.compile(r"\b(?:united[\s-]states|usa|u\.s\.|north[\s-]america|american)\b", re.I)),
    ("Canada", re.compile(r"\bcanada\b", re.I)),
    ("Europe", re.compile(r"\b(?:europe|european|uk|united[\s-]kingdom|israel)\b", re.I)),
)


def region_of(name: str, url: str, default: str) -> str:
    """The seed's ``region_hint``: a region the programme's name or URL path names (India first), else ``default``.
    "Europe Middle East Africa" or "Americas" name more than one region and keep the hub's own."""
    text = " ".join((name or "", urlsplit(url or "").path.replace("/", " ").replace("-", " ")))
    if re.search(r"\b(?:emea|middle[\s-]east|africa|americas|latin[\s-]america|apac|asia)\b", text, re.I):
        return default
    for region, pattern in _REGIONS:
        if pattern.search(text):
            return region
    return default


def judge(html: str, entry: Dict[str, Any], listing_name: str) -> Dict[str, Any]:
    """The cached verdict of one programme page: ``{name, tech, tech_why, programme, rule, rules}``. Only the name
    and the verdict are kept, never the page's text. A soft 404 has no name and the rule ``page_missing``."""
    if ad.is_missing_page(html):
        return {"name": "", "tech": False, "tech_why": "", "programme": False, "rule": "page_missing",
                "rules": RULES_VERSION}
    page_entry = _page_entry(entry)
    name = programme_name(html, entry, listing_name)
    text = ad.award_text(html, page_entry, name)
    tech, why = tech_field.tech_evidence(name, entry["organiser"], text, entry["category"])
    programme, rule = programme_verdict(name, text)
    return {"name": name, "tech": tech, "tech_why": why, "programme": programme, "rule": rule,
            "rules": RULES_VERSION}


def stored_verdict(verdict: Dict[str, Any]) -> Dict[str, Any]:
    """What the run state keeps: all of a kept page's verdict, only the decision for one left out."""
    if verdict.get("tech") and verdict.get("programme"):
        return dict(verdict)
    return {k: verdict[k] for k in ("tech", "tech_why", "programme", "rule", "rules") if k in verdict}


# --------------------------------------------------------------------------- seeds
def route_for(entries: Dict[str, Dict[str, Any]]):
    """The ``build_seeds`` route of hub leads ``{id, db, url, verdict}``: (category, reason)."""
    def route(lead: Dict[str, Any]) -> Tuple[Optional[str], str]:
        verdict = lead.get("verdict")
        if not verdict:
            return None, "page_unread"
        if verdict.get("rule") == "page_missing":
            return None, "page_missing"
        if not verdict.get("programme"):
            return None, verdict.get("rule") or "not_a_programme"
        if not verdict.get("tech"):
            return None, "not_tech"
        if not verdict.get("name"):
            return None, "no_name"
        return entries[lead["db"]]["category"], "ok"
    return route


def hub_seed(entry: Dict[str, Any], url: str, name: str) -> Dict[str, Any]:
    key = hashlib.sha1(ll.url_key(url).encode("utf-8")).hexdigest()[:8]
    sid = "{}-list-hub-{}-{}-{}".format(entry["category"], entry["id"], ll.slug(name, 40), key)
    return {
        "source_id": sid, "programme_id": sid, "programme_name": name[:ll.MAX_NAME],
        "organizer": entry["organiser"][:ll.MAX_NAME], "official_url": url,
        "allowed_path_hints": [urlsplit(url).path.strip("/")], "check_cadence": "monthly",
        "region_hint": region_of(name, url, entry["region"]), "seed_origin": SEED_ORIGIN, "source_kind": "official",
        "discovered_from": "programme_hub:{}".format(entry["id"]),
    }


def seeds_for(leads: Iterable[Dict[str, Any]], entries: Dict[str, Dict[str, Any]]
              ) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """Seeds per category and skip reasons for hub leads through the shared gate (``build_seeds``). A name another
    kept page of the same hub already carries is left out (``same_name``)."""
    names = set()

    def resolve(lead: Dict[str, Any], category: str) -> Tuple[Optional[Dict[str, Any]], str]:
        key = (lead["db"], lead["verdict"]["name"].casefold())
        if key in names:
            return None, "same_name"
        names.add(key)
        return hub_seed(entries[lead["db"]], lead["url"], lead["verdict"]["name"]), "ok"
    return ll.build_seeds(leads, route_for(entries), resolve)
