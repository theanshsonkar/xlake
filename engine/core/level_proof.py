"""A served level is proven by the programme's own words (pure).

``judge`` decides the served ``level`` list of one programme or hackathon row, in one explicit state:

  TITLE      the programme's name states the level plainly: those levels and no other (an "early career"
             or "... and students" name is not exclusive: levels its own sentences state are added)
  QUOTE      its own eligibility sentences name the levels
  CONFIRMED  only the description says it, and it backs a level already stored
  CONFLICT   its sentences name one level and its description the stored, different one: blank
  UNPROVEN   a level is stored but none of the programme's words prove it: served blank
  NONE       nothing stored, nothing stated: blank

Levels are never taken from the category, the audience kind or a stored value alone. A sentence proves
less or other than its level words when:

  * a degree already held is asked for ("hold a bachelor's degree": graduate; "PhD holders": postdoc);
  * it counts years of university study ("completed two years of university": undergraduate);
  * it names a class year ("current sophomores", "rising juniors"): undergraduate, or high school
    where it says so; "must be a freshman" also narrows what other sentences state;
  * it calls applicants "graduates of ..." (a degree finished: graduate);
  * it is an advert, a list of several awards, a rule for one subset ("If you are ..."), an aspiration
    ("interest in postgraduate studies") or is about people the awardee teaches: it proves nothing there.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from core import audience, fact_quotes, levels, name_match, page_sections, page_subject

TITLE, QUOTE, CONFIRMED, CONFLICT, UNPROVEN, NONE = "title", "quote", "confirmed", "conflict", "unproven", "none"

# The served vocabulary (``pipeline.rowshape``), and each value in the ``core.levels`` vocabulary.
ORDER = ("high_school", "undergrad", "grad", "postdoc", "early_career")
_SERVED = {levels.HIGH_SCHOOL: "high_school", levels.UNDERGRAD: "undergrad", levels.GRAD: "grad",
           levels.PHD: "grad", levels.POSTDOC: "postdoc", levels.EARLY: "early_career"}
STORED = {"high_school": levels.HIGH_SCHOOL, "undergrad": levels.UNDERGRAD, "grad": levels.GRAD,
          "postdoc": levels.POSTDOC, "early_career": levels.EARLY}


class Judgement(NamedTuple):
    state: str
    levels: List[str]
    quote: Optional[str] = None  # the words that prove them


_I = re.I

# --------------------------------------------------------------------------- what a sentence does not say
_ADVERT = re.compile(r"\bapply\s+now\b|\bonline\s+application\b", _I)
# "Fellowships and grants for postdocs and early career chemists": a list of several awards.
_AWARD_LIST = re.compile(r"^\W*(?:our\s+)?(?:[\w-]+\s+){0,2}(?:fellowships|grants|awards|scholarships)\s*(?:,|and|&)\s*"
                         r"(?:fellowships|grants|awards|scholarships)\s+for\b", _I)
_SUBSET = re.compile(r"^\W*if\s+you(?:\s+are|['’]re)\b(?!.*\b(?:welcome|eligible\s+to\s+apply|(?:can|may)\s+apply|"
                     r"encouraged\s+to\s+apply))", _I)
_ASPIRATION = re.compile(r"\b(?:potential|interest(?:ed)?|intention|ambition|motivation)\b[^.;]{0,30}?\b(?:in|of|to)\s+"
                         r"(?:(?:undertaking|pursuing|pursue|continu\w+|further)\b|(?=(?:post-?)?graduate\s+stud|doctoral\s+stud))"
                         r".*|\b(?:guidance|help|support|preparation|prepar\w+)\b[^.;]{0,40}?\bapply(?:ing)?\s+(?:to|for)\s+"
                         r"(?:ph\.?\s?d|graduate|doctoral|medical)\b.*", _I)  # to the sentence's end: "... (M.Sc. or Ph.D.)"
# The people an awardee teaches: "asked to give 20 hours of tutoring to bachelor's or master's students".
_TAUGHT = re.compile(r"\b(?:tutoring|teaching|mentoring|supervising|supervision)\s+(?:(?:to|for|of)\s+)?[^.;,]*?\bstudents?\b", _I)

# A job's title, not a student: "Post Graduate Teacher (PGT)".
_JOB_TITLE = re.compile(r"\b(?:(?:trained\s+)?(?:post[- ]?)?graduate\s+(?:teacher|assistant\s+professor|apprentice))s?\b", _I)
# "Applicants must be beyond high school level": past it, not in it.
_PAST_SCHOOL = re.compile(r"\b(?:beyond|above|past)\s+(?:the\s+)?high[- ]school(?:\s+level)?\b", _I)
_PRE_AND_POST_DOC = re.compile(r"\bpre-?\s*(?:/|and|or|&)\s*post-?\s?doc", _I)
_CLASS_FIELD = re.compile(r"\bclass(?:\s+(?:year|level|standing))?\s*:\s*(?:sophomore|junior|senior|freshman)\b", _I)
# A sentence that sets a rule or addresses an applicant; needed where nothing was stored to begin with. A list item
# may open with the rule ("Be an incoming freshman", "1) Full-time undergraduate majoring in ...").
_RULE = re.compile(r"^\W*(?:[\w-]+\s+){0,2}?high[- ]school\s+seniors\b|\b(?:must|should|require[sd]?|welcome|you\s+(?:have|are|hold|will)|(?:student|study|degree)\s+level|"
                   r"level\s+of\s+study|majoring\s+in)\b|^\W*(?:\d{1,2}[).]\s*)?be\s+an?\b|"
                   r"\b(?:offers?|awards?)\b[^.;]{0,60}?\b(?:placements?|internships?|fellowships?|scholarships?)\b[^.;]{0,40}?"
                   r"\bto\s+(?:[\w'’-]+\s+){0,3}?(?:undergraduate|graduate|master|ph\.?d|doctoral)", _I)

# A description sentence whose subject is the programme itself, naming whom it is for.
_FOR_WHOM = re.compile(r"\b(?:scholarships?|fellowships?|grants?|awards?|programmes?|programs?|internships?|bursar(?:y|ies))\b"
                       r"[^.;]{0,60}?\b(?:support\w*|for|open\s+to|available\s+to|awarded\s+to|helps?|enables?)\b", _I)
# Somebody's job, not an applicant: "Associate Dean for Undergraduate Affairs".
_OFFICE = re.compile(r"\b(?:dean|director|chair|coordinator|office|professor)\s+(?:for|of)\s+(?:under)?graduate\s+\w+", _I)

# --------------------------------------------------------------------------- degrees already held
_HAS = (r"(?:hold|holds|holding|held|possess(?:es|ing)?|have|has|having|completed|earned|obtained|received|"
        r"been\s+awarded)\s+(?:already\s+|successfully\s+)?(?:at\s+least\s+)?(?:(?:an?|their|your|the)\s+)?"
        r"(?:(?:recogni[sz]ed|good|relevant|first[- ]class|four[- ]year|university|conferred)\s+){0,2}")
_HELD_FIRST = re.compile(
    r"\b" + _HAS + r"(?:bachelor(?:['’]?s)?|hono(?:u)?rs|undergraduate)(?:\s+\(?hono(?:u)?rs\)?)?\s+degree\b|"
    r"\bwith\s+(?:(?:an?|[\w-]+)\s+){0,2}?bachelor(?:['’]?s)?\s+degrees?\b|"
    r"\bbachelor(?:['’]?s)?\s+(?:degree\s+)?holders?\b|\bholders?\s+of\s+(?:an?\s+)?bachelor(?:['’]?s)?(?:\s+degree)?", _I)
_DOCTORATE = r"(?:ph\.?\s?d\b\.?|d\.?phil\b|doctorate\b|doctoral\s+degree\b)"
_HELD_DOCTORATE = re.compile(r"\b" + _HAS + _DOCTORATE + r"(?!\s+(?:students?|candidates?))|"
                             r"\bph\.?\s?d\.?\s+(?:holders?|graduates?|recipients?)\b|\bholders?\s+of\s+(?:an?\s+)?" + _DOCTORATE, _I)

# --------------------------------------------------------------------------- where someone is in their studies
_YEARS_STUDIED = re.compile(
    r"\b(?:completed|completion\s+of|have|has|at\s+least)\s+(?:(?:at\s+least|a\s+minimum\s+of)\s+)?"
    r"(?:one|two|three|[1-3]|the\s+first|their\s+first|a)\s+(?:full\s+)?(?:years?|semesters?)\s+(?:of\s+)?"
    r"(?:full[- ]time\s+)?(?:undergraduate|university|college|a\s+bachelor|a\s+first\s+degree)", _I)
_YEAR_NAME = r"(?:freshm[ae]n|sophomores?|juniors?|seniors?)"
_NOT_A_CLASS = r"(?!\s+(?:researchers?|scientists?|faculty|fellows?|professionals?|members?|staff|scholars?|level\s+positions?))"
_CLASS_YEAR = re.compile(
    r"(?:\b(?:rising|current(?:ly)?(?:\s+an?)?|be(?:ing)?\s+an?|incoming|graduating|college|university)\s+"
    r"(?:(?:college|university|high[- ]school)\s+)?" + _YEAR_NAME + r"\b|"
    r"\b(?:sophomores?|juniors?)\s*(?:,|and|or|&|/)\s*(?:juniors?|seniors?)\b|"
    r"\b(?:freshm[ae]n|sophomores?)\b)" + _NOT_A_CLASS, _I)
_HIGH = re.compile(r"\b(?:high|secondary)[- ]school|\bgrades?\s+(?:9|10|11|12)\b|\bk-?12\b", _I)
_COLLEGE = re.compile(r"\b(?:college|universit\w+|undergrad\w*|major\w*|degree|semester|credits?|four[- ]year|"
                      r"full[- ]time|graduate\s+(?:school|stud\w+|programs?))\b", _I)
_ONLY_CLASS = re.compile(r"\b(?:must\s+be|only|open\s+only\s+to|restricted\s+to|limited\s+to)\s+(?:(?:an?|current|incoming)\s+)*"
                         r"(?:(?:college|high[- ]school|university)\s+)?(?:" + _YEAR_NAME +
                         r"|first[- ]year\s+(?:undergraduates?|college\s+students?))\b" + _NOT_A_CLASS, _I)
_GRADUATES_OF = re.compile(
    r"\b(?:open\s+to|must\s+be|to\s+be|applicants?\s+(?:are|should\s+be)|candidates?\s+(?:are|should\s+be)|available\s+to)\s+"
    r"(?:(?:an?|all)\s+)?(?:(?:indian|university|college)\s+)?graduates?\b(?=\s+(?:of|from|with|in|who|holding)\b)", _I)
# Applicants "A or B" where one half names no level: none is the programme's level.
_OPEN_HALF = re.compile(
    r"\bor\s+(?:(?:a|any)\s+)?(?:past|former|previous)\s+graduates?\b|\bor\s+just\s+pursuing\b|"
    r"\bdegree[- ]seeking\b[^.;]{0,30}?\bor\s+individuals\b|"
    r"(?:seniors?|students?|graduates?)\b[^.;]{0,40}?(?:,|\bor\b|\band\b)\s*(?:[\w-]+\s+){0,2}?adult\s+learners?\b", _I)
# One group's paperwork or closing day: it names that group, not who may apply.
_GROUP_STEP = re.compile(r"\btranscripts?\s+must\b|\bmust\s+apply\s+by\s+the\b[^.;]{0,30}?\bdeadline\b", _I)
# A "Type of Student" field: every kind of applicant the programme takes, as a comma list.
_STUDENT_TYPES = re.compile(r"\bType of Student\b\s*[.:]*\s*(?P<value>[^.\n]{3,200})")


def student_types(page: str) -> Optional[Tuple[Set[str], str]]:
    """``(levels, quote)`` of the page's "Type of Student" field, None without one. A kind that names no
    level leaves the programme with none."""
    found = _STUDENT_TYPES.search(page)
    if not found:
        return None
    proven = [of_sentence(kind).all for kind in found.group("value").split(",")]
    return (set().union(*proven) if all(proven) else set()), found.group(0)


# A labelled field whose value is who studies: the label stands directly before it. "Eligibility:" only when
# the value begins with the level.
_LEVEL_FIELD = re.compile(
    r"(?:^|[.\n]\s*)(?P<label>(?:educational\s+status|education\s+level|year\s+in\s+school|class\s+level)\s*:|"
    r"eligibility\s*:(?=\s*(?:(?:current|currently|enrolled)\s+)*(?:under|post)?(?:graduate|doctoral|ph\.?d|postdoc|"
    r"high[- ]school|master)))\s*(?P<value>[^.\n]{3,200})", re.I)


def field_levels(page: str) -> Tuple[List[str], Optional[str]]:
    """``(levels, quote)`` of the page's labelled level fields ("Type of Student", "Level of study:",
    "Educational Status:"), in the stored vocabulary; fields that disagree name none."""
    text = fact_quotes.normalise(page)
    found = {}
    types = student_types(text)
    if types is not None:
        found[tuple(STORED[lv] for lv in _ordered(types[0]))] = types[1]
    boxed, box_quote = levels.boxed(text)
    if boxed:
        found[tuple(boxed)] = box_quote
    for field in _LEVEL_FIELD.finditer(text):
        proven = of_sentence(field.group("value")).all
        found.setdefault(tuple(STORED[lv] for lv in _ordered(proven)), field.group(0).lstrip(". \n"))
    if len(found) != 1:
        return [], None
    named_levels, quote = next(iter(found.items()))
    return (list(named_levels), quote) if named_levels else ([], None)


def title_levels(name: object) -> List[str]:
    """The levels a programme's own title states for all its applicants, in the stored vocabulary."""
    proven = of_title(name)
    if not proven or proven == {"early_career"} or _AND_STUDENTS.search(str(name)):
        return []
    return [STORED[lv] for lv in _ordered(proven)]


# "Graduates must be enrolled in 6 semester hours": students now, not people who finished a degree.
_GRADUATES_ENROLLED = re.compile(r"^\W*graduates?\s+must\s+be\s+enrolled\s+in\s+(?:at\s+least\s+)?\d+\s+"
                                 r"(?:(?:semester|credit|quarter)\s+)?(?:hours?|credits?)\b", _I)
# A freshman who is new to the place is a college one, unless the sentence says high school.
_NEW_FRESHMAN = re.compile(r"\b(?:incoming|new|entering)\s+freshm[ae]n\b", _I)
_CLASS_LEVEL_STUDENT = re.compile(r"\b(?:junior|senior)[- ]level\s+(?:college\s+|university\s+)?students?\b", _I)
# "students in good standing in a counseling graduate program": studying in it now.
_IN_GRADUATE_PROGRAM = re.compile(r"\bstudents?\b[^.;]{0,40}?\bin\s+(?:a|an|the)\s+(?:[\w-]+\s+){0,2}graduate\s+program", _I)
# Indian degrees by their letters, only beside "students": "Final year students of B.E., M.Tech and MCA".
_STUDENTS_OF = re.compile(r"\bstudents?\s+(?:of|pursuing)\s+(?:[BM]\.\s?[A-Z]|[BM]Tech|MBA\b|MCA\b)")
_BACHELOR_LETTERS = re.compile(r"\bB\.\s?(?:E\b|Tech\b|Sc\b|Arch\b)|\bB\.?Tech\b")
_MASTER_LETTERS = re.compile(r"\bM\.\s?(?:E\b|Tech\b|Sc\b)|\bM\.?Tech\b|\bMBA\b|\bMCA\b")
# Degrees named without a level word: "a BE(Hons) student", "a full-time bachelor or master at ...".
_UNDERGRAD_DEGREE = re.compile(r"\bBE\s?\(Hons\)|\bBEng\b")
_BACHELOR_OR_MASTER = re.compile(r"\bbachelor(?:['’]?s)?\s+or\s+(?:an?\s+)?master(?:['’]?s)?\b", _I)
_LEAVING_SCHOOL = re.compile(r"\bgraduating\s+(?:from\s+)?(?:an?\s+)?high[- ]school\b", _I)
# "Undergraduates should be within two years of completing a degree": before finishing, not after.
_BEFORE_FINISHING = re.compile(r"\bwithin\s+\w+\s+years?\s+of\s+completing\b", _I)
# A school programme that says so in other words (middle school, teenagers).
_SCHOOL_AGE = re.compile(r"\bmiddle[- ]school|\bteen(?:s|agers?)\b|\bgrades?\s+(?:6|7|8)\b", _I)


def _split(text: object) -> List[str]:
    """Sentences; the items of a list joined by "; " (each starting with a capital) are sentences too."""
    return [s for s in re.split(r"(?<=[.!?])(?<![\s/(.][A-Za-z]\.)\s+(?=[\"'“(]?[A-Z])|\s*;\s+(?=[\"'“(]?[A-Z0-9])|"
                                r"\s*[|\n]\s*", str(text or "")) if s.strip()]


class Proof(NamedTuple):
    named: Set[str]  # levels the sentence's own level words name
    derived: Set[str]  # levels it implies in other words (a degree held, a class year, years studied)

    @property
    def all(self) -> Set[str]:
        return self.named | self.derived


def of_sentence(sentence: object) -> Proof:
    """The served levels one sentence of a programme's own text proves."""
    text = written = fact_quotes.normalise(sentence)
    if (not text or _ADVERT.search(text) or _AWARD_LIST.search(text) or _SUBSET.search(text)
            or _GROUP_STEP.search(text) or _OPEN_HALF.search(text) or fact_quotes.not_an_entry_rule(text)):
        return Proof(set(), set())
    text = _JOB_TITLE.sub(" ", text)
    text = _PAST_SCHOOL.sub(" ", _OFFICE.sub(" ", _TAUGHT.sub(" ", _ASPIRATION.sub(" ", text))))
    box, _quote = levels.boxed(text)
    named = {_SERVED[lv] for lv in set(levels.named(text)) | set(box)}
    derived: Set[str] = set()
    if levels._NEGATED.search(levels._NOT_A_NEGATION.sub(" ", text)):
        # ``named`` judges the clauses; nothing more is read from a sentence that refuses someone.
        return Proof(named, derived)
    if _BEFORE_FINISHING.search(text) and "undergrad" in named:
        named.discard("early_career")
    held = bool(_HELD_FIRST.search(text))
    if held:
        if "undergrad" not in {_SERVED[lv] for lv in levels.named(_HELD_FIRST.sub(" ", text))}:
            named.discard("undergrad")
        if not named & {"early_career", "postdoc"}:
            derived.add("grad")
    if _HELD_DOCTORATE.search(text):
        derived.add("postdoc")
    if _YEARS_STUDIED.search(text):
        derived.add("undergrad")
    if _CLASS_YEAR.search(text):
        if _HIGH.search(text):
            derived.add("high_school")
        elif _COLLEGE.search(written):
            derived.add("undergrad")
    if _NEW_FRESHMAN.search(text) and not _HIGH.search(text):
        derived.add("undergrad")
    if _CLASS_LEVEL_STUDENT.search(text) and not _HIGH.search(text):
        derived.add("undergrad")
    if _IN_GRADUATE_PROGRAM.search(text):
        derived.add("grad")
    if _STUDENTS_OF.search(text):
        if _BACHELOR_LETTERS.search(text):
            derived.add("undergrad")
        if _MASTER_LETTERS.search(text):
            derived.add("grad")
    if _GRADUATES_OF.search(text) and not _HIGH.search(text):
        derived.add("grad")
    if _GRADUATES_ENROLLED.search(text):
        derived.add("grad")
    if _PRE_AND_POST_DOC.search(text):
        derived.add("grad")
    if _CLASS_FIELD.search(text):
        derived.add("undergrad")
    if not held:
        if _UNDERGRAD_DEGREE.search(text) and "grad" not in named:
            named.add("undergrad")
        if _BACHELOR_OR_MASTER.search(text):
            named |= {"undergrad", "grad"}
    if _LEAVING_SCHOOL.search(text):
        named.add("high_school")
    if _SCHOOL_AGE.search(text) and levels._APPLICANT.search(text) and not audience.COLLEGE.search(text):
        named.add("high_school")
    return Proof(named, derived)


# --------------------------------------------------------------------------- the name
_POST_PHD = re.compile(r"\bpost[- ]?ph\.?\s?d\b", _I)
_POSTDOC_NAME = re.compile(r"\bpost[- ]?(?:docs?\b|doctoral|ph\.?\s?d)|\bsociety\s+of\s+fellows\b", _I)
_PHD_NAME = re.compile(r"(?<!post )(?<!post-)\b(?:ph\.?\s?d\b|doctoral\b)|\bjunior\s+research\s+fellow", _I)
_DUAL = re.compile(r"\bm\.?d\.?\s*[-–—/]\s*ph\.?\s?d\b", _I)
_BACHELOR_OF = re.compile(r"\bbachelor\s+of\b", _I)
# "Postdoc and Student Fellowships": students of a level the name does not say.
_AND_STUDENTS = re.compile(r"(?:\band|&|/|\bor)\s+students?\b|\bstudents?\s+(?:and|or|&)\s", _I)
_BOTH = re.compile(r"\b(?:ph\.?\s?d|doctoral)\b[^,;:()]{0,20}?(?:and|&|/|or)\s*post[- ]?doc", _I)


def of_title(name: object) -> Set[str]:
    """The served levels a programme's name states plainly."""
    text = fact_quotes.normalise(name)
    if not text:
        return set()
    bare = _DUAL.sub(" ", _POST_PHD.sub("postdoctoral", text))
    found = {_SERVED[lv] for lv in levels.of_name(bare)}
    if _BACHELOR_OF.search(bare):
        found.add("undergrad")
    if audience.SCHOOL_TITLE.search(bare) or _HIGH.search(bare):
        found.add("high_school")
    elif _CLASS_YEAR.search(bare):
        found.add("undergrad")
    if _POSTDOC_NAME.search(bare):
        found.add("postdoc")
        if _BOTH.search(bare):
            found.add("grad")
    elif _PHD_NAME.search(bare):
        found.add("grad")
    return found


# --------------------------------------------------------------------------- one row
def _evidence_quote(row: Dict[str, Any], key: str) -> str:
    evidence = row.get("official_evidence")
    item = evidence.get(key) if isinstance(evidence, dict) else None
    return str(item.get("quote") or "") if isinstance(item, dict) else ""


def _ordered(found: Set[str]) -> List[str]:
    return [lv for lv in ORDER if lv in found]


def judge(row: Dict[str, Any], title: object = None, claimed: Optional[List[str]] = None,
          experience: Optional[str] = None) -> Judgement:
    """The served levels of one row. ``claimed``: the stored levels in the served vocabulary;
    ``experience``: the row's official experienced-only sentence (``core.audience``)."""
    names = [n for n in (title, row.get("programme_name")) if n]
    if row.get("fact_policy") == "strong":
        # core.strong_facts: the title, or the labelled field kept as the level's quote; never a loose sentence. A list's item is read as under its heading.
        for name in names:
            if title_levels(name):
                return Judgement(TITLE, _ordered(of_title(name)), str(name))
        field = (row.get("official_evidence") or {}).get("level") or {}
        quoted, stated = str(field.get("quote") or ""), []
        if field.get("basis") == "field":
            stated = field_levels(quoted)[0]
        elif field.get("basis") == "list" and quoted:
            stated = (read_listed([quoted]) or ([], None))[0]
        served = _ordered({_SERVED[lv] for lv in stated if lv in _SERVED})
        return Judgement(QUOTE, served, field.get("quote")) if served else Judgement(NONE, [], None)
    named: Set[str] = set()
    for name in names:
        named |= of_title(name)
    name_quote = next((str(n) for n in names if of_title(n)), None)
    partial = named == {"early_career"} or any(_AND_STUDENTS.search(str(n)) for n in names)
    if named and not partial:
        return Judgement(TITLE, _ordered(named), name_quote)

    if any(_OPEN_HALF.search(str(t or "")) for t in (_evidence_quote(row, "level"),
                                                     _evidence_quote(row, "eligibility"), row.get("eligibility"))):
        return Judgement(UNPROVEN if claimed else NONE, [], None)
    stated = set(claimed or ())
    words: Set[str] = set()
    implied: Set[str] = set()
    quote, only = None, set()
    level_quote = _evidence_quote(row, "level")
    if any(fact_quotes.normalise(level_quote).casefold() == fact_quotes.normalise(n).casefold() for n in names):
        level_quote = ""  # the name itself, judged above
    for text in (level_quote, _evidence_quote(row, "eligibility"), row.get("eligibility"), experience):
        for sentence in _split(text):
            if not stated and not (levels._APPLICANT.search(sentence) or _RULE.search(sentence)):
                continue
            proof = of_sentence(sentence)
            if _ONLY_CLASS.search(sentence) and proof.all and not proof.all & {"grad", "postdoc"}:
                only |= proof.all
            if proof.all - words - implied:
                quote = quote or sentence
            words |= proof.named
            implied |= proof.derived
    if level_quote and levels._REU.search(level_quote):
        words.add("undergrad")
        quote = quote or level_quote
    if not words | implied and experience and audience.experience_family(experience) == audience.DOCTORATE:
        implied.add("postdoc")
        quote = experience
    # The level words beside the stored levels: a sentence may also name a level in passing, so it corrects the
    # stored claim where the two agree or wholly disagree, and never adds to it. What the words imply is added.
    found = ((words & stated) or words) | implied
    if only:
        found &= only

    backing: Set[str] = set()
    backing_quote = None
    for sentence in _split(row.get("description")):
        if levels._APPLICANT.search(sentence) or _FOR_WHOM.search(sentence):
            backed = of_sentence(sentence).all & stated
            if backed:
                backing |= backed
                backing_quote = backing_quote or sentence
    if found:
        # The sentences name only other levels than the stored one, and the description still says the stored
        # one: the programme's own words disagree, so neither is served.
        if stated and not found & stated and backing and not implied and not named:
            return Judgement(CONFLICT, [], None)
        return Judgement(QUOTE, _ordered(found | named), quote)
    found, quote = backing, backing_quote
    if found:
        return Judgement(CONFIRMED, _ordered(found | named), quote)
    if named:
        return Judgement(TITLE, _ordered(named), name_quote)
    return Judgement(UNPROVEN if stated else NONE, [], None)


# --------------------------------------------------------------------------- reading a page
# A heading over a list of who may apply: a short item under it is a rule with no applicant word of its own.
_HEADING = re.compile(r"^(?:eligibility(?:\s+(?:criteria|requirements))?|who\s+(?:can|may|should)\s+apply|who\s+is\s+eligible|"
                      r"(?:entry\s+|applicant\s+)?requirements)\W{0,3}$", _I)
_HEADING_REACH = 6  # sentences under a heading that still belong to it


# A sentence that introduces a list of who may apply ("We award scholarships to students who:").
_LIST_INTRO = re.compile(r"\b(?:eligib\w*|appl(?:y|icants?)|must|who|requirements?|students?|candidates?)\b[^.]*:\s*\.?$", _I)
# Items of an either-or list: one alone states only part of who may apply.
_ALTERNATIVES = re.compile(r"\b(?:one|any|either)\s+of\s+the\s+following\b[^.]*:\s*\.?$", _I)
# A piece cut after a degree's initial: "Any B.E./B." + "Tech students".
_CUT_AT_INITIAL = re.compile(r"(?:^|[\s/(.])[A-Za-z]\.$")


def _sentences_of(page: str) -> List[str]:
    out: List[str] = []
    pieces = list(fact_quotes.sentences(page))
    for piece, following in zip(pieces, pieces[1:] + [""]):
        # Cut by a link or bold word (the next piece goes on in lower case), unless it introduces a list.
        if following[:1].islower() and not _LIST_INTRO.search(piece) and not piece.rstrip().endswith(("..", ";.", ";")):
            continue
        if out and _CUT_AT_INITIAL.search(out[-1]) and "{} {}".format(out[-1], piece) in page:
            out[-1] = "{} {}".format(out[-1], piece)
        else:
            out.append(piece)
    return out


def _candidates(page: str):
    """(position, rank, sentence): complete sentences that are about who applies; the rank is higher for an
    eligibility statement, then for an item under an eligibility heading or a list introduction. Such an item
    may start in lower case, as a list item does."""
    under = either = 0
    for position, sentence in enumerate(_sentences_of(page)):
        if _HEADING.match(sentence):
            under, either = _HEADING_REACH, 0
            continue
        if _ALTERNATIVES.search(sentence):
            either, under = _HEADING_REACH, 0
            continue
        if either:
            either -= 1
            continue
        listed, under = under > 0, max(0, under - 1)
        intro = bool(_LIST_INTRO.search(sentence))
        if intro:
            under = _HEADING_REACH
        item = sentence[:1].upper() + sentence[1:] if listed else sentence
        if listed:
            item = re.sub(r"(?:\s*[;,.]+\s*(?:and|or)?)+\s*[;,.]*$", ".", item)  # "...degree; and."
        if intro:
            item = item.rstrip(" .:") + "."  # the introduction itself may name the level in full
        if (fact_quotes.is_fragment(item) or sentence.endswith("?") or fact_quotes._not_a_rule(sentence)
                or fact_quotes._ELIG_OTHER.search(sentence) or levels._BIOGRAPHY.search(sentence)):
            continue
        if fact_quotes.eligibility_ok(sentence):
            yield position, 2, sentence
        elif listed:
            yield position, 1, sentence
        elif levels._APPLICANT.search(sentence) or _RULE.search(sentence) or _CLASS_FIELD.search(sentence):
            yield position, 0, sentence


def _elsewhere(html: str, quote: str, name: object, org: object) -> bool:
    """The sentence belongs to another award or to one partner country's section of the page."""
    return bool(audience._other_programme(quote, name)) or bool(html) and bool(
        page_sections.other_award_section(html, quote, name, org) or page_sections.section_country(html, quote))


# A named award, as a list of awards writes each one: "Art Jess Scholarship Fund".
_AWARD_NAME = re.compile(r"\b(?:(?:[A-Z]\.|[A-Z][\w'’&-]*)\s+){2,7}(?:Scholarship|Fellowship|Bursary|Fund|Award)\b")
_MANY_AWARDS = 8


def lists_awards(text: object, name: object = None, org: object = None) -> bool:
    """The page lists many awards whose applicant sentences name different levels, with no sentence naming
    them all (a common rule), and this programme is not one of those awards: no level, and no one award's
    rule, is the page's."""
    page = fact_quotes.normalise(text)
    if fact_quotes.one_application_for_many(page):
        return True
    named = [p for p in (of_sentence(s).all for _at, _rank, s in _candidates(page)) if p]
    if not named or set().union(*named) in named:
        return False
    awards = {" ".join(m.group(0).split()).casefold() for m in _AWARD_NAME.finditer(page)}
    if len(awards) < _MANY_AWARDS:
        return False
    title = " ".join(str(name or "").split()).casefold()
    if any(a in title for a in awards):
        return False
    own = set(page_subject.name_words(name)) - set(name_match.tokens(org))
    return not own or not any(own <= set(name_match.tokens(a)) for a in awards)


# Two sentences of one rule are joined only when the passage that holds both is this short.
_PASSAGE = 400


def _passage(page: str, first: str, second: str) -> Optional[str]:
    """The page's own words from ``first`` to the end of ``second``, else None."""
    start = page.find(first.rstrip("."))
    end = page.find(second.rstrip("."), start + 1) if start >= 0 else -1
    if end < 0 or end + len(second) - start > _PASSAGE:
        return None
    return page[start:end + len(second.rstrip("."))] + "."


def _widened(page: str, best: tuple, rank: int, position: int, found: list) -> tuple:
    """Every level the page names for applicants is kept: a sentence naming all of the best one's levels
    and more replaces it; else an eligibility sentence beside it (one sentence between at most), naming other levels, joins it."""
    wider = [(len(p), r, -at, p, s) for at, r, p, s in found if p > best[0]]
    if wider:
        top = max(wider, key=lambda w: w[:3])
        return top[3], top[4]
    if rank:
        for at, other_rank, proven, sentence in found:
            if abs(at - position) <= 2 and other_rank and not proven <= best[0]:
                quote = _passage(page, *((sentence, best[1]) if at < position else (best[1], sentence)))
                if quote:
                    return best[0] | proven, quote
    return best


def read_page(text: object, name: object = None, html: str = "", org: object = None):
    """``(levels, quote)`` for one official page, in the stored (``core.levels``) vocabulary: the page's one
    level-of-study box, else its best sentence about applicants, else the programme's name where the page writes
    it out. The same ``of_sentence`` proves a level here and at serving; with no proof, ``([], None)``."""
    page = fact_quotes.normalise(text)
    types = student_types(page)
    if types is not None:
        return ([STORED[lv] for lv in _ordered(types[0])], types[1]) if types[0] else ([], None)
    if any(_OPEN_HALF.search(s) for _at, _rank, s in _candidates(page)):
        return [], None
    best, best_key, found = None, None, []
    for position, rank, sentence in _candidates(page):
        proven = of_sentence(sentence).all
        if not proven or _elsewhere(html, sentence, name, org):
            continue
        found.append((position, rank, proven, sentence))
        if not best_key or (rank, len(proven), -position) > best_key:
            best, best_key = (proven, sentence), (rank, len(proven), -position)
    listed = lists_awards(page, name, org)
    if listed:
        best = None
    elif best:
        best = _widened(page, best, best_key[0], -best_key[2], found)
    boxes, box_quote = levels.boxed(page)
    if boxes and not listed and not _elsewhere(html, box_quote, name, org):
        best = ({_SERVED[lv] for lv in boxes}, box_quote)
    written = levels.name_quote(page, name)
    named = of_title(written)
    if named and (not best or not named & best[0]):
        best = (named, written)
    plain = of_title(name)
    if best and plain and not plain & best[0] and not _AND_STUDENTS.search(str(name)):
        return [], None  # a sentence never overrules what the name states plainly; serving judges the name
    if not best:
        reu = levels._REU.search(page)
        best = ({"undergrad"}, reu.group(0)) if reu else None
    if not best:
        return [], None
    # The sentence's own words where they are stored values ("phd"); the served word's stored form otherwise.
    stored = [lv for lv in levels.named(best[1]) if _SERVED.get(lv) in best[0]]
    stored += [STORED[lv] for lv in _ordered(best[0] - {_SERVED.get(lv) for lv in stored})]
    return stored, best[1]


def read_listed(items: List[str], name: object = None, org: object = None, page: object = None):
    """``read_page`` over the page's own list of entry conditions (``core.eligibility_list``), each item its
    own sentence under an eligibility heading: ``(levels, quote)``, ``([], None)`` when the list is in doubt
    (one item opens it to people of no level), None when it names no level, or the page has its own "Type of
    Student" box, and the page is to be read."""
    if student_types(fact_quotes.normalise(page)) is not None:
        return None
    lines = ["{}.".format(item.rstrip(".")) for item in items]
    if any(_OPEN_HALF.search(line) for line in lines):
        return [], None
    levels_found, quote = read_page("\n".join(["Eligibility."] + lines), name, "", org)
    quote = (quote or "").rstrip(".")
    # A quote must be one item's own words.
    if not levels_found or not any(quote in item for item in items):
        return None
    return levels_found, quote


# --------------------------------------------------------------------------- a stored row with no proof
def unproven(row: Dict[str, Any]) -> bool:
    """The row stores a level that none of its own words prove: its page is worth reading again."""
    stored = row.get("levels")
    claimed = {_SERVED.get(str(v).strip().lower(), "postdoc" if "postdoc" in str(v).lower() else None)
               for v in (stored if isinstance(stored, list) else [stored]) if v}
    claimed.discard(None)
    return bool(claimed) and judge(row, row.get("programme_name"), sorted(claimed), audience.experience_quote(row)).state == UNPROVEN


_AUDIENCE_LEVEL = {audience.SCHOOL: "high_school", audience.POSTDOC: "postdoc"}


def implied_by(kind: object) -> Set[str]:
    """The level a ``school`` or ``postdoc`` audience claims."""
    return {_AUDIENCE_LEVEL[kind]} if kind in _AUDIENCE_LEVEL else set()


def audience_kind(kind: str, served: List[str]) -> str:
    """A served ``school`` or ``postdoc`` audience rests on the proven level; without it the programme is a
    ``student`` one when a study level is proven, else ``unknown``."""
    needs = _AUDIENCE_LEVEL.get(kind)
    if not needs or needs in served:
        return kind
    return audience.STUDENT if set(served) - {"postdoc"} else audience.UNKNOWN


_WOMEN_NAME = re.compile(r"\b(?:wom[ae]n(?:['’]s)?|girls?|female)\b", _I)
_WOMEN_ONLY = re.compile(r"\b(?:wom[ae]n|female|girls?)\b", _I)


def women_proven(row: Dict[str, Any], title: object = None) -> bool:
    """A stored "women" limit rests on the name, a hand verification or a sentence that is not about another
    named award."""
    if row.get("verification_basis") or row.get("manually_verified"):
        return True
    if any(_WOMEN_NAME.search(str(n or "")) for n in (title, row.get("programme_name"))):
        return True
    texts = [_evidence_quote(row, "gender"), _evidence_quote(row, "eligibility"), row.get("eligibility"),
             row.get("description")]
    own = title or row.get("programme_name")
    return any(_WOMEN_ONLY.search(s) and not audience._other_programme(s, own) for t in texts for s in _split(t))
