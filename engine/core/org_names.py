"""An organiser's real name, read from its own site (pure, no I/O).

Some programme rows know their organiser only as a host ("krellinst.org"): the seed generators saw a
link, not a name. This module finds the name the organiser's own site states, and refuses anything
that is not clearly that organisation's name. ``pipeline/org_names.py`` does the reading (homepage,
once per host) and keeps the per-host cache; the collectors call ``page_name`` on the programme page
they already read.

Sources, most trusted first (``SOURCES``):
  og_site_name   ``<meta property="og:site_name">``
  ld_org         the ``name`` of a JSON-LD Organization node (any ``*Organization`` type, college,
                 corporation, NGO), or of a node's ``publisher``
  ld_website     the ``name`` of a JSON-LD WebSite node
  title          a ``<title>`` segment (homepages only: a programme page's title is the programme)

Every candidate must pass ``accept``:
  * 2-80 characters, at most 8 words, no URL / e-mail, not a sentence (ends . ! ?);
  * not a bare host name (``is_hostname``, the one hostname rule: ``publish_supabase`` and
    ``rowshape`` use it too; the site's ``lib/organiser.ts`` hides the same shape);
  * not generic ("Home", "Welcome", "Apply now", CMS defaults such as "WordPress");
  * not an aggregator, job board or application platform (``core.aggregators``, the one list);
  * not the programme's own name, and no programme word (scholarship, fellowship, apply, ...)
    unless the name run together IS the host's label ("Scholarship America" on scholarshipamerica.org);
  * it names THIS host (``names_host``): the name run together, its initials, or one of its words
    (4+ letters) matches the label of the host's registrable domain ("Krell Institute" and
    krellinst.org, "AAUW" and aauw.org, "University Grants Commission" and ugc.ac.in). A sponsor's
    Organization node, a microsite's own name ("Build Your Future" on withgoogle.com) or a slogan
    never pass. Precision over recall: a host with no such name keeps its host (the site hides it).
A segmented candidate ("Home | Krell Institute", "AAUW : Empowering women since 1881") is split
and its segments are tried in order.
"""
from __future__ import annotations

import html as _html
import json
import re
from typing import Any, Iterable, List, Optional, Tuple

from core import aggregators, jobmeta
from core import official_link as ol

SOURCES = ("og_site_name", "ld_org", "ld_website", "title")
PAGE_SOURCES = ("og_site_name", "ld_org", "ld_website")  # a programme page: never its <title>
MAX_CHARS = 80
MAX_WORDS = 8
MIN_WORD = 4  # shortest name word that may match inside a host label

_HOSTNAME = re.compile(r"^(?:https?://)?(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?:/\S*)?$", re.I)
_PIPE = re.compile(r"\s(?:\||::|·|»|•)\s")  # a title separator (dashes join real names: "Texas State University - San Marcos")
_SEGMENTS = re.compile(r"\s+(?:\||-|–|—|::|:|·|»|•)\s+|(?<=\w):\s+")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_WELCOME = re.compile(r"^(?:welcome\s+to\s+(?:the\s+)?)", re.I)
_TRAILING_HOME = re.compile(r"\s+(?:home\s*page|homepage|home|official\s+(?:web\s*)?site|website)$", re.I)
_LINKISH = re.compile(r"https?://|www\.|@|\.(?:com|org|net|edu)\b", re.I)
_PROGRAMME_WORD = re.compile(
    r"\b(?:scholarships?|fellowships?|grants?|internships?|awards?|prizes?|programs?|programmes?|competitions?|"
    r"hackathons?|challenges?|apply|application|applications|admissions?|deadlines?|courses?|jobs?|careers?|"
    r"vacanc(?:y|ies)|news|blog|events?|login|log in|sign in|scholars|fellows|portal|candidates?|forms?|submit|"
    r"formation|bourses?|becas?|stipendi(?:um|en))\b", re.I)
# Words many organisations share: they never show by themselves that a name is this host's ("Life Science
# Incubator" is not creagenincubator.com), though a host label that IS one of them still matches it exactly.
_SHARED_WORDS = frozenset({
    "incubator", "accelerator", "ventures", "venture", "capital", "partners", "group", "labs", "lab", "tech",
    "digital", "health", "data", "science", "sciences", "research", "institute", "foundation", "university",
    "college", "school", "academy", "society", "association", "council", "center", "centre", "network", "project",
    "international", "global", "national", "community", "education", "business", "design", "music", "studio",
    "studios", "media", "systems", "solutions", "services", "software", "online", "world", "india", "america",
    "american", "trust", "fund", "office", "agency", "program", "programme", "scholarship", "fellowship", "grant",
})
_SLOGAN = re.compile(r"^(?:we|we're|we are|our|your|you|join|discover|learn|get|become|why|how|what|select|"
                     r"choose|find|explore|meet|make|build|empowering|welcome)\b", re.I)
# A site-section label in front of the name ("Corporate NTU" on ntu.edu.sg): the section, not the organisation.
_SECTION_PREFIX = re.compile(r"^(?:corporate|main|official|central|global)\s", re.I)
_GENERIC = frozenset({
    "home", "homepage", "home page", "welcome", "index", "main", "main page", "start", "start page", "default",
    "official website", "official site", "website", "web site", "site", "portal", "page", "untitled",
    "untitled document", "document", "new page", "about", "about us", "contact", "contact us",
    "apply", "apply now", "apply here", "apply online", "register", "registration", "login", "log in",
    "sign in", "sign up", "menu", "search", "skip to content", "skip to main content",
    "not found", "page not found", "404", "403", "error", "access denied", "forbidden", "just a moment",
    "attention required", "coming soon", "under construction", "maintenance", "loading",
    "wordpress", "my blog", "my wordpress blog", "my site", "my website", "another wordpress site",
    "drupal", "joomla", "wix", "squarespace", "weebly", "webflow", "hubspot", "ghost", "medium", "notion",
    "google sites", "sites", "github", "github pages", "blogger", "tumblr", "linktree", "eventbrite",
    "typeform", "google forms", "google docs", "jotform", "wufoo",
})
_JOINERS = frozenset({"the", "of", "and", "for", "at", "in", "on", "a", "an", "to", "de", "la", "le", "du",
                      "des", "der", "die", "und", "et", "y", "e", "di", "da", "do"})
# A name that ends in one of these is an organisation even with a programme word in it ("University Grants
# Commission"); "... Fellowship Program" is not.
_ORG_NOUNS = frozenset({
    "commission", "foundation", "institute", "institution", "council", "society", "association", "trust", "agency",
    "ministry", "department", "university", "college", "academy", "school", "centre", "center", "fund", "board",
    "authority", "corporation", "company", "inc", "ltd", "llc", "gmbh", "organization", "organisation", "network",
    "alliance", "federation", "union", "consortium", "laboratory", "laboratories", "office", "service", "bureau",
})
_ORG_TYPES = ("organization", "organisation", "collegeoruniversity", "corporation", "ngo", "governmentorganization",
              "educationalorganization", "researchorganization", "nonprofit", "fundingagency", "library",
              "museum", "school", "hospital", "consortium", "project")


# Shared hosting: every subdomain is someone else's site, so the registrable domain's name is never theirs.
HOSTING_HOSTS = (
    "google.com", "forms.gle", "notion.site", "notion.so", "medium.com", "substack.com", "github.io",
    "github.com", "gitlab.io", "wordpress.com", "wixsite.com", "linktr.ee", "eventbrite.com", "typeform.com",
    "airtable.com", "youtube.com", "forms.office.com", "hackmd.io", "canva.site",
    "carrd.co", "webflow.io", "netlify.app", "vercel.app", "pages.dev", "blogspot.com", "tumblr.com",
    "x.com", "twitter.com", "facebook.com", "instagram.com", "luma.com", "lu.ma", "meetup.com",
    "web.app", "firebaseapp.com", "herokuapp.com", "glitch.me", "replit.app", "repl.co", "framer.website",
    "framer.app", "weebly.com", "squarespace.com", "godaddysites.com", "mystrikingly.com", "wixstudio.io",
)


def parent_host(host: Any) -> str:
    """The registrable domain a subdomain host belongs to ("connect.wooster.edu" -> "wooster.edu",
    "tigpsip.apps.sinica.edu.tw" -> "sinica.edu.tw"), whose homepage names the organisation that runs the
    subdomain; '' when the host is its own registrable domain, or the domain is shared hosting
    (``HOSTING_HOSTS``), an aggregator, platform, ATS or other excluded host (their name is never the
    subdomain owner's)."""
    host = str(host or "").lower().strip(".")
    host = host[4:] if host.startswith("www.") else host
    parent = ol.registrable(host) or ""
    if not parent or parent == host:
        return ""
    if (any(parent == h or parent.endswith("." + h) for h in HOSTING_HOSTS) or ol.is_excluded_host(parent)
            or aggregators.is_platform_host(parent) or jobmeta.is_ats_host(parent)):
        return ""
    return parent


def site_name(raw: Any, host: Any) -> Optional[str]:
    """A page's own ``og:site_name`` as an organiser name: an unsegmented name as stated (the legacy
    ``site_name`` rule), a segmented one ("GuariniGRAD | Guarini School of ...", "SPTHB THESIS Program | Step
    into a career that matters.") only through ``accept`` (a segment that names this host), else None. A site
    title is not an organiser name just because it sits in og:site_name."""
    text = " ".join(_html.unescape(str(raw or "")).split())
    if not text:
        return None
    if not _PIPE.search(text):
        return text
    return accept(text, host)


def is_hostname(value: Any) -> bool:
    """A bare host name or URL ("krellinst.org", "https://www.cis.mpg.de/x"): no spaces, a dot, a letter TLD."""
    return bool(isinstance(value, str) and " " not in value.strip() and _HOSTNAME.match(value.strip()))


def host_of_name(value: Any) -> str:
    """The host a hostname-shaped organiser names ("https://www.krellinst.org/" -> "krellinst.org"); '' if none."""
    if not is_hostname(value):
        return ""
    text = value.strip().lower()
    text = re.sub(r"^https?://", "", text).split("/", 1)[0]
    return text[4:] if text.startswith("www.") else text


def host_label(host: Any) -> str:
    """The first label of the host's registrable domain ("www.krellinst.org" -> "krellinst")."""
    registrable = ol.registrable(str(host or ""))
    return registrable.split(".", 1)[0] if registrable else ""


def _words(name: str) -> List[str]:
    return [w.casefold() for w in _WORD.findall(name)]


def names_host(name: str, host: Any) -> bool:
    """True when ``name`` evidently names ``host``: run together, its initials, or a 4+ letter word of it is the
    host's label (or a part of it)."""
    label = re.sub(r"[^a-z0-9]", "", host_label(host))
    words = _words(name)
    if not label or not words:
        return False
    main = [w for w in words if w not in _JOINERS] or words
    if label in ("".join(words), "".join(main)):
        return True
    if len(label) >= 2 and label in ("".join(w[0] for w in words), "".join(w[0] for w in main)):
        return True
    if _initials_then_words(main, label):
        return True
    joined = re.sub(r"[^a-z0-9]", "", ol.registrable(str(host or "")))
    if len(joined) > len(label) and joined in ("".join(words), "".join(main)):
        return True  # "Bitcamp" on bit.camp: the whole registrable domain run together
    for w in main:
        if w == label:
            return True
        if w not in _SHARED_WORDS and ((len(w) >= MIN_WORD and w in label) or (len(label) >= MIN_WORD and label in w)):
            return True
    return False


def _initials_then_words(main: List[str], label: str) -> bool:
    """The label is the initials of the name's leading words followed by its remaining words run together
    ("The Garden Club of America" on gcamerica.org: g + c + america), with at least two initials and a
    remaining part of 4+ letters."""
    for k in range(2, len(main)):
        rest = "".join(main[k:])
        if len(rest) >= MIN_WORD and label == "".join(w[0] for w in main[:k]) + rest:
            return True
    return False


def _norm(text: str) -> str:
    return " ".join(_words(text))


def _tidy(raw: Any) -> str:
    text = " ".join(_html.unescape(str(raw or "")).split())
    text = _WELCOME.sub("", text)
    text = _TRAILING_HOME.sub("", text)
    return text.strip(" \t\"'“”‘’|-–—:·•»")


def accept(raw: Any, host: Any, programme: str = "", need_host: bool = True) -> Optional[str]:
    """The organisation name in ``raw`` for ``host``, or None (see the module rules). Segmented text is split and
    its segments tried in order. ``need_host=False`` drops only the names-this-host rule (a caller that already
    trusts the source to be the page's own publisher, such as a seed generator reading an admitted page)."""
    whole = " ".join(_html.unescape(str(raw or "")).split())
    if not whole:
        return None
    parts = [whole] + ([p for p in _SEGMENTS.split(whole) if p.strip()] if _SEGMENTS.search(whole) else [])
    label = re.sub(r"[^a-z0-9]", "", host_label(host))
    for part in parts:
        name = _tidy(part)
        if _one_ok(name, host, label, programme, need_host):
            return name
    return None


def _one_ok(name: str, host: Any, label: str, programme: str, need_host: bool = True) -> bool:
    if not (2 <= len(name) <= MAX_CHARS) or _SEGMENTS.search(name):
        return False
    words = _words(name)
    if not words or len(words) > MAX_WORDS or not any(c.isalpha() for c in name):
        return False
    if name.endswith((".", "!", "?")) or _LINKISH.search(name) or is_hostname(name):
        return False
    key = _norm(name)
    if key in _GENERIC or aggregators.is_unofficial_org(name, host) or not jobmeta.real_company(name, host):
        return False
    if programme and key == _norm(programme):
        return False
    if _SLOGAN.search(name) or _SECTION_PREFIX.search(name):
        return False
    if len(words) == 1 and name.islower() and words[0] == label:
        return False  # the host restated ("pickeringfellowship")
    if _PROGRAMME_WORD.search(words[-1]):
        return False  # ends in a programme word: a programme's name ("GEM Fellowship"), not its organiser's
    if (_PROGRAMME_WORD.search(name) and words[-1] not in _ORG_NOUNS
            and label not in ("".join(words), "".join(w for w in words if w not in _JOINERS))):
        return False
    return names_host(name, host) or not need_host


# --------------------------------------------------------------------------- reading a page
def _ld_nodes(page: str) -> List[dict]:
    nodes: List[dict] = []

    def walk(item: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(item, list):
            for sub in item:
                walk(sub, depth + 1)
        elif isinstance(item, dict):
            nodes.append(item)
            for key in ("@graph", "mainEntity", "publisher", "author", "isPartOf", "provider", "sourceOrganization"):
                if key in item:
                    walk(item[key], depth + 1)

    for block in ol._LD.findall(page):
        try:
            walk(json.loads(block.strip()))
        except (ValueError, TypeError):
            continue
    return nodes


def _types(node: dict) -> List[str]:
    raw = node.get("@type")
    return [str(t).rsplit("/", 1)[-1].casefold() for t in (raw if isinstance(raw, list) else [raw]) if t]


def _name(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name")
    if isinstance(value, list):
        value = next((v for v in value if isinstance(v, str) and v.strip()), "")
    return value if isinstance(value, str) else ""


def candidates(page: Any, sources: Iterable[str] = SOURCES) -> List[Tuple[str, str]]:
    """(source, raw text) pairs the page states, in ``SOURCES`` order, limited to ``sources``."""
    if not isinstance(page, str) or "<" not in page:
        return []
    wanted = set(sources)
    out: List[Tuple[str, str]] = []
    if "og_site_name" in wanted:
        for tag in ol._META.findall(page):
            attrs = {k.lower(): v for k, v in ol._ATTR.findall(tag)}
            if (attrs.get("property") or attrs.get("name") or "").lower() == "og:site_name" and attrs.get("content"):
                out.append(("og_site_name", attrs["content"]))
    if wanted & {"ld_org", "ld_website"}:
        nodes = _ld_nodes(page)
        if "ld_org" in wanted:
            for node in nodes:
                if any(t.endswith(_ORG_TYPES) for t in _types(node)) and _name(node):
                    out.append(("ld_org", _name(node)))
            for node in nodes:
                if _name(node.get("publisher")):
                    out.append(("ld_org", _name(node.get("publisher"))))
        if "ld_website" in wanted:
            out += [("ld_website", _name(n)) for n in nodes if "website" in _types(n) and _name(n)]
    if "title" in wanted:
        m = ol._TITLE_TAG.search(page)
        if m:
            out.append(("title", re.sub(r"<[^>]+>", " ", m.group(1))))
    return out


def best_name(page: Any, host: Any, programme: str = "",
              sources: Iterable[str] = SOURCES) -> Optional[Tuple[str, str]]:
    """(name, source) of the first acceptable candidate on ``page`` for ``host``, else None."""
    for source, raw in candidates(page, sources):
        name = accept(raw, host, programme)
        if name:
            return name, source
    return None


def page_name(page: Any, url: Any, programme: str = "") -> Optional[Tuple[str, str]]:
    """The organiser's name a programme page states about its own site (never its title), else None."""
    return best_name(page, aggregators.host_of(url), programme, PAGE_SOURCES)


def home_name(page: Any, host: Any) -> Optional[Tuple[str, str]]:
    """The organiser's name a site's homepage states (its title too), else None."""
    return best_name(page, host, "", SOURCES)


# --------------------------------------------------------------------------- the per-host record
# One record per host (``pipeline/org_names`` keeps them). ``state`` is one of STATES:
#   named           the homepage stated an acceptable name (``name``, ``source``, ``url``)
#   no_name         the homepage was read and states no acceptable name
#   fetch_failed    the read failed and no name was ever found
#   robots_blocked  robots.txt disallows the homepage and no name was ever found
# Transitions (``next_record``): read ok -> named | no_name (what the page states now); read failed or
# blocked -> a named record keeps its name (a failed read never removes a fact) with a retry date, anything else
# becomes fetch_failed | robots_blocked. ``due``: no record -> read; named -> again after NAMED_DAYS; no_name ->
# after NO_NAME_DAYS; failed -> backoff 1, 2, 4 ... 30 days by ``fail_count``; robots -> after BLOCKED_DAYS.
# The same read also judges the organiser's logo (``core.org_logo``): an ok read stores ``logo`` (the
# ``org_logo.next_logo`` record the caller passes); a failed or blocked read keeps the earlier ``logo`` untouched.
# A record read before logos were judged (no ``logo``) is due again, on the same backoff as any other read.
STATES = ("named", "no_name", "fetch_failed", "robots_blocked")
# Version of the name rules (``accept``/``names_host``). A ``no_name`` record judged by an older version is due
# again, so a rule that now accepts a name reaches the hosts it would name. 2: leading initials then words
# ("The Garden Club of America" on gcamerica.org), the whole registrable domain run together (bit.camp).
NAME_RULES = 2
NAMED_DAYS = 180
NO_NAME_DAYS = 60
BLOCKED_DAYS = 30
MAX_BACKOFF_DAYS = 30


def backoff_days(fail_count: int) -> int:
    return min(MAX_BACKOFF_DAYS, 2 ** max(0, fail_count - 1))


def next_record(prev: Optional[dict], outcome: str, today: "date", url: str = "",
                named: Optional[Tuple[str, str]] = None, logo: Optional[dict] = None) -> dict:
    """The host's record after one homepage read. ``outcome``: ok | failed | robots; ``named``: ``home_name``'s
    answer for an ok read; ``logo``: the ``org_logo.next_logo`` record of an ok read (None: logos not judged)."""
    from datetime import timedelta
    day = today.isoformat()
    prev = prev if isinstance(prev, dict) else {}
    if outcome == "ok":
        if named:
            rec = {"state": "named", "name": named[0], "source": "home_" + named[1], "url": url, "checked_at": day,
                   "retry_after": (today + timedelta(days=NAMED_DAYS)).isoformat()}
        else:
            rec = {"state": "no_name", "url": url, "checked_at": day, "rules": NAME_RULES,
                   "retry_after": (today + timedelta(days=NO_NAME_DAYS)).isoformat()}
        logo = logo if logo is not None else prev.get("logo")
        if isinstance(logo, dict):
            rec["logo"] = logo
        return rec
    fails = int(prev.get("fail_count") or 0) + 1
    wait = BLOCKED_DAYS if outcome == "robots" else backoff_days(fails)
    rec = dict(prev) if prev.get("state") == "named" else {
        "state": "robots_blocked" if outcome == "robots" else "fetch_failed", "url": url}
    if isinstance(prev.get("logo"), dict):
        rec["logo"] = prev["logo"]  # a failed read never removes a logo
    rec.update(fail_count=fails, last_attempt=day, retry_after=(today + timedelta(days=wait)).isoformat())
    return rec


def due(rec: Optional[dict], today: "date") -> bool:
    if not isinstance(rec, dict) or rec.get("state") not in STATES:
        return True
    if rec.get("state") in ("named", "no_name") and not isinstance(rec.get("logo"), dict):
        return True  # read before logos were judged
    if rec.get("state") == "no_name" and int(rec.get("rules") or 1) < NAME_RULES:
        return True  # judged "no name" by older name rules: read again with the current ones
    return str(rec.get("retry_after") or "") <= today.isoformat()


def stated_name(rec: Optional[dict]) -> Optional[dict]:
    """The ``organizer_name`` a host's record gives its rows ({name, source, url}), or None."""
    if isinstance(rec, dict) and rec.get("state") == "named" and rec.get("name"):
        return {"name": rec["name"], "source": rec.get("source") or "home", "url": rec.get("url") or ""}
    return None
