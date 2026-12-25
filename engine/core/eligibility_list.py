"""The page's own list of entry conditions for one programme (pure, no I/O).

Many official pages say who may apply as a list under a heading ("Eligibility", "Selection Criteria",
"Who can apply", "Requirements") or a lead-in ("Applicants must:"), one condition per item. One sentence
of such a list is not the rule; the list is.

``read(html, name, org)`` finds that section by the page's structure (h1-h6, ``dt``, accordion titles, a
bold line; then ``li`` items, or else the sentences of the paragraphs and line-broken lines under it) and
returns the items that are entry conditions, in page order, in the page's words, with ``text``: the items
joined by "; " within ``MAX_TEXT`` characters. Each part of ``text`` is a substring of the page's text.

Left out: application documents, how and when to apply, renewal and payment, selection qualities,
preferences and pointers. When the list is longer than ``MAX_TEXT``, whole items are kept: first those
that narrow who may apply (a family or employer tie, a named school, membership, citizenship or
residence, a group), then field and level, then the rest; the text then ends with ``MORE``.

None (the caller reads the page by its sentences) when there is no such section, when its items are
alternatives ("one of the following", "... enrolled in:"), or when the page's sections belong to several
awards and none is this one's.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import List, NamedTuple, Optional

from core import fact_quotes, main_content, name_match, page_sections, page_subject

MAX_TEXT = 300
MORE = "and more conditions on the page"
_MAX_ITEM_WORDS = 90
_MAX_PROSE_BLOCKS = 8


class ConditionList(NamedTuple):
    text: str
    items: List[str]  # every entry condition of the list, in page order


class _Block(NamedTuple):
    text: str
    head: bool  # a heading or a line set in bold
    item: int  # 0: not a list item; else the depth of its list
    level: int  # 1-6 for h1-h6, else 0


# --------------------------------------------------------------------------- blocks
_HEAD_TAGS = frozenset(("h1", "h2", "h3", "h4", "h5", "h6", "dt", "summary", "legend"))
_BLOCK_TAGS = _HEAD_TAGS | frozenset((
    "p", "div", "li", "ul", "ol", "br", "dl", "dd", "table", "tr", "td", "th", "section", "article",
    "blockquote", "header", "main", "figure", "hr"))
_SKIP_TAGS = frozenset(("script", "style", "noscript", "template", "svg", "nav", "footer", "aside", "form",
                        "select", "button"))
_TITLE_CLASS = re.compile(r"(?:accordion|tab|toggle)[-_]?(?:title|header|heading)\b|collapsible-toggle", re.I)
_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"))


class _Blocks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: List[_Block] = []
        self._stack: List[tuple] = []  # (tag, kind)
        self._buf: List[str] = []
        self._bold_chars = 0
        self._chars = 0
        self._skip = 0

    def _count(self, kind: str) -> int:
        return sum(k == kind for _, k in self._stack)

    def _flush(self) -> None:
        text = fact_quotes.normalise("".join(self._buf))
        if text:
            tags = [t for t, _ in self._stack]
            level = next((int(t[1]) for t in reversed(tags) if re.fullmatch(r"h[1-6]", t)), 0)
            head = (bool(level) or self._count("title") > 0 or any(t in _HEAD_TAGS for t in tags)
                    or (self._bold_chars >= self._chars and len(text) <= 80))
            depth = sum(t in ("ul", "ol") for t in tags) if "li" in tags else 0
            self.blocks.append(_Block(text, head, depth or ("li" in tags), level))
        self._buf, self._bold_chars, self._chars = [], 0, 0

    def handle_starttag(self, tag, attrs):
        if tag in _BLOCK_TAGS:
            self._flush()
        if tag in _VOID:
            return
        kind = ""
        if tag in _SKIP_TAGS:
            kind = "skip"
            self._skip += 1
        elif tag in ("strong", "b"):
            kind = "bold"
        elif _TITLE_CLASS.search(dict(attrs).get("class") or ""):
            kind = "title"
            self._flush()
        self._stack.append((tag, kind))

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                if tag in _BLOCK_TAGS or self._stack[i][1] == "title":
                    self._flush()
                self._skip -= sum(k == "skip" for _, k in self._stack[i:])
                del self._stack[i:]
                return

    def handle_data(self, data):
        if self._skip:
            return
        self._buf.append(data)
        size = len("".join(data.split()))
        self._chars += size
        if self._count("bold"):
            self._bold_chars += size


def _blocks(html: str) -> List[_Block]:
    parser = _Blocks()
    try:
        parser.feed(main_content.of(html or ""))
        parser.close()
        parser._flush()
    except (ValueError, TypeError, AssertionError):
        return []
    return parser.blocks


# --------------------------------------------------------------------------- which heading opens the list
_KIND = r"(?:scholarship|program(?:me)?|award|grant|fellowship|internship|applicant|candidate|student|recipient)"
_HEADING = re.compile(
    r"^(?:(?:" + _KIND + r"|general|basic|minimum|entry)\s+)?eligibility"
    r"(?:\s+(?:criteria|requirements?|rules|and\s+(?:rules|requirements|criteria)|"
    r"for\s+(?:(?:the|this)\s+)?(?:applicants?|" + _KIND + r"s?(?:\s+awards?)?)))?$|"
    r"^(?:(?:applicant|candidate|recipient|scholarship|basic|minimum|entry|general)\s+)?"
    r"(?:requirements|criteria|qualifications)$|"
    r"^(?:scholarship\s+)?selection\s+criteria$|"
    r"^who\s+(?:can|may|should)\s+apply$|^who\s+is\s+eligible$|^am\s+i\s+eligible$|^eligible\s+applicants$", re.I)
_LEAD_IN = re.compile(
    r"\b(?:applicants?|candidates?|students?|nominees?|you)\b[^.:]{0,60}?\b(?:must|should)\b[^.:]{0,80}:$|"
    r"\b(?:meets?|satisf\w+)\s+(?:(?:all|each)\s+(?:of\s+)?)?(?:the\s+)?following\b[^.:]{0,40}:$|"
    r"^(?:to\s+be\s+eligible|to\s+qualify)\b[^.:]{0,80}:$", re.I)
_NOT_ENTRY_LEAD = re.compile(
    r"\b(?:submit|includ\w+|provide|upload|documents?|essay|application\s+(?:must|should|package)|renew\w*|"
    r"recipients?\s+(?:must|will))\b", re.I)
# Items that are alternatives, or that only finish the lead-in's sentence: the list alone is not the rule.
_ALTERNATIVES = re.compile(
    r"\b(?:one(?:\s+or\s+more)?|any|either|at\s+least\s+(?:one|two))\s+of\s+(?:the\s+)?(?:following|these|below)\b|"
    r"\b(?:in|of|from|at|a|an|the|to|as|by|with|for|or)\s*:$", re.I)


_OR = re.compile(r"^\W*(?:and\s*/\s*)?or\W*$", re.I)


def _bare(text: str) -> str:
    return text.strip().rstrip(" :?.–—-").strip()


def _opens(block: _Block) -> bool:
    if block.item:
        return False
    if _HEADING.match(_bare(block.text)) and (block.head or block.text.endswith((":", "?"))):
        return True
    last = list(fact_quotes.sentences(block.text))[-1]
    return bool(_LEAD_IN.search(last)) and not _NOT_ENTRY_LEAD.search(last)


# --------------------------------------------------------------------------- which items are entry conditions
_DOCUMENT = re.compile(
    r"^(?:(?:a|an|one|two|three|\d+)\s+)?(?:(?:completed|current|official|unofficial|brief|short|signed)\s+)?"
    r"(?:resume|r[ée]sum[ée]|cv|curriculum\s+vitae|transcripts?|letters?|essays?|photo\w*|headshot|application|"
    r"forms?|copy|work\s+samples?|portfolio|personal\s+statement|statement|abstract|recommendations?|references?|"
    r"proof(?!\s+of\s+(?:[\w.]+\s+){0,2}(?:citizen|residen)))\b|"
    r"\b(?:submit\w*|upload\w*|letters?\s+of\s+recommendation|transcripts?\s+(?:must|should|are|is)|"
    r"abstract\b[^.]*\brequired)\b", re.I)
_PROCESS = re.compile(
    r"\b(?:deadline|due\s+(?:by|date)|renew\w*|how\s+to\s+apply|apply\s+(?:online|by|through|via|here)|"
    r"click|portal|will\s+be\s+(?:notified|announced|awarded|paid|selected|evaluated|disbursed|"
    r"required|judged|given\s+preference)|recipients?\s+(?:will|must|may|are\s+required)|upon\s+selection|"
    r"(?:number|amount)\s+of|limit\s+of|entry\s+may|entries|word\s+count|words|plagiari\w+|"
    r"links?\s+below|information\s+below|can\s+be\s+found|listed\s+below|additional\s+(?:criteria|information)|see\s+(?:the|our)|"
    r"applications?\s+(?:is|are|will|period|open|close)\w*)\b|^\W*to\s+apply\b|^\s*\$|@", re.I)
# What the programme gives ("A $7,000 stipend", "On-campus housing"), listed under the wrong heading.
_BENEFIT = re.compile(r"^\W*(?:(?:an?|the)\s+)?(?:\$[\d,]+\s+)?(?:(?:generous|competitive|weekly|on-campus|free|paid|shared)\s+)*"
                      r"(?:stipends?|housing|lodging|meals?|travel\s+(?:support|allowance|expenses?)|compensation)\b", re.I)
_PREFERENCE = re.compile(r"^\W*(?:(?:strong\s+)?(?:preference|priority|ideally|special\s+consideration)\b|"
                         r"while\s+not\s+required\b)|\b(?:may|will)\s+(?:also\s+)?consider\b|\bis\s+not\s+required\b[^.]*\bpreference\b", re.I)
# "Students majoring in physics ... are encouraged to apply": a wish. Alone under a heading it is no list of
# conditions; beside real conditions it may still name the fields.
_ENCOURAGED = re.compile(r"\b(?:are|is)\s+(?:(?:strongly|especially|particularly|highly|also)\s+)?"
                         r"(?:encouraged|recommended|invited|welcomed?)\s+to\s+apply\b", re.I)
# What the applicant is like, not who may apply.
_TRAIT = re.compile(r"^\W*(?:interested\s+in|motivated\s+to|committed\s+to|ready\s+to|eager\s+to|excited\s+(?:to|about)|passionate\s+about)\b", re.I)
# "We seek sophomore and junior engineering students who are:" (then traits): the lead-in names who.
_SOUGHT = re.compile(r"^We\s+(?:seek|are\s+(?:seeking|looking\s+for))\s+(?P<who>[^:]+?)\s+who\s+are\s*:$", re.I)
# Who is shut out for having won it before or for working for the funder: true, but it decides for almost nobody.
_MINOR = re.compile(r"\b(?:previous|past|former)\s+(?:[\w-]+\s+)?(?:recipients?|winners?)\b|"
                    r"\b(?:staff|board|trustees|directors|committee)\b[^.]*\b(?:not\s+eligible|ineligible)\b|"
                    r"\b(?:not\s+have\s+previously|not\s+been\s+a\s+past)\b", re.I)
_PARENTHESIS = re.compile(r"\([^()]*\)")
_TRAILING_LINK = re.compile(r"\s*(?:\b(?:learn|read)\s+more|\bfind\s+(?:details|more)\s+here|"
                            r"[({](?:\s*additional[^(){}]*)?review[^(){}]*\bhere[)}])\W*$", re.I)
_INITIAL_END = re.compile(r"(?:^|\s)[A-Z]\.$")
_QUALITY_WORD = (r"(?:merit|leadership|character|integrity|passion|humou?r|commitment|involvement|service|"
                 r"potential|success|excellence|enthusiasm|creativity|motivation|dedication|volunteer\w*|"
                 r"extracurricular|activities)")
_QUALITY = re.compile(
    r"^\W*(?:(?:applicants?|candidates?|students?)\s+(?:should|must|will)\s+)?"
    r"(?:(?:show|demonstrat|exhibit|possess|display|embod|achiev|involv|have|has|be|is|strong|excellent|"
    r"outstanding|good|high|active)\w*\s+)[^.]{0,60}?\b" + _QUALITY_WORD + r"\b|"
    r"^\W*(?:leadership|character|community\s+(?:service|involvement)|extracurricular|volunteer)\b|"
    r"\bsomeone\s+who\s+embodies\b|\bsense\s+of\s+humou?r\b", re.I)

# A quality named beside something checkable ("financial need ... at least a 3.0 GPA") is part of a condition.
_MEASURABLE = re.compile(r"\b(?:GPA|grade\s+point|enrolled|full-time)\b|\d\.\d", re.I)

_STRONG = re.compile(
    r"\b(?:employ(?:ee|er|ed)\w*|(?:child|children|grandchild\w*|dependents?|relatives?|descendants?)\s+of|"
    r"members?(?:hip)?|citizen\w*|residen(?:t|ts|cy)|resid(?:e|es|ing)|living\s+in|domicile\w*|county|"
    r"women|woman|female|male|girls|boys|hispanic|latin[oax]\w*|black|african[- ]american|indigenous|"
    r"native\s+american|asian|veterans?|military|international|first[- ]generation|disabilit\w+|lgbt\w*|"
    r"refugees?|daca|u\.?s\.?[- ]based|eligible\s+to\s+work|authori[sz]ed\s+to\s+work|work\s+authori[sz]ation)\b|\bfollowing\s+(?:[\w-]+\s+){0,2}(?:schools|colleges|universities)\b", re.I)
_NAMED_SCHOOL = re.compile(
    r"\b(?:[A-Z][\w.'’-]*\s+){1,5}(?:High\s+School|High\s+school|Academy|University|College)\b|"
    r"\bUniversity\s+of\s+[A-Z]")
_FIELD = re.compile(
    r"\b(?:major\w*|pre-?med\w*|field\s+of|degree\s+in|nurs\w+|engineering|medicine|medical|law)\b", re.I)
_LEVEL = re.compile(
    r"\b(?:high\s+school|undergraduate|graduate|sophomores?|juniors?|seniors?|freshm[ae]n|doctoral|ph\.?d|degree|"
    r"master'?s|bachelor'?s|associate|college|university|semester|credits?|study|studying|studies|pursu\w+|"
    r"years?\s+old|aged?)\b", re.I)
# A sentence above the list that says whom the award is set aside for ("designated for international students").
_SET_ASIDE = re.compile(
    r"\b(?:scholarships?|awards?|funds?|grants?|fellowships?|program(?:me)?s?)\s+(?:is|are)\s+"
    r"(?:designated|reserved|restricted)\s+(?:only\s+|exclusively\s+)?(?:for|to)\b[^.]{0,80}?"
    r"\b(?:students?|applicants?|candidates?|residents?|members?|women|employees)\b", re.I)
_CONDITION = re.compile(
    r"\b(?:must|should|eligible|eligibility|open\s+to|(?:awarded|given|granted|available|limited|restricted)\s+"
    r"to|only|require[sd]?)\b", re.I)


def _rank(item: str) -> int:
    """0: a tie, school, membership, residence, group or field; 1: a level of study or age; 2: the rest."""
    if _MINOR.search(item):
        return 2
    if _STRONG.search(item) or _NAMED_SCHOOL.search(item) or _FIELD.search(item):
        return 0
    return 1 if _LEVEL.search(item) else 2


def _is_condition(item: str) -> bool:
    # A date or a paper named in passing ("(seniors graduating before the deadline are ineligible)") is no step.
    bare = _PARENTHESIS.sub(" ", item)
    return (len(item.split()) <= _MAX_ITEM_WORDS and (len(item.split()) > 1 or _rank(item) == 0)
            and not item.endswith(("?", ":", "!"))
            and not (_BENEFIT.search(item) or _DOCUMENT.search(bare) or _PROCESS.search(bare) or _PREFERENCE.search(item)
                     or (_QUALITY.search(item) and not _MEASURABLE.search(item)) or fact_quotes._not_a_rule(item)
                     or fact_quotes.not_an_entry_rule(item)))


def _trim(item: str) -> str:
    """The item without its list punctuation."""
    item = _TRAILING_LINK.sub("", item)
    return re.sub(r"(?:\s*[;,]\s*(?:and)?|(?<![\s.][A-Z])\.)+\s*$", "", item.strip(" •·*–-"))


def _sentences(text: str) -> List[str]:
    out: List[str] = []
    for piece in fact_quotes.sentences(text):
        # "L. & J. G. Stickley": an initial does not end a sentence.
        if out and _INITIAL_END.search(out[-1]) and "{} {}".format(out[-1], piece) in text:
            out[-1] = "{} {}".format(out[-1], piece)
        else:
            out.append(piece)
    return out


def _section(blocks: List[_Block], start: int) -> Optional[List[str]]:
    """The entry conditions under the heading or lead-in at ``start``; None when they are alternatives."""
    opener = blocks[start]
    if _ALTERNATIVES.search(opener.text):
        return None
    body: List[_Block] = []
    for block in blocks[start + 1:]:
        if body and body[-1].item and not block.item:
            if _OR.match(block.text):
                return None  # one list "or" another
            break  # the list is over
        if not block.item and (block.head or block.level):
            break
        if not block.item and len(body) >= _MAX_PROSE_BLOCKS:
            break
        body.append(block)
    listed = [b for b in body if b.item]
    if listed:
        depths = {int(b.item) for b in listed}
        if len(depths) > 1 or any(b.text.endswith(":") or re.search(r"\bor$", b.text) for b in listed):
            return None
        intro = [b.text for b in body if not b.item]
        sought = _SOUGHT.match(list(fact_quotes.sentences(intro[-1]))[-1]) if intro else None
        if sought and all(_TRAIT.search(b.text) for b in listed):
            return [sought.group("who")]
        if intro and _ALTERNATIVES.search(intro[-1]):
            return None
        # Sentences before the list that set a condition of their own stand with the items.
        units = [s for text in intro for s in _sentences(text) if _CONDITION.search(s)]
        # One item may hold a condition and then its fine print: each sentence stands on its own.
        units += [s for b in listed for s in _sentences(b.text)]
    else:
        units = [s for b in body for s in _sentences(b.text)
                 if _CONDITION.search(s) or _rank(s) == 0]
    return [item for item in (_trim(u) for u in units if _is_condition(u.rstrip(" ."))) if item]


# --------------------------------------------------------------------------- whose list it is
_AWARD_NOUN = re.compile(r"\b(?:scholarship|fellowship|bursary|studentship|grant|award|prize|internship)\b", re.I)


def _owned(blocks: List[_Block], start: int, name: object, org: object) -> Optional[bool]:
    """True: the nearest heading above that names an award is this programme's; False: another's; None:
    no heading above names an award."""
    whole = set(page_subject.name_words(name))
    # "SPE Foundation Scholarships" by the SPE Foundation: a name made of the organiser's words is told by all of them.
    own = whole - set(name_match.tokens(org))
    for block in reversed(blocks[:start]):
        if block.level and _AWARD_NOUN.search(block.text) and not _opens(block):
            words = set(name_match.tokens(block.text))
            if own & words or (whole and not own and whole <= words):
                return True
            return False if page_subject.name_words(block.text) else None
    return None


def _fit(items: List[str]) -> str:
    joined = "; ".join(items)
    if len(joined) <= MAX_TEXT:
        return joined
    room = MAX_TEXT - len("; " + MORE)
    kept, used = set(), -2
    for _rank_of, at in sorted((_rank(item), at) for at, item in enumerate(items)):
        if used + 2 + len(items[at]) <= room:
            kept.add(at)
            used += 2 + len(items[at])
    if not kept:
        return ""
    return "; ".join([item for at, item in enumerate(items) if at in kept] + [MORE])


def read(html: str, name: object = None, org: object = None) -> Optional[ConditionList]:
    blocks = _blocks(html)
    found = []
    for at, block in enumerate(blocks):
        if not _opens(block):
            continue
        items = _section(blocks, at)
        if items is None:
            return None
        if items and not (len(items) == 1 and _ENCOURAGED.search(items[0])):
            found.append((_owned(blocks, at, name, org), items))
    if not found:
        return None
    own = [items for owned, items in found if owned]
    if not own:
        others = [items for owned, items in found if owned is None]
        # Sections under other awards' headings are theirs.
        if not others:
            return None
        own = others
    first = next(at for at, block in enumerate(blocks) if _opens(block))
    aside = [_trim(s) for block in blocks[:first] if not block.head for s in _sentences(block.text)
             if _SET_ASIDE.search(s) and _is_condition(s.rstrip(" ."))]
    items = list(dict.fromkeys(aside[:1] + own[0]))
    # One bare line is no list: it must at least say who.
    if len(items) < 2 and _rank(items[0]) == 2:
        return None
    if page_sections.section_country(html, items[0]):
        return None
    text = _fit(items)
    return ConditionList(text, items) if text else None
