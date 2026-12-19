"""Programme pages open to EXTERNAL applicants on university and research-institute sites. Pure logic, no I/O.

University sites are full of internal awards (current students only), news, alumni stories, donor pages, course
catalogues and repositories. A URL becomes a seed only when every gate passes; one wrong row is worse than ten misses:

1. ``url_reason``: path and host negatives (the finder's news/people/file/date rules plus campus-only areas:
   current students, giving, alumni, faculty/staff, clinical, catalogues, repositories) and a programme
   word in the path or in the link text.
2. ``page_verdict`` on the fetched page: the page is on the institution's own site, its name (title or h1, site
   suffix dropped) is a distinctive programme name (scholarship, fellowship, bursary, studentship, summer research,
   research internship, visiting-student programme), not a list, news, donor, internal or staff page, and the
   page's MAIN content (navigation, header, footer and sidebars removed, so menu links such as "Current students"
   or "Prospective students" never count) names an external audience (prospective, incoming, international or
   admitted applicants; students of any/other institutions; citizens of a country) and carries no internal cue
   (current/continuing students only, enrolled at the university, nominated by the department, staff, student
   login) and an applicant cue (apply, deadline, eligibility).
3. ``category_for``: research (summer research, research internships, visiting students), else fellowships, else
   scholarships.

The category collectors then read the page and decide status and deadline from its own words.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import date
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import audience as programme_audience

from categories.stem import is_vacancy_text
from core.official_link import registrable
from core.seed_filters import (DATE_PATH, EXCLUDED_EXT, EXCLUDED_SEGMENTS, HACKATHON, LAST_SEGMENT_NOISE,
                               NOISE_SUBSTR)

# ----------------------------------------------------------------------------------------------- page parsing
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_SKIP_TAGS = frozenset({"nav", "header", "footer", "aside", "script", "style", "noscript", "form", "svg", "template",
                        "select", "button"})
# Whole class/id tokens of navigation chrome (a token, not a substring: "mainContentContainer" or
# "sticky-nav-wrapper" around the content are never skipped).
_SKIP_TOKENS = frozenset({"nav", "navbar", "navigation", "menu", "menubar", "megamenu", "mega-menu", "breadcrumb",
                          "breadcrumbs", "footer", "site-footer", "global-footer", "header", "site-header",
                          "global-header", "masthead", "sidebar", "side-bar", "offcanvas", "skip-link", "skiplinks",
                          "cookie-banner", "cookie-notice", "site-nav", "main-nav", "primary-nav", "global-nav",
                          "utility-nav", "quicklinks", "quick-links", "social-links", "share"})
_BLOCK = frozenset("p div li ul ol h1 h2 h3 h4 h5 h6 tr td th table section article main br dd dt dl blockquote".split())


class _Page(HTMLParser):
    """Title, h1, links (href, anchor text) and two texts: main (``<main>``/role=main when present, else the body
    without navigation chrome) and all."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: List[Tuple[str, bool, bool]] = []  # (tag, skipped, main)
        self.title, self.h1 = "", ""
        self._in_title = self._in_h1 = False
        self.main_parts: List[str] = []
        self.chrome_free: List[str] = []
        self.links: List[Tuple[str, str]] = []
        self._a: Optional[List[Any]] = None
        self.has_main = False

    def _skipping(self) -> bool:
        return any(s for _, s, _ in self.stack)

    def _in_main(self) -> bool:
        return any(m for _, _, m in self.stack)

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if self._in_h1:  # "<h1><span>Academics</span><span>Scholarships</span>": two words, not "AcademicsScholarships"
            self.h1 += " "
        if tag == "title":
            self._in_title = True
        if tag == "h1" and not self.h1:
            self._in_h1 = True
        if tag == "a":
            self._a = [a.get("href", ""), []]
        if tag in _VOID:
            if tag == "br":
                self._text("\n")
            return
        tokens = set((a.get("class", "") + " " + a.get("id", "")).lower().split())
        skipped = tag in _SKIP_TAGS or a.get("role") in ("navigation", "banner", "contentinfo", "search") or (
            tag in ("div", "section", "ul", "ol", "span") and bool(tokens & _SKIP_TOKENS))
        main = tag == "main" or a.get("role") == "main"
        self.has_main = self.has_main or main
        self.stack.append((tag, skipped, main))
        if tag in _BLOCK:
            self._text("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag == "h1":
            self._in_h1 = False
        if tag == "a" and self._a is not None:
            self.links.append((self._a[0], re.sub(r"\s+", " ", "".join(self._a[1])).strip()))
            self._a = None
        if tag in _VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):  # tolerate unclosed children
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag in _BLOCK:
            self._text("\n")

    def _text(self, data: str) -> None:
        if self._skipping():
            return
        if self._a is not None and any(t == "li" for t, _, _ in self.stack):
            return  # a menu or link list item: its link text is navigation, not the page's own words
        self.chrome_free.append(data)
        if self._in_main():
            self.main_parts.append(data)

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._in_h1:
            self.h1 += data
        if self._a is not None:
            self._a[1].append(data)
        if any(t in ("script", "style", "noscript", "template") for t, _, _ in self.stack):
            return
        self._text(data)


def _squash(text: str) -> str:
    lines = (re.sub(r"[ \t\r\f\v\xa0]+", " ", ln).strip() for ln in text.split("\n"))
    return "\n".join(ln for ln in lines if ln)


def parse_page(html: str) -> Dict[str, Any]:
    """{title, h1, main (main content text), links [(href, text)]}."""
    p = _Page()
    try:
        p.feed(html or "")
        p.close()
    except Exception:  # noqa: BLE001 - a malformed page keeps what was parsed
        pass
    main = _squash("".join(p.main_parts)) if p.has_main else ""
    if len(main) < 200:
        main = _squash("".join(p.chrome_free))
    return {"title": re.sub(r"\s+", " ", p.title).strip(), "h1": re.sub(r"\s+", " ", p.h1).strip(),
            "main": main, "links": p.links}


# --------------------------------------------------------------------------------------------- URL gate
PROGRAMME_PATH = re.compile(
    r"scholarship|bursar|studentship|fellowship|summer-?research|research-?(?:intern|program|experience|fellow)|"
    r"(?:^|[/_-])surf(?:$|[/_.-])|(?:^|[/_-])srfp?(?:$|[/_.-])|visiting-?(?:student|research)|summer-?(?:intern|program|school-research)|"
    r"undergraduate-?research", re.I)
PROGRAMME_ANCHOR = re.compile(
    r"\b(?:scholarships?|bursar(?:y|ies)|studentships?|fellowships?|summer research|research internships?|"
    r"summer internships?|visiting students?|undergraduate research)\b", re.I)
# Campus-only areas, news and non-programme pages (whole path segments, or words inside a segment).
CAMPUS_SEGMENTS = frozenset({
    "current-students", "current-student", "currentstudents", "continuing-students", "returning-students",
    "enrolled-students", "existing-students", "alumni", "alumnae", "giving", "give", "donate", "donors", "donor",
    "endowment", "endowments", "endowed", "development", "advancement", "faculty", "staff", "employees", "employee",
    "hr", "human-resources", "residency", "residents",
    "gme", "clinical", "athletics", "sports", "policies", "policy", "governance", "senate", "council", "committee",
    "committees", "minutes", "reports", "report", "magazine", "catalog", "catalogue", "bulletin", "courses",
    "course", "syllabus", "thesis", "theses", "repository", "bitstream", "handle", "dspace", "eprints", "intranet",
    "internal", "sharepoint", "portal", "my", "forms", "form", "spotlight", "highlights", "in-the-news", "obituaries",
    "recipients", "awardees", "winners", "past-recipients", "past-fellows", "current-fellows", "our-fellows",
    "fellows", "scholars-directory", "honors", "honours", "prizes", "medals", "tuition-waiver", "employment",
    "work-study", "loans", "loan", "external-scholarships", "outside-scholarships", "external-awards",
    "external-funding", "other-scholarships", "scholarship-search", "search", "database", "list", "a-z",
    # funding for the institution's own students going abroad (outbound study abroad), never an open programme
    "financing-study-abroad", "education-abroad", "study-abroad-funding", "study-abroad-scholarships", "outbound",
})
CAMPUS_WORDS = re.compile(r"(?:^|[-_])(?:current|continuing|returning|alumni|donor|donors|giving|endowed|endowment|"
                          r"faculty|staff|employees?|residency|clinical|recipients?|awardees?|"
                          r"winners?|announce[ds]?|named|memorial-fund|stewardship|thank|external|outside|"
                          r"teaching|digital-scholarship|scholarly|commons|internal|nominat\w*|news|press|pressroom|wire|blogs?|"
                          r"tax|taxation|taxinformation|glossary|contact|contact-us|disclosure|consumer-disclosure|articles?)(?:$|[-_])", re.I)
REPO_HOST_LABELS = frozenset({"scholarship", "scholarlycommons", "digitalcommons", "scholarworks", "repository",
                              "ir", "eprints", "dspace", "commons", "catalog", "catalogue", "bulletin", "news",
                              "alumni", "giving", "give", "library", "lib", "my", "portal", "intranet", "events",
                              "calendar", "magazine", "today", "stories", "jobs", "careers", "hr", "sso", "login",
                              "idp", "cas", "shibboleth", "webmail", "mail", "lms", "moodle", "canvas", "blackboard",
                              "athletics", "sports", "shop", "store", "medicine", "med", "hospital", "health",
                              # fundraising, outbound study-abroad offices and unreleased copies of the site
                              "advancement", "development", "studyabroad", "educationabroad", "abroad",
                              "acquiadev", "dev", "staging", "stage", "test", "preview",
                              "clinicaltrials", "gme"})


_SECOND_LEVEL = frozenset({"ac", "edu", "res", "gov", "nic", "ernet", "org", "co", "go", "or", "ne", "net", "sch"})


def site_domain(host: str) -> str:
    """The institution's own domain: its registrable domain, or the host itself when the registrable domain is a
    second-level suffix (``tifr.res.in`` stays ``tifr.res.in``, never ``res.in``)."""
    host = (host or "").lower().strip(".")
    host = host[4:] if host.startswith("www.") else host
    reg = registrable(host) or host
    labels = reg.split(".")
    if len(labels) == 2 and labels[0] in _SECOND_LEVEL and len(labels[1]) == 2:
        return host
    return reg


def same_site(url: str, host: str) -> bool:
    """URL is on the institution's own domain (its subdomains count)."""
    try:
        h = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    reg = site_domain(host)
    return bool(h) and bool(reg) and (h == reg or h.endswith("." + reg))


def url_reason(url: str, host: str, anchor: str = "") -> str:
    """'' when the URL may be an external-applicant programme page on the institution's site, else the reason."""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return "bad_url"
    if p.scheme not in ("http", "https") or not same_site(url, host):
        return "off_site"
    h = (p.hostname or "").lower()
    sub = h[: -len(site_domain(host))].strip(".")
    if set(sub.split(".")) & REPO_HOST_LABELS:
        return "campus_host"
    if p.query and re.search(r"(?:^|&)(?:p|page_id|s|q|search|id|tag|cat)=", p.query):
        return "query_page"
    low = (p.path or "/").lower()
    segs = [s for s in low.split("/") if s]
    if not segs:
        # A subdomain's front page is a candidate only when it is a programme's own site (surf.x.edu,
        # scholarships.x.ac.uk, or a link that names a programme); the institution's front page never is.
        if not sub or sub == "www" or not (PROGRAMME_PATH.search(sub.replace(".", "/"))
                                           or PROGRAMME_ANCHOR.search(anchor or "")):
            return "home"
        return ""
    if EXCLUDED_EXT.search(low) or DATE_PATH.search(low):
        return "file_or_dated"
    if any(s in EXCLUDED_SEGMENTS or s in CAMPUS_SEGMENTS for s in segs):
        return "campus_segment"
    if any(CAMPUS_WORDS.search(s) for s in segs):
        return "campus_word"
    if NOISE_SUBSTR.search(low) or LAST_SEGMENT_NOISE.search(re.sub(r"\.(?:html?|php|aspx?)$", "", segs[-1])):
        return "noise"
    if len(re.split(r"[-_]", segs[-1])) > 7:
        return "long_slug"
    if re.search(r"(?:^|[/_-])(?:19|20)\d{2}(?:$|[/_-])", low) and not re.search(r"20(?:2[6-9]|3\d)", low):
        return "past_year"
    if HACKATHON.search(low):
        return "hackathon"
    if is_vacancy_text(url):
        return "vacancy"
    if not (PROGRAMME_PATH.search(low) or PROGRAMME_ANCHOR.search(anchor or "")):
        return "no_programme_word"
    return ""


# Path words that point at pages for applicants from outside (ranked first when a host has many candidates).
EXTERNAL_PATH = re.compile(r"international|prospective|future|admission|entrance|incoming|visiting|summer|surf|"
                           r"undergraduate-research|external-applicants|apply", re.I)


def rank(url: str, anchor: str = "") -> Tuple[int, int, str]:
    low = urllib.parse.urlsplit(url).path.lower()
    return (0 if EXTERNAL_PATH.search(low + " " + (anchor or "").lower()) else 1, len(low), url)


# -------------------------------------------------------------------------------------------- name gate
_NAME_SPLIT = re.compile(r"\s+(?:\||-|–|—|::|:|·|»|/)\s+")
PROGRAMME_NAME = re.compile(
    r"\b(?:scholarships?|bursar(?:y|ies)|studentships?|fellowships?|scholars? program(?:me)?s?|"
    r"summer research|research internships?|summer internships?|research experience|undergraduate research|"
    r"visiting (?:student|research(?:er)?)s?(?: research)? program(?:me)?s?|SURF|SRFP?|"
    r"research (?:training )?program(?:me)?s?)\b", re.I)
BAD_NAME = re.compile(
    r"\b(?:winners?|recipients?|awardees?|announce[ds]?|announcing|congratulat\w*|news|story|stories|alumni|complet(?:es?|ed)|"
    r"donors?|donate|donating|giving|give|endow\w*|establish(?:ed|ing)?|gift|stewardship|thank\w*|"
    r"faculty|staff|employees?|clinical|residency|residents?|teaching fellow\w*|"
    r"polic(?:y|ies)|reports?|minutes|committee|handbook|faqs?|frequently asked|terms and conditions|"
    r"forms?|search|directory|database|list of|lists|a-z|external|outside|other scholarships|"
    r"opportunities|current|continuing|returning|existing|enrolled|meet (?:our|the)|profiles?|"
    r"past|previous|archived?|results?|selected|shortlist\w*|merit list|tuition|loans?|work[- ]study|"
    r"jobs?|careers?|vacanc\w*|recruitment|positions?|hiring|events?|webinars?|workshop|seminar|conference|"
    r"error|not found|page not found|access denied|log ?in|sign ?in)\b", re.I)
# Words that never identify one programme on a university site.
GENERIC_NAME_WORDS = frozenset("""
scholarship scholarships fellowship fellowships bursary bursaries studentship studentships award awards grant grants
funding fund funds financial aid and the of for in at to a an & our your student students graduate undergraduate
postgraduate program programs programme programmes information info overview home page office school college
university universities institute department centre center division faculty studies study apply application
applications how support fees fee costs cost money finance finances financing scholars scholar opportunity
prize prizes bursaries awards
living tuition prospective future your
international global incoming entering entrance freshmen freshman first year years merit academic academics general masters
transfer restricted
master bachelor bachelors honours honors doctoral phd domestic new commencing current specific wide available types
various range research coursework level
""".split())
# A hub page ("Scholarships for international students", "Merit scholarships") lists many awards: it is not one
# programme, and its row could carry no single deadline. Audience and level words are generic for that reason.


def programme_name(title: str, h1: str, org: str) -> str:
    """The page's programme name: its h1, else the FIRST part of its title. Later title parts are the site or
    section name ("Medicine MBBS | UCL Scholarships and funding"), never the programme's."""
    first = _NAME_SPLIT.split(title or "")[0] if title else ""
    for raw in ((h1 or "").strip() or first, ):
        part = re.sub(r"\s+", " ", raw).strip(" \t-–—|:·")
        if PROGRAMME_NAME.search(part) and 4 <= len(part) <= 140:
            return part
    return ""


def org_words(org: str) -> set:
    """The organisation's own words and its acronym (University College London -> ucl)."""
    words = re.findall(r"[a-z0-9]+", (org or "").lower())
    initials = "".join(w[0] for w in words if w not in ("of", "the", "and", "for", "at", "in"))
    return set(words) | ({initials} if len(initials) >= 2 else set())


def _distinctive(name: str, org: str) -> List[str]:
    own = org_words(org)
    return [w for w in re.findall(r"[a-z0-9]+", name.lower())
            if w not in GENERIC_NAME_WORDS and w not in own and not w.isdigit() and len(w) > 1]


CLINICAL_NAME = re.compile(
    r"\b(?:surg\w*|oncolog\w*|oncopathology|cardiolog\w*|radiolog\w*|patholog\w*|an(?:a)?esthes\w*|orthop\w*|"
    r"ophthalm\w*|glaucoma|retina|cornea|spine|trauma|fetal|foetal|otology|rhinology|neonat\w*|critical care|"
    r"intensive care|emergency medicine|dermatolog\w*|psychiatr\w*|urolog\w*|nephrolog\w*|gastroenterolog\w*|"
    r"endocrinolog\w*|rheumatolog\w*|neurolog\w*|haematolog\w*|hematolog\w*|obstetric\w*|gyn(?:a)?ecolog\w*|"
    r"paediatric\w*|pediatric\w*|geriatric\w*|palliative|clinical|residency|endoscop\w*|laparoscop\w*)\b", re.I)
GUIDE_NAME = re.compile(r"\b(?:tips?|how to|guides?|guidance|writing|references?|referees?|preparing|steps?|"
                        r"checklist|eligibility|instructions|templates?|sample|essay|interview|calculator|"
                        r"finder|explorer|overview|introduction|welcome|contacts?|enquir\w*|apply now|applying|understanding|"
                        r"glossary|terms|taxation|tax|nonresident alien|other|all|more|various|types of|deadlines?|key dates|process|"
                        r"dates|timelines?|guidelines|regulations|rules|apply for|application process|criteria|application|apply|"
                        r"find|search|costs?|visas?|fees|information|portal|database|universe|resources)\b", re.I)


def name_reason(name: str, org: str) -> str:
    """Why a page name is not one programme's name, or "". Postdoc programmes are names like any other (owner
    decision 2026-12-19); a faculty / professor scheme is left out by the shared audience rule (``core.audience``)."""
    if not name:
        return "no_programme_name"
    if BAD_NAME.search(name):
        return "bad_name"
    if programme_audience.classify(name).kind == programme_audience.FACULTY:
        return "audience_faculty"
    if GUIDE_NAME.search(name):
        return "guide_name"
    if CLINICAL_NAME.search(name):
        return "clinical_name"
    if not _distinctive(name, org):
        return "generic_name"
    return ""


# ---------------------------------------------------------------------------------------- audience gate
_LEVEL = r"(?:first[- ]year |undergraduate |graduate |postgraduate |doctoral |ph\.?d\.? |master'?s? )?"
# "International students" alone may be the university's own international students (a placement bursary): it
# counts only on a page that also speaks to people who have not yet joined (FUTURE_CONTEXT).
WEAK_EXTERNAL = re.compile(r"\b(?:international|overseas|foreign|non-?resident) " + _LEVEL +
                           r"(?:students?|applicants?|candidates?)\b", re.I)
FUTURE_CONTEXT = re.compile(
    r"\b(?:commenc\w+|joining (?:the|us|our)|wish(?:es)? to (?:study|pursue|undertake|join)|"
    r"want(?:s)? to (?:study|experience|join|pursue)|plan(?:ning)? to study|prospective|incoming|"
    r"offer (?:of (?:admission|a place)|holders?)|(?:conditional|unconditional) offer|offer of place|"
    r"apply(?:ing)? (?:to study|for admission)|admission application|not (?:currently )?enrolled|"
    r"before (?:you|they) (?:arrive|enrol)|starting (?:your|their) (?:studies|degree|course))\b", re.I)
# Who outside the institution may apply. Two kinds of cue, kept apart so a page's scope is one explicit value
# (``scope``): ENTRANT_CUES name people joining THIS institution (prospective, incoming, admitted, offer holders,
# applicants for admission: an entrance award is for the institution's own entrants); OPEN_CUES name people who stay
# outside it (students of any or other institutions, visiting students, REU participants, from across the country).
ENTRANT_CUES = [re.compile(p, re.I) for p in (
    r"\b(?:prospective|incoming|entering|newly[- ]admitted) " + _LEVEL +
    r"(?:students?|applicants?|candidates?|freshm[ae]n|first[- ]years?)\b",
    # "applicants to the program" alone may be the award's own programme ("Not all applicants to the program will
    # be selected"): a degree, a course or a named programme is what one is admitted to.
    r"\b(?:applicants?|candidates?) (?:for|to|who (?:have )?appl(?:y|ied) (?:for|to)) (?:admission|"
    r"(?:a|an|the|our) (?:\w+ ){0,3}(?:degree|course)|(?:a|an|the|our) (?:\w+ ){1,3}(?:programme|program))",
    r"\b(?:offer (?:of admission|holders?)|offer-holders|(?:conditional|unconditional) offer|"
    r"apply(?:ing)? for admission|admission application|when you apply (?:to|for))\b",
)]
OPEN_CUES = [re.compile(p, re.I) for p in (
    r"\b(?:students?|undergraduates?|applicants?|candidates?) (?:from|at|of|enrolled (?:at|in)|studying at|"
    r"registered (?:at|in|with)) (?:any|other|all|participating|an? (?:accredited|recogni[sz]ed)|accredited|"
    r"recogni[sz]ed|reputed|different) (?:\w+ ){0,2}(?:universit|institut|college|school|IITs?|NITs?)",
    r"\b(?:students?|undergraduates?|applicants?|participants?|candidates?) (?:from )?(?:all over |across )?(?:the )?"
    r"(?:india|country|nation|world|globe|all states)\b",
    r"\b(?:students?|undergraduates?|applicants?) from (?:[\w-]+ ){0,2}(?:colleges|universities|institutions)\b",
    # a reference from the applicant's own (home) institution, or "non-<this university>" students
    r"\b(?:your|their|his or her|the student['’]s|the applicant['’]s|student['’]s|applicant['’]s) (?:current|home) "
    r"(?:institution|university|college|school)\b",

    r"\bvisiting (?:students?|research (?:students?|interns?)|undergraduates?) (?:program(?:me)?|scheme|from)\b",
    r"\bopen to (?:all )?(?:undergraduate|graduate|postgraduate|ph\.?d\.?|master'?s|bachelor'?s|engineering|science) "
    r"students (?:from|of|in|at|across) (?:any|all|other|india|the|recogni)",
    r"\b(?:external|non-?affiliated) (?:students|applicants|candidates)\b",
    r"\bor (?:at )?(?:any )?other (?:\w+ )?(?:colleges?|universit(?:y|ies)|institutions?)\b",
    r"\b(?:enrolled|studying|matriculated) (?:full[- ]time )?(?:at|in) (?:an?|any) (?:(?:accredited|U\.?S\.?|"
    r"four[- ]year|4[- ]year|two[- ]year|2[- ]year|community|degree[- ]granting)\s+)*"
    r"(?:colleges?|universit(?:y|ies)|institutions?)\b",
    # an NSF REU site recruits from other institutions by definition
    r"\bREU site\b|\b(?:an?|our|this) (?:NSF )?REU (?:program(?:me)?|site)\b",
)]
SCHOOL_PUPILS_WITHIN = 1500
# "non-<this university> students" names the institution on purpose (no own-name filter).
NON_MEMBERS = re.compile(r"\bnon-[A-Z][\w&]*(?: [A-Z][\w&]*){0,3}\s+(?:\w+ ){0,4}(?:students|undergraduates|applicants)\b")
# School pupils are never the institution's students: open, unless the page is about entering it (admission). Read
# in the first ``SCHOOL_PUPILS_WITHIN`` characters of the main text only.
SCHOOL_PUPILS = re.compile(r"\bhigh[- ]school (?:rising )?(?:students|juniors|seniors|sophomores|freshmen|interns?)\b|"
                           r"\brising high[- ]school (?:juniors|seniors|sophomores|freshmen)\b", re.I)
# The institution's own students named as applicants next to its entrants ("current and incoming students",
# "Current students: ...", an entering freshman "or current student"), or a programme that moves its admitted
# students into the institution ("transition to the University"): an award or role for its members.
MEMBER_CUES = [re.compile(p, re.I) for p in (
    r"\b(?:current|continuing|returning) (?:and|or) (?:incoming|entering|new|prospective)\b|"
    r"\b(?:incoming|entering|new|prospective) (?:\w+ ){0,2}(?:and|or) (?:current|continuing|returning)\b",
    r"(?:^|\n)\s*current (?:\w+ )?students\s*:",
    r"\b(?:undergraduate )?students \((?:current|continuing)\)",
    r"\btransition(?:s|ing)? (?:in)?to (?:the )?universit(?:y|ies)\b|\btransition(?:s|ing)? (?:in)?to college life\b",
)]
INTERNAL_CUES = [re.compile(p, re.I) for p in (
    r"\b(?:only|exclusively) (?:open|available) to (?:current|continuing|enrolled|registered|existing)",
    r"\b(?:current|continuing|returning|currently[- ]enrolled|existing|registered) (?:full[- ]time )?"
    r"(?:undergraduate |graduate |postgraduate |doctoral |ph\.?d\.? |master'?s? )?(?:students?|undergraduates?) "
    r"(?:only|of (?:the|this) (?:university|college|institute|school))\b",
    r"\bmust (?:be|currently be) (?:a )?(?:currently )?(?:enrolled|registered) (?:full[- ]time )?(?:\w+ ){0,3}"
    r"(?:at|in|with) (?:the|this|our) (?:university|college|institute|school)\b",
    r"\bnominat(?:ed|ion)s? (?:by|from) (?:the |their |your |a )?(?:department|faculty|school|supervisor|"
    r"program(?:me)? director|graduate program|head of department|dean)",
    r"\b(?:students? (?:id|number)|net ?id|log ?in (?:to|with) (?:the |your )?(?:student|university|scholarship) "
    r"(?:portal|account|system)|sign in with your (?:university|student|campus))\b",
    r"\b(?:faculty|staff|employees?) (?:members? )?(?:are|is) eligible\b",
    r"\bfor (?:faculty|staff|employees) (?:members?|only)\b",
    r"\b(?:PGY|ACGME|residency program(?:me)?|board[- ](?:certified|eligible))\b",
    r"\bnominees?\b|\bnominated\b|\bnomination (?:is|are) (?:required|made|submitted)",
    r"\b(?:on|upon) the recommendation of (?:the |their |your )?(?:faculty|department|school|program|graduate)",
    r"\b(?:no|not a) (?:separate |direct )?application(?:s)? (?:is |are )?(?:required|necessary|accepted)\b"
    r"(?![^.]{0,80}\b(?:admission|apply (?:to|for) (?:the|a|an|our)))",
    r"\b(?:students|you) (?:can ?not|may not|do not|cannot) apply (?:directly|for this)",
    r"\binternal (?:\w+ )?(?:application|competition|selection|nomination)",
    r"\bcontinuing (?:\w+ ){0,4}students\b|\b(?:open|available) to (?:all )?current\b",
    r"\bbe enrolled (?:on|in) a (?:full|part)[- ]time (?:or (?:full|part)[- ]time )?basis\b",
    r"\bscholarships? (?:database|portal|search engine)\b|\bone-stop (?:solution|portal|shop)\b|"
    r"\bnational scholarships? portal\b",
    r"\balumni who have (?:completed|graduated|studied)\b|\b(?:students|graduates) or alumni\b|"
    r"\bfinal[- ]year (?:\w+ ){1,4}students\b",
    r"\bas part of (?:their|your) (?:\w+ )?(?:program(?:me)?|degree|course)\b(?! at (?:their|your) home)",
)]
# A news story or announcement about past awardees, not the programme's own page.
NEWS_TEXT = re.compile(r"\b(?:congratulat\w*|we are (?:very )?(?:pleased|delighted|proud) to (?:announce|extend|share)|"
                       r"has been awarded|have been awarded|was awarded|were awarded|recently awarded|"
                       r"winners of the|press release)\b", re.I)
# A dated story: a full date of a past year near the top of the main content ("News ... 7 Dec 2020").
_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
DATED = re.compile(r"\b(?:\d{1,2} " + _MONTHS + r",? ((?:19|20)\d\d)|" + _MONTHS + r" \d{1,2},? ((?:19|20)\d\d))\b", re.I)
STALE = re.compile(r"\b(?:discontinued|previously (?:partnered|offered|ran|run)|ran from (?:19|20)\d\d|no longer (?:offered|available|accepting|awarded|running)|"
                   r"will not be (?:offered|awarded|run)|has been (?:suspended|cancelled|canceled|withdrawn))\b", re.I)
APPLICANT_CUE = re.compile(r"\bappl(?:y|ication|icants?)\b|\bdeadline|\beligib", re.I)
STUDENT_CUE = re.compile(r"\b(?:students?|undergraduates?|graduates?|ph\.?d|doctoral|master'?s|bachelor'?s|"
                         r"degree|b\.?tech|m\.?tech|m\.?sc|b\.?sc|interns?)\b", re.I)


# Scope of a programme page on an institution's own site (one explicit value; ``core.audience`` names the two a seed
# or row may carry):
#   internal              an internal cue (current students only, nomination, staff, portal): never a programme.
#   open                  the page names applicants from outside the institution (OPEN_CUES; school pupils).
#   members               the page names the institution's own students as applicants (MEMBER_CUES, or "<own>
#                         students": "UCI undergraduates", "UCSB students", "students enrolled at Cornell").
#   institution_entrants  only people joining the institution (ENTRANT_CUES; international applicants on a page
#                         about starting there): an entrance award. Served or not by the owner's rule
#                         (``core.audience.SCOPE_INSTITUTION_ENTRANTS``), decided in one place.
#   unknown               nothing above.
SCOPES = ("internal", "open", "members", "institution_entrants", "unknown")
_OWN_NOUN = r"(?:undergraduates|students|majors)"
_OWN_MIDDLE = (r"(?:(?:[A-Z][\w&-]*|undergraduate|graduate|postgraduate|doctoral|ph\.?d\.?|master'?s|engineering|"
               r"science|stem|first[- ]generation|full[- ]time|part[- ]time|current|enrolled|coursework|honours|"
               r"degree[- ]seeking)[ \t]+){0,3}")
# The sentence must make them the audience ("for UCI undergraduates", "NYU students are encouraged to apply"), not
# deny it ("Existing VU students are not eligible", "Are interns required to be UNM students? No.").
_OWN_AUDIENCE = re.compile(r"\b(?:for|to|open|available|eligible|encourag\w*|invit\w*|offer\w*|support\w*|allow\w*|"
                           r"apply|applicants?|must be|only|participate)\b", re.I)
_OWN_DENIED = re.compile(r"\b(?:not|no|never|ineligible|non)\b", re.I)


def own_words(org: str, host: str = "") -> set:
    """Words that name the institution itself: its name's distinctive words and acronym (``org_words``), and its
    site's own label (``uci`` of circ.eng.uci.edu)."""
    own = {w for w in org_words(org) if w not in GENERIC_NAME_WORDS and len(w) > 2}
    label = site_domain(host).split(".")[0] if host else ""
    if len(label) >= 2 and label not in GENERIC_NAME_WORDS:
        own.add(label)
    return own


def own_students(main: str, host: str) -> str:
    """The phrase that makes the institution's own students the audience ("for UCI undergraduates", "UCSB students",
    "students across majors at NYU Tandon are encouraged"), or "". The institution is named by its site's label
    only: an organiser's name holds subject words ("College of Engineering") that are not the institution."""
    label = site_domain(host).split(".")[0] if host else ""
    if len(label) < 2 or label in GENERIC_NAME_WORDS or not main:
        return ""
    name = "(?i:" + re.escape(label) + ")"
    rx = re.compile(r"\b" + name + r"(?:['’]s)?[ \t]+" + _OWN_MIDDLE + r"(?i:" + _OWN_NOUN + r")\b|"
                    r"\b(?i:students|undergraduates)[ \t]+(?i:(?:currently[ \t]+)?(?:enrolled|registered)|across[ \t]+"
                    r"(?:all[ \t]+)?majors)[ \t]+(?i:at|in|with)[ \t]+(?i:the[ \t]+)?" + name + r"\b")
    for m in rx.finditer(main):
        start = max(main.rfind(".", 0, m.start()), main.rfind("\n", 0, m.start()), main.rfind("?", 0, m.start())) + 1
        ends = [i for i in (main.find(".", m.end()), main.find("\n", m.end())) if i >= 0]
        sentence = main[start:min(ends) if ends else len(main)]
        after = main[m.end():m.end() + 12]
        if _OWN_DENIED.search(sentence) or re.match(r"\s*\?\s*no\b", after, re.I):
            continue
        if _OWN_AUDIENCE.search(sentence):
            return m.group(0)
    return ""


def _external_match(rx: "re.Pattern[str]", main: str, own: set) -> str:
    """A cue that does not name the institution itself ("students from other Harvard schools" are its own)."""
    for m in rx.finditer(main):
        tail = (main[m.end():m.end() + 40] or "").lower()
        words = set(re.findall(r"[a-z0-9]+", m.group(0).lower() + " " + tail.split(".")[0]))
        if not own & words:
            return m.group(0)
    return ""


VISITING_NAME = re.compile(r"\bvisiting\b", re.I)


def scope(main: str, org: str = "", host: str = "", name: str = "") -> Tuple[str, str]:
    """(one of ``SCOPES``, the deciding phrase) of a page's main text. Order: internal, open (a ``name`` that says
    visiting is open too: a visiting programme is for people from elsewhere), members, entrants, school pupils
    (open unless the page is about admission), unknown."""
    main = main or ""
    for rx in INTERNAL_CUES:
        m = rx.search(main)
        if m:
            return "internal", m.group(0)
    own = own_words(org, host)
    m = NON_MEMBERS.search(main)
    if m:
        return "open", m.group(0)
    for rx in OPEN_CUES:
        quote = _external_match(rx, main, own)
        if quote:
            return "open", quote
    m = VISITING_NAME.search(name or "")
    if m:
        return "open", name
    for rx in MEMBER_CUES:
        m = rx.search(main)
        if m:
            return "members", m.group(0)
    quote = own_students(main, host)
    if quote:
        return "members", quote
    for rx in ENTRANT_CUES:  # joining this institution: a cue may name it ("admitted to Northeastern")
        m = rx.search(main)
        if m:
            return "institution_entrants", m.group(0)
    m = WEAK_EXTERNAL.search(main)
    if m and FUTURE_CONTEXT.search(main):
        return "institution_entrants", m.group(0)
    m = SCHOOL_PUPILS.search(main[:SCHOOL_PUPILS_WITHIN])  # the page's own lead, not a mentoring week deep inside
    if m:
        return "open", m.group(0)
    return "unknown", ""


def audience(main: str, org: str = "", host: str = "") -> Tuple[str, str]:
    """('external' | 'internal' | 'unknown', the deciding phrase): ``scope`` read for callers that only need to know
    whether anyone outside the institution's current students may apply (open or institution entrants: external;
    internal or members: internal)."""
    kind, quote = scope(main, org, host)
    if kind in ("open", "institution_entrants"):
        return "external", quote
    if kind in ("internal", "members"):
        return "internal", quote
    return "unknown", ""


# Categories whose pages on a university site must show who outside the institution may apply: most scholarships
# and fellowships there are awards for its own students, and most "ambassador" or student-club pages are roles for
# them. Common Crawl discovery, which has no curated list behind a URL, also gates research and internship
# programmes (``CC_AUDIENCE_CATEGORIES``).
AUDIENCE_CATEGORIES = ("scholarships", "fellowships", "community")
CC_AUDIENCE_CATEGORIES = AUDIENCE_CATEGORIES + ("research", "internship_programmes")
# Community roles for a college's entrants (ambassadors to prospective students) are still its members' roles.
_ACCEPTED = {"community": frozenset({"open", "external"})}
_ACCEPTED_DEFAULT = frozenset({"open", "institution_entrants", "external"})


def is_academic(url: str) -> bool:
    """A page on a university or research-institute host (``*.edu``, ``*.ac.<cc>``, ``*.edu.<cc>``, ``*.res.in``)."""
    labels = (urllib.parse.urlsplit(url or "").hostname or "").lower().rstrip(".").split(".")
    return labels[-1] == "edu" or (len(labels) >= 3 and labels[-2] in ("ac", "edu", "res"))


def audience_vetoes(kind: str, category: str, gated: Iterable[str] = AUDIENCE_CATEGORIES) -> bool:
    """On a university site (``is_academic``): an internal or members verdict always vetoes; for the ``gated``
    categories the page must show an accepted scope (community: open; others: open or institution entrants).
    ``kind`` is a ``scope`` value or ``audience``'s legacy kind ("external" is accepted wherever a scope is).
    Shared by the Common Crawl discovery, the hub directories, the programme hubs and the university crawler."""
    if kind in ("internal", "members"):
        return True
    if category not in tuple(gated):
        return False
    return kind not in _ACCEPTED.get(category, _ACCEPTED_DEFAULT)


# A page that lists a unit's awards (or several programmes), not one programme: its row could carry no single
# deadline or eligibility. Read on the page's name and main text.
LIST_NAME = re.compile(
    r"\b(?:department|school|college|faculty|division|programs?|programmes?)\s+(?:of\s+[\w&, ]+?\s+)?"
    r"(?:scholarships|fellowships|awards|funding)\b|"
    r"\b(?:scholarships|fellowships|awards|funding)\s+(?:at|in)\s+(?:the\s+)?(?:department|school|college|faculty|"
    r"[A-Z]{2,})\b|\bfinancial aid\b|\blist\b|"
    r"\b(?:scholarships|fellowships)\s*(?:&|and)\s*(?:internships|awards|grants|assistantships|financial aid|prizes|"
    r"bursaries)\b|\b(?:assistantships|awards|internships|prizes|bursaries)\s*(?:&|and)\s*(?:scholarships|fellowships)\b|"
    r"^\s*our\s+(?:scholarships|fellowships)", re.I)
LIST_TEXT = re.compile(
    r"\b(?:scholarships|fellowships|awards|opportunities|programs|programmes) (?:are )?listed below\b|"
    r"\bthe following (?:list of )?(?:\w+ )?(?:scholarships|fellowships|awards|funding opportunities|"
    r"internship programs|programs)\b|\bexplore our (?:\w+ )?(?:scholarships|fellowships)\b|"
    r"\bdepartmental scholarship programmes?\b", re.I)
_AWARD_NOUN = r"(?:scholarships?|fellowships?|awards?|bursar(?:y|ies)|grants?|prizes?|studentships?|assistantships?|stipends?|funds?)"
_AWARD_LINE = re.compile(r"^(?P<n>(?:[A-Z0-9][\w&.,'’()-]*\s+){0,10}?(?:[A-Z][\w'’.-]*\s+)?(?i:" + _AWARD_NOUN +
                         r")(?:\s+(?:in|for|of)\s+[A-Z][\w&-]*(?:\s+[A-Z][\w&-]*){0,3})?)\s*(?:[:–—-]\s|\(|$)", re.M)
LIST_MIN_OTHER_AWARDS = 3


def other_awards(main: str, name: str, org: str = "") -> List[str]:
    """Distinct award names on their own line (or before a colon) in the main text, other than the page's own."""
    own_name = re.sub(r"\s+", " ", name or "").strip().lower()
    out: List[str] = []
    for m in _AWARD_LINE.finditer(main or ""):
        n = re.sub(r"\s+", " ", m.group("n")).strip().lower()
        if len(n.split()) < 2 or n in out or (own_name and (n in own_name or own_name in n)):
            continue
        if _distinctive(n, org):
            out.append(n)
    return out


def list_reason(name: str, main: str, org: str = "") -> str:
    """'list_page' when the page lists several awards or programmes (its name, a "listed below" phrase, or at least
    ``LIST_MIN_OTHER_AWARDS`` other award names in its text), else ''."""
    if LIST_NAME.search(name or "") or LIST_TEXT.search(main or ""):
        return "list_page"
    return "list_page" if len(other_awards(main, name, org)) >= LIST_MIN_OTHER_AWARDS else ""


# ----------------------------------------------------------------------------------------------- routing
RESEARCH_NAME = re.compile(r"summer research|research internship|summer internship|research experience|"
                           r"undergraduate research|visiting (?:student|research)|\bSURF\b|\bSRFP?\b|"
                           r"summer (?:\w+ )?fellowship|research (?:training )?program", re.I)


def category_for(name: str) -> str:
    if RESEARCH_NAME.search(name):
        return "research"
    if re.search(r"fellowship", name, re.I):
        return "fellowships"
    return "scholarships"


def content_verdict(main: str, today: Optional[date] = None) -> Dict[str, str]:
    """{reason[, quote]} of a programme page's main text: an applicant cue and a student cue, and not a discontinued
    programme, a news story or a dated story. reason '' when the text passes. Shared with ``core.cc_discovery``."""
    if not APPLICANT_CUE.search(main):
        return {"reason": "no_applicant_cue"}
    if not STUDENT_CUE.search(main):
        return {"reason": "no_student_cue"}
    m = STALE.search(main)
    if m:
        return {"reason": "stale", "quote": m.group(0)}
    m = NEWS_TEXT.search(main[:1500])
    if m:
        return {"reason": "news_text", "quote": m.group(0)}
    m = DATED.search(main[:400])
    if m and int(m.group(1) or m.group(2)) < (today or date.today()).year - 1:
        return {"reason": "dated_story", "quote": m.group(0)}
    return {"reason": ""}


def page_verdict(html: str, url: str, final_url: str, host: str, org: str,
                 today: Optional[date] = None) -> Dict[str, str]:
    """{reason} on rejection, else {name, category, audience_quote, scope}: the page must show who outside the
    institution may apply (``scope`` open or institution_entrants) and, for scholarships and fellowships, be one
    award (``list_reason``)."""
    if final_url and final_url != url:
        why = url_reason(final_url, host, "x scholarship")  # the redirect target must pass the path negatives too
        if why and why != "no_programme_word":
            return {"reason": "redirect_" + why}
    page = parse_page(html)
    name = programme_name(page["title"], page["h1"], org)
    why = name_reason(name, org)
    if why:
        return {"reason": why}
    main = page["main"]
    content = content_verdict(main, today)
    if content["reason"]:
        return content
    host_name = (urllib.parse.urlsplit(url).hostname or host or "").lower()
    kind, quote = scope(main, org, host_name, name)
    category = category_for(name)
    if kind not in ("open", "institution_entrants") or audience_vetoes(kind, category):
        return {"reason": "audience_" + kind, "quote": quote}
    if category in ("scholarships", "fellowships") and list_reason(name, main, org):
        return {"reason": "list_page"}
    return {"reason": "", "name": name, "category": category, "audience_quote": quote[:200], "scope": kind}


def link_candidates(links: Iterable[Tuple[str, str]], base: str, host: str) -> Dict[str, str]:
    """{absolute url: anchor text} of a page's links on the institution's site (fragment dropped)."""
    out: Dict[str, str] = {}
    for href, text in links:
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        try:
            u = urllib.parse.urljoin(base, href.strip())
        except ValueError:
            continue
        u = u.split("#", 1)[0]
        if same_site(u, host):
            out.setdefault(u, text or "")
    return out


HUB_LINK = re.compile(r"\b(?:scholarships?|financial aid|funding|fees and funding|fellowships?|"
                      r"undergraduate research|summer research|research internships?|visiting students?|"
                      r"international (?:students?|admissions?)|graduate (?:studies|school|admissions?|office)|"
                      r"admissions?)\b", re.I)
_HUB_BLOCK = frozenset({"campus_host", "campus_segment", "campus_word", "file_or_dated", "noise", "long_slug",
                        "query_page", "past_year", "off_site", "bad_url", "vacancy", "hackathon"})


def hub_links(links: Dict[str, str], host: str, limit: int = 3) -> List[str]:
    """Links worth one more read (funding / admissions / research hubs, also on subdomains), best first.
    The URL negatives apply: a news story or giving page is never a hub."""
    scored = []
    for u, text in links.items():
        if not HUB_LINK.search(text or "") and not HUB_LINK.search(urllib.parse.urlsplit(u).path.replace("-", " ")):
            continue
        if url_reason(u, host, "scholarship") in _HUB_BLOCK:
            continue
        w = 0 if re.search(r"scholarship|fellowship|funding|financial|summer|research", (text + u), re.I) else 1
        scored.append((w, len(u), u))
    out: List[str] = []
    seen = set()
    for _, _, u in sorted(scored):
        key = re.sub(r"^https?://(?:www\.)?", "", u).rstrip("/").lower()
        if key not in seen:
            seen.add(key)
            out.append(u)
    return out[:limit]
