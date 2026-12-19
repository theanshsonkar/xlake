"""EU cascade-funding calls as startup and grant leads: pure logic (no I/O).

EU-funded projects pass part of their money on to third parties (startups, SMEs, developers, individuals) through
their own open calls ("financial support to third parties", FSTP, cascade funding). The Funding & Tenders portal
lists every such call in its public search service (SEDIA, ``type`` 8: one record per call, with the project, the
call's own name, deadline, status and the call text). The portal page itself is the EU's list entry, never the
call's page: the organiser or consortium publishes the call on its own site, and that site's link is inside the
call text. This module reads those records and keeps only calls that
  (a) are open now (status open, opening date reached) with a deadline still ahead,
  (b) are meant for startups, SMEs, companies, developers or individuals (not students, universities, public
      bodies or civil-society groups; scholarships, internships and master's programmes are people programmes),
  (c) any field: calls in every field are kept (owner decision 2026-12-19); ``tech_why``
      (``core.tech_field.tech_evidence``, the serving order's rule) is recorded as a ranking hint only. Whether a
      grant is for organisations is decided at serving (``core.audience``) from the organiser's own call page, not
      from the portal's summary, and
  (d) name the organiser's own page for the call (``call_link``: never the EU portal, a platform or an aggregator,
      a sign-in, a form, a file or a bare site front page).
Every kept call becomes a seed (``seed_origin`` ``eu_cascade``) through the shared ``list_leads.build_seeds`` gate;
the category collector reads the page and decides open / closed / unverified from its own words.

Truth rules kept here: the name is the call's name and the organiser the project's name, both as the portal
records them; the region comes from the call (a single country it says applicants are established in, else
Europe); the call text is read to judge and is never kept, so no contact data (e-mails, phones) reaches a seed. A
call whose only links are a platform's (F6S, Fundingbox, Sploro, OnePass, Evalato, b2match, ...) has no page of its
own and is left out.
"""

from __future__ import annotations

import hashlib
import html as html_module
import json
import re
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from core import aggregators
from core import list_leads as ll
from core import tech_field

SEED_ORIGIN = "eu_cascade"
CATEGORIES = ("startup_founder", "grants")
RULES_VERSION = 2  # 2: every field kept (2026-12-19)

# The portal's public search service (robots.txt: none on the API host, i.e. allowed; one POST per page).
SEARCH_URL = "https://api.tech.ec.europa.eu/search-api/prod/rest/search?apiKey=SEDIA&text=***&pageSize={size}&pageNumber={page}"
PAGE_SIZE = 100
MAX_PAGES = 6
CASCADE_TYPE = "8"                 # the portal's "competitive calls of projects" (calls for third parties)
STATUS_FORTHCOMING, STATUS_OPEN = "31094501", "31094502"
SEARCH_QUERY = {"bool": {"must": [{"terms": {"type": [CASCADE_TYPE]},},
                                  {"terms": {"status": [STATUS_FORTHCOMING, STATUS_OPEN]}}]}}


def search_payload() -> Dict[str, Any]:
    """The JSON body of one search request (``SEARCH_URL`` holds the page)."""
    return {"query": SEARCH_QUERY, "languages": ["en"]}


# --------------------------------------------------------------------------- reading the search response
_TAG = re.compile(r"<[^>]+>")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_URL = re.compile(r"https?://[^\s\"'<>\]]+", re.I)
_TEXT_FIELDS = ("furtherInformation", "description", "beneficiaryAdministration", "destinationDetails", "duration")


def _first(meta: Dict[str, Any], key: str) -> str:
    value = meta.get(key)
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "")


def plain_text(value: str) -> str:
    """A call text field as one line of plain words, without e-mail addresses or phone numbers."""
    text = html_module.unescape(_TAG.sub(" ", value or ""))
    text = _PHONE.sub(" ", _EMAIL.sub(" ", text))
    return " ".join(text.split())


def parse_search(text: str) -> Optional[Tuple[int, List[Dict[str, Any]]]]:
    """(total number of calls the portal reports, the calls of this page), or None when the response is not a
    search response. A call is ``{id, name, project, acronym, deadline, opens, status, fields}`` with ``fields``
    the raw call-text fields (read to judge, never stored)."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("results"), list) or "totalResults" not in data:
        return None
    calls = []
    for result in data["results"]:
        meta = result.get("metadata") if isinstance(result, dict) else None
        if not isinstance(meta, dict) or _first(meta, "type") != CASCADE_TYPE:
            continue
        name = plain_text(_first(meta, "caName") or _first(meta, "callTitle"))
        calls.append({
            "id": _first(meta, "ccm2Id") or str(result.get("reference") or ""),
            "name": name,
            "project": plain_text(_first(meta, "projectName")),
            "acronym": plain_text(_first(meta, "projectAcronym")),
            "deadline": _first(meta, "deadlineDate")[:10],
            "opens": _first(meta, "startDate")[:10],
            "status": _first(meta, "status"),
            "fields": {k: _first(meta, k) for k in _TEXT_FIELDS},
        })
    try:
        total = int(data["totalResults"])
    except (TypeError, ValueError):
        return None
    return total, calls


# --------------------------------------------------------------------------- is the call open now
def is_open(call: Dict[str, Any], today: date) -> Tuple[bool, str]:
    """(open now with a deadline ahead, reason)."""
    if call["status"] != STATUS_OPEN:
        return False, "not_open_yet" if call["status"] == STATUS_FORTHCOMING else "not_open"
    try:
        deadline = date.fromisoformat(call["deadline"])
    except ValueError:
        return False, "no_deadline"
    if deadline <= today:
        return False, "deadline_passed"
    try:
        if call["opens"] and date.fromisoformat(call["opens"]) > today:
            return False, "not_open_yet"
    except ValueError:
        pass
    return True, "open"


# --------------------------------------------------------------------------- who the call is for
# People programmes (study, training, mobility): scholarship and fellowship material, not startups or grants.
_PEOPLE_PROGRAMME = re.compile(
    r"\b(?:scholarships?|master'?s?|msc|phd|doctoral|internships?|traineeships?|students?|summer\s+schools?|"
    r"recruitment\s+cycle|cohort|mobility|training\s+programme|erasmus|vulcanus|bursar(?:y|ies))\b", re.I)
# Money for a partner organisation's own work, not for a company: projects of public bodies and research groups.
_PARTNER_CALL = re.compile(
    r"\b(?:implementing\s+participants?|joint\s+transnational|transnational\s+call|clinical\s+stud|"
    r"civil\s+society|csos?|scos?|local\s+authorit|municipalit|cities|city\s+facility|regional\s+authorit|"
    r"ngos?|artists|cultural|culture|fact-?check|policy\s+support|national\s+funding\s+(?:agenc|bodies)|"
    r"european\s+(?:co-?funded\s+)?partnership|research\s+area)", re.I)
# A field outside tech: a generic word such as "technology" in a call's name does not make a biotech call tech.
_OTHER_FIELD = re.compile(
    r"\b(?:bio-?tech(?:nology)?|life\s+sciences?|clinical|diagnostics?|therap(?:y|ies|eutics?)|pharma\w*|"
    r"medical|health(?:care)?|food|agri-?food|biodiversity|forest\w*)\b", re.I)
_WEAK_NAME_WORDS = ("name:technology", "name:technologies", "name:tech", "name:developer", "name:developers")
# The applicants the call names: companies, startups, SMEs, developers, individuals.
_APPLICANTS = re.compile(
    r"\b(?:start-?ups?|scale-?ups?|smes?|small\s+and\s+medium|micro[\s-]+enterprises?|entrepreneurs?|founders?|"
    r"companies|company|innovators?|developers?|freelancers?|individuals?|spin-?offs?|enterprises?|"
    r"open[\s-]+source|oss)\b", re.I)
# Applicants that are institutions: the call is for them when it names no company, startup or person.
_INSTITUTIONS = re.compile(
    r"\b(?:institutions?|universit(?:y|ies)|research\s+(?:organi[sz]ations?|institutes?|performing)|"
    r"public\s+(?:bodies|authorit(?:y|ies))|hospitals?|schools?|museums?|foundations?|associations?|"
    r"civil\s+society|non-?profits?)\b", re.I)
# Sentences about who may apply (a call's text rarely says it elsewhere).
_STARTUP = re.compile(r"\b(?:start-?ups?|scale-?ups?|founders?|entrepreneurs?|accelerator|incubator|pre-?accelerator|"
                      r"venture|spin-?offs?)\b", re.I)


def audience(call: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """(the category the call belongs to, reason): ``startup_founder`` when the call names startups or founders as
    its applicants, ``grants`` for other companies, SMEs, developers or individuals; None and the reason when the
    call is for students, public bodies, partner organisations or no named applicant."""
    name = " ".join((call["name"], call["project"]))
    if _PEOPLE_PROGRAMME.search(call["name"]):
        return None, "people_programme"
    if _PARTNER_CALL.search(name):
        return None, "partner_call"
    text = plain_text(" ".join(call["fields"].get(k, "") for k in ("description", "furtherInformation")))
    if not _APPLICANTS.search(" ".join((name, text))) and _INSTITUTIONS.search(text):
        return None, "institutions_only"
    return ("startup_founder" if _STARTUP.search(name) or len(_STARTUP.findall(text)) >= 2 else "grants"), "ok"


def tech_verdict(call: Dict[str, Any], category: str) -> Tuple[bool, str]:
    """(tech, why) by the shared rule on the call's name, the project and the call's own text."""
    text = plain_text(" ".join(call["fields"].get(k, "") for k in ("description", "furtherInformation")))
    tech, why = tech_field.tech_evidence(call["name"], call["project"], text, category)
    if tech and why in _WEAK_NAME_WORDS and _OTHER_FIELD.search(" ".join((call["name"], call["project"], text[:600]))):
        return False, "other_field"
    return tech, why


# --------------------------------------------------------------------------- the call's own page
# Hosts that are the EU's, a generic file, form or sharing service, or a redirector: never the call's page.
EU_HOSTS = ("europa.eu", "eur-lex.europa.eu")
GENERIC_HOSTS = (
    "docs.google.com", "drive.google.com", "drive.usercontent.google.com", "forms.gle", "forms.office.com",
    "forms.cloud.microsoft", "hsforms.com", "hsforms.net", "typeform.com", "airtable.com", "notion.so", "notion.site",
    "dropbox.com", "wetransfer.com", "bit.ly", "urls.fr", "linktr.ee", "youtube.com", "youtu.be", "twitter.com",
    "x.com", "facebook.com", "instagram.com", "t.me", "zoom.us", "teams.microsoft.com", "eventbrite.com",
    "app.netsuite.com", "safelinks.protection.outlook.com")
_FILE = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|png|jpe?g|gif|svg|mp4)(?:$|\?)", re.I)
_REDIRECT_KEYS = ("q", "url", "u")
# A path that says it is the call (or the apply, funding or opportunity) page.
_CALL_PATH = re.compile(r"open[-_]?calls?|call[-_s]|/calls?(?:/|$)|apply|application|funding|opportunit|grants?|"
                        r"proposals?|participate|/fstp|cascade|accelerator|catalyst", re.I)


def unwrap(url: str) -> str:
    """The target of a redirector link (Google's ``/url?q=``, Outlook safelinks ``?url=``), else the link."""
    parts = urlsplit(url)
    if parts.hostname and (parts.hostname.endswith("google.com") and parts.path == "/url"
                           or parts.hostname.endswith("safelinks.protection.outlook.com")):
        query = parse_qs(parts.query)
        for key in _REDIRECT_KEYS:
            if query.get(key):
                return unquote(query[key][0])
    return url


def candidate_links(call: Dict[str, Any]) -> List[str]:
    """Every distinct link in the call's text fields, in the order the fields give them (further information
    first), cleaned of tracking parameters."""
    seen: List[str] = []
    for key in _TEXT_FIELDS:
        for raw in _URL.findall(html_module.unescape(call["fields"].get(key, ""))):
            link = ll.clean_link(unwrap(ll.clean_link(raw) or raw))
            if link and link not in seen:
                seen.append(link)
    return seen


def _tokens(call: Dict[str, Any]) -> List[str]:
    """Words of the project's acronym and name that can appear in its own site's address."""
    words = re.findall(r"[a-z0-9]{4,}", " ".join((call["acronym"], call["project"])).lower())
    generic = {"call", "open", "project", "european", "europe", "network", "programme", "initiative", "second",
               "first", "third", "with", "from", "that", "digital", "innovation", "support", "centre", "national"}
    return [w for w in dict.fromkeys(words) if w not in generic]


def link_problem(url: str) -> Optional[str]:
    """Why a link cannot be the call's own page, or None."""
    if ll.on_hosts(url, EU_HOSTS):
        return "eu_portal"
    if aggregators.is_platform_url(url) or aggregators.is_aggregator_url(url):
        return "platform"
    if ll.on_hosts(url, GENERIC_HOSTS):
        return "generic_host"
    if _FILE.search(url):
        return "file"
    if ll.NOT_A_PROGRAMME_PAGE.search(url):
        return "sign_in_or_form"
    return ll.link_problem(url)


def call_link(call: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """(the call's own page, reason). Of the usable links the best is the one whose address names the call (an
    open-call, apply or funding path) or the project (its acronym or name in the host or path); a link that does
    neither is some other page the call text mentions. ``platform_only`` when the only links are a platform's."""
    tokens = _tokens(call)
    best: Optional[Tuple[int, int, str]] = None
    seen_platform = False
    for position, link in enumerate(candidate_links(call)):
        problem = link_problem(link)
        if problem == "platform":
            seen_platform = True
        if problem:
            continue
        parts = urlsplit(link)
        address = (parts.hostname or "") + parts.path
        score = (2 if _CALL_PATH.search(parts.path) else 0) + (2 if any(t in address.lower() for t in tokens) else 0)
        if score == 0:
            continue
        key = (-score, position, link)
        best = key if best is None or key < best else best
    if best:
        return best[2], "ok"
    return None, "platform_only" if seen_platform else "no_call_page"


# --------------------------------------------------------------------------- region
COUNTRIES = (
    "Austria", "Belgium", "Bulgaria", "Croatia", "Cyprus", "Czechia", "Czech Republic", "Denmark", "Estonia",
    "Finland", "France", "Germany", "Greece", "Hungary", "Ireland", "Italy", "Latvia", "Lithuania", "Luxembourg",
    "Malta", "Netherlands", "Poland", "Portugal", "Romania", "Slovakia", "Slovenia", "Spain", "Sweden", "Norway",
    "Iceland", "Switzerland", "Ukraine", "Serbia", "Turkey", "Moldova", "Georgia", "Albania", "Montenegro",
    "North Macedonia", "Bosnia and Herzegovina", "Kosovo")
_COUNTRY = re.compile(r"\b(" + "|".join(sorted(COUNTRIES, key=len, reverse=True)) + r")\b")
_ESTABLISHED = re.compile(r"\b(?:established|registered|based|located|incorporated|domestic|operating)\s+in\s+"
                          r"(?:the\s+)?(?:" + "|".join(sorted(COUNTRIES, key=len, reverse=True)) + r")\b", re.I)


def region_of(call: Dict[str, Any]) -> str:
    """The seed's ``region_hint`` from the call: the one country its name or project names, or the one country
    its text says applicants are established in; otherwise Europe."""
    named = {m.group(1) for m in _COUNTRY.finditer(" ".join((call["name"], call["project"])))}
    if len(named) == 1:
        return named.pop()
    text = plain_text(call["fields"].get("description", "") + " " + call["fields"].get("furtherInformation", ""))
    in_text = {_COUNTRY.search(m.group(0)).group(1) for m in _ESTABLISHED.finditer(text)}
    if len(in_text) == 1:
        return in_text.pop()
    return "Europe"


# --------------------------------------------------------------------------- one call
def judge(call: Dict[str, Any], today: date) -> Dict[str, Any]:
    """The verdict of one call: ``{id, keep, rule, category, name, organizer, url, region, tech_why}``. ``rule`` is
    the first rule that left the call out, or ``ok``. Only these short facts are kept, never the call text."""
    verdict: Dict[str, Any] = {"id": call["id"], "keep": False, "rule": "", "category": None, "name": call["name"],
                               "organizer": call["project"] or call["acronym"], "url": None, "region": "",
                               "tech_why": "", "rules": RULES_VERSION}
    ok, rule = is_open(call, today)
    if not ok:
        verdict["rule"] = rule
        return verdict
    category, rule = audience(call)
    if not category:
        verdict["rule"] = rule
        return verdict
    verdict["tech_why"] = tech_verdict(call, category)[1]
    url, rule = call_link(call)
    if not url:
        verdict["rule"] = rule
        return verdict
    if not call["name"] or not verdict["organizer"]:
        verdict["rule"] = "no_name"
        return verdict
    verdict.update(keep=True, rule="ok", category=category, url=url, region=region_of(call))
    return verdict


# --------------------------------------------------------------------------- seeds
def cascade_seed(verdict: Dict[str, Any]) -> Dict[str, Any]:
    url = verdict["url"]
    key = hashlib.sha1(ll.url_key(url).encode("utf-8")).hexdigest()[:8]
    sid = "{}-list-eu-cascade-{}-{}".format(verdict["category"], ll.slug(verdict["name"], 40), key)
    return {
        "source_id": sid, "programme_id": sid, "programme_name": verdict["name"][:ll.MAX_NAME],
        "organizer": verdict["organizer"][:ll.MAX_NAME], "official_url": url,
        "allowed_path_hints": [urlsplit(url).path.strip("/")], "check_cadence": "weekly",
        "region_hint": verdict["region"], "seed_origin": SEED_ORIGIN, "source_kind": "official",
        "discovered_from": "eu_cascade:funding-tenders-portal",
    }


def seeds_for(verdicts: Iterable[Dict[str, Any]]) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """Seeds per category and the count of every reason a call was left out, through the shared gate
    (``build_seeds``: past-cycle names, same page)."""
    leads = [dict(v, id=str(i)) for i, v in enumerate(verdicts)]

    def route(lead: Dict[str, Any]) -> Tuple[Optional[str], str]:
        return (lead["category"], "ok") if lead["keep"] else (None, lead["rule"] or "left_out")
    return ll.build_seeds(leads, route, lambda lead, category: (cascade_seed(lead), "ok"))
