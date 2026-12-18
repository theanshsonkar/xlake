"""Programme pages open to EXTERNAL applicants on university and research-institute sites. Pure logic, no I/O.

University sites are full of internal awards (current students only), news, alumni stories, donor pages, course
catalogues and repositories. A URL becomes a seed only when every gate passes; one wrong row is worse than ten misses:

1. ``url_reason``: path and host negatives (the finder's news/people/file/date rules plus campus-only areas:
   current students, giving, alumni, faculty/staff, postdoc, clinical, catalogues, repositories) and a programme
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
from datetime import date, timedelta
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Optional, Tuple

from categories.stem import is_vacancy_text
from core import opportunity_text
from core.official_link import registrable
from core.seed_filters import (DATE_PATH, EXCLUDED_EXT, EXCLUDED_SEGMENTS, HACKATHON, LAST_SEGMENT_NOISE,
                               NOISE_SUBSTR)
from core import seed_filters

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
    "hr", "human-resources", "postdoc", "postdocs", "postdoctoral", "post-doctoral", "residency", "residents",
    "gme", "clinical", "athletics", "sports", "policies", "policy", "governance", "senate", "council", "committee",
    "committees", "minutes", "reports", "report", "magazine", "catalog", "catalogue", "bulletin", "courses",
    "course", "syllabus", "thesis", "theses", "repository", "bitstream", "handle", "dspace", "eprints", "intranet",
    "internal", "sharepoint", "portal", "my", "forms", "form", "spotlight", "highlights", "in-the-news", "obituaries",
    "recipients", "awardees", "winners", "past-recipients", "past-fellows", "current-fellows", "our-fellows",
    "fellows", "scholars-directory", "honors", "honours", "prizes", "medals", "tuition-waiver", "employment",
    "work-study", "loans", "loan", "external-scholarships", "outside-scholarships", "external-awards",
    "external-funding", "other-scholarships", "scholarship-search", "search", "database", "list", "a-z",
})
# A medical residency, never an AI or research residency ("ai-residency", "AI Residency Program").
RESIDENCY = r"(?<!ai[-_ ])(?<!ml[-_ ])(?<!research[-_ ])(?<!software[-_ ])(?<!engineering[-_ ])residency"
CAMPUS_WORDS = re.compile(r"(?:^|[-_])(?:current|continuing|returning|alumni|donor|donors|giving|endowed|endowment|"
                          r"faculty|staff|employees?|postdocs?|postdoctoral|" + RESIDENCY + r"|clinical|recipients?|awardees?|"
                          r"winners?|announce[ds]?|named|memorial-fund|stewardship|thank|external|outside|"
                          r"teaching|digital-scholarship|scholarly|commons|internal|nominat\w*|news|press|pressroom|wire|blogs?|"
                          r"tax|taxation|taxinformation|glossary|contact|contact-us|disclosure|consumer-disclosure)(?:$|[-_])", re.I)
REPO_HOST_LABELS = frozenset({"scholarship", "scholarlycommons", "digitalcommons", "scholarworks", "repository",
                              "ir", "eprints", "dspace", "commons", "catalog", "catalogue", "bulletin", "news",
                              "alumni", "giving", "give", "library", "lib", "my", "portal", "intranet", "events",
                              "calendar", "magazine", "today", "stories", "jobs", "careers", "hr", "sso", "login",
                              "idp", "cas", "shibboleth", "webmail", "mail", "lms", "moodle", "canvas", "blackboard",
                              "athletics", "sports", "shop", "store", "medicine", "med", "hospital", "health",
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
    r"\b(?:winners?|recipients?|awardees?|announce[ds]?|announcing|congratulat\w*|news|story|stories|alumni|"
    r"donors?|donate|donating|giving|give|endow\w*|establish(?:ed|ing)?|gift|stewardship|thank\w*|"
    r"faculty|staff|employees?|post-?doc\w*|post-doctoral|clinical|" + RESIDENCY + r"|residents?|teaching fellow\w*|"
    r"assistantships?|"
    r"polic(?:y|ies)|reports?|minutes|committee|handbook|faqs?|frequently asked|terms and conditions|"
    r"forms?|search|directory|database|list of|lists|a-z|external|outside|other scholarships|"
    r"opportunities|current|continuing|returning|existing|enrolled|meet (?:our|the)|profiles?|"
    r"past|previous|archived?|results?|selected|shortlist\w*|merit list|tuition|loans?|work[- ]study|financial aid|"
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
international global incoming entering entrance freshmen freshman first year years merit academic general masters
master bachelor bachelors honours honors doctoral phd domestic new commencing current specific wide available types
various range research coursework level
""".split())
# A hub page ("Scholarships for international students", "Merit scholarships") lists many awards: it is not one
# programme, and its row could carry no single deadline. Audience and level words are generic for that reason.
# A name ending in a plural programme noun lists a school's options ("Summer Research Programmes", "Internship
# Programs"): there "summer" and "internship" are generic too ("Summer Research Scholarship" stays one programme).
PLURAL_HUB_NOUN = re.compile(r"\b(?:programs|programmes|internships|schemes|opportunities)\s*$", re.I)
PLURAL_HUB_WORDS = frozenset({"summer", "internship", "internships", "opportunities", "schemes"})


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
    hub = PLURAL_HUB_WORDS if PLURAL_HUB_NOUN.search(name) else frozenset()
    return [w for w in re.findall(r"[a-z0-9]+", name.lower())
            if w not in GENERIC_NAME_WORDS and w not in hub and w not in own and not w.isdigit() and len(w) > 1]


CLINICAL_NAME = re.compile(
    r"\b(?:surg\w*|oncolog\w*|oncopathology|cardiolog\w*|radiolog\w*|patholog\w*|an(?:a)?esthes\w*|orthop\w*|"
    r"ophthalm\w*|glaucoma|retina|cornea|spine|trauma|fetal|foetal|otology|rhinology|neonat\w*|critical care|"
    r"intensive care|emergency medicine|dermatolog\w*|psychiatr\w*|urolog\w*|nephrolog\w*|gastroenterolog\w*|"
    r"endocrinolog\w*|rheumatolog\w*|neurolog\w*|haematolog\w*|hematolog\w*|obstetric\w*|gyn(?:a)?ecolog\w*|"
    r"paediatric\w*|pediatric\w*|geriatric\w*|palliative|clinical|" + RESIDENCY + r"|endoscop\w*|laparoscop\w*)\b",
    re.I)
GUIDE_NAME = re.compile(r"\b(?:tips?|how to|guides?|guidance|writing|references?|referees?|preparing|steps?|"
                        r"checklist|eligibility|instructions|templates?|sample|essay|interview|calculator|"
                        r"finder|explorer|overview|introduction|welcome|contacts?|enquir\w*|apply now|applying|understanding|"
                        r"glossary|terms|taxation|tax|nonresident alien|other|all|more|various|types of|deadlines?|key dates|"
                        r"dates|timelines?|guidelines|regulations|rules|apply for|application process|criteria|application|apply|"
                        r"find|search|costs?|visas?|fees|information|portal|database|universe)\b", re.I)


def name_reason(name: str, org: str) -> str:
    if not name:
        return "no_programme_name"
    if BAD_NAME.search(name):
        return "bad_name"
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
EXTERNAL_CUES = [re.compile(p, re.I) for p in (
    r"\b(?:prospective|incoming|entering|newly[- ]admitted) " + _LEVEL + r"(?:students?|applicants?|candidates?)\b",
    r"\b(?:applicants?|candidates?) (?:for|to|who (?:have )?appl(?:y|ied) (?:for|to)) (?:admission|"
    r"(?:a|an|the|our) (?:\w+ ){0,3}(?:degree|programme|program|course))",
    r"\b(?:students?|undergraduates?|applicants?|candidates?) (?:from|at|of|enrolled (?:at|in)|studying at|"
    r"registered (?:at|in|with)) (?:any|other|all|participating|an? (?:accredited|recogni[sz]ed)|accredited|"
    r"recogni[sz]ed|reputed|different) (?:\w+ ){0,2}(?:universit|institut|college|school|IITs?|NITs?)",
    r"\b(?:from|across) (?:all over |the )?(?:india|the country|the world|the globe|all states)\b",
    r"\b(?:citizens|nationals) of\b",  # never "residents of": residency tables list a country's own residents
    r"\b(?:offer (?:of admission|holders?)|(?:conditional|unconditional) offer|apply(?:ing)? for admission|"
    r"admission application|when you apply (?:to|for))\b",
    r"\bvisiting (?:students?|research (?:students?|interns?)|undergraduates?) (?:program(?:me)?|scheme|from)\b",
    # "students from any university", never "students in any field within the College of Engineering"
    r"\bopen to (?:all )?(?:undergraduate|graduate|postgraduate|ph\.?d\.?|master'?s|bachelor'?s|engineering|science) "
    r"students (?:from|of|in|at|across) (?:(?:any|all|other) (?:\w+ ){0,2}(?:universit|institut|college|school|"
    r"countr|state)|india|the (?:country|world|globe|us|usa|uk|united)|recogni)",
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
    r"\b(?:PGY|ACGME|" + RESIDENCY + r" program(?:me)?|board[- ](?:certified|eligible))\b",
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
    r"\balready (?:enrolled|registered)\b",
)]
# The institution's own students named on its own page ("UIC students", "graduate students at Cornell University",
# "Master of Cyber Security students"): weaker than an internal cue, so any external cue on the same page wins
# ("incoming first-year students ... four years as Bucknell students"). ``{own}`` is the site's own name
# (``own_name``).
_OWN_LEVEL = r"(?:(?:undergraduate|graduate|postgraduate|doctoral|ph\.?d\.?|master'?s|engineering|science|current|first[- ]year) )"
OWN_STUDENT_CUES = (
    r"\b{own}(?:['’]s)? (?:(?!and |or )\w+ )?" + _OWN_LEVEL + r"?(?:students?|undergraduates?|interns|alumni)\b",
    r"\b(?:students?|undergraduates?|interns) (?:at|of) (?:the )?{own}\b",
    r"\b(?:master|bachelor|doctor)(?:['’]?s)? of (?:[\w&]+ ){1,4}students (?:have|are|may|can|will|who)\b",
)
# A news story or announcement about past awardees, not the programme's own page.
NEWS_TEXT = re.compile(r"\b(?:congratulat\w*|we are (?:very )?(?:pleased|delighted|proud) to (?:announce|extend|share)|"
                       r"has been awarded|have been awarded|was awarded|were awarded|recently awarded|"
                       r"winners of the|press release)\b", re.I)
# A dated story: a full date of a past year near the top of the main content ("News ... 7 Dec 2020").
_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
DATED = re.compile(r"\b(?:\d{1,2} " + _MONTHS + r",? ((?:19|20)\d\d)|" + _MONTHS + r" \d{1,2},? ((?:19|20)\d\d))\b", re.I)
STALE = re.compile(r"\b(?:discontinued|previously (?:partnered|offered|ran|run)|ran from (?:19|20)\d\d|no longer (?:offered|available|accepting|awarded|running)|"
                   r"will not be (?:offered|awarded|run)|has been (?:suspended|cancelled|canceled|withdrawn))\b", re.I)
# A page that lists people (profiles with their e-mail addresses), not a programme's own page.
EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
PEOPLE_EMAILS = 3
APPLICANT_CUE = re.compile(r"\bappl(?:y|ication|icants?)\b|\bdeadline|\beligib", re.I)
STUDENT_CUE = re.compile(r"\b(?:students?|undergraduates?|graduates?|ph\.?d|doctoral|master'?s|bachelor'?s|"
                         r"degree|b\.?tech|m\.?tech|m\.?sc|b\.?sc|interns?)\b", re.I)


def own_name(url: str) -> str:
    """The site's own short name as its pages write it: the first label of its domain (``engineering.uic.edu`` ->
    ``uic``, ``kicnano.cornell.edu`` -> ``cornell``), or '' when that is a single letter."""
    host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    label = site_domain(host).split(".")[0] if host else ""
    return label if len(label) >= 2 else ""


def own_students(main: str, url: str) -> str:
    """The phrase that names the site's own students (``OWN_STUDENT_CUES``), or ''."""
    own = own_name(url)
    for cue in OWN_STUDENT_CUES:
        if "{own}" in cue and not own:
            continue
        m = re.search(cue.replace("{own}", re.escape(own)), main or "", re.I)
        if m:
            return m.group(0)
    return ""


def audience(main: str, org: str = "", url: str = "") -> Tuple[str, str]:
    """('external' | 'internal' | 'unknown', the deciding phrase). Any internal cue vetoes. An external cue that
    names the institution itself ("students from other Harvard schools") is about its own students: not external.
    With the page's ``url``, a page with no external cue that names the site's own students is internal."""
    for rx in INTERNAL_CUES:
        m = rx.search(main or "")
        if m:
            return "internal", m.group(0)
    own = {w for w in org_words(org) if w not in GENERIC_NAME_WORDS and len(w) > 2}
    for rx in EXTERNAL_CUES:
        for m in rx.finditer(main or ""):
            tail = (main[m.end():m.end() + 40] or "").lower()
            words = set(re.findall(r"[a-z0-9]+", m.group(0).lower() + " " + tail.split(".")[0]))
            if own & words:
                continue
            return "external", m.group(0)
    m = WEAK_EXTERNAL.search(main or "")
    if m and FUTURE_CONTEXT.search(main or ""):
        return "external", m.group(0)
    own = own_students(main, url) if url else ""
    if own:
        return "internal", own
    return "unknown", ""


# Categories whose pages on a university site must name an external audience: most scholarships and fellowships
# there are awards for the university's own students.
AUDIENCE_CATEGORIES = ("scholarships", "fellowships")


def is_academic(url: str) -> bool:
    """A page on a university or research-institute host (``*.edu``, ``*.ac.<cc>``, ``*.edu.<cc>``, ``*.res.in``)."""
    labels = (urllib.parse.urlsplit(url or "").hostname or "").lower().rstrip(".").split(".")
    return labels[-1] == "edu" or (len(labels) >= 3 and labels[-2] in ("ac", "edu", "res"))


def audience_vetoes(kind: str, category: str) -> bool:
    """On a university site (``is_academic``): an internal cue (current students only, nomination by the
    department) always vetoes; for ``AUDIENCE_CATEGORIES`` the page must also name an external audience. ``kind``
    is ``audience``'s verdict. Shared by the Common Crawl discovery and the programme hubs."""
    return kind == "internal" or (kind != "external" and category in AUDIENCE_CATEGORIES)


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


_MONTH_YEAR = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?,? ((?:19|20)\d\d)\b", re.I)
_MONTH_NUM = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_COPYRIGHT = re.compile(r"(?:©|\(c\)|copyright)\s*(?:19|20)\d\d(?:\s*[-–]\s*(?:19|20)\d\d)?", re.I)
# Page metadata, not the programme's cycle: "Last updated Mar 24, 2026", "Published 3 May 2025".
_PAGE_DATE = re.compile(r"\b(?:last\s+)?(?:updated|modified|reviewed|published|posted)\b[^.\n]{0,25}", re.I)


def _month_end(year: int, month: int) -> date:
    return date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)


def cycle_over(main: str, today: Optional[date] = None) -> str:
    """The latest dated mention of a page whose every dated mention is over, else ''. A dated mention is a full
    date with its year ("August 3, 2026"), a month with a year ("September 2025") or a season with a year ("Summer
    2026", over at the season's end). A page that names a later year anywhere ("2027 pre-application"), or has no
    dated mention at all, is never over: only a page that describes nothing but a finished cycle is."""
    today = today or date.today()
    text = _PAGE_DATE.sub(" ", _COPYRIGHT.sub(" ", seed_filters._without_founding_years(main or "")))
    if any(int(y) > today.year for y in re.findall(r"\b((?:19|20)\d\d)\b", text)):
        return ""
    ends: List[Tuple[date, str]] = []
    for d in opportunity_text.parse_dates(text):
        if not d.get("inferred") and re.search(r"(?:19|20)\d\d", d.get("quote", "")):
            ends.append((d["end"], d["quote"].strip()))
    for m in _MONTH_YEAR.finditer(text):
        ends.append((_month_end(int(m.group(2)), _MONTH_NUM[m.group(1).lower()[:3]]), m.group(0)))
    for m in seed_filters._SEASON_YEAR.finditer(text):
        season, year = (m.group(1) or m.group(4)).lower(), int(m.group(2) or m.group(3))
        end_month, add = seed_filters._SEASON_END[season]
        ends.append((_month_end(year + add, end_month), m.group(0)))
    # A date more than two years back is history ("established in memory of ... January 1995"), not a cycle.
    ends = [(end, q) for end, q in ends if end.year >= today.year - 2]
    if not ends or any(end >= today for end, _q in ends):
        return ""
    return max(ends)[1]


def content_verdict(main: str, today: Optional[date] = None) -> Dict[str, str]:
    """{reason[, quote]} of a programme page's main text: an applicant cue and a student cue, and not a discontinued
    programme, a news story, a dated story, a list of people (``PEOPLE_EMAILS`` or more e-mail addresses) or a
    finished cycle (``cycle_over``). reason '' when the text passes.
    Shared with ``core.cc_discovery``."""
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
    if len(set(EMAIL.findall(main))) >= PEOPLE_EMAILS:
        return {"reason": "people_page"}
    over = cycle_over(main, today)
    if over:
        return {"reason": "past_cycle", "quote": over}
    return {"reason": ""}


def page_verdict(html: str, url: str, final_url: str, host: str, org: str,
                 today: Optional[date] = None) -> Dict[str, str]:
    """{reason} on rejection, else {name, category, audience_quote}."""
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
    kind, quote = audience(main, org)
    if kind != "external":
        return {"reason": "audience_" + kind, "quote": quote}
    return {"reason": "", "name": name, "category": category_for(name), "audience_quote": quote[:200]}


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
