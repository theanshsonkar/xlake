"""Does an Apply link's label name a different programme? (pure, no I/O)

An official page often lists many programmes, and its menus carry other programmes' application
links ("Aranmore Memorial Travelling Scholarships - Application form" in the side menu of the
"Global Talent Fund BIG Scholarships" page). Such a link is not this programme's application.

``names_other(label, subject)``: the label's words, minus the apply vocabulary (apply, application
form, now, online, programme kinds such as scholarship), name something, and none of those words is
a word of ``subject`` or part of its initials ("URAP" in Berkeley Undergraduate
Research Apprentice Program) (the programme's name and organiser). A label made only of
apply vocabulary ("Apply now", "Application form") names nothing and is kept.

``site_apply(href, official_url, name)``: the link is the site's general application or admissions
page ("Apply to CSI" -> csi.cuny.edu/admissions/applying-csi from an REU page; grad.illinois.edu/
admissions/apply-now from a summer research programme): its path is in an admissions section or is
a top-level apply page, it is not under the official page's own path, the official page is not
at the top of the same site (then the site is the programme's own: pdsoros.org/apply), carries no query (a form
link such as apply.scripps.edu/apply/?sr=... is specific), and no word of its path or subdomain
belongs to the programme's name. Such a link is how to enrol at the institution, not how to apply
to this programme.

``is_apply_label(label)``: the text is about applying: a form of the verb "apply", the singular
noun "application", or plural "applications" in a call ("call for applications", "applications
open", "accepting applications"). Plural "applications" alone is a topic ("Quantum applications
today", "Software & Applications", "Pedagogical Applications"), never an application link.

``foreign(label, href, official_url, name, org)``: the reason a link is not this programme's
application (``not_apply_label`` / ``names_other`` / ``other_purpose`` / ``site_apply`` / ``admissions``,
``core.fact_owner`` / ``names_other_address``), else None.

One rule for extraction (``categories.programme_enrich.find_application_link``, the fallback in
``categories.programme_core.parse_programme``) and for serving stored links
(``pipeline.rowshape.programme_apply_url``, judged on the stored label).
"""
from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urlparse

from core import fact_owner, jobmeta, name_match

# Words that only say "this is an application link" or which kind of programme it is.
APPLY_WORDS = frozenset((
    "apply", "applying", "application", "applications", "applicant", "applicants", "form", "forms",
    "portal", "now", "here", "today", "online", "link", "page", "system", "submit", "start", "begin",
    "open", "go", "your", "our", "this", "my", "click", "register", "registration", "nomination",
    "nominate", "more", "info", "information", "details", "round", "cycle", "call", "intake", "cohort",
    "program", "programme", "scheme", "scholarship", "fellowship", "grant", "award", "prize", "bursary",
    "studentship", "internship", "funding", "fund", "opportunity", "position", "role", "student",
    "undergraduate", "postgraduate", "graduate", "phd", "doctoral", "master", "masters", "new", "current",
    "prospective", "via", "using", "use", "it", "is", "are", "be", "you", "we", "all", "summer", "winter",
    "spring", "autumn", "fall", "year", "annual", "edition", "pdf", "download", "word", "doc", "docx",
    # How-to-apply vocabulary: a link to this page's own application steps names nothing else.
    "how", "process", "procedure", "procedures", "instruction", "instructions", "guideline", "guidelines",
    "guide", "requirement", "requirements", "criteria", "before", "after", "who", "should", "can", "do",
    "i", "step", "steps", "logistics", "question", "questions", "faq", "timeline", "deadline", "deadlines",
    "date", "dates", "by", "until", "eligibility", "eligible", "overview", "learn", "read", "see", "view",
    "about", "join", "us", "become", "as", "be", "a", "fellow", "scholar", "intern", "mentee", "mentor",
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
    "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov",
    "dec", "submission", "submissions", "submit", "material", "materials", "required", "info", "general",
    "candidate", "candidates", "nominee", "nominees", "proposal", "proposals", "folder", "section",
    "admission", "admissions", "enrolment", "enrollment", "document", "documents", "fee", "fees",
    "checklist", "template", "sample", "example", "mode", "selection", "why", "check", "find", "out",
    "prepare", "preparing", "follow", "fill", "explore", "opportunities", "create", "account", "secure",
    "initial", "request", "participate", "another", "batch", "closed", "closes", "close", "opens",
    "full", "complete", "status", "track", "tracks", "stage", "first", "second", "final",
))
_YEARISH = re.compile(r"^\d{2,4}$")


def _content_words(text: object) -> list:
    return [w for w in name_match.tokens(text) if w not in APPLY_WORDS and not _YEARISH.match(w)]


def names_other(label: object, subject: Iterable[object], href: object = "") -> bool:
    """True when ``label`` names something that is not ``subject`` (name, organiser, ...). A label
    word found in the link's host ("Apply via Handshake" to joinhandshake.com) names the platform."""
    words = _content_words(label)
    if not words:
        return False
    subject = [s for s in subject if s]
    if not subject:
        return False
    known = [w for s in subject for w in name_match.tokens(s)]
    inits = {name_match.initials(s) for s in subject} - {""}
    host = (urlparse(str(href or "")).hostname or "").casefold()
    for w in words:
        if len(w) >= 4 and w in host:
            return False
        if any(name_match.same_word(w, k) for k in known) or any(len(w) >= 3 and w in i for i in inits):
            return False
    return True


_ADMISSIONS = re.compile(r"admission|admit", re.I)
# A top-level apply page: /apply, /apply-now, /how-to-apply, /applying-csi, /apply-to-study, ...
_TOP_APPLY = re.compile(r"^(?:apply|applying|application|applications|how-to-apply|apply-?now|apply-to-[a-z]+|"
                        r"applying-[a-z]+|apply-online|apply-for-admission)$", re.I)
# Words of an apply page's address that say nothing about which programme it is for.
_LINK_WORDS = frozenset(("apply", "applying", "application", "applications", "how", "now", "online", "process",
                         "requirement", "requirements", "procedure", "student", "future", "prospective",
                         "info", "information", "edu", "go", "here", "today"))
# A university's "study" section: /study/apply is the general apply page, as /apply is.
_STUDY_SECTIONS = frozenset(("study", "studying", "study-with-us"))
_SKIP_SEGMENTS = frozenset(("", "en", "en-us", "en-gb", "us", "uk", "index.php", "index.html", "web", "www"))
_GENERIC_HOST_LABELS = frozenset(("www", "web", "m"))


def related(word: str, name_words: list, inits: set) -> bool:
    """``word`` (of a link address) belongs to a name: the same word, one holding the other
    ("mathreu" / "reu"), or part of the name's initials."""
    for k in name_words:
        if name_match.same_word(word, k):
            return True
        if len(k) >= 3 and len(word) >= 3 and (k in word or word in k):
            return True
    return any(len(word) >= 3 and word in i for i in inits)


def site_apply(href: object, official_url: object, name: object) -> bool:
    """True when ``href`` is the site's general apply / admissions page, not this programme's."""
    try:
        link, page = urlparse(str(href or "")), urlparse(str(official_url or ""))
    except ValueError:
        return False
    if not link.hostname or link.query:
        return False
    path = link.path.rstrip("/")
    page_path = page.path.rstrip("/")
    if page.hostname == link.hostname and page_path and (path + "/").startswith(page_path + "/"):
        return False  # under the official page's own section
    domain = jobmeta.registrable_domain(link.hostname) or link.hostname
    page_segments = [seg for seg in page_path.split("/") if seg.lower() not in _SKIP_SEGMENTS]
    if page.hostname and jobmeta.registrable_domain(page.hostname) == domain and len(page_segments) <= 1:
        return False  # the programme's own site (pdsoros.org, an Erasmus Mundus master's site)
    segments = [seg for seg in path.split("/") if seg.lower() not in _SKIP_SEGMENTS]
    host = link.hostname.lower()
    sub_labels = [h for h in host[: -len(domain)].strip(".").split(".") if h and h not in _GENERIC_HOST_LABELS]
    stem = lambda seg: re.sub(r"\.(?:aspx?|php|html?)$", "", seg.lower())
    admissions = any(_ADMISSIONS.search(x) for x in segments + sub_labels)
    # A top-level apply page, or anything under a study section's apply pages (/study/apply/undergraduate/process).
    top_apply = bool(segments) and ((len(segments) == 1 and bool(_TOP_APPLY.match(stem(segments[0]))))
                                    or (len(segments) >= 2 and segments[0].lower() in _STUDY_SECTIONS
                                        and bool(_TOP_APPLY.match(stem(segments[1])))))
    if not (admissions or top_apply):
        return False
    words = [w for x in segments + sub_labels for w in name_match.tokens(stem(x).replace("-", " ").replace("_", " "))]
    # The institution's own short name in the address ("uvic.ca/admissions/uvic-admissions") names no programme.
    own = {part for part in domain.lower().split(".") if len(part) >= 3}
    words = [w for w in words if w not in _LINK_WORDS and not _ADMISSIONS.search(w) and not w.isdigit()
             and w not in own]
    name_words = name_match.tokens(name)
    inits = {name_match.initials(name)} - {""}
    return not any(related(w, name_words, inits) for w in words)


_APPLY_VERB = re.compile(r"\bappl(?:y|ying|ied|ies)\b|\bapplication\b|\bpre-application\b", re.I)
_APPLICATIONS_CALL = re.compile(
    r"\b(?:call|calls|request|requests|invitation|invitations)\s+(?:for|of)\s+applications\b|"
    r"\bapplications\s+(?:are\s+)?(?:now\s+)?(?:open|closed|close|due|invited|welcome)\b|"
    r"\b(?:accepting|submit(?:ting)?|inviting)\s+applications\b", re.I)


def is_apply_label(label: object) -> bool:
    """Link text about applying (see the module note); plural "applications" alone is a topic."""
    text = str(label or "")
    return bool(_APPLY_VERB.search(text) or _APPLICATIONS_CALL.search(text))


# "Apply to mentor", "Apply to be a reviewer": a call for the programme's helpers, not its applicants.
_HELPER_LABEL = re.compile(r"\bapply(?:ing)?\s+(?:to\s+(?:be(?:come)?\s+)?|as\s+)(?:an?\s+|our\s+)?"
                           r"(mentor|reviewer|judge|volunteer|sponsor|partner|host|supervisor)s?\b", re.I)
_HELPER_PATH = re.compile(r"(mentor|reviewer|judge|volunteer|sponsor|partner|host)s?[-_](?:expression|application|form|signup|sign-up)", re.I)
# Student housing has its own application form.
_HOUSING_PATH = re.compile(r"(accommodation|housing|dormitor(?:y|ies)|residence-halls?)", re.I)


def other_purpose(label: object, href: object, name: object) -> bool:
    """The link applies for something else than the programme: to help run it, or for student housing. A
    programme whose own name says so ("Mentor Fellowship", "Housing Policy Fellowship") keeps its link."""
    path = urlparse(str(href or "")).path
    found = _HELPER_LABEL.search(str(label or "")) or _HELPER_PATH.search(path) or _HOUSING_PATH.search(path)
    return bool(found) and found.group(1).lower().rstrip("s") not in str(name or "").lower()


# Programme nouns that, in the last words of an address, name one programme.
_ONE_PROGRAMME = frozenset(("scholarship", "fellowship", "studentship", "bursary", "bootcamp", "accelerator",
                            "prize", "award", "internship", "hackathon", "challenge"))
# Words of an address that are about applying or paying, not a programme's name.
_PORTAL_WORDS = frozenset(("portal", "portals", "apply", "application", "applications", "form", "forms", "submit",
                           "submission", "submissions", "administration", "filter", "search", "committee", "awards"))


def names_other_address(href: object, official_url: object, name: object, org: object = None) -> bool:
    """The link's address is another programme's page on the same site: a part of it names one
    programme ("/venture-scientist-bootcamp") whose words are none of this programme's, its
    organiser's or its page's. Application forms and portals are never judged."""
    link, page = urlparse(str(href or "")), urlparse(str(official_url or ""))
    if not link.hostname or jobmeta.registrable_domain(link.hostname) != jobmeta.registrable_domain(page.hostname or ""):
        return False
    if (link.path.rstrip("/") + "/").startswith(page.path.rstrip("/") + "/"):
        return False
    words_of = lambda text: name_match.tokens(re.sub(r"[-_/.]+", " ", str(text or "")))
    known = [w for s in (name, org, page.path, page.hostname) for w in words_of(s)]
    inits = {name_match.initials(name), name_match.initials(org)} - {""}
    for segment in link.path.split("/"):
        words = re.findall(r"[a-z0-9]+", re.sub(r"\.\w{2,4}$", "", segment).lower())  # unstemmed: a plural is a list
        if not set(words) & _ONE_PROGRAMME or set(words) & _PORTAL_WORDS or any("form" in w for w in words):
            continue
        own = [w for w in name_match.tokens(" ".join(words)) if len(w) >= 3 and w not in APPLY_WORDS and w not in _LINK_WORDS and not w.isdigit()]
        if own and not any(related(w, known, inits) for w in own):
            return True
    return False


def foreign(label: object, href: object, official_url: object, name: object, org: object = None):
    """Why ``href`` (with link text ``label``) is not this programme's application, else None."""
    if label and not is_apply_label(label):
        return "not_apply_label"
    if names_other(label, (name, org), href):
        return "names_other"
    if other_purpose(label, href, name):
        return "other_purpose"
    if site_apply(href, official_url, name):
        return "site_apply"
    if fact_owner.admissions_page(str(name or ""), str(official_url or ""), str(href or "")):
        return fact_owner.ADMISSIONS
    if names_other_address(href, official_url, name, org):
        return "names_other_address"
    return None
