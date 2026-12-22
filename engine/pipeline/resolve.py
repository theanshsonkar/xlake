"""Company -> board token, by reading the company's own careers page.

This is the most reused code in the project. Every other layer depends on it:
adding boards, correcting wrong ones, and growing the registry from company
names alone.

Why it exists: guessing tokens is how you get silent failures. Two Workday
entries in the old registry were dead because the token was guessed. Worse,
`ashby:vercel` returned HTTP 200 with an empty list forever because Vercel had
moved to Greenhouse — a guessed token that *works* and returns nothing is
indistinguishable from a company that is not hiring. Reading the careers page
removes the guess.

Method:
  1. Try a handful of conventional careers paths on the company domain.
  2. Follow redirects; the final URL is often the board itself.
  3. Otherwise scan the returned HTML for any known ATS URL, including iframe
     and embed-script forms.
  4. Report what was found AND the evidence, so a wrong answer is debuggable.

Detects platforms we can read (the JSON ones) and also platforms we cannot yet
read (Zoho Recruit, Freshteam, bespoke pages). Knowing a company is on one of
those platforms is useful even before a dedicated adapter exists.

No AI in this file.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from adapters.boards import UA, _request, _throttle, _release  # reuse politeness + UA
from core import robots

import urllib.error
import urllib.request

CAREERS_PATHS = (
    "/careers",
    "/jobs",
    "/career",
    "/company/careers",
    # Added after measuring against the known-company list on 2026-07-31. The
    # four paths above found a page for Jump Trading and IMC, but both REDIRECT
    # to the marketing homepage, which carries no board link — so both were
    # recorded as "bespoke, no ATS" while their real Greenhouse boards
    # (job-boards.greenhouse.io/jumptrading, job-boards.eu.greenhouse.io/imc)
    # were sitting one click away. These are the shapes that actually occur.
    "/careers/jobs",
    "/careers/open-positions",
    "/careers/students",
    "/join-us",
    "/about/careers",
    "/en/careers",
    "/in/careers",
    "/company/jobs",
    "/work-with-us",
)

# Links that lead from a careers marketing page (or a homepage) to the actual
# listing, scored by link_score. This is what a person does when a careers page
# is all photographs and values statements: click "View open roles".
#
# Measured 2026-12-13 on 111 Indian companies: the old single pattern matched
# "intern" inside "International" (PhonePe and Acko hopped to travel-insurance
# pages), ranked /careers/life-at-x above /careers/jobs, and missed anchors
# whose inner markup ran past 120 characters (Webflow/Framer cards).
#   LISTING_HINT  the listing itself: open roles, current openings, job openings
#   CAREERS_HINT  the way in: careers, jobs, we're hiring, join us
#   AWAY_HINT     careers-adjacent pages that never hold the listing
LISTING_HINT = re.compile(
    r"\b(?:open[\s_-]?(?:roles?|positions?|jobs?|opportunities)|"
    r"current[\s_-]?(?:openings?|vacanc\w*|roles?|jobs?)|"
    r"job[\s_-]?(?:openings?|board|search|listings?)|"
    r"(?:view|see|explore|browse|search)[\s_-]+(?:all[\s_-]+|our[\s_-]+)?(?:open[\s_-]+)?"
    r"(?:jobs?|roles?|openings?|positions?|opportunities)|"
    r"openings|vacanc\w*|positions)\b",
    re.I,
)
CAREERS_HINT = re.compile(
    r"\b(?:careers?|jobs|hiring|join[\s_-]?(?:us|our[\s_-]?team)|joinus|work[\s_-]?with[\s_-]?us|"
    r"students?|university|campus|graduates?|interns?|internships?)\b",
    re.I,
)
AWAY_HINT = re.compile(
    r"\b(?:life[\s_-]?at|culture|how[\s_-]?we[\s_-]?hire|hiring[\s_-]?process|benefits|polic(?:y|ies)|"
    r"testimonials?|gallery|blog|news|press|faq|talent[\s_-]?(?:community|form|network|pool)|"
    r"privacy|terms|insurance|diversity|inclusion|learning|events?|stories)\b",
    re.I,
)

# What a followed page must call itself to count as a careers page (title,
# path), and hosts that are careers sites by name.
PAGE_HINT = re.compile(
    r"\b(?:careers?|join[\s_-]?(?:us|our[\s_-]?team)|joinus|work[\s_-]?with[\s_-]?us|"
    r"we'?re[\s_-]?hiring|openings|open[\s_-]?(?:roles|positions)|vacanc\w*)\b",
    re.I,
)
CAREERS_HOSTS = ("careers.", "career.", "jobs.")

# How many candidate pages to follow per company, across every page that
# loaded, and how many careers scripts to read. Kept small: this multiplies
# requests, and the per-host delay means each one costs real time.
MAX_FOLLOW = 4
MAX_SCRIPTS = 2
# A link found on a followed page may be followed once more (homepage ->
# careers page -> "View openings"), within the same MAX_FOLLOW budget.
MAX_DEPTH = 2

# Bot-protection interstitials. A challenge page is a refusal, not a careers
# page and not a homepage: Zepto's /careers answered 202 with an AWS WAF
# challenge (recorded as "bespoke"), and Persistent's redirected to a Radware
# validation host (recorded as "redirects to homepage"). Never solved or
# bypassed; the company is reported as bot_blocked.
CHALLENGE_PAGE = re.compile(
    r"awsWafCookieDomainList|\.token\.awswaf\.com/|window\._cf_chl_opt|"
    r"<title>\s*Just a moment\.\.\.\s*</title>|id=[\"']px-captcha[\"']",
    re.I,
)
CHALLENGE_HOSTS = ("validate.perfdrive.com",)

# Careers pages are not APIs; a slow one is usually a dead one. 9 paths at a
# 25s timeout meant a single unreachable company could burn 3+ minutes.
PAGE_TIMEOUT = 8

# Platforms we can enumerate today. Kept in step with fetch._ADAPTERS — a
# platform listed here but not implemented there produces a "verified" company
# that never yields a posting, which is the silent failure this module exists to
# prevent.
#
# Changes from the previous version, both measured on 2026-07-31:
#   + keka             the adapter works now; the real endpoint has two extra
#                      path segments (/careers/api/embedjobs/{portal}/active/{guid})
#   + eightfold        /api/pcsx/search, robots-allowed
#   + successfactors   sitemap.xml, one request for the whole board
#   - smartrecruiters  MOVED OUT. Its API is robots-disallowed to everyone except
#                      LinkedInBot, so it is not something we may read.
# Added 2026-12-13:
#   + phenom           the employer's own Phenom careers site, read through its
#                      server-rendered search page (country-filtered)
# Added 2026-12-14:
#   + kula             careers.kula.ai/{company}, the employer's server-rendered
#                      board page (robots.txt disallows only /api/)
#   + oracle           Oracle Recruiting Cloud candidate sites
#                      (<pod>.oraclecloud.com/hcmUI/CandidateExperience/.../sites/CX_n)
READABLE = {
    "greenhouse",
    "lever",
    "ashby",
    "workable",
    "workday",
    "personio",
    "recruitee",
    "keka",
    "eightfold",
    "successfactors",
    "zohorecruit",
    "darwinbox",
    "phenom",
    "kula",
    "oracle",
    "gem",
    "breezy",
    "teamtailor",
}

# Detected, but we may not or cannot read the listing. Worth recording either
# way: knowing a company is on one of these platforms is useful even before a
# dedicated adapter exists.
#
# smartrecruiters is here for a legal/consent reason rather than a technical one
# — see fetch.SMARTRECRUITERS_NOTE. The public HTML board at
# jobs.smartrecruiters.com/{token} is readable, so it is a page-reader target.
UNREADABLE = {
    "smartrecruiters",
    "freshteam",
    "bespoke",
}

# Ordered: more specific patterns first. Order matters — the embed form
# `boards.greenhouse.io/embed/job_board?for=cloudsek` also matches the generic
# board pattern and yields the token "embed", so it must be tested first.
PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("greenhouse", r"greenhouse\.io/embed/job_board(?:/js)?\?for=([a-zA-Z0-9_-]+)"),
    ("greenhouse", r"boards-api\.greenhouse\.io/v1/boards/([a-zA-Z0-9_-]+)"),
    # EU-hosted boards (job-boards.eu.greenhouse.io/groww) are read through the
    # same boards-api host; the token is the same slug.
    ("greenhouse", r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/([a-zA-Z0-9_-]+)"),
    ("lever", r"jobs\.(?:eu\.)?lever\.co/([a-zA-Z0-9_-]+)"),
    ("lever", r"api\.lever\.co/v0/postings/([a-zA-Z0-9_-]+)"),
    ("ashby", r"jobs\.ashbyhq\.com/([a-zA-Z0-9_.-]+?)(?=[/\"'?#\s]|$)"),
    ("ashby", r"api\.ashbyhq\.com/posting-api/job-board/([a-zA-Z0-9_.-]+)"),
    ("smartrecruiters", r"jobs\.smartrecruiters\.com/([a-zA-Z0-9_-]+)"),
    ("smartrecruiters", r"careers\.smartrecruiters\.com/([a-zA-Z0-9_-]+)"),
    ("workable", r"apply\.workable\.com/([a-zA-Z0-9_-]+)"),
    ("recruitee", r"([a-zA-Z0-9_-]+)\.recruitee\.com"),
    ("personio", r"([a-zA-Z0-9_-]+)\.jobs\.personio\.(?:de|com)"),
    # Eightfold. The token needs a domain as well as a tenant, so _scan patches
    # it up afterwards — see EIGHTFOLD_RE.
    ("eightfold", r"([a-zA-Z0-9_-]+)\.eightfold\.ai"),
    # Unreadable-but-worth-knowing
    ("keka", r"([a-zA-Z0-9_-]+)\.keka(?:hire)?\.com"),
    ("darwinbox", r"([a-zA-Z0-9_-]+)\.darwinbox\.(?:in|com)"),
    # zohorecruit.in boards live in Zoho's India data centre: the token keeps the
    # full host so the adapter reads the right one ("acme" means acme.zohorecruit.com).
    ("zohorecruit", r"([a-zA-Z0-9_-]+\.zohorecruit\.in)\b"),
    ("zohorecruit", r"([a-zA-Z0-9_-]+)\.zohorecruit\.com"),
    ("freshteam", r"([a-zA-Z0-9_-]+)\.freshteam\.com"),
    # Kula boards are a path on one shared host (careers.kula.ai/plumhq);
    # "_next/..." asset paths never start with a letter or digit.
    ("kula", r"careers\.kula\.ai/([a-zA-Z0-9][a-zA-Z0-9_-]*)"),
    ("gem", r"jobs\.gem\.com/([a-zA-Z0-9][a-zA-Z0-9_.-]*[a-zA-Z0-9])"),
    ("gem", r"api\.gem\.com/job_board/v0/([a-zA-Z0-9_.-]+)"),
    ("breezy", r"//([a-zA-Z0-9][a-zA-Z0-9-]*)\.breezy\.hr"),
    ("teamtailor", r"//((?!(?:www|app|api|assets|images|cdn|support|blog)\.)"
                   r"[a-z0-9-]+(?:\.na)?\.teamtailor\.com)"),
)

# Eightfold's board token is "tenant|domain"; the tenant is in the hostname but
# the domain is a separate query parameter the site passes to its own API.
EIGHTFOLD_RE = re.compile(r"([a-zA-Z0-9_-]+)\.eightfold\.ai")

# SAP SuccessFactors career sites sit on the company's OWN hostname
# (careers.wipro.com, jobs.mahindracareers.com), so there is no tenant to
# extract from a vendor domain. What gives it away is the asset CDN every CSB
# site loads from, and the platform paths it serves.
#
# The token is therefore the careers HOST itself, taken from the final URL after
# redirects, because that is what the sitemap adapter needs.
SUCCESSFACTORS_HINT = re.compile(
    r"rmkcdn\.successfactors\.com|"
    r"\.successfactors\.com/[a-z0-9]+/|"
    r"/platform/js/search/search\.js|"
    r"careersite[A-Za-z]*\.js|"
    r"data-careersite-propertyid",
    re.I,
)

# Phenom career sites also sit on the employer's own host (careers.statestreet.com,
# jobs.thermofisher.com). A Phenom site page carries BOTH its runtime config
# (`phApp.ddo` / `phApp.` globals) and assets from Phenom's CareerConnect CDN; a
# page that merely embeds a Phenom widget has the CDN but not the runtime. The
# token is "host|locale" from the final URL (see adapters.boards.phenom_parts).
PHENOM_RUNTIME = re.compile(r"\bphApp\.(?:ddo|sessionParams|pageName)\b|\bphApp\s*=\s*phApp\b")
PHENOM_CDN = re.compile(r"(?:cdn|assets)\.phenompeople\.com/CareerConnectResources", re.I)


# Teamtailor career sites often sit on the employer's own host (careers.acme.com):
# the page loads Teamtailor's career-site bundle, and the token is that host.
TEAMTAILOR_SITE = re.compile(r"teamtailor-cdn\.com/assets/careersite", re.I)


def phenom_token(text: str, final_url: str) -> Tuple[Optional[str], str]:
    """(token, evidence) when the page is a Phenom career site, else (None, "")."""
    if not (PHENOM_RUNTIME.search(text or "") and PHENOM_CDN.search(text or "")):
        return None, ""
    parts = urllib.parse.urlsplit(final_url or "")
    host = (parts.hostname or "").lower()
    if not host or host.endswith(".phenompeople.com"):
        return None, ""
    from adapters.boards import phenom_locale_of
    locale = phenom_locale_of(final_url)
    m = PHENOM_CDN.search(text)
    return ("{}|{}".format(host, locale) if locale else host), m.group(0)[:160]


# Tokens that are really URL path words, not company slugs.
NOT_TOKENS = {
    # "j" is here because apply.workable.com/j/<shortcode> is a JOB url, not a
    # board url, and the board regex happily returned the token "j" for
    # Innovaccer — a resolution that verified as http_404 and would otherwise
    # have been recorded as a dead company.
    "j", "o", "view", "widget", "accounts",
    "www", "api", "jobs", "careers", "career", "app", "help", "docs", "embed",
    "job_board", "job-boards", "boards", "posting-api", "static", "assets",
    "images", "cdn", "en", "search", "job", "openings", "v1", "v0", "share",
}

# Domains belonging to job-board vendors are origins of the resolver, not
# company domains. Keep this list here so all registry writers apply the same
# rule without deriving a domain from a company/token name.
_ATS_VENDOR_BASES = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "myworkdayjobs.com",
    "myworkdaysite.com",
    "keka.com",
    "kekahire.com",
    "zohorecruit.com",
    "zohorecruit.in",
    "darwinbox.in",
    "darwinbox.com",
    "smartrecruiters.com",
    "workable.com",
    "recruitee.com",
    "personio.de",
    "personio.com",
    "eightfold.ai",
    "freshteam.com",
    "phenompeople.com",
    "kula.ai",
    "oraclecloud.com",
    "jobs.gem.com",
    "api.gem.com",
    "breezy.hr",
    "teamtailor.com",
)


def normalize_company_domain(url_or_host: object) -> Optional[str]:
    """Return a canonical company host, or ``None`` for unusable origins."""
    if not isinstance(url_or_host, str) or not url_or_host.strip():
        return None
    value = url_or_host.strip()
    try:
        # urlsplit treats a bare ``example.com/path`` as a path. The ``//``
        # makes it parse as a network location while preserving URL behavior.
        parsed = urllib.parse.urlsplit(
            value if value.startswith("//") or "://" in value else "//" + value
        )
        host = parsed.hostname
    except (TypeError, ValueError):
        return None
    if not host or any(char.isspace() for char in host):
        return None
    host = host.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return None
    if any(host == base or host.endswith("." + base)
           for base in _ATS_VENDOR_BASES):
        return None
    return host

# Workday needs host|tenant|site, so it gets its own extractor. The locale
# segment is matched in any case: links often carry "/en-us/" and the site is
# the segment after it, never the locale itself.
WORKDAY_RE = re.compile(
    r"https?://([a-zA-Z0-9_.-]*\.myworkday(?:jobs|site)\.com)/(?:([a-zA-Z]{2}-[a-zA-Z]{2})/)?([a-zA-Z0-9_-]+)"
)

# The shared-host form of Workday: wdN.myworkdaysite.com/[locale/]recruiting/<tenant>/<site>.
WORKDAY_SITE_RE = re.compile(
    r"https?://(wd\d+\.myworkdaysite\.com)/(?:[a-zA-Z]{2}-[a-zA-Z]{2}/)?recruiting/"
    r"([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)", re.I)

# Oracle Recruiting Cloud: the token is "host|siteNumber" from a candidate-site
# link (https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/...).
# The language segment is optional and may carry a region (en, en-GB).
ORACLE_RE = re.compile(
    r"https?://([a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.oraclecloud\.com)"
    r"/hcmUI/CandidateExperience/(?:[a-zA-Z]{2}(?:[-_][a-zA-Z]{2})?/)?sites/([A-Za-z0-9_]+)"
)


@dataclass
class Resolution:
    company: str
    domain: str
    platform: Optional[str] = None
    token: Optional[str] = None
    readable: bool = False
    evidence: str = ""
    careers_url: str = ""
    # True when the board was only found by following a link off the careers
    # page, rather than on the careers page itself. Worth recording: it says the
    # company's /careers path is marketing copy, which matters for the reader.
    found_via_hop: bool = False
    tried: List[str] = field(default_factory=list)
    error: Optional[str] = None
    # Filled by resolve_and_verify()
    state: Optional[str] = None  # verified | empty | dead
    verify_status: Optional[int] = None
    verify_jobs: Optional[int] = None
    verify_error: Optional[str] = None
    # A bespoke careers page: hiring vendors its pages name that we have no adapter for
    # (``vendor_hints``), for deciding which reader is worth writing next.
    vendor_hint: List[str] = field(default_factory=list)

    def as_registry_entry(self) -> Optional[Dict[str, str]]:
        if not (self.platform and self.token and self.readable):
            return None
        entry = {
            "platform": self.platform,
            "token": self.token,
            "company": self.company,
            "source": "resolver",
            "evidence": self.evidence,
        }
        company_domain = normalize_company_domain(self.domain)
        if company_domain:
            entry["company_domain"] = company_domain
        return entry


def _fetch_page(url: str, user_agent: str = UA) -> Tuple[Optional[int], str, str, Optional[str]]:
    """GET with redirects, returning (status, final_url, html, error).

    robots.txt is checked first, and a host that answered 429 is left alone:
    the resolver reads thousands of company sites when fed company lists, so it
    keeps the same consent rules as the board adapters."""
    may, why = robots.allowed(url)
    if not may:
        return None, url, "", why
    if robots.is_rate_limited(url):
        return None, url, "", "rate_limited_backoff"
    lock = _throttle(url)
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": user_agent,
                # Careers pages are HTML; ask for it or some CDNs return JSON errors.
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=PAGE_TIMEOUT) as resp:
                # Read the whole page. A 400KB cap hid the Greenhouse link on
                # Vercel's careers page, which is a large Next.js bundle, and
                # made a resolvable company look bespoke.
                return (
                    resp.getcode(),
                    resp.geturl(),
                    resp.read(4_000_000).decode("utf-8", errors="replace"),
                    None,
                )
        except urllib.error.HTTPError as e:
            if e.code == 429:
                robots.note_rate_limited(url, e.headers.get("Retry-After") if e.headers else None)
            body = ""
            try:
                body = e.read(4_000_000).decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            # A 403 still often contains the board link in the shell.
            return e.code, url, body, "http_{}".format(e.code)
        except Exception as e:  # noqa: BLE001
            return None, url, "", "{}: {}".format(type(e).__name__, str(e)[:120])
    finally:
        _release(url, lock)


def _scan(text: str, final_url: str, eightfold_domain: str = "",
          vendor_urls_only: bool = False) -> Tuple[Optional[str], Optional[str], str]:
    """Find an ATS reference in a page. Returns (platform, token, evidence).

    `eightfold_domain` is the company's own domain, needed because Eightfold's
    board token is "tenant|domain" and only the tenant is in the URL.

    `vendor_urls_only` skips the two signals that describe the PAGE rather than
    a board URL (Phenom runtime, SuccessFactors assets). Used for JavaScript
    files, where only a vendor board URL means anything.
    """
    haystack = final_url + "\n" + text

    # Phenom first: a Phenom site that fronts a Workday board can carry the
    # board's apply links, and the site's own country-filtered search is the
    # cheaper read. Admission still refuses a Phenom site whose fronted board is
    # already registered (pipeline.admit_boards.fronted_keys).
    token, evidence = (None, "") if vendor_urls_only else phenom_token(text, final_url)
    if token:
        return "phenom", token, evidence

    if not vendor_urls_only and TEAMTAILOR_SITE.search(text or ""):
        host = (urllib.parse.urlsplit(final_url or "").hostname or "").lower()
        if host:
            return "teamtailor", host, TEAMTAILOR_SITE.search(text).group(0)

    m = WORKDAY_SITE_RE.search(haystack)
    if m:
        host, tenant, site = m.group(1).lower(), m.group(2), m.group(3)
        return "workday", "{}|{}|{}".format(host, tenant, site), m.group(0)[:160]

    m = WORKDAY_RE.search(haystack)
    if m and not m.group(1).lower().endswith(".myworkdaysite.com"):
        host, _locale, site = m.group(1), m.group(2), m.group(3)
        tenant = host.split(".")[0]
        return "workday", "{}|{}|{}".format(host, tenant, site), m.group(0)[:160]

    m = ORACLE_RE.search(haystack)
    if m:
        return "oracle", "{}|{}".format(m.group(1).lower(), m.group(2)), m.group(0)[:160]

    for platform, pat in PATTERNS:
        for m in re.finditer(pat, haystack):
            token = m.group(1)
            if token.lower() in NOT_TOKENS:
                continue
            if platform == "eightfold":
                # The adapter needs "tenant|domain". The domain is the company's
                # own, which is the host we started from, so it is passed in by
                # the caller rather than guessed from the tenant name — Nvidia's
                # tenant is "nvidia" and its domain is "nvidia.com", but that
                # coincidence does not hold in general.
                # A link on the page that names the board's own domain beats both
                # (Northrop Grumman: tenant "ngc", site domain "ngc.com", company
                # domain northropgrumman.com).
                own = re.search(r"{}\.eightfold\.ai/[^\s\"'<>]*?[?&]domain=([a-zA-Z0-9.-]+)".format(
                    re.escape(token)), haystack.replace("&amp;", "&"))
                token = "{}|{}".format(token, own.group(1).lower() if own else
                                       (eightfold_domain or (token + ".com")))
            return platform, token, m.group(0)[:160]

    # SuccessFactors last: its signal is an asset host rather than a board URL,
    # so a page that ALSO carries a real board link should resolve to that board
    # instead. Checked here so it never shadows a more specific match.
    if not vendor_urls_only and SUCCESSFACTORS_HINT.search(haystack):
        host = urllib.parse.urlsplit(final_url).netloc.lower()
        if host:
            m = SUCCESSFACTORS_HINT.search(haystack)
            return "successfactors", host, (m.group(0) if m else "")[:160]

    return None, None, ""


def _bare_host(netloc: str) -> str:
    host = netloc.lower().split("@")[-1].split(":")[0].rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _same_site(netloc: str, base_netloc: str) -> bool:
    """Same host, or a subdomain of the base host (never the reverse: a link
    from careers.acme.com up to acme.com is not followed, nor a sibling site)."""
    host, base = _bare_host(netloc), _bare_host(base_netloc)
    return bool(host) and (host == base or host.endswith("." + base))


def is_challenge(final_url: str, html: str) -> bool:
    """True when the page is a bot-protection interstitial, not content."""
    if _bare_host(urllib.parse.urlsplit(final_url or "").netloc) in CHALLENGE_HOSTS:
        return True
    return bool(CHALLENGE_PAGE.search((html or "")[:20000]))


def _get(url: str) -> Tuple[Optional[int], str, str, Optional[str]]:
    """_fetch_page, with a bot challenge reported as a refusal and no body."""
    status, final_url, html, err = _fetch_page(url)
    if html and is_challenge(final_url, html):
        return status, final_url, "", "bot_challenge"
    return status, final_url, html, err


_ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a\s*>", re.I | re.S)
_HREF_RE = re.compile(r"""(?:^|\s)href\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_LABEL_RE = re.compile(r"""(?:^|\s)(?:aria-label|title)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
_SCRIPT_SRC_RE = re.compile(r"""<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", re.I)
_LISTING_PATH = re.compile(r"(?:^|/)(?:jobs?|openings|open-(?:roles|positions)|job-openings|"
                           r"current-openings|positions|vacancies)(?:/|\.html?$|$)", re.I)
_SCRIPT_HINT = re.compile(r"career|jobs?\b|job[-_.]|opening|hiring|vacanc", re.I)


def link_score(text: str, path: str, host: str = "") -> int:
    """How likely a link (anchor text + URL host and path) leads to the job
    listing.

    0 means "not a careers link at all". Words are matched separately in the
    text and the path, the path with separators read as spaces. A careers.* or
    jobs.* host counts like a listing path: ReNew links "Apply Now" to
    careers.renew.com/, which has no path to read."""
    words = urllib.parse.unquote(path).replace("/", " ").replace("-", " ").replace("_", " ")
    score = 0
    if LISTING_HINT.search(text):
        score += 4
    elif CAREERS_HINT.search(text):
        score += 2
    if (_LISTING_PATH.search(path) or LISTING_HINT.search(words)
            or _bare_host(host).startswith(CAREERS_HOSTS)):
        score += 3
    elif CAREERS_HINT.search(words):
        score += 1
    if score and (AWAY_HINT.search(text) or AWAY_HINT.search(words)):
        score -= 3
    return max(score, 0)


def _anchors(html: str, base_url: str) -> List[Tuple[str, str]]:
    """(absolute url without fragment, visible text) for every http(s) anchor."""
    out = []
    for m in _ANCHOR_RE.finditer(html or ""):
        hm = _HREF_RE.search(m.group(1))
        if not hm:
            continue
        href = (hm.group(1) or hm.group(2) or hm.group(3) or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full = urllib.parse.urljoin(base_url, href.replace("&amp;", "&"))
        if urllib.parse.urlsplit(full).scheme not in ("http", "https"):
            continue
        text = re.sub(r"<[^>]+>", " ", m.group(2))
        lm = _LABEL_RE.search(m.group(1))
        if lm:
            text += " " + (lm.group(1) or lm.group(2) or "")
        out.append((full.split("#")[0], " ".join(text.split())[:200]))
    return out


def _candidate_links(html: str, base_url: str) -> List[Tuple[int, str]]:
    """Same-site links that look like they lead to the real job listing, as
    (score, url), best first, deduped.

    Restricted to the company's own host and its subdomains so this never
    wanders onto an aggregator; an off-site ATS link is already caught by _scan.
    """
    base = urllib.parse.urlsplit(base_url)
    here = urllib.parse.urlunsplit(
        (base.scheme, base.netloc, base.path.rstrip("/"), "", ""))
    best: Dict[str, int] = {}
    for full, text in _anchors(html, base_url):
        parts = urllib.parse.urlsplit(full)
        if not _same_site(parts.netloc, base.netloc):
            continue
        # One entry per page: filter queries (?department=...) and a trailing
        # slash name the same listing and would spend the follow budget on it.
        norm = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
        if norm == here:
            continue
        score = link_score(text, parts.path, parts.netloc)
        if score > best.get(norm, 0):
            best[norm] = score
    return sorted(((s, u) for u, s in best.items()), key=lambda x: -x[0])


def _careers_scripts(html: str, base_url: str) -> List[str]:
    """Same-site scripts named for careers or jobs (us-careers.js,
    pages/careers-<hash>.js). Zeta's careers page loads its Lever board from
    one; the board URL is in no HTML page."""
    base = urllib.parse.urlsplit(base_url)
    out: List[str] = []
    for src in _SCRIPT_SRC_RE.findall(html or ""):
        full = urllib.parse.urljoin(base_url, src.replace("&amp;", "&"))
        parts = urllib.parse.urlsplit(full)
        if (parts.scheme in ("http", "https") and _same_site(parts.netloc, base.netloc)
                and _SCRIPT_HINT.search(parts.path.rsplit("/", 1)[-1]) and full not in out):
            out.append(full)
    return out


# Hiring vendors without an adapter, told apart by the hosts or assets their pages load.
# Only a measure (which reader is worth writing next); nothing is read from them.
VENDOR_HINTS: Tuple[Tuple[str, str], ...] = (
    ("icims", r"\.icims\.com"),
    ("taleo", r"\.taleo\.net"),
    ("avature", r"\.avature\.net|avature\.com"),
    ("jobvite", r"jobs\.jobvite\.com|\.jobvite\.com"),
    ("brassring", r"brassring\.com|kenexa"),
    ("ukg", r"ultipro\.com|ukg\.net|rec\.pro\.ukg"),
    ("dayforce", r"dayforcehcm\.com"),
    ("adp", r"workforcenow\.adp\.com|recruiting\.adp\.com"),
    ("cornerstone", r"csod\.com"),
    ("paylocity", r"recruiting\.paylocity\.com"),
    ("radancy", r"radancy|talentbrew|tbcdn\.talentbrew"),
    ("jibe", r"jibeapply\.com|\bjibe\b"),
    ("smartrecruiters", r"smartrecruiters\.com"),
    ("teamtailor", r"teamtailor"),
    ("workday", r"myworkdayjobs\.com|myworkdaysite\.com"),
    ("jsonld_jobposting", r'"@type"\s*:\s*"JobPosting"'),
)


def vendor_hints(html: str) -> List[str]:
    """Hiring vendors (and schema.org JobPosting data) a page names."""
    return [name for name, pat in VENDOR_HINTS if re.search(pat, html or "", re.I)]


def _is_real_careers_page(status: Optional[int], final_url: str, html: str) -> bool:
    """Did we actually land on a careers page, or get bounced to the homepage?

    `/careers` returning 200 after redirecting to `https://www.imc.com/in/` is
    not a careers page. Counting it as one is what produced a confident
    "bespoke, no ATS reference" for two companies with live Greenhouse boards.
    """
    if not (status and 200 <= status < 300 and len(html) > 2000):
        return False
    parts = urllib.parse.urlsplit(final_url)
    # The root of a careers.* / jobs.* host is a careers page, not a homepage.
    return bool(parts.path.strip("/")) or _bare_host(parts.netloc).startswith(CAREERS_HOSTS)


def _names_careers(final_url: str, html: str) -> bool:
    """A followed page is a careers page only when its own path, host or title
    says so. Following "Jobs" off a field-service homepage reaches a product
    page (/solutions/work-order-jobs); "Campus" off a shop reaches shoes."""
    parts = urllib.parse.urlsplit(final_url)
    m = re.search(r"<title[^>]*>(.*?)</title>", html[:200000], re.I | re.S)
    said = " ".join([urllib.parse.unquote(parts.path).replace("-", " ").replace("_", " ")
                     .replace("/", " "), m.group(1) if m else ""])
    return bool(PAGE_HINT.search(said)) or _bare_host(parts.netloc).startswith(CAREERS_HOSTS)


def _found(res: Resolution, platform: str, token: str, evidence: str,
           careers_url: str, via_hop: bool = False) -> Resolution:
    res.platform, res.token, res.evidence = platform, token, evidence
    res.readable = platform in READABLE
    res.careers_url = careers_url
    res.found_via_hop = via_hop
    return res


def resolve(company: str, domain: str) -> Resolution:
    """Find the board for one company."""
    res = Resolution(company=company, domain=domain)
    domain = domain.replace("https://", "").replace("http://", "").strip("/")

    # Pages that were reachable but held no board link, kept so the follow step
    # has somewhere to start. A redirect to the homepage still belongs here: it
    # is a bad careers page but a fine place to look for a link to the real one.
    landed: List[Tuple[str, str]] = []  # (final_url, html)
    careers_pages: List[str] = []       # real careers pages reached, in order

    for path in CAREERS_PATHS:
        url = "https://{}{}".format(domain, path)
        status, final_url, html, err = _get(url)
        res.tried.append("{} -> {}".format(path, err if err == "bot_challenge" else (status or err)))
        if not html:
            continue

        platform, token, evidence = _scan(html, final_url, domain)
        if platform:
            return _found(res, platform, token, evidence, final_url)

        if status and 200 <= status < 300 and len(html) > 2000:
            if _is_real_careers_page(status, final_url, html):
                careers_pages.append(final_url)
                landed.append((final_url, html))
                # Two REAL careers pages is plenty to hunt through. Counting
                # homepage bounces here stopped Jump Trading after /careers and
                # /jobs, so the deeper paths that might have worked were never
                # tried.
                if len(careers_pages) >= 2:
                    break
            elif len(landed) < 4:
                # A homepage bounce is a poor careers page but a fine place to
                # look for a link to the real one.
                landed.append((final_url, html))

    # No careers path loaded at all: the homepage is where a person would look
    # next (many startups link "Careers" to a subdomain or straight to an ATS).
    if not landed:
        status, final_url, html, err = _get("https://{}/".format(domain))
        res.tried.append("/ -> {}".format(err if err == "bot_challenge" else (status or err)))
        if html:
            platform, token, evidence = _scan(html, final_url, domain)
            if platform:
                return _found(res, platform, token, evidence, final_url)
            if status and 200 <= status < 300:
                landed.append((final_url, html))

    # Follow step: the most promising in-site links across every page that
    # loaded, best first, one level further from a followed page, plus scripts
    # named for careers. This turns "bespoke" into a real board for companies
    # whose /careers page is marketing copy with a "View open roles" button.
    seen = {urllib.parse.urlunsplit((p.scheme, p.netloc, p.path.rstrip("/"), "", ""))
            for p in (urllib.parse.urlsplit(u) for u, _h in landed)}
    frontier: List[Tuple[int, int, str]] = []  # (score, depth, url)
    scripts: List[str] = []

    def add_links(html: str, page_url: str, depth: int) -> None:
        for score, link in _candidate_links(html, page_url):
            if link not in seen:
                seen.add(link)
                frontier.append((score, depth, link))
        for s in _careers_scripts(html, page_url):
            if s not in scripts:
                scripts.append(s)

    for final_url, html in landed:
        add_links(html, final_url, 1)

    hops = 0
    while frontier and hops < MAX_FOLLOW:
        frontier.sort(key=lambda x: (-x[0], x[1]))
        _score, depth, link = frontier.pop(0)
        hops += 1
        status, f2, h2, err = _get(link)
        res.tried.append("hop {} -> {}".format(
            urllib.parse.urlsplit(link).path[:40], err if err == "bot_challenge" else (status or err)))
        if not h2:
            continue
        platform, token, evidence = _scan(h2, f2, domain)
        if platform:
            return _found(res, platform, token, evidence, f2, via_hop=True)
        if (_is_real_careers_page(status, f2, h2) and _names_careers(f2, h2)
                and _same_site(urllib.parse.urlsplit(f2).netloc, domain)):
            careers_pages.append(f2)
            if depth < MAX_DEPTH:
                add_links(h2, f2, depth + 1)
            else:
                scripts.extend(s for s in _careers_scripts(h2, f2) if s not in scripts)

    for src in scripts[:MAX_SCRIPTS]:
        status, f2, body, err = _fetch_page(src)
        res.tried.append("script {} -> {}".format(
            urllib.parse.urlsplit(src).path[-40:], status or err))
        platform, token, evidence = _scan(body or "", "", domain, vendor_urls_only=True)
        if platform:
            return _found(res, platform, token, evidence, careers_pages[0] if careers_pages
                          else src, via_hop=True)

    if careers_pages:
        for _u, page in landed:
            res.vendor_hint.extend(v for v in vendor_hints(page) if v not in res.vendor_hint)
        # Reached a real careers page (by path or by following a careers link)
        # and still found no known ATS: genuinely bespoke or JS-only. A
        # page-reader target.
        res.platform = "bespoke"
        res.token = None
        res.readable = False
        res.careers_url = careers_pages[0]
        res.evidence = "careers page reachable, no known ATS reference after {} hops".format(hops)
        return res

    if landed:
        # Every careers path bounced to the homepage and no link off it led to a
        # board. Named separately from "no careers page" because the site is up
        # and something is there — it just is not reachable by convention.
        res.platform = None
        res.error = "careers_path_redirects_to_homepage"
        res.careers_url = landed[0][0]
        return res

    # Nothing loaded at all. Distinguish blocked from absent: a 403 or a bot
    # challenge is bot protection, which is a different problem from a company
    # having no careers page, and the two need different handling.
    statuses = [t.rsplit(" -> ", 1)[-1] for t in res.tried]
    if statuses and all("nodename nor servname" in s or "Name or service not known" in s
                        or "getaddrinfo" in s for s in statuses):
        # Every path failed DNS: the domain itself does not exist. That is a
        # defect in data/operations/companies.txt, not a fact about the employer, and
        # conflating them would quietly under-report coverage.
        res.error = "domain_does_not_resolve"
    elif any(s in ("403", "406", "429", "bot_challenge") for s in statuses):
        res.error = "bot_blocked"
    else:
        res.error = "no_careers_page_found"
    return res


def resolve_and_verify(company: str, domain: str) -> Resolution:
    """Resolve, then prove the token works by actually calling the board.

    A resolution is a hypothesis. The Vercel bug happened because nobody ever
    checked whether the stored token returned anything. Verification collapses
    three outcomes that otherwise look alike:

      verified -> token answers, has postings
      empty    -> token answers, zero postings (real; company may be frozen)
      dead     -> token does not answer (404/422); the token is wrong
    """
    from adapters.boards import list_board

    res = resolve(company, domain)
    if not (res.platform in READABLE and res.token):
        return res

    board = list_board(res.platform, res.token)
    res.verify_status = board.status
    res.verify_jobs = board.count
    res.verify_error = board.error
    if board.error:
        res.state = "dead"
    elif board.count == 0:
        res.state = "empty"
    else:
        res.state = "verified"
    return res


# --------------------------------------------------------------------------- #
# CLI: python3 resolve.py "Zepto" zepto.co.in
#      python3 resolve.py --file companies.txt      ("Name,domain" per line)
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    import sys

    pairs: List[Tuple[str, str]] = []
    if len(sys.argv) >= 3 and sys.argv[1] == "--file":
        for line in open(sys.argv[2]):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, _, dom = line.partition(",")
            pairs.append((name.strip(), dom.strip()))
    elif len(sys.argv) >= 3:
        pairs.append((sys.argv[1], sys.argv[2]))
    else:
        print('usage: python3 resolve.py "Company" company.com')
        print("       python3 resolve.py --file companies.txt")
        raise SystemExit(2)

    tally: Dict[str, int] = {}
    total_jobs = 0

    # Companies are different hosts, so resolving them concurrently is polite —
    # the per-host lock in fetch.py still serialises requests to any one site.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda p: resolve_and_verify(*p), pairs))

    for (name, dom), r in zip(pairs, results):
        label = r.platform or "none"
        tally[label] = tally.get(label, 0) + 1
        total_jobs += r.verify_jobs or 0
        print(
            "{:<22} {:<24} {:<15} {:<32} {:<9} {}".format(
                name[:22],
                dom[:24],
                label,
                (r.token or "-")[:32],
                r.state or "",
                ("{} jobs".format(r.verify_jobs) if r.verify_jobs is not None else ""),
            )
        )

    if len(pairs) > 1:
        print("\n--- platform tally ---")
        readable_n = sum(v for k, v in tally.items() if k in READABLE)
        for k in sorted(tally, key=lambda x: -tally[x]):
            print("  {:<18} {}".format(k, tally[k]))
        print(
            "\n  on a platform we can read: {} / {}  ({:.0f}%)".format(
                readable_n, len(pairs), 100.0 * readable_n / len(pairs)
            )
        )
        print("  total postings reachable:  {}".format(total_jobs))
