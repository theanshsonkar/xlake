"""Deterministic serving-side quality gate shared by the Supabase publisher.

Applied to NON-job rows (programmes, hackathons) in ``build_serving`` so a
bad row is simply not served; the normal soft-retire then sets it
``is_live=false`` (rows are never deleted and stay in the lake).

Rules (each returns a short reason string, or None to keep the row):
  * ``title_gate``      bare URL/domain/path titles, generic/index/overview/list
                        page titles, scrape junk, malformed URLs, GitHub-Pages /
                        README list aggregations.
  * ``org_name_title``  a programme title that is only its organisation's name
                        ("Cornell" for a cs.cornell.edu hub link); callers first try
                        the page's own headings (core.page_subject).
  * ``audience_gate``   who the programme is for (``core.audience``, one rule shared with discovery):
                        faculty / professor schemes and grants for organisations, labs or
                        institutions (or pools >= 1M USD) are hidden; postdoc, school-level and
                        experienced-only programmes are served and labelled.
  * ``job_posting_gate`` a single job posting (ATS/careers posting URL, or a "Sr." job title)
                        typed as a programme.
  * ``hackathon_gate``  closed "X vs Y" national-team matches (World Hackathon
                        Federation) that students cannot join.
  * ``dedupe``          same normalised title + same organiser (or official
                        host), or the same normalised official URL, within a
                        category (and across programme categories) keeps one
                        row.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from typing import Dict, Iterable, List, Optional
from urllib.parse import urlsplit

from core import aggregators, audience, name_match
from core.url_clean import clean_url

# --------------------------------------------------------------------------- #
# Title / URL gate
# --------------------------------------------------------------------------- #
_BARE_URL = re.compile(r"^(?:https?://)?(?:www\.)?[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?::\d+)?(?:/\S*)?$", re.I)
_GENERIC_TITLES = frozenset({
    "overview", "home", "homepage", "home page", "faq", "faqs", "opportunities",
    "programs", "programmes", "program list", "programs list", "programme list",
    "programmes list", "apply", "apply now", "apply / details", "details", "learn more",
    "read more", "more", "click here", "here", "link", "website", "about", "about us",
    "contact", "contact us", "resources", "directory", "welcome", "index", "login",
    "log in", "sign up", "register", "info", "information", "untitled", "n/a",
    # Site navigation and error pages, never a programme's name.
    "careers", "career", "jobs", "news", "events", "get involved", "how to apply",
    "eligibility", "admissions", "menu", "search", "page not found", "not found", "404",
    "access denied", "error", "just a moment...", "just a moment", "attention required",
})
# A title made only of generic words that names a kind of page, not one programme:
# "Fellowship Opportunities", "Fellowships & Funding", "Scholarships", "Graduate Fellowships".
_GENERIC_WORDS = frozenset(
    "student students graduate graduates undergraduate undergraduates phd doctoral postdoctoral "
    "research summer external internal current prospective international domestic other our "
    "fellowship scholarship grant award internship funding financial aid support career job "
    "training study abroad and the for of".split())
_INDEX_WORDS = frozenset(
    "opportunities options resources information programs programmes fellowships scholarships "
    "grants awards internships funding".split())
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_INDEX_TITLE = re.compile(
    r"^(?:(?:the\s+)?(?:complete\s+|ultimate\s+|curated\s+)?list\s+of\b"
    r"|awesome[\s-](?!foundation)"
    r"|resources\s+for\b"
    r"|(?:a\s+)?(?:directory|database|collection)\s+of\b"
    r"|how\s+to\s+apply\b"                                    # a guide to applying, for many awards
    r"|current\s+funding\s+opp\w+)", re.I)
# A news digest or briefing reports on many calls.
_DIGEST_TITLE = re.compile(r"\b(?:briefing|digest|newsletter|round-?up)\b", re.I)
_INDEX_SUFFIX = re.compile(
    r"(?:\boverview|\bprograms?\s+list|\bprogrammes?\s+list|\bfaqs?|\bhome(?:\s?page)?)\s*$", re.I)
# "... Opportunities" is an index page unless it names a real scheme.
_OPPORTUNITIES_SUFFIX = re.compile(r"\bopportunities\s*$", re.I)
_SCHEME_WORDS = re.compile(
    r"\b(?:program|programme|fellowship|scholarship|award|grant|internship|"
    r"experience|initiative|challenge|competition)s?\b", re.I)
# A scraped sentence run-on: a lower-case word, a full stop, then a new sentence ("... the form. Students must
# apply"). Case-sensitive: a company or name abbreviation ("Canada Inc. Entrance Scholarship", "Corp.", "Ltd.")
# starts with a capital and is part of a programme's name.
_JUNK_TITLE = re.compile(r"\*\*|\]\(|(?i:not application listings)|\b[a-z]{3,}\.\s+[A-Z][a-z]+\s+[a-z]+")
# Markdown-table rows / scraped blobs that ended up as a title.
_TITLE_MAX = 150
_BLOB_TITLE = re.compile(r"---|##|\u2705|\*\*")
# Database / list / forum pages (not a single programme).
_DATABASE_TITLE = re.compile(
    r"^(?:a\s+)?(?:\S+\s+){0,2}database\s+of\b|\bfunding\s+schemes\b|\bcommunity\s+forum\b", re.I)
_BAD_HOSTS = frozenset({"ecrcentral.org", "github.community"})
_LIST_WORDS = re.compile(
    r"(?:^|[-_/.])(?:list|lists|awesome|programs?|programmes?|resources|collection|"
    r"directory|opportunities)(?:[-_/.]|$)|list-?of", re.I)


def _norm_ws(v: object) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(v or ""))).strip()


def is_github_list_url(url: object) -> bool:
    """GitHub Pages site or README/repo that aggregates other programmes."""
    try:
        parts = urlsplit(str(url or ""))
        host = (parts.hostname or "").casefold().rstrip(".")
        path = (parts.path or "").casefold()
    except ValueError:
        return False
    if host.endswith(".github.io"):
        return bool(_LIST_WORDS.search(host[:-len(".github.io")] + path)) or path.strip("/") == ""
    if host in ("github.com", "raw.githubusercontent.com", "gist.github.com"):
        segs = [s for s in path.split("/") if s]
        if len(segs) >= 2:
            return bool(_LIST_WORDS.search("/".join(segs[1:]))) or "readme" in path or "awesome" in path
    return False


_BOLD_WRAPPED = re.compile(r"^\*\*([^*|#\[\]]+)\*\*$")


# A link's call to action before the name it links to ("Learn more about the Rhodes Scholarship").
_LINK_LEAD = re.compile(r"^(?:learn|read|find\s+out)\s+more\s+about\s+(?:the\s+|our\s+)?(?=\S)", re.I)


# A news headline's end: "ACC Bioscience Incubator now accepting applications – Austin Technology Incubator".
_NOW_OPEN_TAIL = re.compile(r"(?<=\w)\s+(?:is\s+|are\s+)?now\s+(?:accepting|open\s+for)\s+applications?\b.*$", re.I)


def clean_title(title: object) -> str:
    """Whitespace-normalised title; a title that is only ``**bold**`` loses the markers, a link text its
    "Learn more about the", a news headline its "now accepting applications ..."."""
    t = _norm_ws(title)
    m = _BOLD_WRAPPED.match(t)
    return _NOW_OPEN_TAIL.sub("", _LINK_LEAD.sub("", m.group(1).strip() if m else t))


def _bad_host(url: object) -> bool:
    try:
        host = (urlsplit(str(url or "")).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in _BAD_HOSTS)


def title_gate(title: object, url: object = None) -> Optional[str]:
    t = clean_title(title)
    if not t:
        return "empty_title"
    low = t.casefold().strip(" .:-–—→>")
    if _BARE_URL.match(t) or (" " not in t and "/" in t):
        return "title_is_url"
    if low in _GENERIC_TITLES:
        return "generic_title"
    words = _WORD.findall(low)
    if words and len(words) <= 5 and set(words) <= _GENERIC_WORDS | _INDEX_WORDS and set(words) & _INDEX_WORDS:
        return "generic_title"
    if _INDEX_TITLE.match(t) or _INDEX_SUFFIX.search(t) or _DIGEST_TITLE.search(t):
        return "index_title"
    if _OPPORTUNITIES_SUFFIX.search(t) and not _SCHEME_WORDS.search(t):
        return "index_title"
    if _JUNK_TITLE.search(t):
        return "scrape_junk_title"
    if t.count("|") >= 2 or _BLOB_TITLE.search(t) or len(t) > _TITLE_MAX:
        return "scrape_junk_title"
    if _DATABASE_TITLE.search(t):
        return "index_title"
    if _bad_host(url):
        return "index_host"
    u = str(url or "")
    if u.strip() != clean_url(u) or "**" in u:
        return "malformed_url"
    if is_github_list_url(u):
        return "github_list_url"
    return None


# --------------------------------------------------------------------------- #
# A programme title that is only its organisation's name ("Cornell")
# --------------------------------------------------------------------------- #
ORG_NAME_TITLE = "org_name_title"
# A word that makes a title name a programme, not an institution.
_PROGRAMME_WORDS = frozenset(
    "fellowship fellowships fellows fellow scholarship scholarships scholars program programs programme "
    "programmes award awards grant grants internship internships intern interns research prize prizes "
    "studentship bursary residency camp academy olympiad challenge competition initiative exchange reu "
    "surf lab laboratory project course school workshop institute fund".split())
# Words of an institution's name (a title that is an institution, not a programme).
_INSTITUTION_WORDS = frozenset(
    "university universidad universite universität college school institute institution department "
    "faculty centre center office polytechnic".split())
_NAME_GLUE = frozenset("of the and at in for".split())


def _brand_labels(host: object) -> List[str]:
    """The name-bearing labels of a host: without "www", the top-level domain and a leading
    subdomain ("cs.cornell.edu" -> cornell; "season.kde.org" -> kde; "admissions.kaust.edu.sa"
    -> kaust, edu), each also split at hyphens."""
    h = str(host or "").casefold().strip().rstrip(".")
    if "://" in h:
        try:
            h = (urlsplit(h).hostname or "").rstrip(".")
        except ValueError:
            return []
    labels = [x for x in h.split(".") if x and x != "www"][:-1]
    if len(labels) >= 2:
        labels = labels[1:]
    return labels + [w for x in labels if "-" in x for w in x.split("-")]


def _is_host(v: str) -> bool:
    return bool(v) and " " not in v and "." in v


def org_name_title(title: object, org: object = None, url: object = None) -> bool:
    """Is a programme title only its organisation's name ("Cornell" for cs.cornell.edu,
    "Cornell University")? It names no programme (no programme word), every word belongs to
    the organiser's name or the official host's name, and either
      * the title's initials are the official host's name ("American Chemical Society" on acs.org), or
      * the organiser is itself only a host name (a hub link's text taken as the name, as
        "Cornell" for cs.cornell.edu), or
      * the title is (part of) an institution's name: it, or the organiser, has an
        institution word (university, college ...) and the organiser does not merely gain one
        ("Meta University" by Meta is a programme's name).
    Precision first: a programme named after its organiser ("Echoing Green", "Chevening")
    is kept."""
    words = set(_WORD.findall(clean_title(title).casefold()))
    if not words or words & _PROGRAMME_WORDS:
        return False
    initials = name_match.initials(clean_title(title))
    if len(initials) >= 3 and initials not in words and initials in _brand_labels(url):
        return True
    org_s = _norm_ws(org).casefold()
    org_is_host = _is_host(org_s)
    org_words = set(_brand_labels("https://" + org_s)) if org_is_host else set(_WORD.findall(org_s))
    known = org_words | set(_brand_labels(url)) | _INSTITUTION_WORDS | _NAME_GLUE
    if not words <= known:
        return False
    if org_is_host:
        return True
    institution = words & _INSTITUTION_WORDS
    org_institution = org_words & _INSTITUTION_WORDS
    part_of_institution = bool(org_institution) and words <= org_words | _NAME_GLUE  # "Stanford" by Stanford University
    names_institution = bool(institution) and (not org_s or bool(org_institution))  # "Cornell University"
    return part_of_institution or names_institution


# --------------------------------------------------------------------------- #
# Event titles typed as funding programmes; login/auth URLs (word lists live in data/serving_rules.json)
# --------------------------------------------------------------------------- #
_RULES_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "serving_rules.json")


def _rules() -> dict:
    try:
        with open(_RULES_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _word_re(words):
    words = [w for w in (words or ()) if w]
    return re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")s?\b", re.I) if words else None


_RULE_DATA = _rules()
_EVENT_RE = _word_re(_RULE_DATA.get("event_title_words"))
_SCHEME_RE = _word_re(_RULE_DATA.get("scheme_title_words"))
_EVENT_CATEGORIES = frozenset(_RULE_DATA.get("event_gate_categories") or ())
# Individual job-posting URL shapes on ATS / careers hosts (data: ``job_posting_urls`` in serving_rules.json).
_JOB_POSTING_URLS = tuple((str(e["host"]).casefold(), re.compile(e["path"], re.I))
                          for e in (_RULE_DATA.get("job_posting_urls") or ()) if e.get("host") and e.get("path"))


def is_job_posting_url(url: object) -> bool:
    """True when ``url`` is ONE job posting on an ATS/careers host (``amazon.jobs/jobs/<id>``,
    ``boards.greenhouse.io/<co>/jobs/<id>``...). The rule is about the posting path, never the host:
    a programme page on the same host (``amazon.science/.../internship``) is not a posting."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    host = (parts.hostname or "").casefold().rstrip(".")
    path = parts.path or ""
    return any((host == h or host.endswith("." + h)) and rx.search(path) for h, rx in _JOB_POSTING_URLS)


# "Sr." as a job's seniority opens the title or a part of it ("Sr. Research Scientist", "Amazon - Sr Data
# Scientist"); after a person's name it is a name suffix ("Stanley Frank Trzop Sr. and Jr. Memorial Scholarship").
_SENIOR_JOB_TITLE = re.compile(r"(?:^|[,(|:;–—-]\s*)sr\.?\s", re.I)


def job_posting_gate(row: Dict, title: object = None) -> Optional[str]:
    """A programme-category row whose official page (``official_url`` / ``url``) is a single job posting, or
    whose title is a senior job title ("Sr. Research Scientist"; not a name suffix), is a vacancy, not a programme: jobs and
    internships come from the board sweep. Not served."""
    for key in ("official_url", "url"):
        if is_job_posting_url(row.get(key)):
            return "job_posting"
    if title is not None and _SENIOR_JOB_TITLE.search(_norm_ws(title)):
        return "senior_job_title"
    return None


def event_gate(title: object, category: object) -> Optional[str]:
    """An event (career fair, webinar, summit...) typed as fellowship/scholarship/grant/research is not served,
    unless the title also names a funding scheme (e.g. "Summit Fellowship")."""
    if category not in _EVENT_CATEGORIES or not _EVENT_RE:
        return None
    t = clean_title(title)
    if _EVENT_RE.search(t) and not (_SCHEME_RE and _SCHEME_RE.search(t)):
        return "event_not_programme"
    return None


_AUTH_PATH = re.compile(
    r"(?:^|[/._-])(?:log[-_]?in|sign[-_]?in|sign[-_]?on|sso|auth|oauth|authenticate|"
    r"account/login|users?/login)(?:\.\w+)?(?:[/._-]|$)", re.I)
_AUTH_HOST = re.compile(r"^(?:login|signin|sso|auth|accounts?|id)\.", re.I)


def is_auth_url(url: object) -> bool:
    """Login / sign-in / SSO page: never a valid official or apply link."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return bool(parts.hostname and (_AUTH_HOST.match(parts.hostname) or _AUTH_PATH.search(parts.path or "")))


# --------------------------------------------------------------------------- #
# Recover a programme name from a scraped markdown-table row
# --------------------------------------------------------------------------- #
_US_STATES = frozenset(s.casefold() for s in (
    "Alabama Alaska Arizona Arkansas California Colorado Connecticut Delaware Florida Georgia Hawaii Idaho "
    "Illinois Indiana Iowa Kansas Kentucky Louisiana Maine Maryland Massachusetts Michigan Minnesota "
    "Mississippi Missouri Montana Nebraska Nevada Ohio Oklahoma Oregon Pennsylvania Tennessee Texas Utah "
    "Vermont Virginia Washington Wisconsin Wyoming").split()) | {
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota",
    "rhode island", "south carolina", "south dakota", "west virginia", "district of columbia"}
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_T_DATE = re.compile(r"^\s*(?:" + _MONTH + r"\s+\d{1,2}\b|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})", re.I)
_T_STATUS = re.compile(
    r"^(?:rolling|fafsa|automatic|quarterly|monthly|annual|varies|deadline|new\s*\(|check\s+site)\b|"
    r"^(?:open|opens?\s+soon|closed|tbd|tba|multiple|remote|n/a|none|status|company|program|type|location|"
    r"fellowship|scholarship|grant|award|internship|rolling)$", re.I)
_T_DEADLINE_TAIL = re.compile(r"\s+[\u2014\u2013-]+\s+(?:deadline|incoming|cohort)\b.*$|\s+\(\s*deadline\b.*$", re.I)
_T_NOUN = re.compile(
    r"\b(?:scholarships?|fellowships?|fellows?|grants?|programs?|programmes?|awards?|prizes?|expert|leader|"
    r"promise|hope|tap|ignite|focus|scholars\w*|internships?|initiative|challenge|intensive)\b", re.I)
_T_ORG = re.compile(r"\b(?:universit(?:y|ies)|college|consortium|foundation|institute|/)\b|/", re.I)
_T_NOISE_CELL = re.compile(r"##|---|^>|:warning:|\bresident\b|\bup to\b|\bfafsa\b|\bpriority\b|\bpassed\b", re.I)
_T_EMOJI = re.compile("[\u2705\U0001F525\u23F3\u274C\u26A0\uFE0F\U0001F4A1\u2B50]")
_T_TAG = re.compile(r"\[(?:OPEN|CLOSED|OPENS?\s+SOON)\]", re.I)


def _t_cell(c: str) -> str:
    c = _T_EMOJI.sub("", c)
    c = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", c)  # [text](url) -> text
    c = _T_TAG.sub("", c).replace("**", "").replace("__", "")
    c = _T_DEADLINE_TAIL.sub("", _norm_ws(c))
    return c.strip(" -\u2014\u2013:;,")


_T_COMPLETE = ("Scholarship", "Fellowship", "Program", "Grant", "Award", "Prize")


def _t_repair_truncated(c: str) -> str:
    """Last cell of a title cut at the length cap: drop dangling bits, complete a partial noun."""
    c = re.sub(r"\s*\([^)]*$", "", c)  # unclosed paren
    if re.search(r"\s[\u2014\u2013]\s", c):
        c = re.split(r"\s[\u2014\u2013]\s", c)[:-1]
        c = " \u2014 ".join(c)  # the last segment is the cut-off one
    else:
        m = re.search(r"(\S+)$", c)
        if m and not c.endswith(")"):
            w = m.group(1)
            full = next((n for n in _T_COMPLETE if n.casefold().startswith(w.casefold())), None)
            if full and (len(w) >= 2 or len(c.split()) > 1):
                return c[:m.start()] + full
            if len(c.split()) > 1:
                c = c[:m.start()]
    c = re.sub(r"(?:\s+(?:for|and|of|in|the|at|to|&|a|an|with|on))+$", "", c.strip(), flags=re.I)
    return c.strip(" -\u2014\u2013:;,")


def recover_table_title(title: object) -> Optional[str]:
    """Programme name hidden in a scraped markdown-table row, or None when only noise remains."""
    raw = _norm_ws(title)
    if "|" not in raw and not _T_TAG.search(raw) and not _T_EMOJI.search(raw):
        return None
    parts = raw.split("|")
    truncated = len(raw) >= 119 and not raw.endswith("|")
    cells, tcells = [], []
    for i, c in enumerate(parts):
        if re.search(r"##|---|^\s*>|:warning:", c):
            continue
        last = truncated and i == len(parts) - 1
        c0 = c
        c = _t_cell(c)
        if last and not _T_DEADLINE_TAIL.search(_norm_ws(_T_EMOJI.sub("", c0))):
            c = _t_repair_truncated(c)
        low = c.casefold()
        if (not c or _T_DATE.match(c) or _T_STATUS.match(c) or low in _US_STATES
                or len(re.findall(r"[A-Za-z]", c)) < 4 or len(c) > 100
                or (re.match(r"^(?:\d|\$)", c) and not _T_NOUN.search(c)) or _T_NOISE_CELL.search(c)):
            continue
        (tcells if last else cells).append(c)
    named = [c for c in cells if _T_NOUN.search(c)] + [c for c in tcells if _T_NOUN.search(c)]
    if named:
        plain = [c for c in named if not _T_ORG.search(c)]
        pick = (plain or named)[0]
    else:
        # no programme noun: org cell then programme cell; a lone cell is just an organiser name
        allc = cells + tcells
        pick = allc[1] if len(allc) >= 2 else None
    if not pick or title_gate(pick) or len(pick) < 4:
        return None
    return pick


# --------------------------------------------------------------------------- #
# Who the programme is for (core.audience: one rule for serving and discovery)
# --------------------------------------------------------------------------- #
FACULTY_ONLY = "faculty_only"
_HIDDEN_REASON = {"organisation_title": "grant_for_organisations", "organisation_text": "grant_for_organisations",
                  "organisation_pool": "grant_pool_too_large"}


def audience_gate(row: Dict, title: object = None, eligibility: object = None, row_id: object = None) -> Optional[str]:
    """Reason when ``core.audience`` hides the programme (faculty / professor schemes; grants for organisations,
    labs or institutions), else None. Postdoc, school-level and experienced-only programmes are served (owner
    decision 2026-12-19); their kind is a label and a ranking signal only."""
    verdict = audience.classify_row(row, title, eligibility, row_id)
    if not verdict.hidden:
        return None
    return FACULTY_ONLY if verdict.kind == audience.FACULTY else _HIDDEN_REASON[verdict.rule]


# --------------------------------------------------------------------------- #
# Hackathons that students cannot join
# --------------------------------------------------------------------------- #
_VS_TITLE = re.compile(r"\S\s+vs\.?\s+\S", re.I)
_CLOSED_MATCH = re.compile(r"national\s+team|invitation|invite[- ]only|team\s+only", re.I)


def hackathon_gate(title: object, organizer: object, eligibility: object) -> Optional[str]:
    org, elig, ttl = _norm_ws(organizer), _norm_ws(eligibility), _norm_ws(title)
    if _VS_TITLE.search(ttl):
        if "world hackathon federation" in org.casefold() or _CLOSED_MATCH.search(elig):
            return "closed_team_match"
    return None  # high-school events are served (core.audience labels them ``school``)


# --------------------------------------------------------------------------- #
# Dedupe
# --------------------------------------------------------------------------- #
_MULTI_SUFFIX = {"co.uk", "ac.uk", "gov.uk", "org.uk", "co.in", "ac.in", "gov.in", "org.in",
                 "com.au", "edu.au", "co.jp", "ac.jp", "com.br", "edu.cn"}
_GENERIC_ORG = frozenset({"", "unknown", "n/a", "none"})


_PLURAL_WORDS = re.compile(r"\b(fellowship|scholarship|grant|award|program|programme|internship|prize|challenge)s\b")
# Spellings of one thing: "Mentoring Program" and "Mentorship Programme" are one name.
_SAME_WORDS = {"mentoring": "mentorship", "programme": "program"}
_SAME_WORD = re.compile(r"\b(%s)\b" % "|".join(_SAME_WORDS))
# A link label left on a name ("LFX Mentorship Apply").
_TRAILING_APPLY = re.compile(r"(?<=\w)(?<!\bto) apply(?: now)?$")


def norm_title(v: object) -> str:
    s = unicodedata.normalize("NFKC", str(v or "")).casefold()
    s = re.sub(r"^the\s+", "", s)
    s = re.sub(r"['’]s\b", "", s)
    s = re.sub(r"\(s\)", "", s)  # "Fellowship(s)" -> "Fellowship"
    s = re.sub(r"(?<=\w)\.(?=\w)", "", s)  # "Ph.D." -> "PhD"
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    s = _PLURAL_WORDS.sub(r"\1", s)
    s = _SAME_WORD.sub(lambda m: _SAME_WORDS[m.group(1)], s)
    return _TRAILING_APPLY.sub("", re.sub(r"\s+", " ", s).strip())


def norm_url(url: object) -> str:
    """host (no www) + path without trailing slash; scheme/query/fragment dropped.
    Empty for a bare homepage (many programmes share an organiser's root URL)."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    host = (parts.hostname or "").casefold().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/+$", "", parts.path or "").casefold()
    if not host or not path:
        return ""
    return host + path


def host_key(url: object) -> str:
    """Second-level label of the host (``fellowship.mlh.io`` and ``.com`` -> ``mlh``)."""
    try:
        host = (urlsplit(str(url or "")).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""
    labels = [x for x in host.split(".") if x]
    if len(labels) < 2:
        return ""
    if aggregators.is_platform_host(host):
        return host  # a hosted platform serves many organisers, one tenant each: the tenant is the site
    if ".".join(labels[-2:]) in _MULTI_SUFFIX and len(labels) >= 3:
        return labels[-3]
    return labels[-2]


def _org_key(v: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", unicodedata.normalize("NFKC", str(v or "")).casefold())


def _similar_title(a: str, b: str) -> bool:
    """Equal, or one title's words are all inside the other's (>= 2 words)."""
    if not a or not b:
        return False
    ta, tb = set(a.split()), set(b.split())
    if ta == tb:
        return True
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return len(small) >= 2 and small <= big


def same_programme(a: Dict, b: Dict) -> bool:
    """Same normalised title and same official host or same organiser name; or the
    same normalised official URL with a near-identical title (an aggregator page
    such as scholarships.gov.in/All-Scholarships lists many distinct schemes, so
    a shared URL alone never merges rows)."""
    if a.get("url") and a.get("url") == b.get("url") and _similar_title(a["title"], b["title"]):
        return True
    if not a["title"] or a["title"] != b["title"]:
        return False
    if a["host"] and a["host"] == b["host"]:
        return True
    return bool(a["org"] and a["org"] == b["org"] and a["org"] not in _GENERIC_ORG)


_CATEGORY_PRIORITY = ["open-source-programmes", "fellowship", "research", "internship", "scholarship",
                      "grant", "startup-founder", "community"]


def _cat_rank(cat: object) -> int:
    try:
        return len(_CATEGORY_PRIORITY) - _CATEGORY_PRIORITY.index(cat)
    except ValueError:
        return 0


def _curated(c: Dict) -> int:
    return int("-hub-" not in c["id"])  # hand-curated seed beats an auto-discovered hub row


def _rank_within(c: Dict):
    return (c["official"], c["verified"], _curated(c), c["checked"], c["has_deadline"], c["id"])


def _rank_cross(c: Dict):
    # last_checked / deadline excluded: separate scoped runs must agree on one winner.
    return (c["verified"], c["official"], _curated(c), _cat_rank(c["category"]), c["id"])


def candidate(row: Dict, row_id: str, title: object, company: object, url: object) -> Dict:
    return {
        "id": row_id, "category": row.get("category"), "title": norm_title(title),
        "host": host_key(url) or host_key(row.get("official_url")),
        "url": norm_url(url) or norm_url(row.get("official_url")),
        "org": _org_key(company or row.get("organizer")),
        "official": int(str(row.get("source_kind") or "") == "official"),
        "verified": int(bool(row.get("manually_verified") or row.get("verified_by") or row.get("verified") is True)),
        "checked": str(row.get("last_checked_at") or row.get("last_seen") or ""),
        "has_deadline": int(bool(row.get("deadline"))),
    }


def dedupe(cands: List[Dict], foreign: Iterable[Dict] = ()) -> Dict[str, str]:
    """Return {loser_id: winner_id}. ``cands`` are this run's serving rows;
    ``foreign`` are live rows of OTHER programme categories (already published),
    used only to decide cross-category losers among ``cands``."""
    losers: Dict[str, str] = {}
    by_cat: Dict[object, List[Dict]] = {}
    for c in cands:
        by_cat.setdefault(c["category"], []).append(c)
    for rows in by_cat.values():
        keep: List[Dict] = []
        for c in sorted(rows, key=_rank_within, reverse=True):
            twin = next((k for k in keep if same_programme(k, c)), None)
            if twin is None:
                keep.append(c)
            else:
                losers[c["id"]] = twin["id"]
    survivors = [c for c in cands if c["id"] not in losers]
    pool = survivors + list(foreign)
    for c in survivors:
        for o in pool:
            if o["id"] == c["id"] or o["category"] == c["category"] or not same_programme(o, c):
                continue
            if _rank_cross(o) > _rank_cross(c):
                losers[c["id"]] = o["id"]
                break
    return losers
