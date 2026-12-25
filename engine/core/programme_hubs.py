"""Official programme hubs as programme leads of every kind: pure logic (no I/O).

Organisers publish their own programmes on one hub: a programmes page or a sitemap that links one official page
per programme (Google for Startups: every regional accelerator, academy and fund; a research lab's academic
programmes; an open-source fund's open calls; a company's student-programmes page; a funding office's list of
scholarships and fellowships). One reader covers them all, configured by a small registry
(``data/operations/programme_hubs.json``), never a crawler per site. Per hub the registry gives the organiser, the
category its programmes belong to (one of ``CATEGORIES``: the stems of the programme collectors, which read
``generated_seeds/list_<category>.json``), the listing (a page or a sitemap, read with the award-database listing
rules: ``core.award_db.listing_pages`` / ``parse_listing``) and the regex of programme links on it (field reference
in ``validate_registry``). A hub that lists several kinds sets ``"route": "by_name"``: each programme then goes to
the category its own name or URL names (``category_of``, the Common Crawl discovery's programme-word rule), else
to the hub's category.

Per programme page this module takes the programme's name from the page (its title or h1, as the registry orders
them; with ``brand`` set, a name that does not name the organiser is shown as "<brand>: <name>") and keeps only
pages that
  (a) are a programme one applies to (``programme_verdict``: the page speaks of applying, registering interest,
      eligibility or a call for proposals; a report, a recipients or winners list, a news or blog page is not), and
  (b) are for someone the shared audience rule serves (``core.audience``: not a faculty / professor scheme, not a
      grant for organisations). Programmes in every field are kept (owner decision 2026-12-19); the verdict still
      records ``core.tech_field.tech_evidence`` (the serving order's rule) as a ranking hint,
  (c) on a university host, are not for the university's own students (``university_programmes.audience`` /
      ``audience_vetoes``, as in the Common Crawl discovery), and
  (c2) on a hub of donor funds (``one_school_out``), are not only for one to three named schools (``only_schools``), and
  (d) pass the collectors' title gate (``programme_core.programme_title_ok``: no advice page, job board, past-year
      or malformed name); a name without a programme noun is left out only where the category's name must say
      its kind (``NAME_MUST_SAY_KIND``: open source and community, owner decision 2026-12-17), since elsewhere
      the page's apply signal already shows it is a programme.
Every kept page becomes a seed (``seed_origin`` ``programme_hub``) through the shared ``list_leads.build_seeds``
gate; the category collector reads the page and decides open / closed / unverified from its own words.

Truth rules kept here: the organiser runs the hub, so the seed link is always the organiser's own programme page
(never an aggregator); the name comes from that page; only the name, the verdict and the word that decided it are
kept, never the page's text.
"""

from __future__ import annotations

import hashlib
import html as html_module
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from core import award_db as ad
from core import cc_discovery as cc
from core import list_leads as ll
from core import audience, main_content, strong_facts, tech_field
from core import university_programmes as up

SEED_ORIGIN = "programme_hub"
# The programme collectors' generated-seed stems (``programme_core.load_generated_seeds``). Hackathons are not
# here: their collector reads its own hub lists, not generated programme seeds.
CATEGORIES = ("startup_founder", "grants", "scholarships", "fellowships", "research", "internship_programmes",
              "open_source", "community")
# Categories whose seed name must name the kind of programme (the collectors' open-source and community noun rules).
NAME_MUST_SAY_KIND = ("open_source", "community")
ROUTES = ("by_name",)
# Bump when a classifier rule changes: cached verdicts of an older version are read again. (The ``audience`` kept
# since 2026-12-18 needed no bump: it is applied only on university hosts, and no verdict cached before it was.)
RULES_VERSION = 2  # 2: every field kept (2026-12-19); verdicts of non-tech pages held no name

# --------------------------------------------------------------------------- registry
_REQUIRED = ("id", "organiser", "category", "region", "listing", "link")


def validate_registry(data: Any) -> List[Dict[str, Any]]:
    """The hubs of a registry document, each checked; raises ValueError on a bad entry.

    Entry fields: ``id`` (slug), ``organiser`` (the organisation that runs every programme on the hub),
    ``category`` (one of ``CATEGORIES``), optional ``route`` (``"by_name"``: a programme whose own name or URL
    names a kind (research, internship programme, community, fellowship, scholarship) goes to that category,
    the rest to ``category``; without it every programme takes ``category``), ``region`` (default seed ``region_hint``), ``listing`` =
    ``{"urls": [...], "first_page": 0, "max_pages": N}`` (as in ``core.award_db``: a page or a sitemap, ``{page}``
    for paging, ``index`` for index pages that name the listing pages), ``link`` (regex with a named group ``url`` and optionally ``name``), optional ``url_must`` (regex
    every programme URL must match), ``url_skip`` (regex of URLs that are not programmes: reports, directories,
    past programmes), ``university`` (``false`` for a hub on an academic-looking host whose organiser is not a university, such as a
    research agency on ``.edu.sg``: the audience rule for a university's own students is then not applied),
    ``one_school_out`` (``true`` for a hub of donor funds: an award only for one to three named schools is left
    out, ``one_school``; a name without a programme noun takes the one the page writes it with, ``named_with_noun``),
    ``fact_policy`` (``strong``: its awards show only strongly stated facts, ``core.strong_facts``),
    ``region_from_name`` (``false`` when a programme's name names its destination, not its applicants: Fulbright's
    awards for US students in Germany keep the hub's region),
    ``name`` (preference order of ``h1`` / ``title`` / ``link``), ``brand`` (the organiser's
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
        if entry.get("route") is not None and entry["route"] not in ROUTES:
            raise ValueError("hub {}: route must be one of {}".format(entry["id"], ROUTES))
        urls = entry["listing"].get("urls")
        if not urls or not all(isinstance(u, str) and u.startswith("https://") for u in urls):
            raise ValueError("hub {}: listing.urls must be https URLs".format(entry["id"]))
        if "url" not in re.compile(entry["link"], re.S | re.I).groupindex:
            raise ValueError("hub {}: link regex needs a (?P<url>...) group".format(entry["id"]))
        if entry["listing"].get("index") and "url" not in re.compile(entry["listing"]["index"]).groupindex:
            raise ValueError("hub {}: listing.index needs a (?P<url>...) group".format(entry["id"]))
        if not isinstance(entry.get("university", True), bool):
            raise ValueError("hub {}: university must be true or false".format(entry["id"]))
        strong_facts.policy_of(entry)  # an unknown fact_policy is an error
        if not isinstance(entry.get("one_school_out", False), bool):
            raise ValueError("hub {}: one_school_out must be true or false".format(entry["id"]))
        if not isinstance(entry.get("region_from_name", True), bool):
            raise ValueError("hub {}: region_from_name must be true or false".format(entry["id"]))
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


def listing_pages(entry: Dict[str, Any], urls: Optional[List[str]] = None) -> List[List[str]]:
    return ad.listing_pages(entry, urls)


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


_PROGRAMME_NOUN = re.compile(r"\b(?:scholar(?:ship)?s?|funds?|awards?|fellowships?|grants?|prizes?|endowments?|program(?:me)?s?)\b", re.I)


def named_with_noun(name: str, html: str) -> str:
    """A name with no programme noun (often a person's: "Art Piz") as the page writes it with one ("Art Piz Memorial
    Scholarship"); unchanged when the page never does."""
    if not name or _PROGRAMME_NOUN.search(name):
        return name
    text = html_module.unescape(re.sub(r"<[^>]+>", " ", html or ""))
    match = re.search(r"(?<!\w)" + r"\s+".join(map(re.escape, name.split())) +
                      r"(?:\s+(?:Memorial|Family|Legacy))?\s+(?:Scholarship(?:\s+Fund)?|Fund|Award)(?!\w)", text, re.I)
    if not match:
        return name
    words = match.group(0).split()[len(name.split()):]
    return " ".join([name] + [w[:1].upper() + w[1:] for w in words])


def programme_name(html: str, entry: Dict[str, Any], listing_name: str) -> str:
    """The programme's name from its page (``core.award_db.award_name``), with the organiser's ``brand`` put
    before it when the page's own name does not carry it ("CodeSupply" on NLnet's site -> "NLnet: CodeSupply").
    With a brand, a title whose dash tail names a programme family of the brand gives the name (``_family_title``)."""
    brand = (entry.get("brand") or "").strip()
    name = _family_title(html, brand) if (entry.get("name") or ["h1"])[0] == "title" else ""
    name = name or ad.award_name(html, _page_entry(entry), listing_name)
    if entry.get("one_school_out"):
        name = named_with_noun(name, html)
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


# A donor fund of one, two or three schools (owner policy): the page's own requirement sentences name only those.
# Applied only to hubs marked ``one_school_out``.
MAX_ONLY_SCHOOLS = 3
_SCHOOL = re.compile(
    r"\bUniversity\s+of\s+[A-Z][a-z]+|(?:(?<![\w-])[A-Z][\w.'’-]*[ \t]+){1,5}(?:High[ \t]+[Ss]chool|Law[ \t]+School|School[ \t]+of[ \t]+Law|Academy|University|College)\b(?!/)"
    r"(?![ \t]+(?:Scholarship|Fund|Award))"
    r"|(?:(?<![\w-])[A-Z][\w.'’-]*[ \t]+){1,3}School[ \t]+of[ \t]+(?!Law\b)[A-Z][a-z]+\b"
    r"|(?:(?<![\w-])[A-Z][\w.'’-]*[ \t]+){1,5}High(?=[ \t]*\(20\d\d\))")  # in a rotation: "Enka High (2028)"
_REQUIRES = re.compile(
    r"\bmust\b|\bapplicants?\s+attend\b|\bexpecting\s+to\b|\bstudents?\s+at\b|(?<!after )\b(?:graduating|current(?:\s+or\s+former)?)\s+(?:[\w-]+\s+){0,3}?(?:seniors?|students?|from)\b|"
    r"\bpursuing\s+(?:[\w-]+\s+){0,5}?degree\s+at\b|\bgraduates\s+(?:of|from)\b|\bany\s+graduate\s+of\b|\bbe\s+a\s+(?:graduating\s+senior|graduate)\b|\b(?:high\s+school|future)\s+graduates\b|"
    r"\b(?:awarded|available|open)\s+to\b|\b(?:High\s+School|Academy)\s+(?:students|seniors|graduates)\b|"
    r"\b(?:plan(?:ning)?\s+to\s+attend|who\s+will\s+(?:study|attend)|students?\s+attending|enrolled\s+at)\b|"
    r"^\s*20\d\d[\d ,]*:|"  # a rotation by year: "2028, 2031: Griswold High School"
    r"\b(?:majors?|undergraduates?|students?)\b[^.]{0,90}?\bat\s+the\s+University\b|\bto\s+attend\s+the\s+University\b|"
    r"\bthis\s+scholarship\b[^.]{0,60}?\bcontact\b", re.I)
# The sentence opens the award to other schools; a preference named before the school.
_NOT_ONLY = re.compile(
    r"\b(?:or|and)\s+(?:other|any)\s+(?:[\w-]+\s+){0,3}?(?:schools|universities|colleges)\b|"
    r"\b(?:all|any)\s+[\w\s]{0,30}?(?:high\s+schools|universities|colleges)\b", re.I)
# Said before the school: it is only preferred, or one choice of many.
_PREFERS = re.compile(
    r"\bprefer|\bpriority\b|\bconsideration\b|\bone\s+of\s+the\s+\d+\b|\bfrom\s+an?\s+(?:[\w-]+\s+){1,3}?institution\b", re.I)
# "In 1939 he enrolled at ...": a life story, not a requirement.
_BIOGRAPHY = re.compile(r"(?=.*\b19\d\d\b)(?=.*\b(?:he|she)\b)", re.I | re.S)
_SCHOOL_KIND = re.compile(
    r"\b(?:the|university|of|high|school|academy|senior|junior|central|current|former|graduating|students?|type|any|a|an|"
    r"college|community|technical|accredited|four|two|year|undergraduate|graduate|this|law)\b|"
    r"[^a-z ]", re.I)


def only_schools(text: str) -> List[str]:
    """The schools an award is only for: every requirement sentence of the page that names a high school, college or
    university, taken together, names one to ``MAX_ONLY_SCHOOLS``. Empty for none, or for a longer list."""
    named: Dict[str, str] = {}
    for sentence in re.split(r"\n|(?<=[a-z0-9)])(?<!\bSt)(?<!\bMt)\.\s", text or ""):
        if not _REQUIRES.search(sentence) or _NOT_ONLY.search(sentence) or _BIOGRAPHY.match(sentence):
            continue
        for match in _SCHOOL.finditer(sentence):
            before = sentence[:match.start()]
            if re.search(r"\b(?:of|from|at)\s+an?\s+$", before, re.I):
                continue  # "graduates of a Wyoming High School": any of them
            if re.search(r"(?<!be a )(?<!any )(?<!senior or )\bgraduate\s+of\s+(?:the\s+)?$", before, re.I):
                continue  # a donor's or namesake's own school
            if _PREFERS.search(before):
                continue
            if match.group(0).endswith("College") and re.match(r"\s+or\s+University\b", sentence[match.end():]):
                continue  # "a Kansas College or University": any of them
            if re.search(r"\bgraduating\s+from\s+$", before, re.I) and re.search(r"\b(?:she|he)\b", before, re.I):
                continue  # "... she grew up there before graduating from Berea College"
            school = " ".join(match.group(0).split())
            key = " ".join(_SCHOOL_KIND.sub(" ", school.replace("-", " ")).lower().split())
            if key:
                named.setdefault(key, school)
    return list(named.values()) if len(named) <= MAX_ONLY_SCHOOLS else []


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


def category_of(entry: Dict[str, Any], name: str, url: str) -> str:
    """The category of one programme of a hub: with ``route`` ``by_name``, the kind its own name names, else the
    kind its URL path names (``core.cc_discovery.route_words``: research, internship programme, community,
    fellowship, scholarship, in that order); else the hub's ``category``."""
    if entry.get("route") == "by_name":
        routed = cc.route_words(ll.slug(name or "", 400)) or cc.route(url)
        if routed:
            return routed
    return entry["category"]


def judge(html: str, entry: Dict[str, Any], listing_name: str) -> Dict[str, Any]:
    """The cached verdict of one programme page: ``{name, tech, tech_why, programme, rule, audience, rules}``. Only
    the name and the verdict are kept, never the page's text. ``audience`` is ``university_programmes.audience``'s
    kind (applied by ``route_for`` only on a university host). A soft 404 has no name and the rule
    ``page_missing``."""
    if ad.is_missing_page(html):
        return {"name": "", "tech": False, "tech_why": "", "programme": False, "rule": "page_missing",
                "rules": RULES_VERSION}
    page_entry = _page_entry(entry)
    name = programme_name(html, entry, listing_name)
    text = ad.award_text(html, page_entry, name)
    tech, why = tech_field.tech_evidence(name, entry["organiser"], text, entry["category"])
    programme, rule = programme_verdict(name, text)
    kind, _quote = up.audience(text, entry["organiser"])
    verdict = {"name": name, "tech": tech, "tech_why": why, "programme": programme, "rule": rule,
               "audience": kind, "rules": RULES_VERSION}
    # Read without the site's news cards: a story about a student of one school is no requirement.
    if entry.get("one_school_out") and only_schools(ad.award_text(main_content.of(html), page_entry, name)):
        verdict["one_school"] = True
    return verdict


def stored_verdict(verdict: Dict[str, Any]) -> Dict[str, Any]:
    """What the run state keeps: all of a kept page's verdict, only the decision for one left out."""
    if verdict.get("programme"):
        return dict(verdict)
    return {k: verdict[k] for k in ("tech", "tech_why", "programme", "rule", "rules") if k in verdict}


# --------------------------------------------------------------------------- seeds
def title_problem(name: str, url: str, category: str) -> str:
    """Why the collectors' title gate (``programme_core.programme_title_ok``) refuses a seed name, or "". A missing
    programme noun counts only for ``NAME_MUST_SAY_KIND``."""
    from categories.programme_core import programme_title_ok  # the collectors' own gate (no I/O)
    ok, why = programme_title_ok(name, url, category)
    if ok or (why == "missing_programme_noun" and category not in NAME_MUST_SAY_KIND):
        return ""
    return why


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
        entry = entries[lead["db"]]
        name = verdict.get("name") or ""
        category = category_of(entry, name, lead["url"])
        if not name:
            return None, "no_name"
        if verdict.get("one_school"):
            return None, "one_school"
        who = audience.classify(name, None, None, category)
        if who.hidden:
            return None, "audience_" + who.kind
        if entry.get("university", True) and up.is_academic(lead["url"]) and up.audience_vetoes(verdict.get("audience") or "unknown", category):
            return None, "audience_" + (verdict.get("audience") or "unknown")
        why = title_problem(name, lead["url"], category)
        if why:
            return None, why
        return category, "ok"
    return route


def hub_seed(entry: Dict[str, Any], url: str, name: str, category: Optional[str] = None) -> Dict[str, Any]:
    """The seed of one kept programme page. ``category`` is the programme's own (``category_of``); it leads the
    seed id, so a hub without ``route`` keeps the ids it always had."""
    key = hashlib.sha1(ll.url_key(url).encode("utf-8")).hexdigest()[:8]
    sid = "{}-list-hub-{}-{}-{}".format(category or entry["category"], entry["id"], ll.slug(name, 40), key)
    return {
        "source_id": sid, "programme_id": sid, "programme_name": name[:ll.MAX_NAME],
        "organizer": entry["organiser"][:ll.MAX_NAME], "official_url": url,
        "allowed_path_hints": [urlsplit(url).path.strip("/")], "check_cadence": "monthly",
        "region_hint": region_of(name, url, entry["region"]) if entry.get("region_from_name", True) else entry["region"],
        "seed_origin": SEED_ORIGIN, "source_kind": "official",
        "discovered_from": "programme_hub:{}".format(entry["id"]),
        **({strong_facts.FIELD: entry[strong_facts.FIELD]} if entry.get(strong_facts.FIELD) else {}),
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
        return hub_seed(entries[lead["db"]], lead["url"], lead["verdict"]["name"], category), "ok"
    return ll.build_seeds(leads, route_for(entries), resolve)
