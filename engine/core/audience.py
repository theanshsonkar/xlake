"""Who a programme is for: one explicit audience classification (pure, stdlib only).

Owner decision 2026-12-19: programmes are open to every field and to students at every stage, postdocs and school
pupils included, and to experienced-only programmes (ranked after the ones open to students and freshers; what
counts as experienced-only is the owner rule of 2026-12-20, ``experience_statement``). Still hidden: programmes for faculty / professors and grants for organisations, labs or institutions.
This module is that rule's only definition. Two callers use it: serving (``serving_quality.audience_gate``, every
programme and hackathon row) and discovery (the seed filters and lead routers: ``hub_seeds.admit_candidate``,
``seed_filters``, ``award_db``, ``programme_hubs``, ``list_leads``, ``university_programmes``).

``classify(...)`` returns a ``Verdict``: one ``kind`` and the rule that decided it. The kinds, in the order the rules
are tried (the first that matches wins; each is a state a row can be in, never a combination of loose flags):

  ``faculty``       hidden. The title names a faculty-level scheme (tenure-track, assistant / associate professor,
                    faculty fellowships and awards, visiting faculty, investigator and career awards such as NSF
                    CAREER, ERC Starting / Consolidator / Advanced Grants) and no student; or (after the
                    organisation and postdoc-title rules) the page's own text names faculty as the applicants and
                    names no student.
  ``organisation``  hidden; grants only (``GRANT_CATEGORIES``). The title names an institution-facing scheme, or the
                    text says the applicant is an organisation, institution, company, lab or PI and names no student
                    or individual, or the grant is a pool of ``GRANT_POOL_USD`` or more with no student or individual.
                    Startup programmes are for companies by nature and are never ``organisation``. A grant whose text
                    names entrepreneurs (people) as its applicants is for individuals.
  ``postdoc``       served. A postdoctoral scheme by its title (tried before the faculty text rule: "Postdoctoral
                    Fellowships for early-career faculty and researchers"), or page text naming no student, or
                    ``levels`` that hold only postdoc, or an official sentence saying the applicant already holds a
                    doctorate (``doctorate`` family below: ranked last too, since ``experience`` holds it).
  ``school``        served. School pupils (Classes 1-10, Pre-Matric, high-school-only events), or ``levels`` that hold
                    only high school.
  ``experienced``   served, ranked after programmes open to students and freshers: an official eligibility
                    sentence makes the programme experienced-only (owner rule 2026-12-20; ``FAMILIES``: N years of
                    professional experience, mid-career / established, working professionals / journalists /
                    investors). ``experience`` holds that sentence; never guessed from the name.
  ``student``       served. Students named in the title, eligibility or description, or a student ``levels``.
  ``unknown``       served. Nothing above.

``experience`` is filled whenever the quoted statement exists, whatever served kind (a postdoc scheme can ask for
it too), so a reader can rank on it (``ranked_last``).
ERC Starting Grants are ``faculty``: the ERC's own text makes the applicant the
Principal Investigator who starts an independent research team at a host institution (a group leader), not a
postdoctoral fellow; postdoctoral fellowships (Marie Sklodowska-Curie, Humboldt, JSPS, EMBO) are ``postdoc``.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Iterable, List, NamedTuple, Optional

STUDENT = "student"
SCHOOL = "school"
POSTDOC = "postdoc"
EXPERIENCED = "experienced"
FACULTY = "faculty"
ORGANISATION = "organisation"
UNKNOWN = "unknown"
KINDS = (FACULTY, ORGANISATION, POSTDOC, SCHOOL, EXPERIENCED, STUDENT, UNKNOWN)
HIDDEN = frozenset({FACULTY, ORGANISATION})
# Kinds a reader ranks after the ones open to students and freshers (owner: experienced-only programmes last).
RANKED_LAST = frozenset({EXPERIENCED})
GRANT_CATEGORIES = frozenset({"grant", "grants"})


class Verdict(NamedTuple):
    kind: str
    rule: str  # the rule that decided, e.g. "faculty_title", "organisation_text", "student_levels", "none"
    experience: Optional[str] = None  # the official experienced-only sentence (``experience_statement``), when any

    @property
    def hidden(self) -> bool:
        return self.kind in HIDDEN

    @property
    def ranked_last(self) -> bool:
        """Ranked after programmes open to students and freshers (the quoted experienced-only sentence)."""
        return ranked_last(self.kind, self.experience)


def ranked_last(kind: object, experience: object) -> bool:
    """A served row is experienced-only, ranked after every programme open to students and freshers: its
    ``audience`` kind is in ``RANKED_LAST`` or it carries an ``experience_required`` sentence. The API's rule
    is the same ("audience = 'experienced' OR experience_required IS NOT NULL")."""
    return kind in RANKED_LAST or bool(experience)


# --------------------------------------------------------------------------- scope (which institution's people)
# A second axis next to ``kind``: who may apply in terms of institutions. One field on a seed and its lake row:
#   ``open``                  not restricted to people joining one institution (the default when a seed or row
#                             carries no ``scope``).
#   ``institution_entrants``  only people joining the host institution: an entrance scholarship or fellowship for
#                             that university's prospective / incoming / admitted students (university award
#                             databases, and university pages whose only applicant cue is admission there).
#   ``institution_students``  only the host institution's own (current or admitted) students: an award read from a
#                             university's own scholarship portal (``core.university_portals``, owner 2026-12-20).
# Awards for an institution's current students are otherwise never seeds (``university_programmes.scope``
# "members" / "internal"). Readers that serve, rank or count by scope read it through ``scope_of``.
SCOPE_OPEN = "open"
SCOPE_INSTITUTION_ENTRANTS = "institution_entrants"
SCOPE_INSTITUTION_STUDENTS = "institution_students"
SCOPES = (SCOPE_OPEN, SCOPE_INSTITUTION_ENTRANTS, SCOPE_INSTITUTION_STUDENTS)
INSTITUTION_SCOPES = (SCOPE_INSTITUTION_ENTRANTS, SCOPE_INSTITUTION_STUDENTS)  # ranked after open programmes

# Owner decision 2026-12-20 (final, after the dry run): of the institution scopes only entrance awards are served
# (scholarships a university gives to the students it admits: labelled by their ``scope``, ranked after programmes
# open to everyone, kept out of the featured selection and the open dataset). Awards only one institution's own
# current students can apply to (``institution_students``) are not served: they stay in the lake (``publish_supabase``
# reason ``single_institution``), get no reference page and their seeds are not read. Rows read from the university
# portals are unserved by their source, whatever their scope (``university_portals.ENABLED``).
SERVED_INSTITUTION_SCOPES = frozenset({SCOPE_INSTITUTION_ENTRANTS})


def normalise_scope(value: object) -> str:
    """A ``SCOPES`` value (anything else is ``open``)."""
    return value if value in SCOPES else SCOPE_OPEN


def scope_of(record: Dict[str, Any]) -> str:
    """A seed's or row's scope (``open`` when it carries none)."""
    return normalise_scope(record.get("scope"))


def served_scope(record: Dict[str, Any]) -> bool:
    """The record's (row's or seed's) scope is one the warehouse serves: not an institution scope, or one in
    ``SERVED_INSTITUTION_SCOPES``."""
    scope = scope_of(record)
    return scope not in INSTITUTION_SCOPES or scope in SERVED_INSTITUTION_SCOPES


def norm(value: object) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value or ""))).strip()


# --------------------------------------------------------------------------- faculty
FACULTY_TITLE = re.compile(
    r"\btenure[- ]track\b|\b(?:assistant|associate|full)\s+professors?(?:hips?)?\b|\bprofessorships?\b|"
    r"\bjunior\s+faculty\b|\bvisiting\s+faculty\b|\bearly[- ]career\s+(?:faculty|investigators?)\b|"
    r"\bfaculty\s+(?:research\s+)?(?:fellow|award|early|scholars?|programs?|programmes?)|"
    r"(?<!early\s)(?<!early-)\bcareer\s+awards?\b|\binvestigators?\b|"
    r"\b(?:starting|consolidator|advanced|synergy)\s+grants?\b", re.I)
_CAREER_UPPER = re.compile(r"\bCAREER\b")  # NSF CAREER (case-sensitive: "Career Prep Program" is not it)
# A title that names students is never a faculty scheme ("Ai2 Predoctoral Young Investigators Program").
_STUDENT_IN_TITLE = re.compile(r"\bpre-?\s?doctoral\b|\bstudents?\b|\bundergrad\w*\b", re.I)
FACULTY_TEXT = re.compile(
    r"\bearly[- ]career\s+faculty\b|\btenure[- ]track\b|"
    r"\b(?:for|to)\s+(?:\w+\s+){0,3}?(?:assistant|associate)\s+professors\b|"
    r"\bindependent\s+investigators?\b|"
    r"\binvites\s+[^.]{0,80}\bfaculty\b[^.]{0,80}\bnominations?\b|"
    r"\b(?:start|establish|build|lead)\w*\s+(?:their|your|his\s+or\s+her)\s+own\s+(?:independent\s+)?research\s+"
    r"(?:teams?|groups?|labs?)\b|\b(?:open|available|eligible)\s+(?:only\s+)?to\s+(?:full[- ]time\s+)?faculty\b", re.I)

# --------------------------------------------------------------------------- postdoc
POSTDOC_TITLE = re.compile(
    r"\bpost-?\s?doc(?:toral|s)?\b|\bsociety\s+of\s+fellows\b|\bjunior\s+(?:research\s+)?fellow(?:s|ships?)?\b|"
    r"\bearly[- ]career\s+(?:awards?|fellows?(?:hips?)?|researchers?)\b|\bhfsp\b|\bhuman\s+frontier\s+science\b", re.I)
POSTDOC_TEXT = re.compile(
    r"\bsupports?\s+post-?\s?doctoral\b|\bpost-?\s?doctoral\s+(?:and\s+senior\s+)?(?:scientists|researchers|scholars|fellows)\b|"
    r"\bfor\s+post-?\s?doctoral\b|\bpostdoctoral\s+positions?\b|\bindependent\s+research\s+career\b|"
    r"\b(?:phd|ph\.d\.?|doctorate)\s+(?:holders?|graduates?)\b|"
    r"\bwithin\s+\w+\s+years\s+of\s+(?:\w+\s+)?(?:phd|ph\.d|doctora)", re.I)
STUDENT_TEXT = re.compile(
    r"\b(?:undergraduates?|graduate\s+students?|phd\s+students?|doctoral\s+students?|"
    r"master'?s\s+students?|masters?\s+students?|college\s+students?|students?)\b", re.I)

# A student programme by its own name ("Google PhD Fellowship", "Summer Undergraduate Research").
STUDENT_TITLE = re.compile(r"\b(?:ph\.?d|doctoral|graduate|undergrad\w*|master'?s|students?|reu|freshers?|"
                           r"interns?(?:hips?)?)\b", re.I)

# --------------------------------------------------------------------------- school
# School-level schemes (India's Pre-Matric scholarships for classes 1-10, "Grades 8-12"); a college word keeps the
# programme a student one ("Scholarship for grades 11-12 entering college").
SCHOOL_TITLE = re.compile(
    r"\bgrades?\s+(?:[1-9]|1[0-2])\s*(?:[-–]|to)\s*(?:[1-9]|1[0-2])\b(?!.*\b(?:college|universit|undergrad))|"
    r"\bpre[- ]?matric\b|\bclass(?:es)?\s+(?:[1-9]|10)(?:\s*(?:-|to|and)\s*(?:[1-9]|10))?\b(?!\s*\+)|"
    r"\bschool\s+students?\b", re.I)
HIGH_SCHOOL = re.compile(
    r"\bhigh[- ]?school(?:ers?|\s+students?)?\b|\bmiddle[- ]school(?:ers?)?\b|\bsecondary[- ]school\b|"
    r"\bk-?12\b|\bteen(?:s|agers?)?\b|\bgrades?\s+(?:6|7|8|9|10|11|12)\b", re.I)
COLLEGE = re.compile(
    r"\bcollege\b|\buniversit(?:y|ies)\b|\bundergrad\w*\b|\bgraduate\b|\bpost-?secondary\b|"
    r"\bbachelor'?s?\b|\buni\s+students?\b", re.I)

# --------------------------------------------------------------------------- experienced-only (quoted statement)
# Owner rule 2026-12-20: a programme whose official eligibility text says the applicant must already be past
# the student / fresher stage is experienced-only, ranked after the programmes open to students and freshers.
# Four families of statements about WHO MAY APPLY, each kept only as the official sentence itself:
#   ``years``         "N(+) years of (professional / work / research / relevant / journalism ...) experience",
#                     any N >= 1, stated as a requirement ("at least", "minimum", "must", "required", "N+").
#   ``career_stage``  "mid-career", "established / senior / experienced researchers (scientists, professionals ...)".
#   ``working``       "working professionals / journalists", "practising lawyers", "full-time journalists",
#                     journalists, investors, venture capital professionals, "employees of", "currently employed".
#   ``doctorate``     the applicant already holds a doctorate: "post-PhD", "after (completing) the PhD", "must hold
#                     a PhD", "N years after / of the PhD", "PhD holders", "N years of postdoctoral experience".
#                     Such a programme is a ``postdoc`` one (its level stays postdoc) that is also ranked last.
# The career-stage, working and doctorate families need the applicant as the subject ("applicants must be", "open
# to", "if you are", "we recruit", "designed for", a list item "Be ..." / "Hold ..."); none of them counts in a
# sentence that also opens the programme to students, freshers or early-career people, that negates it ("are not
# eligible"), that is about mentors, judges, speakers or alumni, or that names another programme.
YEARS = "years"
CAREER_STAGE = "career_stage"
WORKING = "working"
DOCTORATE = "doctorate"
FAMILIES = (YEARS, DOCTORATE, CAREER_STAGE, WORKING)  # also the preference when several sentences qualify

_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
                 "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}
_NUM_ALT = r"\d{1,2}|" + "|".join(_NUMBER_WORDS)
_NUM = "(?:" + _NUM_ALT + ")"
# "at least five years of professional experience", "3+ years experience", "five years' relevant
# experience", "three consecutive years of experience covering science" (up to three words name the kind).
_YEARS_EXPERIENCE = re.compile(
    r"\b(?P<n>" + _NUM_ALT + r")\s*\+?\s*(?:\(\d{1,2}\)\s*)?(?:or\s+more\s+)?"
    r"(?:(?:full[- ]time|consecutive|continuous|post-?qualification)\s+)?years?['’]?\s+(?:of\s+)?"
    r"(?P<kind>(?:[\w-]+\s+){0,3}?)experience\b", re.I)
# Bounds and ranges that are not a minimum: "no more than five years", "maximum of 2", "1-3 years".
_NOT_A_MINIMUM = re.compile(r"(?:\b(?:no|not)\s+more\s+than|\bmaximum(?:\s+of)?|\bmax\.?|\b(?:less|fewer)\s+than|"
                            r"\bup\s+to|\bwithin|\bunder|\d\s*(?:-|–|—|to)\s*)\s*$", re.I)
# Experience that is not professional work (a student's coding or study, postdoc years since the PhD).
_NOT_WORK_EXPERIENCE = re.compile(r"\b(?:programming|coding|post-?\s?doc\w*|post-?\s?phd|teaching|volunteer\w*|"
                                  r"language|undergraduate|college|school|academic|coursework|study|internships?)\b", re.I)
# The years are asked of the applicant ("at least", "minimum", "must", "3+"), not an organisation's history
# ("With over 30 years of experience, the foundation ...").
_REQUIRED = re.compile(r"\b(?:at\s+least|minimum|min\.|must|required|requires?|requirements?|need(?:s|ed)?|"
                       r"should\s+have|eligib\w+|applicants?|candidates?|you|or\s+more)\b|\d\s*\+|"
                       r"\b(?:professionals?|researchers?|journalists?|graduates|individuals|people|leaders?|practitioners?|"
                       r"scientists?|engineers?|managers?)\s+(?:[\w/'’-]+\s+){0,6}?with\b|"
                       r"^(?:have|be|possess|hold)\b", re.I)
# A wish or one of several paths, not a requirement on every applicant.
_NOT_REQUIRED = re.compile(r"\b(?:preferred|preferably|preference|ideally|desirable|desired|encouraged|recommended|"
                           r"as\s+a\s+guideline|(?:can|may|will|would)\s+(?:\w+\s+)?(?:strengthen|support)\s+(?:your|the|an?)\s+application|a\s+plus)\b", re.I)
_ALTERNATIVE = re.compile(r"\bor\b[^.;]{0,60}$", re.I)
EXPERIENCE_YEARS_MIN = 1  # owner 2026-12-20: any stated number of years of professional experience (was 3)

# The applicant as the subject, right before the statement (at most eight words between).
_FRAME = re.compile(
    r"(?:\b(?:applicants?|candidates?|nominees?|you)\s+(?:must|should|need\s+to|are\s+required\s+to|shall|will\s+need\s+to)"
    r"\s+(?:also\s+|already\s+|currently\s+)*(?:be|have\s+been)|"
    r"\bmust\s+(?:also\s+|already\s+|currently\s+)*be|\b(?:applicants?|candidates?)\s+(?:who\s+are|are)|"
    r"\b(?:if|when)\s+you\s+are|\byou\s+are|"
    r"\b(?:open|available|limited|restricted|eligible)\s+(?:only\s+)?to|"
    r"\b(?:designed|intended|aimed|targeted|meant|created|tailored|reserved)\s+(?:only\s+)?(?:for|at)|"
    r"\b(?:is|are)\s+(?:only\s+)?(?:for|open\s+to)|\b(?:funding|support)\s+for|\bcareer\s+stage\s*:|"
    r"\b(?:we|it|they)\s+(?:recruit|select|accept|invite|seek|welcome|look\s+for|choose)\w*|"
    r"\binvites?\s+applications\s+from|\bapplications\s+(?:are\s+)?(?:invited|welcome[d]?|accepted)\s+from|"
    r"\b(?:fellowships?|programmes?|programs?|awards?|grants?|schemes?|scholarships?)\s+for|"
    r"\bfor\b(?=\s+(?:[\w'’-]+\s+){0,3}(?:journalists?|investors?)\s+with)|"
    r"^(?:be|must\s+be)|:\s*be)\s+((?:[\w'’,-]+\s+){0,8}?)$", re.I)
_CAREER_STAGE = re.compile(
    r"\bmid[- ]?career\b|\b(?:established|senior|experienced|seasoned)\s+(?:[\w-]+\s+)?(?:researchers?|scientists?|"
    r"investigators?|professionals?|artists?|writers?|journalists?|scholars?|practitioners?|academics?|leaders?|"
    r"engineers?|investors?|clinicians?|executives?|managers?)\b", re.I)
_WORKING = re.compile(
    r"\bworking\s+(?:professionals?|journalists?|artists?|writers?|engineers?|scientists?|adults?|lawyers?)\b|"
    r"\bpracti[sc]ing\s+(?:journalists?|lawyers?|attorneys?|engineers?|physicians?|doctors?|architects?|clinicians?|"
    r"teachers?|artists?|professionals?|nurses?)\b|\bfull[- ]time\s+(?:journalists?|staff|employees?|professionals?)\b|"
    r"\b(?:venture\s+capital(?:ists?)?|vc|investment|industry)\s+(?:professionals?|investors?)\b|\bventure\s+capitalists?\b|"
    r"\b(?:angel\s+)?investors?\b|\bjournalists?\b|\bemployees\s+of\b|\bcurrently\s+employed\b", re.I)
# The working noun is not yet a working person: "student journalists", "aspiring investors".
_NOT_YET = re.compile(r"\b(?:student|aspiring|young|emerging|future|budding|new|trainee|early[- ]career|citizen)\s+"
                      r"(?:[\w-]+\s+)?$", re.I)
_DOCTORATE = r"(?:ph\.?\s?d\b\.?|d\.?\s?phil\b|doctorate|doctoral\s+(?:degree|qualification))"
_DOCTORATE_STATEMENT = re.compile(
    r"\bpost-?\s?(?:ph\.?\s?d\b|doctorate\b|doctoral\s+degree\b)|"
    r"\bafter\s+(?:(?:completing|completion\s+of|obtaining|receiving|earning|being\s+awarded|(?:the\s+)?award\s+of|"
    r"(?:the\s+)?conferral\s+of)\s+)?(?:a\s+|an\s+|the\s+|their\s+|your\s+|his\s+or\s+her\s+)?" + _DOCTORATE + r"|"
    # "5 years after the PhD", "within five years of their PhD" ("two years of their PhD" is study, not since)
    r"(?:\b" + _NUM + r"\s+years?\s+(?:after|since|following|from)|\bwithin\s+(?:the\s+(?:last|past)\s+)?" + _NUM +
    r"\s+years?\s+(?:of|after|since|from))\s+(?:the\s+|their\s+|your\s+|a\s+)?"
    r"(?:(?:award|completion|conferral|receipt)\s+of\s+(?:the\s+|their\s+|your\s+|a\s+)?)?" + _DOCTORATE +
    r"(?!\s*(?:stud|program|course|candid|level|research|work|defen))|"
    r"(?:\b(?:applicants?|candidates?|nominees?|you|fellows?)\s+(?:must|should|need\s+to|are\s+required\s+to|shall|"
    r"will\s+need\s+to)\s+(?:also\s+)?(?:already\s+)?|^)(?:hold|have|possess|have\s+(?:completed|obtained|earned|"
    r"received|been\s+awarded|been\s+conferred))\s+(?:a\s+|an\s+|the\s+|their\s+|your\s+)?(?:completed\s+|recent\s+)?"
    + _DOCTORATE + r"|"
    r"\b(?:a\s+|the\s+)?(?:completed\s+)?" + _DOCTORATE + r"\s+(?:degree\s+)?(?:\(or\s+equivalent\)\s+|or\s+(?:an\s+)?"
    r"equivalent\s+(?:degree\s+)?)?(?:is|are)\s+(?:required|mandatory|a\s+(?:pre-?)?requirement)|"
    r"\b(?:open|available|limited|restricted|eligible|designed|intended)\s+(?:only\s+)?(?:to|for)\s+(?:[\w-]+\s+){0,3}?"
    r"(?:ph\.?\s?d|doctorate|doctoral\s+degree|doctoral)\s+(?:holders?|graduates?)\b|"
    r"\b(?:at\s+least|minimum\s+of|must\s+have|required)\s+[^.;]{0,30}\bpost-?\s?doctoral\s+"
    r"(?:research\s+|work\s+)?experience\b",
    re.I)
# A lower degree is one of the accepted paths, or the applicants are still doctoral students.
_BELOW_DOCTORATE = re.compile(
    r"\b(?:bachelor\w*|master\w*|undergrad\w*|m\.?sc|mba|b\.?tech|m\.?tech|graduate\s+students?|"
    r"(?:ph\.?\s?d|doctoral)\s+(?:students?|candidates?|scholars?|researchers?\s+in\s+training)|pursuing|enrolled|"
    r"working\s+towards?|currently\s+(?:studying|registered))\b", re.I)
# The programme is (also) open to people who are not experienced.
_OPEN_TO_ALL = re.compile(
    r"\b(?:students?|undergrad\w*|freshers?|(?<!phd\s)(?<!ph\.d\s)(?<!ph\.d\.\s)(?<!doctoral\s)graduates|"
    r"recent\s+grad\w*|anyone|everyone|beginners?|all\s+(?:levels|ages|backgrounds|career\s+stages)|"
    r"no\s+(?:prior\s+)?experience|regardless\s+of\s+(?:experience|career))\b",
    re.I)
_EARLY_CAREER = re.compile(r"\bearly[- ]career\b|\bearly-\s+(?:and|or|to)\b|"
                           r"\bearly[- ]stage\s+(?:researchers?|professionals?|career)\b", re.I)
# The sentence says who may NOT apply.
_SAYS_NOT = re.compile(r"\bnot\s+(?:be\s+)?(?:eligible|open|accepted|considered)\b|\bineligible\b|\bcannot\s+apply\b|"
                       r"\b(?:may|must)\s+not\s+(?:apply|be)\b|\bexcluded\b|\bnot\s+required\b", re.I)
# The statement is about someone other than the applicant ("you will work with established researchers").
_OTHERS = re.compile(
    r"\b(?:mentors?|mentored|mentorship|judges?|judged|speakers?|alumni|alumnae|advis[eo]rs?|coach(?:es|ed)?|taught|"
    r"instructors?|led\s+by|work(?:ing)?\s+(?:with|alongside)|learn\s+from|network\s+of|panel(?:ists)?|reviewers?|"
    r"reviewed\s+by|previous|past|former|pitch\w*|connect\w*|introduc\w*|access\s+to|supervis\w*|hosted\s+by|"
    r"under\s+the\s+(?:guidance|direction))\b", re.I)
# A programme named in the sentence: "for the Logan Science Journalism Program".
_PROGRAMME_NAME = re.compile(r"\b((?:[A-Z][\w'’&.-]*\s+){1,6}(?:Fellowships?|Scholarships?|Programmes?|Programs?|"
                             r"Awards?|Grants?|Prizes?|Schemes?))\b")
_NAME_GENERIC = frozenset(("the", "and", "for", "of", "fellowship", "fellowships", "scholarship", "scholarships",
                           "programme", "programmes", "program", "programs", "award", "awards", "grant", "grants",
                           "prize", "prizes", "scheme", "schemes", "research", "international", "global", "national",
                           "summer", "annual"))
# Students listed next to other groups ("open to students and professionals with 2 years of experience"): the years
# are one group's, not every applicant's.
_GROUPS_WITH_STUDENTS = re.compile(
    r"\b(?:students?|freshers?|graduates|beginners?)\s*(?:,|and\b|or\b|&)|\b(?:and|or|&)\s+(?:recent\s+)?"
    r"(?:students?|freshers?|graduates)\b", re.I)
_EVIDENCE_KEYS = ("experience", "eligibility", "requirements", "eligibility_qualifier")


_STUDENTS_IN_TITLE = re.compile(r"\b(?:students?|undergrad\w*|pre-?\s?doctoral|freshers?)\b", re.I)


class Requirement(NamedTuple):
    quote: str   # the official sentence, at most 300 characters
    family: str  # one of FAMILIES


def _sentences(text: str) -> List[str]:
    return [x.strip() for x in re.split(r"(?<=[.;!?])\s+|\n+|\s+•\s+", text) if x.strip()]


def _name_words(text: object) -> frozenset:
    return frozenset(w for w in re.findall(r"[a-z0-9]+", norm(text).casefold()) if len(w) > 2 and w not in _NAME_GENERIC)


def _other_programme(sentence: str, title: object) -> bool:
    """The sentence names a programme that is not this one (a multi-programme page)."""
    own = _name_words(title)
    if not own:
        return False
    for m in _PROGRAMME_NAME.finditer(sentence):
        named = _name_words(m.group(1))
        if named and not named & own:
            return True
    return False


def _years(sentence: str) -> bool:
    """A stated minimum of N years of work experience, asked of every applicant."""
    if not _REQUIRED.search(sentence):
        return False
    for m in _YEARS_EXPERIENCE.finditer(sentence):
        n = m.group("n").lower()
        years = int(n) if n.isdigit() else _NUMBER_WORDS[n]
        before = sentence[:m.start()]
        if (years < EXPERIENCE_YEARS_MIN or _NOT_A_MINIMUM.search(before)
                or _NOT_WORK_EXPERIENCE.search(m.group("kind")) or _ALTERNATIVE.search(before)
                or _OTHERS.search(before) or _GROUPS_WITH_STUDENTS.search(before)):
            continue
        return True
    return False


def _framed(rx: "re.Pattern[str]", sentence: str) -> bool:
    """``rx`` names the applicant: an applicant frame right before it, and not a not-yet-working modifier."""
    for m in rx.finditer(sentence):
        before = sentence[:m.start()]
        if _FRAME.search(before) and not _NOT_YET.search(before) and not _OTHERS.search(before):
            return True
    return False


def _family(sentence: str) -> Optional[str]:
    """The family of experienced-only statement one sentence makes, else None (guards in the section comment)."""
    if _NOT_REQUIRED.search(sentence):
        return None
    if _years(sentence):
        return YEARS
    if _SAYS_NOT.search(sentence) or _OPEN_TO_ALL.search(sentence):
        return None
    doctorate = _DOCTORATE_STATEMENT.search(sentence)
    if doctorate and not _BELOW_DOCTORATE.search(sentence) and not _OTHERS.search(sentence[:doctorate.start()]):
        return DOCTORATE  # "early-career researchers within 5 years of their PhD" still hold a PhD
    if _EARLY_CAREER.search(sentence):
        return None  # early-career is not experienced (owner 2026-12-19)
    if _framed(_CAREER_STAGE, sentence):
        return CAREER_STAGE
    if _framed(_WORKING, sentence):
        return WORKING
    return None


def experience_statement(texts: Iterable[object], title: object = None) -> Optional[Requirement]:
    """The official sentence that makes the programme experienced-only, else None: of the qualifying sentences,
    the first of the most specific family (``FAMILIES`` order: a stated number of years reads best as
    "Requires: ..."). ``title`` is the programme's own name: a sentence naming another programme is skipped."""
    if _STUDENTS_IN_TITLE.search(norm(title)):
        return None  # the programme's own name opens it to students ("Q-FARM Postdoc and Student Fellowships")
    best: Optional[Requirement] = None
    for text in texts:
        for sentence in _sentences(norm(text)):
            family = _family(sentence)
            if not family or _other_programme(sentence, title):
                continue
            if best is None or FAMILIES.index(family) < FAMILIES.index(best.family):
                best = Requirement(sentence[:300], family)
    return best


def experience_requirement(texts: Iterable[object], title: object = None) -> Optional[str]:
    """The quote of ``experience_statement`` (the official sentence), else None."""
    found = experience_statement(texts, title)
    return found.quote if found else None


def experience_family(quote: object) -> Optional[str]:
    """The family of a stored experienced-only quote (``FAMILIES``), else None."""
    found = experience_statement([quote])
    return found.family if found else None


def experience_quote(row: Dict[str, Any]) -> Optional[str]:
    """The official experienced-only sentence of a programme row: its eligibility and requirements, then its
    official quotes (``official_evidence.experience``, kept when the page was read, then the eligibility quotes).
    Never the description: a page's first paragraph can be about another programme on it (a journalism
    fellowship on an REU page)."""
    texts: List[object] = [row.get("eligibility")]
    req = row.get("requirements")
    texts += req if isinstance(req, list) else [req]
    ev = row.get("official_evidence") if isinstance(row.get("official_evidence"), dict) else {}
    texts += [ev[k].get("quote") for k in _EVIDENCE_KEYS if isinstance(ev.get(k), dict)]
    return experience_requirement((t for t in texts if isinstance(t, str) and t),
                                  _first(row.get("title"), row.get("programme_name")))


# --------------------------------------------------------------------------- organisation (grants)
_ORG_NOUN = (r"(?:institutions?|organi[sz]ations?|compan(?:y|ies)|smes?|universit(?:y|ies)|"
             r"principal\s+investigators?|pis|faculty|research\s+(?:teams?|groups?|centres?|centers?)|"
             r"consorti(?:um|a)|start-?ups?\s+compan(?:y|ies)|non-?profits?|ngos?|"
             r"businesses|firms|enterprises|laborator(?:y|ies)|labs|hospitals?|public\s+bodies)")
ORGANISATION_TEXT = re.compile(
    r"\b(?:open|available|eligible|restricted|limited|aimed|targeted|designed|intended)\s+(?:only\s+)?(?:to|for|at)\s+(?:\w+[\s-]+){0,3}" + _ORG_NOUN + r"\b|"
    r"\bapplicants?\s+(?:must|should|need\s+to|have\s+to|are|can\s+be)\s+(?:be\s+)?(?:an?\s+|the\s+|registered\s+|legally\s+|eligible\s+)*(?:\w+[\s-]+){0,3}" + _ORG_NOUN + r"\b|"
    r"\b(?:organi[sz]ations?|institutions?|compan(?:y|ies)|universit(?:y|ies)|smes?|consorti(?:um|a)|"
    r"principal\s+investigators?|faculty(?:\s+members?)?)\s+(?:can|may|must|should)\s+(?:apply|submit)\b|"
    r"\bsupports?\s+(?:\w+\s+){0,2}(?:universit(?:y|ies)|institutions|organi[sz]ations|researchers?\s+at\s+(?:universit|institut)|smes?)\b|"
    r"\bprincipal\s+investigators?\b|\bsmall\s+and\s+medium(?:-sized)?\s+(?:enterprises|businesses)\b|\bsmes\b|"
    r"\bfaculty\s+members?\b|\bconsorti(?:um|a)\b|\bsbir\b|\bsttr\b|\bcalls?\s+for\s+proposals\b|"
    r"\bacademic\s+institutions?\b|\bbusiness-led\b|\bgrowth[- ]stage\s+startups?\b|"
    r"\binvests?\s+in\s+(?:\w+[- ]){0,2}(?:startups|companies)\b|\bestablished\s+researchers\b|\bregistered\s+(?:legal\s+)?(?:entit|compan|organi)", re.I)
# Titles that name an institution/PI-facing scheme even when the page text is thin.
ORGANISATION_TITLE = re.compile(
    r"\b(?:simons|kauffman|mellon|macarthur|rockefeller|ford|gates|moore|open\s+society)\s+foundations?\b|"
    r"\bsmart\s+grants?\b|\bcalls?\s*$|(?<!transition\s)\bfunding(?:\s+opportunities)?\s*$|\bdiscovery\s+(?:grants?|awards?)\b|"
    r"\bextramural\b|\bcore\s+research\b|(?<!globalink\s)\bresearch\s+(?:awards?|grants?)\b|"
    r"\bpathfinder\b|\bresearch\s+scholar\b|\bsbir\b|\bsttr\b", re.I)
INDIVIDUAL_TEXT = re.compile(
    r"\bstudents?\b|\bundergrad\w*\b|\bindividual\s+(?:founders?|applicants?|developers?|creators?)\b|"
    r"\bearly[- ]stage\s+founders?\b|\bsolo\s+founders?\b|\bindividuals?\b|\byoung\s+(?:people|founders|entrepreneurs)\b|"
    r"\bfirst[- ]time\s+founders?\b|\bentrepreneurs\b|\bmaintainers?\b|\bopen[- ]source\s+(?:projects?|developers?|contributors?)\b|\bbuilders?\b", re.I)
GRANT_POOL_USD = 1_000_000
_FELLOW_TITLE = re.compile(r"\bfellow(?:s|ship|ships)?\b", re.I)
# Curated grants for people that the organisation rule would wrongly hide.
KEEP_IDS = frozenset({"programme:grant-github-fund",
                      # Their pages take single citizens of India: a researcher, a postgraduate student, an artist.
                      "programme:grants-found-anrfonline-in-00ae3984", "programme:grants-found-nticva-org-03d78276",
                      "programme:grants-found-www-charleswallaceindiatrust-com-49c779c0"})


def _organisation(title: str, own: str, funding_usd: object, row_id: object) -> Optional[str]:
    """The organisation rule for a grant, or None: individual fellowships and ``KEEP_IDS`` never match."""
    if row_id in KEEP_IDS or _FELLOW_TITLE.search(title):
        return None
    if ORGANISATION_TITLE.search(title):
        return "organisation_title"
    if INDIVIDUAL_TEXT.search(own):
        return None
    try:
        usd = float(funding_usd) if funding_usd not in (None, "") else 0.0
    except (TypeError, ValueError):
        usd = 0.0
    if usd >= GRANT_POOL_USD:
        return "organisation_pool"
    if ORGANISATION_TEXT.search(own):
        return "organisation_text"
    return None


# --------------------------------------------------------------------------- levels (official quotes)
_STUDENT_LEVELS = frozenset({"undergraduate", "graduate", "phd", "early-career"})


def _levels(levels: object) -> frozenset:
    values = levels if isinstance(levels, (list, tuple, set, frozenset)) else [levels] if levels else []
    return frozenset(str(v).strip().lower() for v in values if v)


# --------------------------------------------------------------------------- the rule
_NEGATED = re.compile(r"\b(?:not|never|no\s+longer|ineligible)\b|\bnot\s+(?:eligible|open)\b", re.I)


def _named(rx: "re.Pattern[str]", text: str) -> bool:
    """``rx`` names the applicants in a sentence that does not negate them ("Postdoctoral fellows are not
    eligible to apply" names who may NOT apply)."""
    return any(rx.search(sentence) and not _NEGATED.search(sentence) for sentence in _sentences(text))


def classify(title: object, eligibility: object = None, description: object = None, category: object = None,
             organiser: object = None, levels: object = None, funding_usd: object = None,
             requirements: object = None, experience: Optional[str] = None, row_id: object = None) -> Verdict:
    """The audience of one programme (see the module docstring for the rules and their order). ``eligibility`` and
    ``description`` are the source's own text; derived summaries are not trusted (they list "undergraduate" for
    postdoc schemes). ``experience`` is the quoted experienced-only sentence when the caller has it
    (``experience_quote``); else it is looked for in ``eligibility`` and ``requirements``. ``levels`` are the
    row's quoted levels (``core.levels`` vocabulary)."""
    ttl = norm(title)
    reqs = " ".join(norm(x) for x in requirements) if isinstance(requirements, list) else norm(requirements)
    own = " ".join(x for x in (norm(eligibility), norm(description)) if x)
    student_named = bool(STUDENT_TEXT.search(own))
    if experience is None:
        experience = experience_requirement((t for t in (eligibility, reqs) if t), ttl)
    lv = _levels(levels)

    def verdict(kind: str, rule: str) -> Verdict:
        return Verdict(kind, rule, experience if kind not in HIDDEN else None)

    if (FACULTY_TITLE.search(ttl) or _CAREER_UPPER.search(ttl)) and not _STUDENT_IN_TITLE.search(ttl):
        return verdict(FACULTY, "faculty_title")
    if str(category or "").strip().lower() in GRANT_CATEGORIES:
        why = _organisation(ttl, " ".join(x for x in (ttl, own, reqs) if x), funding_usd, row_id)
        if why:
            return verdict(ORGANISATION, why)
    if POSTDOC_TITLE.search(ttl) and not STUDENT_TEXT.search(ttl):
        return verdict(POSTDOC, "postdoc_title")
    if _named(FACULTY_TEXT, own) and not student_named:
        return verdict(FACULTY, "faculty_text")
    if _named(POSTDOC_TEXT, own) and not student_named:
        return verdict(POSTDOC, "postdoc_text")
    if lv and lv <= {"postdoc"}:
        return verdict(POSTDOC, "postdoc_levels")
    if experience and experience_family(experience) == DOCTORATE:
        return verdict(POSTDOC, "doctorate_quote")
    if SCHOOL_TITLE.search(ttl):
        return verdict(SCHOOL, "school_title")
    school_text = " ".join(x for x in (ttl, norm(organiser), norm(eligibility)) if x)
    if HIGH_SCHOOL.search(school_text) and not COLLEGE.search(school_text):
        return verdict(SCHOOL, "school_text")
    if lv and lv <= {"high school"}:
        return verdict(SCHOOL, "school_levels")
    if experience:
        return verdict(EXPERIENCED, "experience_quote")
    if STUDENT_TITLE.search(ttl) or student_named:
        return verdict(STUDENT, "student_text")
    if lv & _STUDENT_LEVELS:
        return verdict(STUDENT, "student_levels")
    return verdict(UNKNOWN, "none")


def _first(*values: object) -> str:
    for v in values:
        if isinstance(v, str) and v.strip():
            return v
    return ""


def classify_row(row: Dict[str, Any], title: object = None, eligibility: object = None,
                 row_id: object = None) -> Verdict:
    """``classify`` for one lake row (programme or hackathon). ``title`` / ``eligibility`` override the row's own
    when the caller has cleaned them (the serving publisher's recovered title); ``row_id`` is its stable id
    (``KEEP_IDS``)."""
    category = row.get("category")
    if str(row.get("record_type") or "") == "hackathon" or str(category or "") in ("hackathon", "hackathons"):
        category = "hackathons"
    return classify(
        _first(title, row.get("title"), row.get("programme_name"), row.get("organizer")),
        eligibility if eligibility is not None else _first(row.get("eligibility")),
        _first(row.get("description")), category, _first(row.get("organizer"), row.get("company")),
        row.get("levels"), row.get("funding_amount_usd"), row.get("requirements"),
        experience_quote({**row, "eligibility": eligibility}) if eligibility is not None else experience_quote(row),
        row_id)
