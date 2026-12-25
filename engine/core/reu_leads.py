"""NSF REU Site leads: pure logic (no I/O).

NSF's public Award Search API lists the REU Site awards that are active. An award is only a LEAD: it names a
site (title, institution, state, end date) but is not the programme's page, and it has no dates we may serve.
The served page must be the site's own official page, confirmed by ``core.official_link.confirm`` plus an
"REU" check. ``pipeline/reu_leads`` does the fetching and writes the state and seeds; this module only parses,
ranks and judges, so it is unit-tested offline from fixtures.

No personal data is kept: the API returns PI names, emails and phones with every award, and ``parse_awards``
copies only ``award_id, title, institution, state, exp_date``, public programme URLs found in the abstract and
``org_host``: the institution's host part of the PI address (``chem.example.edu``), never the address itself.
It only points the finder at the institution's (often the department's) own site; free-mail hosts are dropped.
``division`` (NSF division, e.g. ``CHE``) names the department hosts worth a look (``chem.<domain>``).
"""

from __future__ import annotations

import html
import re
import unicodedata
import urllib.parse
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import official_link as ol
from core import strong_facts
from core.url_clean import find_urls

API_URL = "https://api.nsf.gov/services/v1/awards.json"
SEED_ORIGIN = "nsf_reu_lead"
MAX_HINTS = 2
MAX_NAME = 150
# NSF / federal hosts are the funder's, never the programme's own page.
NSF_HOSTS = ("nsf.gov", "research.gov", "grants.gov", "doi.org", "usa.gov")
OFFICIAL_RETRY_DAYS = 30
# Bump when the finding or confirming rules change: records made by older rules (not confirmed) are read again.
FINDER_VERSION = 4
# A page a person reviewed (data/operations/reu_pages.json) is confirmed on its own basis (``confirm_reviewed``).
REVIEWED_BASIS = "reviewed_page"
FETCH_BACKOFF_START_DAYS, FETCH_BACKOFF_MAX_DAYS = 1, 30

_REU_TITLE = re.compile(r"\bREU\s+Sites?\b", re.I)
_REU_PROGRAM = re.compile(r"UNDERGRAD\w*\s+SITES", re.I)
NAME_LINE_MAX = 200   # a longer line is running text, not a site's name
_REU_PAGE = re.compile(r"\bREUs?\b|research\s+experiences?\s+(?:for|in)\s+undergraduates?", re.I)
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset({"of", "the", "at", "and", "in", "for", "a", "an", "inc", "llc"})
_GENERIC = frozenset({"university", "college", "institute", "school", "state", "technology", "tech", "research",
                      "foundation", "corporation", "system", "campus", "engineering", "experiment", "station",
                      "community", "polytechnic", "science", "sciences"})
_STATE = re.compile(r"^[A-Z]{2}$")
_DIVISION = re.compile(r"^[A-Z]{2,5}$")
# NSF division -> the department host labels a university commonly uses for it (a word list, no per-site code).
DEPT_LABELS = {"PHY": ("physics",), "CHE": ("chem", "chemistry"), "MMS": ("math",), "DMS": ("math",),
               "AST": ("astro", "physics"), "MRS": ("mse", "physics"), "DMR": ("mse", "physics"),
               "IIC": ("bio", "biology"), "DBI": ("bio", "biology"), "HCCE": ("cs", "cse"), "CNS": ("cs", "cse"),
               "EEC": ("engineering", "eng"), "GCP": ("geo", "geology"), "OCE": ("ocean", "geo"), "EAR": ("geo", "geology"),
               "SCP": ("psych", "psychology"), "SMA": ("psych", "psychology")}
# Legal-entity words in NSF awardee names ("Regents of the University of Michigan", "... Research Foundation") and
# state system names ("SUNY at Albany" is "University at Albany" on its own site): a homepage never has to carry them.
_LEGAL = frozenset({"regents", "board", "trustees", "obo", "nshe", "corporation", "corp", "enterprises", "foundation",
                    "main", "campus", "univ", "inc", "llc", "research", "suny", "cuny"})
# Mail-server labels in an address host ("mail.wvu.edu"): not a department site.
_MAIL_LABELS = frozenset({"mail", "email", "e-mail", "exchange", "student", "students", "alumni", "my", "post"})


# --------------------------------------------------------------------------- parsing the API response
def _iso(mdy: Any) -> Optional[str]:
    try:
        return datetime.strptime(str(mdy).strip(), "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def clean_institution(name: Any) -> str:
    """'OHIO STATE UNIVERSITY, THE' -> 'The Ohio State University'; all-caps names are title-cased."""
    text = " ".join(str(name or "").split())
    m = re.match(r"^(.*?),\s*the$", text, re.I)
    if m:
        text = "The " + m.group(1)
    if text.removeprefix("The ").isupper():
        text = " ".join(w if w in ("of", "at", "the", "and") else w.capitalize() for w in text.lower().split())
        text = text[:1].upper() + text[1:]
    return text


def site_title(award_title: Any) -> str:
    """The award title without the 'REU Site:' prefix."""
    text = " ".join(str(award_title or "").split())
    text = re.sub(r"^(?:collaborative research\s*:\s*)?REU\s+Sites?\s*[:\-–—]?\s*", "", text, flags=re.I)
    return text.strip()


# Words every REU page carries: they never tell one site from another, so they are not matched as title words.
_REU_GENERIC = frozenset({"reu", "reus", "site", "sites", "research", "researchers", "experience", "experiences",
                          "undergraduate", "undergraduates", "undergrad", "students", "student", "program", "programs",
                          "summer", "training", "opportunities", "opportunity", "renewal", "collaborative", "nsf"})


def site_topic(award_title: Any) -> str:
    """The site title without words every REU page carries ("Research Experiences for Undergraduates in
    Robotics" -> "in Robotics"): what tells this site from another. Pure."""
    return " ".join(w for w in re.findall(r"\S+", site_title(award_title))
                    if not set(_words(w)) or not set(_words(w)) <= _REU_GENERIC)


def is_nsf_host(host: Any) -> bool:
    h = str(host or "").lower()
    return any(h == n or h.endswith("." + n) for n in NSF_HOSTS)


def hint_urls(abstract: Any) -> List[str]:
    """Programme URLs the award abstract names (non-NSF, non-excluded hosts), at most MAX_HINTS. The abstract
    itself is never stored."""
    found: List[str] = []
    for raw in find_urls(abstract):
        url = ol.clean_url(raw)
        if not url:
            continue
        host = urllib.parse.urlsplit(url).hostname or ""
        if is_nsf_host(host) or ol.is_excluded_host(host) or any(ol.same_url(url, f) for f in found):
            continue
        found.append(url)
        if len(found) >= MAX_HINTS:
            break
    return found


def org_host(email: Any) -> str:
    """The institution host of an address (``a@chem.x.edu`` -> ``chem.x.edu``; ``a@mail.x.edu`` -> ``x.edu``), or ''
    for free-mail, NSF, excluded or malformed hosts. Only the host is returned; the address is never kept."""
    text = str(email or "").strip().lower()
    if text.count("@") != 1:
        return ""
    host = text.split("@", 1)[1].strip(".")
    if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", host):
        return ""
    reg = ol.registrable(host)
    if not reg or reg in ol.FREE_MAIL_DOMAINS or is_nsf_host(reg) or ol.is_excluded_host(reg):
        return ""
    labels = host[: -len(reg)].strip(".").split(".") if host != reg else []
    while labels and labels[0] in _MAIL_LABELS:
        labels.pop(0)
    return ".".join(labels + [reg])


def parse_awards(payload: Any, today: date) -> Tuple[List[Dict[str, Any]], int]:
    """(leads, total_count) from one API response. Raises ValueError on an error or unexpected shape.

    A lead is an award whose title names an 'REU Site' (or whose funding program is the REU sites one) and
    whose end date is on or after ``today``. Only the five lead fields plus hint URLs are kept."""
    response = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(response, dict):
        raise ValueError("unexpected NSF response shape")
    notes = response.get("serviceNotification")
    if notes:
        raise ValueError("NSF API notification: %s" % str(notes)[:200])
    awards = response.get("award")
    if awards is None:
        awards = []
    if not isinstance(awards, list):
        raise ValueError("unexpected NSF award list")
    total = int((response.get("metadata") or {}).get("totalCount") or 0)
    leads: List[Dict[str, Any]] = []
    for award in awards:
        if not isinstance(award, dict):
            continue
        title = " ".join(str(award.get("title") or "").split())
        if not (_REU_TITLE.search(title) or _REU_PROGRAM.search(str(award.get("fundProgramName") or ""))):
            continue
        exp = _iso(award.get("expDate"))
        award_id = str(award.get("id") or "").strip()
        institution = clean_institution(award.get("awardeeName"))
        if not (exp and award_id.isdigit() and institution and site_title(title)) or exp < today.isoformat():
            continue
        state = str(award.get("awardeeStateCode") or "").strip().upper()
        lead = {"award_id": award_id, "title": title, "institution": institution,
                "state": state if _STATE.match(state) else "", "exp_date": exp,
                "hints": hint_urls(award.get("abstractText"))}
        host = org_host(award.get("piEmail"))
        if host:
            lead["org_host"] = host
        division = str(award.get("divAbbr") or "").strip().upper()
        if _DIVISION.match(division):
            lead["division"] = division
        leads.append(lead)
    return leads, total


# --------------------------------------------------------------------------- institution -> domain
def _words(text: Any) -> List[str]:
    return _WORD.findall(str(text or "").casefold())


def name_words(institution: Any) -> List[str]:
    return [w for w in _words(institution) if w not in _STOP]


def core_words(institution: Any) -> List[str]:
    """Distinctive institution words (no 'university', 'state', ...); all words when nothing else remains."""
    words = name_words(institution)
    return [w for w in words if w not in _GENERIC] or words


def domain_guesses(institution: Any, limit: int = 5) -> List[str]:
    """Registrable domains an institution's own site may use, most likely first. Guesses only: each is
    verified on its homepage (``homepage_matches``) before use."""
    words = name_words(institution)
    core = core_words(institution)
    if not core:
        return []
    slug = "".join(core)
    names: List[str] = []
    if words and words[0] == "university":
        names.append("u" + slug)
    names.append(slug)
    acronym = "".join(w[0] for w in words)
    if len(acronym) >= 3:
        names.append(acronym)
    if words and words[0] == "university" and len(core) >= 2:
        names.append("u" + "".join(w[0] for w in core))
    if "university" in words or "college" in words:
        names.append(slug + "u")
    out: List[str] = []
    for n in names:
        for tld in ("edu", "org"):
            d = "%s.%s" % (n, tld)
            if d not in out and (tld == "edu" or not ({"university", "college"} & set(words))):
                out.append(d)
    return out[:limit]


def _prefix_hit(token: str, page_words: Iterable[str]) -> bool:
    return any(w == token or (len(token) >= 4 and (w.startswith(token) or token.startswith(w) and len(w) >= 4))
               for w in page_words)


def _head(page: str) -> str:
    """The page's own name: <title>, og:title and og:site_name."""
    heads = [m.group(1) for m in [ol._TITLE_TAG.search(page)] if m]
    for tag in ol._META.findall(page):
        attrs = {k.lower(): v for k, v in ol._ATTR.findall(tag)}
        if (attrs.get("property") or attrs.get("name") or "").lower() in ("og:title", "og:site_name"):
            heads.append(attrs.get("content", ""))
    return " ".join(heads)


def homepage_matches(institution: Any, page: Any, head_only: bool = False) -> bool:
    """True when a homepage carries every word of the institution's name (legal-entity words aside). For a
    guessed domain (``head_only``) the words must be in the page's own name (title, og:title, og:site_name):
    the University of Washington's homepage mentions "state" somewhere but is not Washington State's."""
    if not isinstance(page, str) or not page.strip():
        return False
    words = set(_words(_head(page) if head_only else ol._page_text(page)[:20000]))
    # every word, generic ones too ("University of Rochester" is not RIT), except legal-entity words
    tokens = [w for w in name_words(institution) if w not in _LEGAL] or name_words(institution)
    return bool(tokens) and all(_prefix_hit(t, words) for t in tokens)


def domain_from_hints(hints: Iterable[str], institution: Any) -> Optional[str]:
    """The registrable domain of a hint URL when it is plausibly the institution's own: an .edu name, or a
    name that carries one of the institution's distinctive words."""
    core = core_words(institution)
    for url in hints:
        reg = ol.registrable(url)
        if not reg or is_nsf_host(reg):
            continue
        label = reg.split(".")[0]
        if reg.endswith(".edu") or any(len(t) >= 4 and t in label for t in core):
            return reg
    return None


def site_hosts(lead: Dict[str, Any], domain: Optional[str], main: Optional[str] = None) -> List[str]:
    """Hosts to look for the site's page on: the department host from ``org_host`` when it is under the
    institution's domain, the department hosts its NSF division suggests (``DEPT_LABELS``), then ``main`` (the
    host whose homepage verified the domain), else ``www.`` + the domain (a bare domain often has no web server
    of its own). Pure."""
    if not domain:
        return []
    main = main if main and main != domain else "www." + domain
    dept = str(lead.get("org_host") or "")
    hosts = [dept] if dept.endswith("." + domain) and dept != main else []
    hosts += ["%s.%s" % (label, domain) for label in DEPT_LABELS.get(str(lead.get("division") or ""), ())]
    return list(dict.fromkeys(h for h in hosts + [main] if h))


# "(BUEE)", "(SynBREU2.0)": the version number is not part of the name.
_ACRONYM = re.compile(r"\(([A-Za-z][A-Za-z0-9-]{2,11}?)(?:\s?\d\.\d)?\)")
_NOT_ACRONYM = frozenset({"reu", "reus", "nsf", "usa", "stem", "iot", "phd"})


def title_acronyms(title: Any) -> List[str]:
    """The site's own short names in its award title ("... Environment Program (BUEE)" -> ["buee"]), lowercased:
    a site often lives at ``<acronym>.<institution domain>``. Generic ones (REU, NSF, STEM) are dropped. Pure."""
    out = [a.lower() for a in _ACRONYM.findall(str(title or "")) if sum(c.isupper() for c in a) >= 2]
    return [a for a in dict.fromkeys(out) if a not in _NOT_ACRONYM]


def _squash(text: Any) -> str:
    return "".join(_words(text))


def site_markers(title: Any) -> List[str]:
    """The site's short names, squashed to letters and digits: its own acronyms ("(H-CORE)" -> "hcore") and the
    initials of its topic words ("Aquatic Sciences, Engineering, and Technology" -> "aset"), 3 to 8 letters. A
    site's pages often live under such a name ("/hcore/", "/aset-research-experience-undergrads-reu"). Pure."""
    out = [_squash(a) for a in title_acronyms(title)]
    words = [w for w in _words(re.sub(r"\([^)]*\)", " ", site_topic(title))) if w not in _STOP and not w.isdigit()]
    initials = "".join(w[0] for w in words)
    if 3 <= len(initials) <= 8:
        out.append(initials)
    return [m for m in dict.fromkeys(out) if len(m) >= 3 and m not in _NOT_ACRONYM]


_YEAR_TOKEN = re.compile(r"^(?:19|20)\d{2}$")
# Words of a segment that holds past cohorts, not the site's current page ("/reu-archive", "/past-reu").
_PAST_WORDS = frozenset({"archive", "archives", "archived", "past", "previous", "former"})


def _names_site(segment: str, markers: Iterable[str]) -> bool:
    """A path segment that names an REU site: REU ("reu-program", "moereu"), "research experiences for
    undergraduates", or one of the site's markers; never one that names a year (a past cohort's page)."""
    words = _words(urllib.parse.unquote(segment))
    if not words or any(_YEAR_TOKEN.match(w) or w in _PAST_WORDS for w in words):
        return False
    base = re.sub(r"\.\w{2,5}$", "", urllib.parse.unquote(segment).lower())
    marks = set(markers)
    if _squash(base) in marks or marks & set(words):
        return True
    if any(w in ("reu", "reus") or (len(w) > 4 and w.endswith("reu")) for w in words):
        return True  # "moereu", never "...reus" ("aureus", "hylocereus")
    # "research experiences for undergraduates", not "undergraduate research" (an office or a list of options)
    return {"research"} <= set(words) and bool({"experience", "experiences"} & set(words)) \
        and bool({"undergraduate", "undergraduates", "undergrad", "undergrads"} & set(words))


def site_root(url: Any, markers: Iterable[str] = ()) -> Optional[str]:
    """The shortest ancestor of ``url`` whose last segment names an REU site (``_names_site``):
    ``x.edu/hcore/what-is-h-core/`` -> ``x.edu/hcore/``, ``x.edu/pas/undergraduate/reu/schedule.html`` ->
    ``x.edu/pas/undergraduate/reu/``. A URL the index lists is often a sub-page of the site; its root is the site's
    own page. None when no segment names a site, or the root is a story, people page or file. Pure."""
    clean = ol.clean_url(url)
    if not clean:
        return None
    parts = urllib.parse.urlsplit(clean)
    if parts.query:
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    marks = list(markers)
    for i, seg in enumerate(segments):
        if _names_site(seg, marks):
            last = i == len(segments) - 1
            path = "/" + "/".join(segments[: i + 1]) + ("" if last and not parts.path.endswith("/") else "/")
            root = "%s://%s%s" % (parts.scheme, parts.netloc, path)
            return None if is_bad_path(root) else root
    return None


# Host labels of a newsroom, events, alumni, career-services or library repository site: their pages are stories,
# lists of other programmes or archived reports, never an REU site's own page.
_OTHER_HOSTS = frozenset({"news", "newsroom", "events", "calendar", "today", "magazine", "alumni", "giving", "stories",
                          "library", "lib", "libraries", "digitalcommons", "scholarworks", "repository", "career",
                          "careers", "careercenter", "careerservices"})
# A last path segment that names a list or a database of programmes ("national-science-foundation-reu-database").
_LIST_WORDS = frozenset({"database", "databases", "directory", "list", "listing", "listings", "lists"})


def is_other_site(url: Any) -> bool:
    """A page on a newsroom, events, alumni, career-services or library host, or whose last segment names a list,
    a database or an archive of past cohorts: never one REU site's current page. Pure."""
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    reg = ol.registrable(host)
    labels = host[: -len(reg)].strip(".").split(".") if reg and host != reg else []
    last = parts.path.rstrip("/").rsplit("/", 1)[-1]
    last_words = set(_words(urllib.parse.unquote(last)))
    return bool(_OTHER_HOSTS & set(labels) or (_LIST_WORDS | _PAST_WORDS) & last_words)


def _root_score(root: str, lead: Dict[str, Any], domain: str) -> Optional[Tuple[int, int]]:
    """(score, local) of one site root for a lead, or None when it is off the institution's domain, a story or on
    a newsroom host. score: 2 per site marker and 1 per title word in the host labels and path; local: the root is on
    the award's department host, plus 1 when it carries a department word of the award's NSF division."""
    if ol.registrable(root) != domain or is_bad_path(root):
        return None
    parts = urllib.parse.urlsplit(root)
    host = (parts.hostname or "").lower()
    labels = host[: -len(domain)].strip(".").split(".") if host != domain else []
    if is_other_site(root):
        return None
    markers = set(site_markers(lead.get("title")))
    tokens = set(ol.title_tokens(site_topic(lead.get("title")), lead.get("institution")))
    words = set(_words(urllib.parse.unquote(parts.path))) | {w for lab in labels for w in _words(lab)}
    squashed = {_squash(seg) for seg in parts.path.split("/") if seg} | set(labels)
    dept_host = str(lead.get("org_host") or "").removeprefix("www.")
    dept_words = {w for label in DEPT_LABELS.get(str(lead.get("division") or ""), ()) for w in _words(label)}
    local = int(dept_host.endswith("." + domain) and host.removeprefix("www.") == dept_host) \
        + int(bool(dept_words & words))
    return 2 * len(markers & (words | squashed)) + len(tokens & words), local


def rank_roots(roots: Iterable[str], lead: Dict[str, Any], domain: Optional[str], limit: int = 4) -> List[str]:
    """Site roots (``site_root``) from the institution's index most likely to be this lead's page, best first:
    by score (``_root_score``), department, shortest path. A bare REU root (no marker or title word) is another
    site's as often as this one's: it is kept only on the award's department, or when the institution has at most
    two of them (two reads cannot pick the wrong one of many); at most two bare roots per lead. Pure."""
    scored: List[Tuple[int, int, int, str]] = []
    for root in dict.fromkeys(roots):
        got = _root_score(root, lead, domain) if domain else None
        if got is not None:
            scored.append((-got[0], -got[1], len(urllib.parse.urlsplit(root).path), root))
    scored.sort()
    named = [r for s, _, _, r in scored if s < 0]
    bare = [(local, r) for s, local, _, r in scored if s == 0]
    bare_ok = [r for local, r in bare if local < 0] or ([r for _, r in bare] if len(bare) <= 2 else [])
    return (named[:limit] + bare_ok[:2])[:limit]


def probe_landed(probe: str, final: str) -> bool:
    """A guessed URL counts only where it landed on itself: the same host, and for a path (``/reu``) a final URL
    that still names REU. A guess redirected to a department's front page or another host is no page. Pure."""
    p, f = urllib.parse.urlsplit(probe), urllib.parse.urlsplit(str(final or probe))
    if (p.hostname or "").removeprefix("www.") != (f.hostname or "").removeprefix("www."):
        return False
    return p.path.strip("/") == "" or is_reu_path(str(final or probe))


# --------------------------------------------------------------------------- candidate pages
def _path_tokens(url: str) -> List[str]:
    p = urllib.parse.urlsplit(url)
    return _words(urllib.parse.unquote(p.netloc.split(".")[0] + " " + p.path))


_BAD_PATH = re.compile(r"/(?:news|events?|blog|people|person|profiles?|faculty|staff|calendar|stories|story|"
                       r"press|directory|tag|category|alumni|publications?|wp-content|blogs)(?:/|\.\w{2,5}$|$)", re.I)
# A path segment joining such words ("news-events", "press-releases", "news-and-events") is a story too.
_BAD_SEGMENT = re.compile(r"/(?:[a-z0-9]+-)*(?:news|events?|press|stories|story|blog|alumni)(?:-[a-z0-9]+)*"
                          r"(?:/|\.\w{2,5}$|$)", re.I)
_BAD_EXT = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|jpe?g|png|gif|svg|zip|mp4|xml|json|ics)$", re.I)
# A dated post (/2019/02/08/...) or a slug that tells a story ("nsf-grant-establishes-...", "...-receives-...").
_DATED = re.compile(r"/(?:19|20)\d{2}/\d{1,2}(?:/|$)|/(?:19|20)\d{2}-\d{2}-\d{2}")
_STORY_SLUG = re.compile(r"(?:^|-)(?:establish(?:es|ed)|awarded|receives?|received|wins?|won|announc\w*|"
                         r"launch(?:es|ed)|congratulat\w*|celebrat\w*)(?:-|$)", re.I)


def is_reu_path(url: str) -> bool:
    """A page URL whose host or path names REU or undergraduate research ("research-experiences-undergraduates"),
    and is not a story, people page or file."""
    if is_bad_path(url):
        return False
    words = set(_path_tokens(url))
    return bool({"reu", "reus"} & words or ({"undergraduate", "undergraduates", "undergrad"} & words
                                           and "research" in words))


# A path that is only an REU name: "/reu", "/nsf-reu-program", "/reu.html", "/undergraduate/reu-program.aspx",
# "/research-experiences-for-undergraduates".
_BARE_REU = re.compile(r"^(?:/[^/]+)*?/(?:(?:nsf-?)?reus?(?:-?(?:site|program|programs))?|"
                       r"research-experiences?-(?:for-)?undergrad(?:uate)?s?)"
                       r"(?:/?(?:index\.\w+)?|\.(?:s?html?|php|aspx?))$", re.I)


def is_bad_path(url: str) -> bool:
    """News, events, people pages and non-HTML files: never a programme's own page."""
    path = urllib.parse.urlsplit(url).path
    last = path.rstrip("/").rsplit("/", 1)[-1]
    return bool(_BAD_EXT.search(url) or _BAD_PATH.search(path) or _BAD_SEGMENT.search(path) or _DATED.search(path)
                or _STORY_SLUG.search(last))


def rank_urls(urls: Iterable[str], title: Any, institution: Any = None, limit: int = 3) -> List[str]:
    """Sitemap URLs most likely to be this site's page: the path must name REU (or 'undergraduate research');
    ranked by title-word overlap (a site marker counts twice), then shortest path. A path with no title word is kept only when its last
    segment is a bare REU name ("/reu", "/nsf-reu"): it is read and judged by ``confirm_site``. Pure."""
    tokens = set(ol.title_tokens(site_topic(title), institution))
    markers = set(site_markers(title))
    scored: List[Tuple[int, int, str]] = []
    for url in dict.fromkeys(urls):
        if not is_reu_path(url):
            continue
        words = _path_tokens(url)
        squashed = {_squash(seg) for seg in urllib.parse.urlsplit(url).path.split("/") if seg}
        hits = len(tokens & set(words)) + 2 * len(markers & (set(words) | squashed))
        if tokens and hits == 0 and not _BARE_REU.match(urllib.parse.urlsplit(url).path):
            continue
        scored.append((-hits, len(urllib.parse.urlsplit(url).path), url))
    scored.sort()
    return [u for _, _, u in scored[:limit]]


def rank_links(anchors: Iterable[Tuple[str, str]], lead: Dict[str, Any], domain: Optional[str],
               limit: int = 3) -> List[str]:
    """Links on an REU hub page (a department's or the institution's REU list) likely to be this site's page:
    on the institution's domain, not a story or file, path or anchor text carrying a distinctive title word;
    ranked by title words hit, REU named, shortest path. Pure."""
    tokens = set(ol.title_tokens(site_topic(lead.get("title")), lead.get("institution")))
    scored: List[Tuple[int, int, int, str]] = []
    seen = set()
    for url, text in anchors:
        clean = ol.clean_url(url)
        if not clean or not domain or ol.registrable(clean) != domain or is_bad_path(clean) or clean in seen:
            continue
        seen.add(clean)
        path = urllib.parse.urlsplit(clean).path
        if path.strip("/") == "":
            continue
        words = set(_path_tokens(clean)) | set(_words(text))
        hits = len(tokens & words)
        if hits == 0:
            continue
        reu = bool({"reu", "reus"} & words or _REU_PAGE.search(str(text)))
        scored.append((-hits, -int(reu), len(path), clean))
    scored.sort()
    return [u for _, _, _, u in scored[:limit]]


def named_link(anchors: Iterable[Tuple[str, str]], lead: Dict[str, Any], domain: Optional[str],
               url: str) -> Optional[str]:
    """A link on a confirmed page whose own anchor text names the site (``official_link.names_title``), on the
    institution's domain and not the page itself: the page may be a list of programmes and the link the site's
    own page, which is read first. Pure."""
    for link, text in anchors:
        clean = ol.clean_url(link)
        if not clean or not domain or ol.registrable(clean) != domain or is_bad_path(clean) or ol.same_url(clean, url):
            continue
        if urllib.parse.urlsplit(clean).path.strip("/") and ol.names_title(text, site_topic(lead.get("title")),
                                                                           lead.get("institution")):
            return clean
    return None


# --------------------------------------------------------------------------- what a title says
def subject_words(lead: Dict[str, Any]) -> List[str]:
    """The award title's words that say what the site studies: no grant rhetoric ("advancing", "workforce") or
    broad words ("science"); all title words when nothing else is left. Pure."""
    tokens = ol.title_tokens(site_topic(lead.get("title")), lead.get("institution"))
    return [t for t in tokens if t not in _GRANT_WORDS and t not in _BROAD] or tokens


def same_programme(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Two awards are one programme (renewed or collaborative): a shared acronym, or most subject words. Pure."""
    if set(title_acronyms(a.get("title"))) & set(title_acronyms(b.get("title"))):
        return True
    x, y = set(subject_words(a)), set(subject_words(b))
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= 0.6


def _says_site(line: str, lead: Dict[str, Any]) -> bool:
    """The line says REU and writes this site's name, every title word of it (3 or more), and is not a sentence."""
    if not _REU_PAGE.search(line) or line.rstrip().endswith((".", "!", "?")):
        return False
    tokens = ol.title_tokens(site_topic(lead.get("title")), lead.get("institution"))
    return len(tokens) >= 3 and set(tokens) <= set(_words(line))


def site_name_line(page: str, lead: Dict[str, Any]) -> str:
    """The page's title, heading or short line that writes this site's name (``_says_site``), or ''. Running text
    (a sentence, a long line) is not a name. Pure."""
    lines = [_head(page)] + [_plain_text(h) for h in _SUBHEADINGS.findall(page)] + ol._page_text(page).split("\n")
    return next((ln.strip() for ln in lines if len(ln) <= NAME_LINE_MAX and _says_site(ln, lead)), "")


def _own_name(page: str) -> str:
    return " ".join([_head(page)] + [_plain_text(h) for h in _H1.findall(page)[:2]])


def title_fit(page: str, lead: Dict[str, Any]) -> int:
    """How well a page names this award: 2 its own name (title, h1) carries most subject words, 1 one of its lines
    does, 0 neither. Used to choose between awards that share a page. Pure."""
    subject = set(subject_words(lead))
    if not subject:
        return 0
    if len(subject & set(_words(_own_name(page)))) / len(subject) >= 0.6:
        return 2
    lines = ol._page_text(page).split("\n")
    return int(len(subject) > 1 and any(len(subject & set(_words(ln))) / len(subject) >= 0.6 for ln in lines))


def _unit_reu_page(url: str, lead: Dict[str, Any]) -> bool:
    """A bare REU page of the unit the award names: every subject word is in the host or path
    ("physics.x.edu/research/reu/", "/chemistry/nsf-reu-program/")."""
    parts = urllib.parse.urlsplit(url)
    where = set(_words((parts.hostname or "") + " " + urllib.parse.unquote(parts.path)))
    subject = set(subject_words(lead))
    return bool(subject) and subject <= where and bool(_BARE_REU.match(parts.path))


def _acronym_page(page: str, lead: Dict[str, Any]) -> bool:
    """The page's own name carries the site's acronym ("SynBREU", "POWER-UP") and the page at least half of the
    other subject words."""
    own = _own_name(page).casefold()
    words = set(_words(ol._page_text(page)))
    for acronym in title_acronyms(lead.get("title")):
        if len(acronym) < 4 or not re.search(r"(?<![a-z0-9])%s(?![a-z])" % re.escape(acronym), own):
            continue
        rest = set(subject_words(lead)) - set(_words(acronym))
        rest = {w for w in rest if not w.startswith(_squash(acronym))}
        if rest and len(rest & words) * 2 >= len(rest):
            return True
    return False


def _named_evidence(page: str, lead: Dict[str, Any], url: str) -> Optional[Dict[str, Any]]:
    """Evidence for a page on the institution's domain that names the site in its own way: writes its name, is the
    named unit's REU page, or carries its acronym. None for a page whose headings name another subject."""
    if heading_names_other_subject(page, lead):
        return None
    line, basis = site_name_line(page, lead), "site_name_on_page"
    if not line and _unit_reu_page(url, lead):
        line, basis = _head(page), "unit_reu_page"
    if not line and _acronym_page(page, lead):
        line, basis = _head(page), "acronym_on_page"
    if not line:
        return None
    quote = " ".join(_CONTACT.sub("", line).split())[:ol.QUOTE_MAX]
    return {"url": ol.clean_url(url), "quote": quote, "title_tokens": basis, "organiser_basis": basis}


# --------------------------------------------------------------------------- confirming
def is_reu_page(page: Any) -> bool:
    """The page says REU or 'Research Experiences for Undergraduates'."""
    return isinstance(page, str) and bool(_REU_PAGE.search(ol._page_text(page)))


_AWARD_NO = re.compile(r"(?:award|grant|nsf|no\.|#|\b[A-Z]{3,4}-)\D{0,25}?(?<![\d.,])([12]\d{6})(?!\d|[.,]\d)", re.I)


def names_award(page: Any, award_id: Any) -> bool:
    """The page names this award's number (``2349136``, ``OCE-2349136``, ``#2349136``) and no other award number:
    a page citing several awards is a list of sites or grants, not this site's own page."""
    aid = str(award_id or "")
    if not (aid.isdigit() and len(aid) == 7 and isinstance(page, str)):
        return False
    text = ol._page_text(page)
    if not re.search(r"(?<![\d.,])%s(?!\d|[.,]\d)" % aid, text):
        return False
    return not ({m for m in _AWARD_NO.findall(text)} - {aid})


_CONTACT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}")


# Posts, not programme pages. Neither og:type "article" nor article:published_time is used: some sites (Drupal)
# mark every page that way.
_ARTICLE = re.compile(r"[\"']@type[\"']\s*:\s*[\"'](?:NewsArticle|BlogPosting)[\"']", re.I)


def is_site_page(page: str, lead: Dict[str, Any], url: str) -> bool:
    """The page is about one REU site, not a department's front, degree or general research page that mentions
    REU: its own title names REU, or its URL does ("/reu", "/moereu", "reu.x.edu"), or its host or last path segment
    is named for the site (a marker, "research-experiences-for-undergraduates"), or its last path segment carries
    the site's topic words ("/summer-systematics-institute")."""
    if _REU_PAGE.search(_head(page)):
        return True
    parts = urllib.parse.urlsplit(url)
    labels = (parts.hostname or "").split(".")
    path_words = _words(urllib.parse.unquote(parts.path))
    if any(w in ("reu", "reus") or (len(w) > 4 and w.endswith(("reu", "reus"))) for w in path_words + labels[:1]):
        return True
    markers = site_markers(lead.get("title"))
    if labels and _squash(labels[0]) in markers or _names_site(parts.path.rstrip("/").rsplit("/", 1)[-1], markers):
        return True  # "/hcore/", "/aset", "/research-experiences-for-undergraduates"
    tokens = set(ol.title_tokens(site_topic(lead.get("title")), lead.get("institution")))
    last = set(_words(urllib.parse.unquote(parts.path.rstrip("/").rsplit("/", 1)[-1])))
    return len(tokens & last) >= 2  # one word ("/applied-physics") is not enough


def _head_says_reu(page: str, lead: Dict[str, Any]) -> bool:
    """The page's own title (<title> / og:title) names REU or a distinctive title word: a programme page, not a
    CV or a grants list that happens to cite the award."""
    head = _head(page)
    tokens = set(ol.title_tokens(site_topic(lead.get("title")), lead.get("institution")))
    return bool(_REU_PAGE.search(head) or tokens & set(_words(head)))


_H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1\s*>", re.I | re.S)


# Topic and heading words too broad to tell one site from another ("Environmental Science" and "Astronomy and
# Planetary Science" share "science").
_BROAD = frozenset({"science", "sciences", "engineering", "technology", "technologies", "studies", "systems",
                    "applied", "advanced", "interdisciplinary", "integrated", "integrative", "innovation", "innovative",
                    "frontier", "frontiers", "modern", "emerging", "century", "future", "methods", "approaches",
                    "ret", "stem"})
# Words of a page heading that name the page kind or its host, not a subject.
_HEADING_PLAIN = frozenset({"internship", "internships", "department", "dept", "home", "homepage", "school", "college", "university", "institute",
                            "center", "centre", "office", "welcome", "about", "overview", "apply", "application",
                            "page", "division", "graduate", "faculty", "national", "foundation", "funded",
                            "supported", "sponsored", "program", "programme", "search", "menu", "main", "content",
                            "projects", "project", "mentors", "participants", "schedule", "contact", "information",
                            "details", "eligibility", "activities", "people"})


def _stem(word: str) -> str:
    return word[:5]


_SUBHEADINGS = re.compile(r"<h[1-4]\b[^>]*>(.*?)</h[1-4]\s*>", re.I | re.S)
# Words of a grant's title that say how or why the site is run, not what it studies.
_GRANT_WORDS = frozenset({"multidisciplinary", "interdisciplinary", "through", "within", "using", "collaborative",
                          "collaboration", "partnerships", "early", "stage", "hsi", "advancing", "enhancing",
                          "fostering", "broadening", "participation", "diversity", "inclusion", "engaging",
                          "engagement", "training", "applying", "tools", "explore", "exploring", "exploration",
                          "leveraging", "unpacking", "pioneering", "next", "generation", "workforce", "development",
                          "mentorship", "innovation", "new"})


def _plain_text(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def heading_names_other_subject(page: str, lead: Dict[str, Any]) -> bool:
    """The page's own headings (its h1, and the first segment of its <title>) name a subject, and neither names
    this site's topic or marker: "Physics and Autonomy REU" is another site than "Theoretical and
    Application-Driven Mathematics", "Alumni of the NWC REU Program" is not the "Physics" site. Words every REU page
    carries, page-kind words ("Department", "Program"), the institution's own words, broad words ("science") and
    words of three letters or fewer are not a subject; a heading with none left ("REU Program", "Research
    Experience for Undergraduates") names no other subject. Stems compare ("Astronomy" names "Astrophysics"). A lower
    heading that says REU and names the topic ("REU in Polymer Science") names this site too. Pure."""
    m = ol._TITLE_TAG.search(page)
    title = m.group(1) if m else ""
    first = re.split(r"\s[|\u2013\u2014-]\s|\s::\s", html.unescape(title).strip(), maxsplit=1)[0]
    headings = [first] + [re.sub(r"<[^>]+>", " ", h) for h in _H1.findall(page)[:1]]
    plain = _REU_GENERIC | _BROAD | _HEADING_PLAIN | _STOP | set(ol.TITLE_STOP_WORDS) \
        | set(name_words(lead.get("institution"))) | {"".join(w[0] for w in name_words(lead.get("institution")))}
    topic = [w for w in _words(site_topic(lead.get("title"))) if len(w) > 3] + site_markers(lead.get("title"))

    def same(a: str, b: str) -> bool:  # "math" ~ "mathematics", "astronomy" ~ "astrophysics"
        return a.startswith(b) or b.startswith(a) or _stem(a) == _stem(b)
    other = named = False
    for heading in headings:
        words = [w for w in _words(html.unescape(heading)) if len(w) > 3 and w not in plain and not w.isdigit()]
        hit = any(same(w, t) for w in words for t in topic)
        named, other = named or hit, other or bool(words and not hit)
    if other and not named:
        lower = [_words(_plain_text(h)) for h in _SUBHEADINGS.findall(page) if _REU_PAGE.search(_plain_text(h))]
        named = any(same(w, t) for words in lower for w in words if len(w) > 3 and w not in plain for t in topic)
    return other and not named  # an h1 is often the department's name ("Biology") above the site's own title


def confirm_site(page: Any, lead: Dict[str, Any], url: str, domain: Optional[str] = None,
                 today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Evidence that ``url``'s page is this REU site's own page, else None.

    Needs ``core.official_link.confirm`` on (site title, institution) and the page must itself say REU or
    'Research Experiences for Undergraduates'; the NSF and other funder or aggregator hosts never pass. A grant's
    title is often not the site's own wording, so a page on the institution's domain also passes when it names the
    site another way (``_named_evidence``) or cites this award's number."""
    if is_nsf_host(urllib.parse.urlsplit(str(url)).hostname) or is_bad_path(str(url)) or is_other_site(url):
        return None  # a hint URL from the award abstract can be a news story about the award
    if not is_reu_page(page):
        return None
    if _ARTICLE.search(page):
        return None  # a news or blog post about the site, not the site's page
    topic = site_topic(lead.get("title"))
    ev = ol.confirm(page, topic, lead.get("institution"), url, organiser_domain=domain, today=today)
    if ev and (not is_site_page(page, lead, str(url)) or heading_names_other_subject(page, lead)):
        ev = None
    if ev or not domain or ol.registrable(url) != domain or ol.is_parked(page):
        return ev
    named = _named_evidence(page, lead, str(url))
    if named:
        return named
    # The page cites this award's number, is on the institution's own domain and its title names REU or the
    # site's topic: it is this site's page even when its wording differs from the award title.
    if names_award(page, lead.get("award_id")) and _head_says_reu(page, lead):
        text = ol._page_text(page)
        aid = str(lead["award_id"])
        line = next((ln for ln in text.split("\n") if aid in ln), "")
        i = line.find(aid)
        quote = _CONTACT.sub("", line[max(0, i - 120): i + 120]).strip()
        return {"url": ol.clean_url(url), "quote": " ".join(quote.split())[:ol.QUOTE_MAX], "title_tokens": "award",
                "organiser_basis": "award_on_page"}
    return None


# --------------------------------------------------------------------------- reviewed pages
_SUMMER_RESEARCH = re.compile(r"summer\s+(?:\w+\s+){0,2}?undergraduate\s+research|"
                              r"undergraduate\s+(?:\w+\s+){0,2}?summer\s+research|"
                              r"summer\s+research\s+(?:program|experience|internship|fellowship)s?"
                              r"[^.\n]{0,60}?\bundergraduate", re.I)
_TYPOGRAPHY = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-",
                             "\u2014": "-", "\u2011": "-", "\u00ad": None, "\u200b": None, "\ufeff": None})


def _quote_key(text: Any) -> str:
    """Text compared without whitespace and typographic marks (markup splits words and punctuation differently)."""
    return "".join(unicodedata.normalize("NFKC", html.unescape(str(text or ""))).translate(_TYPOGRAPHY).split())


def confirm_reviewed(page: Any, entry: Dict[str, Any], url: str, today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Evidence for a reviewed page: it still carries the stored quote and speaks of an REU or a summer
    undergraduate research programme. The host may be another than the institution's: that is what was reviewed."""
    if not isinstance(page, str) or ol.is_parked(page) or is_nsf_host(urllib.parse.urlsplit(str(url)).hostname):
        return None
    text = ol._page_text(page)
    quote = _quote_key(entry.get("quote"))
    if not quote or quote not in _quote_key(text) or not (_REU_PAGE.search(text) or _SUMMER_RESEARCH.search(text)):
        return None
    return {"url": ol.clean_url(url), "quote": " ".join(_CONTACT.sub("", str(entry["quote"])).split())[:ol.QUOTE_MAX],
            "organiser_basis": REVIEWED_BASIS}


def review_pending(record: Optional[Dict[str, Any]], entry: Optional[Dict[str, Any]]) -> bool:
    """A reviewed page that has not been tried: the lead is not confirmed and its quote was not yet found gone."""
    record = record or {}
    return bool(entry) and record.get("outcome") != "confirmed" and record.get("reviewed_miss") != entry.get("url")


# --------------------------------------------------------------------------- records and seeds
def next_retry(outcome: str, today: date, previous: Optional[Dict[str, Any]] = None) -> Tuple[str, int]:
    """(retry_after ISO date, fail_count) for a non-confirmed outcome. fetch_failed backs off 1 day doubling
    up to 30; the others retry after 30 days."""
    if outcome != "fetch_failed":
        return (today + timedelta(days=OFFICIAL_RETRY_DAYS)).isoformat(), 0
    fails = int((previous or {}).get("fail_count") or 0) + 1
    days = min(FETCH_BACKOFF_START_DAYS * 2 ** (fails - 1), FETCH_BACKOFF_MAX_DAYS)
    return (today + timedelta(days=days)).isoformat(), fails


def due(record: Optional[Dict[str, Any]], today: date, version: Optional[int] = None) -> bool:
    """A lead is read when it has no record, or a non-confirmed record whose retry date has come or (given
    ``version``) that older finding rules made."""
    if not record:
        return True
    if record.get("outcome") == "confirmed":
        return is_bad_path(str(record.get("url") or ""))  # confirmed under an older, looser path rule
    if version is not None and int(record.get("v") or 1) < version:
        return True  # judged by older finding rules: read again under the current ones
    return str(record.get("retry_after") or "") <= today.isoformat()


def needs_recheck(record: Optional[Dict[str, Any]], version: int) -> bool:
    """A confirmed record made by older confirming rules: its own page is judged again under the current ones
    (a failed read keeps it; only a page read and refused by the current rules replaces it). Pure."""
    return bool(record) and record.get("outcome") == "confirmed" and not is_bad_path(str(record.get("url") or "")) \
        and int(record.get("v") or 1) < version


def seed_for(lead: Dict[str, Any], official: Dict[str, Any], organiser: Optional[str] = None,
             previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A finder-style generated seed for a confirmed lead (validates under ``load_generated_seeds``). ``previous``,
    the programme's seed of an earlier run, keeps its ids and fact policy; a new seed shows strong facts only."""
    url = official["url"]
    p = urllib.parse.urlsplit(url)
    host_slug = re.sub(r"[^a-z0-9]+", "-", (p.hostname or "").lower()).strip("-")[:40]
    name = ("REU Site: " + site_title(lead["title"]))[:MAX_NAME].rstrip()
    seed = {
        "source_id": "reu-%s" % lead["award_id"],
        "programme_id": "research-reu-%s-%s" % (lead["award_id"], host_slug),
        "programme_name": name,
        "organizer": organiser or institution_name(lead["institution"]),
        "official_url": url,
        "allowed_path_hints": [(p.path or "/").strip("/")],
        "check_cadence": "monthly",
        "region_hint": "US",
        "seed_origin": SEED_ORIGIN,
        "source_kind": "official",
        "discovered_from": "nsf_award:%s" % lead["award_id"],
    }
    if previous is None:
        seed[strong_facts.FIELD] = strong_facts.STRONG
    else:
        seed.update({k: previous[k] for k in ("source_id", "programme_id") if previous.get(k)})
        if previous.get(strong_facts.FIELD):
            seed[strong_facts.FIELD] = previous[strong_facts.FIELD]
    return seed


_INDEX_PAGE = re.compile(r"/(?:index|default)\.(?:s?html?|php|aspx?|cshtml)$", re.I)


def page_key(url: Any) -> Tuple[str, str, str]:
    """One page, however it is written: host without www, path without a trailing slash or index file, query."""
    parts = urllib.parse.urlsplit(ol.clean_url(url) or "")
    path = _INDEX_PAGE.sub("", parts.path.rstrip("/")).rstrip("/").lower()
    return (parts.hostname or "").removeprefix("www."), path, parts.query


def _on_own_domain(lead: Dict[str, Any], domain: str, owners: Dict[str, set]) -> bool:
    return bool(domain) and (ol.registrable(lead.get("org_host")) == domain
                             or lead.get("institution") in owners.get(domain, ()))


def _programmes(group: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """The awards of one page, split into programmes (``same_programme``)."""
    out: List[List[Dict[str, Any]]] = []
    for lead in group:
        joined = [c for c in out if any(same_programme(lead, other) for other in c)]
        out = [c for c in out if c not in joined] + [sum(joined, []) + [lead]]
    return out


def choose_award(group: List[Dict[str, Any]], owners: Dict[str, set],
                 previous_award: str = "") -> Optional[Dict[str, Any]]:
    """The one award a shared page seeds, or None. Different programmes: the one whose title the page matches
    best (``official.fit``); on a tie the programme already seeded, else none. One programme (renewed or
    collaborative): the award of the institution the page is on, then the title that fits, then the newest."""
    def fit(lead: Dict[str, Any]) -> int:
        return int(lead["official"].get("fit") or 0)
    programmes = _programmes(group)
    if len(programmes) > 1:
        best = max(fit(l) for l in group)
        top = [c for c in programmes if best and max(map(fit, c)) == best]
        if len(top) != 1:
            top = [c for c in (top or programmes) if any(l["award_id"] == previous_award for l in c)]
        if len(top) != 1:
            return None
        programmes = top
    domain = ol.registrable(group[0]["official"]["url"])
    return max(programmes[0], key=lambda l: (_on_own_domain(l, domain, owners), fit(l),
                                             str(l.get("exp_date") or ""), int(l["award_id"])))


_LEGAL_NAME = re.compile(r"^(?:the\s+)?regents\s+of\s+(?:the\s+)?|^the\s+(?=university\b)|\s+(?:board\s+of\s+(?:trustees|regents)|"
                         r"research\s+foundation)$", re.I)


def institution_name(legal: Any) -> str:
    """The university as students know it, from the legal name on its award: "Regents of the University of
    Michigan - Ann Arbor" is the University of Michigan - Ann Arbor. A name without "University" stays."""
    name = str(legal or "")
    short = _LEGAL_NAME.sub("", _LEGAL_NAME.sub("", name)).strip()
    return short if re.search(r"\buniversity\b", short, re.I) else name


def _organiser(lead: Dict[str, Any], group: List[Dict[str, Any]], owners: Dict[str, set],
               reviewed: Dict[str, Any]) -> str:
    """The organiser of a site: the lead's institution; for a collaborative site on a partner's domain, the
    institution the page is on (the reviewed entry names it when no lead does)."""
    named = (reviewed.get(lead["award_id"]) or {}).get("organiser")
    if named:
        return str(named)
    domain = ol.registrable(lead["official"]["url"])
    collaborative = str(lead.get("title") or "").lower().startswith("collaborative") \
        or len({l["institution"] for l in group}) > 1
    there = owners.get(domain, set())
    if collaborative and len(there) == 1 and not _on_own_domain(lead, domain, owners):
        return institution_name(next(iter(there)))
    return institution_name(lead["institution"])


def build_seeds(leads: Iterable[Dict[str, Any]], today: date, previous: Iterable[Dict[str, Any]] = (),
                owners: Optional[Dict[str, set]] = None,
                reviewed: Optional[Dict[str, Any]] = None, taken: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """Seeds for the confirmed leads whose award is still active, at most one per page (``choose_award``), sorted.
    Deterministic. ``previous`` are the seeds of the last run (their ids stay), ``owners`` maps a domain to the
    institutions whose own it is, ``reviewed`` the reviewed pages by award id, ``taken`` the pages other research
    registries already seed (no new seed for one, however its URL is written)."""
    owners, reviewed = owners or {}, reviewed or {}
    groups: Dict[Any, List[Dict[str, Any]]] = {}
    for lead in sorted(leads, key=lambda l: l["award_id"]):
        official = lead.get("official") or {}
        if official.get("outcome") != "confirmed" or not ol.clean_url(official.get("url")) \
                or is_bad_path(official["url"]) or str(lead.get("exp_date") or "") < today.isoformat():
            continue
        groups.setdefault(page_key(official["url"]), []).append(lead)
    held_pages = {page_key(s["official_url"]): s for s in previous}
    held_awards = {str(s.get("discovered_from", "")).rpartition(":")[2]: s for s in previous}
    elsewhere = {page_key(url) for url in taken}
    seeds: List[Dict[str, Any]] = []
    for key, group in groups.items():
        held = held_pages.get(key)
        held_award = str((held or {}).get("discovered_from", "")).rpartition(":")[2]
        lead = choose_award(group, owners, held_award)
        if lead is None:
            continue
        held = held or held_awards.get(lead["award_id"])
        if held is None and key in elsewhere:
            continue
        seeds.append(seed_for(lead, lead["official"], _organiser(lead, group, owners, reviewed), held))
    return sorted(seeds, key=lambda s: s["official_url"])


def drop_is_sharp(previous_active: int, fresh_active: int, ratio: float = 0.5) -> bool:
    """A refresh that returns 0 leads, or fewer than ``ratio`` of the active leads we already hold, is a failure."""
    return fresh_active == 0 or (previous_active >= 10 and fresh_active < previous_active * ratio)
