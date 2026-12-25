"""Applicant study levels an official page states, with the sentence that states them (pure).

A programme's ``levels`` say who may apply: still at school, an undergraduate, a graduate
(master's or PhD) student, a postdoc, or early in a career. A level is kept only when one
sentence of the official page names it ABOUT THE APPLICANT; that sentence is the level's
evidence quote. Unknown stays unknown: no level is ever inferred from the organiser, the
category or a word that names someone else.

* ``named(sentence)`` -- the levels one sentence names about its applicants. A mention does
  not count when its clause is negated ("not open to undergraduates", "PhD students are not
  eligible", "except PhD students"), when it is about other people ("mentored by PhD
  researchers", "work alongside graduate students", "graduate student mentors"), or when it
  is a past qualification ("must hold a bachelor's degree", "passed Class 12", "PhD holders").
  A bare "graduate(s)" is a person who finished a degree, never a graduate student; "high
  school graduates" and "a graduate of" are not levels.
* ``statement(text)`` -- ``(levels, quote)`` for the page sentence that best states the
  applicants' level, else ``([], None)``. Candidates are complete sentences (``fact_quotes``
  rules: 6-60 words, no fragment, no pointer or first-person story) that are about applying:
  an eligibility statement (``fact_quotes.eligibility_ok``), the item under an eligibility
  heading, or a sentence with an applicant word (apply, eligible, open to, enrolled,
  pursuing, candidates, ...). Eligibility statements win, then the sentence naming more
  levels, then the earlier one. The quote is an exact substring of ``fact_quotes.normalise``.

Level names are the programme ``levels`` vocabulary: ``high school``, ``undergraduate``,
``graduate``, ``phd``, ``postdoc``, ``early-career`` (``pipeline.rowshape._one_level`` maps
them to the served values).
"""
from __future__ import annotations

import re
from typing import Iterator, List, Optional, Tuple

from core import fact_quotes

HIGH_SCHOOL = "high school"
UNDERGRAD = "undergraduate"
GRAD = "graduate"
PHD = "phd"
POSTDOC = "postdoc"
EARLY = "early-career"
ORDER = (HIGH_SCHOOL, UNDERGRAD, GRAD, PHD, POSTDOC, EARLY)

_I = re.I
_CLASS_NUM = r"(?:9|10|11|12|ix|x|xi|xii)"
# Each level: patterns whose match is one mention. Case-sensitive patterns carry their own flags.
# "bachelors and masters students", "Bachelor/Master degree": a level word paired with another level
# word before the noun.
_PAIR = (r"\b{}\b(?=\s*(?:,|/|and|or|&)\s*(?:[\w'’-]+\s+){{0,2}}?(?:masters?|bachelors?|doctoral|ph\.?d|graduate)\b"
         r"[\w'’ ]{{0,20}}\b(?:students?|degrees?|programmes?|programs?|levels?|candidates?|courses?))")
_PATTERNS = {
    HIGH_SCHOOL: [
        re.compile(r"\b(?:high|secondary|senior secondary|higher secondary)[- ]schools?\s+(?:students?|pupils?|learners?|"
                   r"juniors?|seniors?|sophomores?|freshm[ae]n|girls|boys|level|youth)\b", _I),
        re.compile(r"\bhigh[- ]schoolers\b", _I),
        # "high school, undergraduate, and graduate students"
        re.compile(r"\bhigh[- ]school\b(?=\s*(?:,|/|and|or|&)\s*(?:[\w'’-]+\s*,?\s+){0,3}?(?:undergrad\w*|college|graduate|"
                   r"university)\b[^.]{0,30}?\bstudents?\b)", _I),
        re.compile(r"\b(?:current|currently in|attending|enrolled in|studying in)\s+(?:a\s+)?(?:high|secondary)[- ]school\b", _I),
        re.compile(r"\b(?:rising|current|graduating)\s+(?:high[- ]school\s+)?(?:juniors|seniors|sophomores)\b(?=[^.]*\bhigh[- ]school)", _I),
        re.compile(r"(?<!graduate )(?<!medical )(?<!law )(?<!business )(?<!nursing )(?<!grad )\bschool(?:[- ]going)? (?:students|pupils|children|girls)\b", _I),
        re.compile(r"\bclass(?:es)?\s+(?:[1-8]|i{1,3}|iv|v|vi{1,3})(?:st|nd|rd|th)?\s*(?:-|–|to)\s*" + _CLASS_NUM + r"(?:th)?\b", _I),
        re.compile(r"\bpre-?college\s+(?:students?|level|youth)\b", _I),
        re.compile(r"\bclass(?:es)?\s+" + _CLASS_NUM + r"(?:th)?\b(?:\s*(?:-|–|to|and|&|or|,)\s*" + _CLASS_NUM + r"(?:th)?\b)*", _I),
        re.compile(r"\b(?:9|10|11|12)(?:th)?\s+(?:class|standard|std)\b", _I),
        re.compile(r"\bstandards?\s+(?:9|10|11|12|ix|x|xi|xii)\b", _I),
        re.compile(r"\bgrades?\s+(?:9|10|11|12)\b(?:\s*(?:-|–|to|and|&|or|,)\s*(?:9|10|11|12)\b)*", _I),
        re.compile(r"\b(?:9|10|11|12)th[- ]grade(?:rs)?\b", _I),
    ],
    UNDERGRAD: [
        re.compile(r"\bundergrad(?:uate)?s?\b", _I),
        re.compile(r"\bbachelors?(?:['’]s)?\s+(?:degrees?|students?|programs?|programmes?|level|courses?|studies|study|candidates?)\b", _I),
        re.compile(r"\bbachelor['’]s\b", _I),
        re.compile(r"\bbachelors?\s+students?\b", _I),
        re.compile(_PAIR.format("bachelors?"), _I),
        re.compile(r"\b(?:B\.\s?Tech|BTech|B\.\s?E\.|B\.\s?Sc\.?|BSc|B\.\s?S\.|BCA|BBA|B\.\s?Com|MBBS|B\.\s?Pharm|B\.\s?Arch|B\.\s?Des|LLB|B\.\s?Ed)(?![\w.])"),
        re.compile(r"\bUG\b"),
        re.compile(r"\b(?:baccalaureate|associate'?s?)\s+(?:degree|program|programme|students?)\b", _I),
        re.compile(r"\bcommunity college students?\b", _I),
        # "high school and college students": beside high school, college is the next level up
        re.compile(r"(?:(?<=high school and )|(?<=high school or )|(?<=high-school and )|(?<=high school & ))"
                   r"college\s+students?\b", _I),
        # "graduating from high school or in college", "high school seniors or current college students"
        re.compile(r"(?:(?<=high school or )|(?<=high school and ))(?:already\s+)?in\s+college\b", _I),
        re.compile(r"(?:(?<=seniors or )|(?<=seniors and ))(?:current\s+)?college\s+students?\b", _I),
        # "students at a 2 or 4-year college": students there now, never a college someone plans to attend
        re.compile(r"\b(?:students?|applicants?\s+(?:must|should)\s+be)\s+(?:currently\s+)?(?:at|in|attending|enrolled\s+(?:at|in))\s+"
                   r"(?:an?\s+)?(?:accredited\s+)?(?:(?:2|two)\s*(?:-\s*)?(?:or|and|/|-|to)\s*)?(?:4|four)[- ]year[- ]"
                   r"(?:colleges?|universit\w+|institutions?)\b", _I),
        # "Associate, Bachelor, Master, or Doctorate ... degree program": a list of degrees
        re.compile(r"\b(?:associate|bachelor)(?:['’]?s)?\b(?=\s*,\s*(?:(?:bachelor|master|doctora\w+|ph\.?d)(?:['’]?s)?\b"
                   r"\s*,?\s*(?:(?:or|and)\s+)?)+[^.;]{0,50}?\b(?:degrees?|programs?|programmes?|courses?)\b)", _I),
        # "final year BA students", "BA, MA or PhD students"
        re.compile(r"\bBA\b(?=(?:\s*(?:,|/|and|or|&)\s*(?:MA|MSc|PhD)\b)*\s+students?\b)"),
        re.compile(r"\b(?:freshm[ae]n|sophomores?)\b(?=[^.]*\b(?:college|university|universities|undergraduate)\b)(?![^.]*\bhigh[- ]school)", _I),
    ],
    GRAD: [
        re.compile(r"(?<!high school )(?<!high-school )\bgraduate[- ](?:students?|degrees?|studies|study|level|"
                   r"researchers?|scholars?|fellows?|applicants?|candidates?|education|coursework|programs? of study)\b", _I),
        re.compile(r"\b(?:enrolled in|attending|applying to|entering|admitted to|bound for|starting|beginning)\s+graduate school\b", _I),
        re.compile(r"\b(?:enrolled|enrolling|admitted|accepted|registered|studying|pursuing|study)\s+(?:in|into|to)?\s*"
                   r"(?:a|an|the|their|your|any)?\s*(?:[\w-]+\s+)?graduate\s+(?:degree\s+)?(?:programs?|programmes?)\b", _I),
        re.compile(r"\bundergrad(?:uate)?s?\s*(?:,|and|or|&|/)\s*(?:\w+\s+)?grad(?:uate)?s?\b", _I),
        re.compile(r"\bgraduate\s*(?:and|or|&|/)\s*(?:undergrad(?:uate)?|post-?doctoral|doctoral|phd)\b", _I),
        re.compile(r"\bgrad students?\b", _I),
        re.compile(r"\bmaster(?:['’]?s)?\b(?=\s*,\s*(?:(?:or|and)\s+)?(?:doctora\w+|ph\.?d)\b[^.;]{0,50}?"
                   r"\b(?:degrees?|programs?|programmes?|courses?)\b)", _I),
        re.compile(r"\bMA(?=\s*(?:,|/|and|or|&)\s*(?:MSc|PhD)\s+students?\b)"),
        re.compile(r"\bmasters?(?:['’]s)?\s+(?:degrees?|students?|programs?|programmes?|level|courses?|studies|study|candidates?|thesis)\b", _I),
        re.compile(r"\bmaster['’]s\b", _I),
        re.compile(r"\bmasters\s+students?\b", _I),
        re.compile(_PAIR.format("masters?"), _I),
        re.compile(r"\b(?:M\.\s?Tech|MTech|M\.\s?E\.|M\.\s?Sc\.?|MSc|MBA|M\.\s?S\.|MCA|M\.\s?Phil|MPhil|LLM|M\.\s?Pharm|M\.\s?Arch|M\.\s?Des|M\.\s?Ed)(?![\w.])"),
        # "Masters by Research or PhD students", "our PhD and MS programs"
        re.compile(r"\bmasters?\s+by\s+(?:research|coursework)\b", _I),
        re.compile(r"\bMS\b(?=\s*(?:and|or|&|/)\s*Ph\.?D)|(?:(?<=PhD and )|(?<=PhD or )|(?<=PhD/)|(?<=PhD & ))MS\b"),
        re.compile(r"\bpost[- ]?graduate(?:s|\s+(?:students?|degrees?|programs?|programmes?|courses?|studies|level|diploma))?\b", _I),
        re.compile(r"\bpostgrad\b", _I),
        re.compile(r"\bPG\b"),
    ],
    PHD: [
        re.compile(r"\bph\.?\s?d\.?s?(?![\w])", _I),
        re.compile(r"\b(?<!post)(?<!post-)doctoral\s+(?:students?|candidates?|researchers?|degrees?|studies|study|programs?|programmes?|"
                   r"level|scholars?|training|research|thesis|dissertation)\b", _I),
        re.compile(r"(?<!post)(?<!post-)(?<!post )\bdoctorate\b", _I),
    ],
    POSTDOC: [
        re.compile(r"\bpost-?docs?\b", _I),
        re.compile(r"\bpost-?doctoral\b", _I),
        re.compile(r"\bpost[- ]?doctorates?\b", _I),
    ],
    EARLY: [
        re.compile(r"\bearly[- ]career\b", _I),
        re.compile(r"\b(?:recent|new|newly qualified)\s+(?:\w+\s+)?(?:graduates?|grads)\b", _I),
        re.compile(r"\brecently\s+(?:graduated|completed)\b", _I),
        re.compile(r"\bgraduated\s+(?:in|within)\s+the\s+(?:last|past)\s+\w+\s+years?\b", _I),
        re.compile(r"\bwithin\s+\w+\s+years?\s+(?:of|after|since)\s+(?:their\s+|the\s+)?(?:graduat\w+|completing|completion|receiving|"
                   r"earning|award\w*)\b", _I),
        re.compile(r"\bfreshers?\b", _I),
        re.compile(r"\byoung professionals?\b", _I),
        re.compile(r"\bjunior\s+(?:researchers?|scientists?|faculty|professionals?)\b", _I),
        re.compile(r"\b(?:0|zero)\s*(?:-|–|to)\s*[1-3]\s+years?\s+(?:of\s+)?(?:work\s+|professional\s+)?experience\b", _I),
        re.compile(r"\bentry[- ]level\s+(?:professionals?|researchers?|scientists?|employees?|staff|positions?|candidates?)\b", _I),
    ],
}

# Clause boundaries: a parenthesis, a semicolon, a comma (not one before and/or), or a contrast word.
_CLAUSE = re.compile(r"\s*(?:([;()\[\]])|,(?!\s*(?:and|or|undergrad\w*|graduate|post-?graduate|masters?|master['’]s|bachelors?|bachelor['’]s|doctoral|doctorate|ph\.?\s?d|high[- ]school|college|university)\b)|\s(?=(?:but|except|excluding|other than|apart from|however|"
                     r"while|whereas|although|though|nor)\b))\s*", _I)
_CONTRAST = re.compile(r"^(?:but|except|excluding|other than|apart from|however|while|whereas|although|though|nor)\b", _I)
_NEGATED = re.compile(
    r"\b(?:not|never|ineligible|cannot|can't|isn't|aren't|won't|excluded?|excluding|except|other than|apart from|"
    r"no longer|unless|nor)\b|\bno\s+(?:\w+\s+)?(?:students?|applicants?|undergraduates?|graduates?)\b", _I)
# "whether or not", "regardless of": no rule against anyone.
_NOT_A_NEGATION = re.compile(
    r"\b(?:whether or not|regardless of whether(?: or not)?|if not all|(?:but\s+)?not\s+limited\s+to|no (?:longer|more|later|earlier) than|"
    # a timing rule, not a rule against a level: "who will not graduate before December"
    r"(?:will|must|should|do|does|did|have|has|had)\s+not\s+(?:yet\s+)?(?:have\s+)?(?:graduat\w*|completed?|finish\w*)|"
    r"not\s+yet\s+(?:graduat\w*|completed?))\b", _I)
# About other people: mentors, supervisors, colleagues. A mention after one of these, or
# right before a mentor noun, is not the applicant.
_OTHERS_BEFORE = re.compile(
    r"\b(?:(?:mentored|supervised|led|taught|guided|advised|coached|reviewed|judged|run|organi[sz]ed|hosted|"
    r"delivered|facilitated|trained|selected|evaluated|assessed)\s+by|(?:work|works|working|collaborat\w+|interact\w*|"
    r"network\w*|paired|matched|engage\w*|connect\w*|learn\w*|together)\s+(?:closely\s+|directly\s+)?with|alongside|"
    r"under the (?:guidance|supervision|mentorship|direction) of|mentors?(?:hip)?|supervisors?|advisors?|"
    r"team of|community of|network of)\b", _I)
_OTHERS_AFTER = re.compile(
    r"^\W*(?:\w+\s+)?(?:mentors?|supervisors?|advisors?|tutors?|teaching assistants?|TAs|coaches|judges|reviewers|alumni|staff)\b|"
    r"^\W*(?:students?\s+|researchers?\s+)?(?:will|who will|who)\s+(?:mentor|supervise|guide|teach|lead|coach|serve as|act as|support)\b", _I)
# A past qualification: what the applicant already has, not what they are studying now.
_DONE_BEFORE = re.compile(
    r"\b(?:hold|holds|holding|held|holders?\s+of|possess\w*|ha(?:ve|s|ving)\s+(?:already\s+|successfully\s+)?(?:completed|obtained|"
    r"earned|received|finished|passed|cleared|been awarded)|completed|completion of|completing|obtained|earned|passed|"
    r"cleared|after|since|graduated|receiv(?:e|ed|ing)|receipt of|award of|conferral of|graduates?\s+(?:of|from|with)|with\s+(?:an?|their)|scored|secured|marks|"
    r"percentage|aggregate|minimum of|at least)\b(?:\W+\w+){0,4}?\W*$"
    r"|\bha(?:ve|s|ving)\s+(?:a|an)\s+(?:[\w-]+\s+){0,2}$"
    r"|\b(?:must|should|will|shall)\s+(?:have\s+)?(?:obtain|earn|complete|finish|attain|receive)\w*\b(?:\W+\w+){0,4}?\W*$", _I)
_DONE_AFTER = re.compile(
    r"^['’]?s?\s*(?:degree\s+)?(?:holders?|graduates?|qualified|completed|passed|pass(?:ed)?[- ]outs?|marks|exam\w*|board|results?|"
    r"percentage|certificates?|diploma|qualification|or equivalent|level qualification)\b", _I)
# Studying it now or next: "who pursue graduate study", "enrolling in a bachelor's degree".
_NOW_BEFORE = re.compile(
    r"\b(?:pursu\w*|enrol\w*|stud(?:y|ying|ies)|undertak\w*|begin\w*|commenc\w*|enter\w*|start\w*|plan\w*\s+to|"
    r"intend\w*\s+to|admitted\s+(?:to|into)|accepted\s+(?:to|into|for)|currently\s+(?:in|a|an))\s+"
    r"(?:(?:in|into|a|an|the|their|full-time|part-time|first|year|of|[\w-]+)\s+){0,3}$", _I)
# Applicant words: the sentence is about who applies or takes part.
_APPLICANT = re.compile(
    r"\b(?:eligib\w*|apply|applying|applied\s+(?:for\s+)?by|applicants?|applications?\s+(?:to|for|from)|open to|enrol(?:l)?(?:ed|ing|ment)|pursuing|"
    r"currently|candidates?|nominat\w+|who can|who may|invit\w+|intended for|designed for|aimed at|targeted at|"
    r"available (?:to|for)|limited to|restricted to|reserved for|must be|should be|award(?:ed|s)? to|receives?|are paid|"
    # "We offer three-month internships ... for international Bachelor's and Master's students"
    r"we\s+offer\b[^.;]{0,90}?\bfor\s+(?:[\w'’-]+\s+){0,4}?students|"
    # "Awarded on the basis of financial need to a ... student"
    r"awarded\b[^.;]{0,90}?\bto\s+(?:an?|one|the)\s+(?:[\w-]+\s+){0,4}?student|"
    r"entering|commencing|incoming|"
    # "offers undergraduates the chance", "designed to provide undergraduate students with", "awards fellowships to undergraduate"
    r"(?:support(?:s|ing)?|provid(?:e|es|ing)|offer(?:s|ing)?|giv(?:e|es|ing)|award(?:s|ing)?|introduc(?:e|es|ing)|engag(?:e|es|ing))\s+(?:(?:fellowships?|scholarships?|"
    r"awards?|grants?|funding|support|opportunities|training)\s+to\s+)?(?:[\w'\u2019-]+\s+){0,2}?(?:undergraduates?|high[- ]school(?:ers)?|"
    r"(?:post-?)?graduate|post-?doctoral|doctoral|ph\.?d|college|bachelor['\u2019]?s|master['\u2019]?s)\b(?=(?:\s+(?:and|or)\s+[\w-]+)?\s+(?:students?|candidates?|fellows|researchers|the|with|an?|opportunit|hands)\b)|"
    # "a scholarship for undergraduate students", "a training program for current undergraduate and graduate students"
    r"(?:programs?|programmes?|scholarships?|fellowships?|internships?|awards?|grants?|bursar(?:y|ies)|studentships?|"
    r"opportunit(?:y|ies)|competitions?|hackathons?|camps?|courses?|schemes?)\s+(?:is\s+|are\s+)?(?:[\w-]+\s+){0,2}?for\s+"
    r"(?:[\w'’-]+\s+){0,8}?(?:students|undergraduates|graduates|researchers|scholars|learners|pupils|freshers|"
    r"professionals|postdocs|candidates|children))\b", _I)


# Study someone may go on to: "a stepping stone towards pursuing a master's or Ph.D.", "considering a doctorate".
_ASPIRES = re.compile(
    r"\b(?:stepping[- ]stone\s+(?:towards?|to)|consider(?:ing)?|aspir\w+\s+to|go(?:ing)?\s+on\s+to)\s+"
    r"(?:(?:pursu\w+|apply\w*\s+to|study\w*|entering|further)\s+)?(?:(?:a|an|the|their)\s+)?(?:[\w'’./]+\s+(?:or\s+|and\s+)?){0,3}$", _I)
# Who gives the mentoring, listed: "mentorship from a graduate student, postdoc, or other lab member".
_GUIDED_BY = re.compile(r"\b(?:mentorship|mentoring|supervision|guidance)\s+(?:from|by)\s[^.;:]*", _I)
# A biography or a signature line, not a rule: "He is currently pursuing a PhD", "Doctoral Candidate, History".
_BIOGRAPHY = re.compile(r"^(?:he|she|his|her)\b|^(?:doctoral|ph\.?\s?d\.?)\s+(?:candidate|student)\s*,", _I)


def _clauses(sentence: str) -> List[Tuple[str, bool]]:
    """(clause, set_apart): set apart when a parenthesis or semicolon opens it, or a contrast word
    ("but", "except", ...) starts it: a negation there is its own, not the sentence's."""
    out: List[Tuple[str, bool]] = []
    apart, depth = False, 0
    pieces = _CLAUSE.split(sentence)
    # re.split with one group: text, delimiter-or-None, text, ...
    for index in range(0, len(pieces), 2):
        clause = (pieces[index] or "").strip()
        if clause:
            out.append((clause, apart or depth > 0 or bool(_CONTRAST.match(clause))))
        delim = pieces[index + 1] if index + 1 < len(pieces) else None
        if delim in ("(", "["):
            depth += 1
        elif delim in (")", "]"):
            depth = max(0, depth - 1)
        apart = delim == ";"
    return out


def _mentions(clause: str) -> Iterator[Tuple[str, re.Match]]:
    for level in ORDER:
        for pattern in _PATTERNS[level]:
            for match in pattern.finditer(clause):
                yield level, match


# "an Honours degree (First or Upper Second Class) at undergraduate level", "a Merit in their undergraduate
# Honours degree": a degree already held.
_HELD_AT_LEVEL = re.compile(r"\bdegree\s*(?:\([^()]*\)\s*)?at\s+(?:the\s+)?(?:undergraduate|bachelor['\u2019]?s?)\s+level\b", _I)
# "... with a Merit (Upper Second Class) in their undergraduate Honours degree"
_RESULT_IN_DEGREE = re.compile(r"\b(distinction|merit|first[- ]class|gpa|grades?|marks?)\b([^.;]{0,60}?)\bin\s+(?:their|your|an?|the)\s+"
                               r"(?:undergraduate|bachelor['\u2019]?s?)\s+(?:honou?rs\s+)?degree\b", _I)


def needs_first_degree(sentence: Optional[str]) -> bool:
    """An official sentence that asks applicants to hold a bachelor's degree already (and refuses nobody)."""
    text = fact_quotes.normalise(sentence)
    if not text or _NEGATED.search(_NOT_A_NEGATION.sub(" ", text)) or named(text):
        return False
    return bool(_HOLDS_FIRST_DEGREE.search(text))


_HOLDS_FIRST_DEGREE = re.compile(
    r"\b(?:hold|holds|holding|possess(?:es|ing)?|have\s+(?:completed|obtained|earned)|must\s+have|should\s+have)\s+"
    r"(?:at\s+least\s+)?(?:(?:an?|their)\s+)?(?:recogni[sz]ed\s+|good\s+|relevant\s+)?"
    r"(?:honou?rs|bachelor['\u2019]?s?|undergraduate)\s+degree\b", _I)


def _about_applicant(clause: str, match: re.Match, level: str) -> bool:
    before, after = clause[:match.start()], clause[match.end():]
    if _OTHERS_BEFORE.search(before) or _OTHERS_AFTER.search(after) or _ASPIRES.search(before):
        return False
    if level in (HIGH_SCHOOL, UNDERGRAD, GRAD, PHD) and not _NOW_BEFORE.search(before) and (
            _DONE_BEFORE.search(before) or _DONE_AFTER.search(after)):
        return False
    return True


def named(sentence: Optional[str]) -> List[str]:
    """Levels one sentence names about its applicants (``ORDER``; see the module docstring)."""
    sentence = _RESULT_IN_DEGREE.sub(r"\1\2", _HELD_AT_LEVEL.sub("degree", fact_quotes.normalise(sentence)))
    clauses = _clauses(_GUIDED_BY.sub("", _NOT_A_NEGATION.sub(" ", sentence)))
    if any(_NEGATED.search(c) and not apart for c, apart in clauses):
        return []  # the sentence itself says who may NOT apply ("MBA students are not eligible")
    found = set()
    for clause, _apart in clauses:
        if _NEGATED.search(clause):
            continue  # "..., but not PhD students", "(final-year students not eligible)"
        for level, match in _mentions(clause):
            if _about_applicant(clause, match, level):
                found.add(level)
    return [lv for lv in ORDER if lv in found]


def _candidates(text: str) -> Iterator[Tuple[str, int]]:
    """(sentence, rank): eligibility statements 2, heading items 1, applicant sentences 0."""
    items = fact_quotes.whole_sentences(fact_quotes.normalise(text))
    seen = set()
    for sentence, bonus in fact_quotes._eligibility_candidates(text):
        seen.add(sentence)
        yield sentence, 1 + bonus
    for sentence in items:
        if sentence in seen or not fact_quotes._statement(sentence) or fact_quotes._not_a_rule(sentence):
            continue
        if fact_quotes._ELIG_OTHER.search(sentence) or not _APPLICANT.search(sentence):
            continue
        yield sentence, 0


def statement(text: Optional[str]) -> Tuple[List[str], Optional[str]]:
    """``(levels, quote)``: the page sentence that best states the applicants' level."""
    best, best_key = None, None
    for position, (sentence, rank) in enumerate(_candidates(text or "")):
        levels = [] if _BIOGRAPHY.search(sentence) else named(sentence)
        if not levels:
            continue
        key = (rank, len(levels), -position)
        if best_key is None or key > best_key:
            best, best_key = (levels, sentence), key
    return best if best else ([], None)


# A programme name names its level as a title does: "Summer Undergraduate Research Fellowship",
# "Erasmus Mundus Joint Master", "Postdoctoral Fellowship", "Early Careers Internship Program".
_NAME_EXTRA = {
    HIGH_SCHOOL: [re.compile(r"\bhigh[- ]school\b", _I)],
    UNDERGRAD: [re.compile(r"\bREUs?\b")],  # Research Experiences for Undergraduates
    GRAD: [re.compile(r"\bgraduate\s+(?:research\s+|student\s+)?(?:fellowships?|scholarships?|studentships?|awards?)\b", _I),
           re.compile(r"\b(?:joint\s+)?masters?\b(?!\s*-?\s*class)(?!card)", _I)],
    PHD: [re.compile(r"\bdoctoral\b(?!\s+fellowship\s+for\s+postdoc)", _I)],
    EARLY: [re.compile(r"\bearly[- ]careers?\b", _I)],
}
# A programme noun: the name is a programme's title, not a sentence.
_PROGRAMME_NOUN = re.compile(r"\b(?:fellowships?|scholarships?|studentships?|bursar(?:y|ies)|awards?|grants?|internships?|"
                             r"programmes?|programs?|schemes?|REU|research|school|institute|academy|prize)\b", _I)


# The level a programme leads to, not the applicant's: "Bridge to Doctorate", "Predoctoral to Postdoctoral".
_ON_THE_WAY = re.compile(r"\bto\s+(?:(?:a|an|the)\s+)?$", _I)
_DUAL_DEGREE = re.compile(r"\bM\.?D\.?\s*[-/]\s*Ph\.?D\b", _I)


def of_name(name: Optional[str]) -> List[str]:
    """Levels a programme's own name states ("Summer Undergraduate Research Fellowship" -> undergraduate)."""
    name = fact_quotes.normalise(name)
    if not name or len(name) > 160 or not _PROGRAMME_NOUN.search(name) and not re.search(r"\bmasters?\b", name, _I):
        return []
    found = set()
    for level in ORDER:
        for pattern in _PATTERNS[level] + _NAME_EXTRA.get(level, []):
            match = pattern.search(name)
            if match and not _OTHERS_AFTER.search(name[match.end():]) and not _ON_THE_WAY.search(name[:match.start()]):
                found.add(level)
    if POSTDOC in found:
        found.discard(PHD)  # "Postdoctoral" also reads "doctoral"
    if UNDERGRAD in found and _DUAL_DEGREE.search(name):
        found.discard(PHD)  # "MD-PhD Summer Undergraduate Fellowship": the doctorate is what comes later
    return [lv for lv in ORDER if lv in found]


def name_quote(text: Optional[str], name: Optional[str]) -> Optional[str]:
    """The programme name exactly as the page writes it (case aside), else None."""
    page, want = fact_quotes.normalise(text), fact_quotes.normalise(name)
    if not want:
        return None
    at = page.casefold().find(want.casefold())
    return page[at:at + len(want)] if at >= 0 else None


# A fact box: "Level of Study. Postgrad Coursework.", "Program/s:. Undergraduate law degree."
_BOX = re.compile(r"(?:^|[.\n]\s*)(?P<label>(?:levels?\s+of\s+study|(?:study|degree|course|program(?:me)?|academic|award)\s+levels?|student\s+levels?|"
                  r"program(?:me)?/s|program(?:me)?\(s\)|courses?\s+type|type\s+of\s+course))\s*[.:]+\s*(?P<value>[^.\n]{2,120}?)(?=\.|\n|$)", _I)
# "Postgraduate research (HDR)": a research master's or a doctorate.
_BOX_RESEARCH = re.compile(r"\bpost-?grad(?:uate)?\s+research\b|\bhigher\s+degrees?\s+by\s+research\b|\bHDR\b", _I)


def boxed(text: Optional[str]) -> Tuple[List[str], Optional[str]]:
    """The levels the page's one level-of-study box names; boxes that disagree (a list of awards) name none."""
    found = {}
    for box in _BOX.finditer(fact_quotes.normalise(text)):
        value = box.group("value").strip()
        levels = {lv for lv, _m in _mentions(value)} | ({PHD} if _BOX_RESEARCH.search(value) else set())
        if levels and not _NEGATED.search(value):
            found.setdefault(tuple(lv for lv in ORDER if lv in levels), "{}: {}".format(box.group("label"), value))
    if len(found) != 1:
        return [], None
    levels, quote = next(iter(found.items()))
    return list(levels), quote


# The NSF programme's own full name, on the page of one of its sites.
_REU = re.compile(r"\bResearch\s+Experiences?\s+for\s+Undergraduates?\b(?:\s+\(REU\))?", _I)


def page_levels(text: Optional[str], name: Optional[str] = None) -> Tuple[List[str], Optional[str]]:
    """The page's level-of-study box, else ``statement(text)``; with none, the levels the programme's name
    states when the page writes that name out (the name as written is the quote)."""
    box, box_quote = boxed(text)
    levels, quote = statement(text)
    named_quote = name_quote(text, name)
    in_name = of_name(named_quote)
    if in_name and levels and not set(in_name) & set(levels):
        return in_name, named_quote  # a "Postdoctoral Fellowship" whose text asks about an earlier BSc
    if box and not (_BOX_RESEARCH.search(box_quote) and levels and set(levels) < set(box)):
        return box, box_quote  # "postgraduate research" is less exact than "open to PhD candidates"
    if levels:
        return levels, quote
    if in_name:
        return in_name, named_quote
    reu = _REU.search(fact_quotes.normalise(text))
    return ([UNDERGRAD], reu.group(0)) if reu else ([], None)


def is_sentence(text: Optional[str]) -> bool:
    """A complete statement (``fact_quotes`` rules), as opposed to a name or title."""
    return fact_quotes._statement(fact_quotes.normalise(text))
