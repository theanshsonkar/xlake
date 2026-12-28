"""Deterministic enrichment for programme pages (no network, no LLM).

Pure functions over the HTML/text of an official programme page: structured
data (JSON-LD / microdata / OpenGraph), description, funding, eligibility
flags, region, logo, organizer domain and application link.  Used by
``programme_core.parse_programme``; publish reuses ``clean_location``.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime
from html.parser import HTMLParser
from typing import Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from categories.stem import is_vacancy_text
from core import aggregators, applicant_countries, apply_label, eligibility_list, fact_quotes, logos, org_names, page_facts
from core import page_sections
from core import audience as audience_rules
from core import level_proof
from core import levels as levels_rule

PLACEHOLDERS = {"", "not_stated", "needs_confirmation", "unknown", "n/a", "none", "null"}


def is_placeholder(value) -> bool:
    return value is None or str(value).strip().casefold() in PLACEHOLDERS


def clean_text(value) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value))).strip()


def truncate(value: str, limit: int) -> str:
    value = clean_text(value)
    if len(value) <= limit:
        return value
    cut = value[:limit - 1]
    space = cut.rfind(" ")
    if space > limit * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


# --------------------------------------------------------------------------- #
# Structured data
# --------------------------------------------------------------------------- #
_LD_TYPES = {
    "event", "educationaloccupationalprogram", "course", "grant", "monetarygrant",
    "organization", "webpage", "collegeoruniversity", "educationalorganization",
    "ngo", "corporation", "researchproject", "scholarlyarticle-not", "program",
    "courseinstance", "project", "fundingscheme", "webSite".casefold(),
}
_ITEMPROPS = {
    "applicationdeadline": "deadline", "validthrough": "deadline",
    "startdate": "start_date", "enddate": "end_date", "description": "description",
    "logo": "logo", "image": "image", "name": "name",
}


class _StructuredParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ld: List[str] = []
        self.meta: Dict[str, str] = {}
        self.icons: List[Tuple[str, str, str]] = []  # (rel, sizes, href)
        self.itemprops: Dict[str, str] = {}
        self.title = ""
        self._script = False
        self._buf: List[str] = []
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "script":
            self._script = "ld+json" in a.get("type", "").lower()
            self._buf = []
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            content = a.get("content", "")
            if key and content and key not in self.meta:
                self.meta[key] = content
        elif tag == "link":
            rel = a.get("rel", "").lower()
            if "icon" in rel and a.get("href"):
                self.icons.append((rel, a.get("sizes", "").lower(), a["href"]))
        elif tag == "title":
            self._in_title = True
        prop = a.get("itemprop", "").lower()
        if prop in _ITEMPROPS and _ITEMPROPS[prop] not in self.itemprops:
            value = (a.get("content") or a.get("datetime") or
                     (a.get("src") if tag in ("img", "meta") else "") or
                     (a.get("href") if tag == "link" else ""))
            if value:
                self.itemprops[_ITEMPROPS[prop]] = value

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "script" and self._script:
            self.ld.append("".join(self._buf))
            self._script = False
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._script:
            self._buf.append(data)
        elif self._in_title and not self.title:
            self.title = clean_text(data)


def _ld_nodes(blocks: Iterable[str]) -> List[dict]:
    nodes: List[dict] = []

    def walk(item, depth=0):
        if depth > 6:
            return
        if isinstance(item, list):
            for sub in item:
                walk(sub, depth + 1)
        elif isinstance(item, dict):
            nodes.append(item)
            for key in ("@graph", "mainEntity", "mainEntityOfPage", "about", "itemListElement"):
                if key in item:
                    walk(item[key], depth + 1)

    for block in blocks:
        try:
            walk(json.loads(block.strip()))
        except (ValueError, TypeError):
            continue
    return nodes


def _types(node: dict) -> set:
    raw = node.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    return {str(v).rsplit("/", 1)[-1].casefold() for v in values if v}


def _ld_str(value) -> str:
    """Return the most useful string for an LD value (string, dict, list)."""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        for item in value:
            text = _ld_str(item)
            if text:
                return text
        return ""
    if isinstance(value, dict):
        for key in ("url", "contentUrl", "name", "@id", "value"):
            text = _ld_str(value.get(key))
            if text:
                return text
    return ""


def _ld_date(value) -> Optional[str]:
    text = _ld_str(value)
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if not match:
        return None
    try:
        date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None
    return match.group(0)


def _money(amount, currency) -> Optional[Tuple[str, Optional[int]]]:
    if isinstance(amount, dict):
        currency = amount.get("currency") or amount.get("priceCurrency") or currency
        amount = amount.get("value", amount.get("maxValue", amount.get("minValue")))
    try:
        number = float(str(amount).replace(",", ""))
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    code = str(currency or "").upper()
    symbol = {"USD": "$", "EUR": "€", "GBP": "£", "INR": "₹", "": "$"}.get(code)
    shown = "{:,.0f}".format(number) if number == int(number) else "{:,.2f}".format(number)
    text = "{}{}".format(symbol, shown) if symbol else "{} {}".format(shown, code)
    return text, (int(number) if code in ("USD", "") and symbol == "$" else None)


def parse_structured(html: str, base_url: str = "") -> Dict:
    """Extract schema.org / microdata / OpenGraph facts from a page."""
    parser = _StructuredParser()
    try:
        parser.feed(html or "")
        parser.close()
    except (TypeError, ValueError, AssertionError):
        pass
    out: Dict = {"meta": parser.meta, "icons": parser.icons, "title": parser.title}
    nodes = _ld_nodes(parser.ld)
    wanted = [n for n in nodes if _types(n) & _LD_TYPES]
    # Programme-like nodes first so e.g. a WebPage description never beats a Program's.
    rank = {"event": 0, "educationaloccupationalprogram": 0, "course": 0, "grant": 0,
            "monetarygrant": 0, "courseinstance": 0, "program": 0}
    wanted.sort(key=lambda n: min((rank.get(t, 1) for t in _types(n)), default=2))
    for node in wanted:
        for field in ("applicationDeadline", "validThrough"):
            found = _ld_date(node.get(field))
            if found and "deadline" not in out:
                out["deadline"], out["deadline_field"] = found, field
        offers = node.get("offers")
        offer_list = offers if isinstance(offers, list) else [offers]
        for offer in offer_list:
            if isinstance(offer, dict):
                found = _ld_date(offer.get("validThrough"))
                if found and "deadline" not in out:
                    out["deadline"], out["deadline_field"] = found, "offers.validThrough"
        for field, key in (("startDate", "start_date"), ("endDate", "end_date")):
            found = _ld_date(node.get(field))
            if found and key not in out:
                out[key] = found
        if "description" not in out and _ld_str(node.get("description")):
            out["description"] = _ld_str(node.get("description"))
        if "funding" not in out:
            candidates = [node.get("amount"), node.get("funding"), node.get("monetaryAmount")]
            candidates += [o for o in offer_list if isinstance(o, dict) and o.get("price") not in (None, "", 0, "0")]
            for cand in candidates:
                if isinstance(cand, dict) and ("price" in cand):
                    money = _money(cand.get("price"), cand.get("priceCurrency"))
                elif isinstance(cand, dict) and "@type" in cand and "grant" in str(cand.get("@type")).casefold():
                    money = _money(cand.get("amount"), None)
                else:
                    money = _money(cand, None)
                if money:
                    out["funding"], out["funding_usd"] = money
                    break
        for field in ("eligibleRegion", "applicantLocationRequirements", "spatialCoverage"):
            value = _ld_str(node.get(field))
            if value and "region" not in out:
                out["region_text"] = value
        for field in ("audience", "educationalLevel", "educationalCredentialAwarded", "typicalAgeRange"):
            value = _ld_str(node.get(field))
            if value and "audience" not in out:
                out["audience"] = value
        if "organizer" not in out:
            for field in ("organizer", "provider", "funder", "publisher", "sponsor"):
                value = _ld_str(node.get(field)) if not isinstance(node.get(field), dict) else _ld_str(node[field].get("name"))
                if value:
                    out["organizer"] = value
                    break
        for field in ("logo", "image", "thumbnailUrl"):
            value = _ld_str(node.get(field))
            if value and field not in out:
                out[field] = value
        for field in ("provider", "organizer", "publisher", "funder"):
            sub = node.get(field)
            if isinstance(sub, dict) and "logo_nested" not in out and _ld_str(sub.get("logo")):
                out["logo_nested"] = _ld_str(sub.get("logo"))
        location = node.get("location")
        loc_node = location[0] if isinstance(location, list) and location else location
        if isinstance(loc_node, dict) and "location_text" not in out:
            address = loc_node.get("address")
            parts = []
            if isinstance(address, dict):
                parts = [_ld_str(address.get(k)) for k in ("addressLocality", "addressRegion", "addressCountry")]
            elif isinstance(address, str):
                parts = [clean_text(address)]
            text = ", ".join(p for p in parts if p) or _ld_str(loc_node.get("name"))
            if text:
                out["location_text"] = text
    # Microdata fills only what JSON-LD did not provide.
    props = parser.itemprops
    if "deadline" not in out and _ld_date(props.get("deadline")):
        out["deadline"], out["deadline_field"] = _ld_date(props["deadline"]), "microdata"
    for key in ("start_date", "end_date"):
        if key not in out and _ld_date(props.get(key)):
            out[key] = _ld_date(props[key])
    if "description" not in out and props.get("description"):
        out["description"] = clean_text(props["description"])
    if "logo" not in out and props.get("logo"):
        out["logo"] = props["logo"]
    out["base_url"] = base_url
    return out


# --------------------------------------------------------------------------- #
# Description
# --------------------------------------------------------------------------- #
_BOILERPLATE = re.compile(
    r"cookie|privacy policy|we use (?:cookies|analytics)|accept all|all rights reserved|"
    r"javascript|sign up for|subscribe|newsletter|skip to|log ?in|sign in|menu|copyright|"
    r"terms of (?:use|service)|enable (?:js|javascript)|browser", re.I)
_SKIP_CONTAINERS = frozenset(("nav", "header", "footer", "aside", "form", "script", "style",
                              "noscript", "template", "svg", "button", "select", "dialog"))
_SKIP_ATTR = re.compile(r"cookie|consent|banner|gdpr|modal|popup|newsletter|breadcrumb|sidebar|menu|nav", re.I)


class _Paragraphs(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_main: List[str] = []
        self.anywhere: List[str] = []
        self._stack: List[Tuple[str, bool, bool]] = []  # tag, skip, main
        self._skip = 0
        self._main = 0
        self._buf: Optional[List[str]] = None
        self._p_skip = False
        self._p_main = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("br", "img", "meta", "link", "input", "hr"):
            return
        a = dict(attrs)
        marker = "{} {}".format(a.get("class") or "", a.get("id") or "")
        skip = tag in _SKIP_CONTAINERS or bool(_SKIP_ATTR.search(marker)) or (a.get("aria-hidden") == "true") or ("hidden" in a)
        main = tag in ("main", "article") or (a.get("role") == "main")
        self._stack.append((tag, skip, main))
        self._skip += skip
        self._main += main
        if tag == "p":
            self._buf = []
            self._p_skip, self._p_main = bool(self._skip), bool(self._main)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "p" and self._buf is not None:
            text = clean_text(" ".join(self._buf))
            if text and not self._p_skip:
                (self.in_main if self._p_main else self.anywhere).append(text)
            self._buf = None
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                for _, skip, main in self._stack[i:]:
                    self._skip -= skip
                    self._main -= main
                del self._stack[i:]
                break

    def handle_data(self, data):
        if self._buf is not None:
            self._buf.append(data)


class _ContentText(HTMLParser):
    """The page's text outside site chrome (nav, header, footer, menus, sidebars, banners)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._stack: List[Tuple[str, bool]] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("br", "img", "meta", "link", "input", "hr", "wbr", "source", "area", "col", "base"):
            return
        a = dict(attrs)
        marker = "{} {}".format(a.get("class") or "", a.get("id") or "")
        skip = tag in _SKIP_CONTAINERS or bool(_SKIP_ATTR.search(marker)) or a.get("aria-hidden") == "true" \
            or "hidden" in a or a.get("role") in ("navigation", "banner", "contentinfo")
        self._stack.append((tag, skip))
        self._skip += skip

    def handle_endtag(self, tag):
        tag = tag.lower()
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                self._skip -= sum(skip for _, skip in self._stack[i:])
                del self._stack[i:]
                break

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


# Below this much content text the page is not read for its region without its chrome (a script-built page).
_CONTENT_MIN = 200


def content_text(html: str) -> str:
    """Page text without site chrome, or "" when too little is left to judge by."""
    parser = _ContentText()
    try:
        parser.feed(html or "")
        parser.close()
    except (ValueError, TypeError, AssertionError):
        return ""
    text = clean_text(" ".join(parser.parts))
    return text if len(text) >= _CONTENT_MIN else ""


def _good_description(text: str, title: str = "") -> bool:
    text = clean_text(text)
    words = text.split()
    if len(text) < 40 or len(words) < 7 or _BOILERPLATE.search(text):
        return False
    if title and text.casefold() == clean_text(title).casefold():
        return False
    return not re.search(r"[{};]|https?://\S{30,}", text)


def extract_description(html: str, structured: Optional[Dict] = None, limit: int = 300) -> Optional[str]:
    structured = structured or parse_structured(html)
    title = structured.get("title", "")
    meta = structured.get("meta", {})
    for candidate in (structured.get("description"), meta.get("og:description"),
                      meta.get("description"), meta.get("twitter:description")):
        if candidate and _good_description(candidate, title):
            return truncate(re.sub(r"<[^>]+>", " ", candidate), limit)
    parser = _Paragraphs()
    try:
        parser.feed(html or "")
        parser.close()
    except (ValueError, TypeError, AssertionError):
        pass
    for paragraph in parser.in_main + parser.anywhere:
        if _good_description(paragraph, title):
            return truncate(paragraph, limit)
    return None


# --------------------------------------------------------------------------- #
# Funding
# --------------------------------------------------------------------------- #
_CURRENCY = {
    "$": ("$", "USD"), "us$": ("$", "USD"), "usd": ("$", "USD"), "us dollars": ("$", "USD"),
    "€": ("€", "EUR"), "eur": ("€", "EUR"), "euro": ("€", "EUR"), "euros": ("€", "EUR"),
    "£": ("£", "GBP"), "gbp": ("£", "GBP"),
    "chf": ("CHF ", "CHF"), "₹": ("₹", "INR"), "inr": ("₹", "INR"), "rs": ("₹", "INR"),
    "cad": ("CA$", "CAD"), "aud": ("A$", "AUD"), "c$": ("CA$", "CAD"), "a$": ("A$", "AUD"),
}
# European thousands: "100 000", "2 500 000", "12 500" (a spaced last group is 000 or 500: "$100 200 people" is not
# one number) and "100.000".
_SPACED = r"(?<!\d)\d{1,3}(?:\s\d{3})*\s[05]00(?![\d,]|\.\d)|(?<!\d)\d{1,3}(?:\.\d{3})+(?![\d,]|\.\d)"
_NUM = r"\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|" + _SPACED + r"|\d+(?:\.\d+)?"
_MULT = r"million|thousand|lakhs?|lacs?|crores?|[kKmM](?![a-z])"
_AMOUNT = re.compile(
    # never the "rs" of "offers 100% tuition", never a percentage
    r"(?<![A-Za-z])(?P<pre>US\$|USD|C\$|A\$|CAD|AUD|CHF|EUR|GBP|INR|Rs\.?|[$€£₹])\s?"
    r"(?P<num>" + _NUM + r")(?!\d|[.,]\d|\s?%)\s?(?P<mult>" + _MULT + r")?"
    r"|(?P<num2>\d{1,3}(?:,\d{2,3})+|" + _SPACED + r"|\d{3,})\s?(?P<post>USD|EUR|GBP|CHF|INR|euros?|US dollars)\b", re.I)
# "... - Rs. 20,000" / "to 2 lakh" right after an amount: the upper end of a range.
_RANGE_TAIL = re.compile(
    r"\s*(?:\([a-z ]{1,20}\)\s*)?(?:-|\u2013|\u2014|to)\s*(?:US\$|USD|INR|Rs\.?|[$€£₹])?\s?(?P<num>" + _NUM + r")\s?(?P<mult>" + _MULT + r")?", re.I)
_MULT_VALUE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "lakh": 1e5, "lakhs": 1e5,
               "lac": 1e5, "lacs": 1e5, "crore": 1e7, "crores": 1e7}


def _digits(written: str) -> str:
    """A matched ``_NUM`` as plain digits: "100 000", "100.000" and "100,000" -> "100000"; "2.5" stays."""
    if re.fullmatch(_SPACED, written):
        return re.sub(r"[.\s]", "", written)
    return written.replace(",", "")


def format_inr(number):
    """Indian digit grouping: 1200000 -> '12,00,000'."""
    n = int(round(number))
    head, tail = str(n)[:-3], str(n)[-3:]
    if not head:
        return tail
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


_FUND_LABELS = (
    ("monthly allowance", "monthly allowance"), ("living allowance", "living allowance"),
    ("stipend", "stipend"), ("allowance", "allowance"), ("tuition", "tuition"),
    ("scholarship", "scholarship"), ("grant", "grant"), ("award", "award"), ("prize", "prize"),
    ("salary", "salary"), ("fellowship", "fellowship"), ("funding", "funding"), ("fund", "funding"),
    ("honorarium", "honorarium"), ("bursary", "bursary"), ("support", "support"),
)
_PER_WEEK_AFTER = re.compile(r"\s*(?:(?:stipend|allowance)\s*)?(?:(?:/|per\s+|a\s+|each\s+)\s*(?:week|wk)\b|weekly\b(?!\s+(?!for\b)\w))", re.I)
_WEEKLY_BEFORE = re.compile(r"\bweekly\s+(?:(?:stipend|allowance|salary|pay(?:ment)?)\s+)?(?:of\s+|is\s+|:\s*)?(?:up\s+to\s+)?$", re.I)
_PER_MONTH_AFTER = re.compile(r"\s*/\s?mo\b", re.I)
_FUND_NEGATIVE = re.compile(
    r"\b(?:fee|fees|dues|donat\w*|cost|costs|price|purchase|ticket|revenue|raised|valuation|"
    r"series [a-e]|investors?|deposit|refund\w*|membership|registration|loan|debt|salary range)\b", re.I)
_FULLY_FUNDED = re.compile(
    r"\bfully[- ]funded\b|\bfull(?:y)? (?:tuition )?(?:funding|scholarship|ride)\b|"
    r"\ball expenses paid\b|\bfull funding\b", re.I)
_TUITION_COVERED = re.compile(
    r"\btuition (?:is |will be )?(?:fully )?(?:covered|waived|paid)\b|\b(?:covers?|waives?) (?:full |all )?tuition\b|"
    r"\btuition (?:waiver|remission)\b", re.I)
_STIPEND_PROVIDED = re.compile(
    r"\b(?:receive|receives|provid(?:e|es|ed|ing)|offer(?:s|ed|ing)?|include(?:s|d)?|paid|with|earn)\s+"
    r"(?:a |an |the )?(?:[\w-]+\s+){0,3}(?:monthly )?(?:stipend|allowance)\b", re.I)


_ABBREV_PROTECT = re.compile(r"\b(?:[A-Z]\.){2,}|\b(?:B|M)\.(?=(?:Tech|Sc|Sc|E|S|A|Com|Phil|Ed)\b)|\b(?:Ph\.D|Dr|Mr|Ms|Mrs|Prof|St|vs|etc|Rs|e\.g|i\.e)\.", re.I)


def _sentence_split(text: str) -> List[str]:
    protected = _ABBREV_PROTECT.sub(lambda m: m.group(0).replace(".", "\u2024"), text)
    parts = re.findall(r"(?:[^.!?\n]|(?<=\d)\.(?=\d))+(?:[.!?]|$)", protected)
    return [s.strip().replace("\u2024", ".") for s in parts if s.strip()]


def _fully_funded(text: str):
    """The first "fully funded" statement that is not negated ("these are not fully funded positions")."""
    return next((m for m in _FULLY_FUNDED.finditer(text)
                 if not re.search(r"(?:\bnot|n't)\s+(?:\w+\s+)?$", text[max(0, m.start() - 24):m.start()], re.I)
                 # "also apply for X, a fully funded program": another programme's funding
                 and not re.search(r"\balso\s+(?:apply|submit\s+an\s+application)\b[^.]*$",
                                   text[max(0, m.start() - 250):m.start()], re.I)), None)


# "between $500 and $5,000"; "award amounts are $10,000, $7,500 and $2,000".
_AND_TAIL = re.compile(r"\s*\band\s+(?:US\$|USD|INR|Rs\.?|[$€£₹])\s?(?P<num>" + _NUM + r")\s?(?P<mult>" + _MULT + r")?", re.I)
_LIST_TAIL = re.compile(r"(?:\s*,\s*(?:(?:and|or)\s+)?|\s*\b(?:and|or)\s+)(?:US\$|USD|INR|Rs\.?|[$€£₹])\s?(?P<num>" + _NUM
                        + r")\s?(?P<mult>" + _MULT + r")?", re.I)


def _amount_range(sentence: str, match, number: float, mult: str) -> Tuple[float, Optional[float], int]:
    """``(low, high, end)`` of the amount at ``match``: a range ("$500 to $5,000", "between ... and ..."),
    or the list of an award's amounts ("award amounts are A, B and C"); ``high`` is None for one amount."""
    def value(found):
        return float(_digits(found.group("num"))) * _MULT_VALUE.get((found.group("mult") or mult).casefold(), 1)

    before = sentence[:match.start()]
    tail = _RANGE_TAIL.match(sentence, match.end())
    if not tail and re.search(r"\bbetween\s*$", before, re.I):
        tail = _AND_TAIL.match(sentence, match.end())
    if tail and number < value(tail) <= number * 1000:
        return number, value(tail), tail.end()
    if re.search(r"\bamounts\b[^$€£₹]{0,30}$", before, re.I):
        values, end = [number], match.end()
        while True:
            item = _LIST_TAIL.match(sentence, end)
            if not item:
                break
            values.append(value(item))
            end = item.end()
        if len(set(values)) > 1 and max(values) <= min(values) * 1000:
            return min(values), max(values), end
    return number, None, match.end()


def extract_funding(text: str) -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """Return ``(short_text, usd_amount, quote)`` for a page's funding facts."""
    text = (text or "").replace("\xa0", " ")
    best = None
    if fact_quotes.one_application_for_many(text):
        return None, None, None
    for sentence in _sentence_split(text):
        lowered = sentence.casefold()
        if not any(label in lowered for label, _ in _FUND_LABELS) or fact_quotes.shared_or_condition(sentence):
            continue
        for match in _AMOUNT.finditer(sentence):
            pre = (match.group("pre") or match.group("post") or "").casefold().rstrip(".")
            symbol, code = _CURRENCY.get(pre, (None, None))
            if not symbol:
                continue
            raw = _digits(match.group("num") or match.group("num2"))
            try:
                number = float(raw)
            except ValueError:
                continue
            mult = (match.group("mult") or "").casefold()
            number *= _MULT_VALUE.get(mult, 1)
            if number < 100 or number > (5e8 if code != "INR" else 5e10):
                continue
            number, upper, end = _amount_range(sentence, match, number, mult)
            window_before = sentence[max(0, match.start() - 45):match.start()]
            window_after = sentence[match.end():match.end() + 45]
            near = window_before + " " + window_after + " " + sentence[end:end + 45]
            if _FUND_NEGATIVE.search(window_before) or re.match(r"\s*(?:application )?(?:fee|fees)\b", window_after, re.I):
                continue
            label = None
            best_pos = 999
            after_l, before_l = window_after.casefold(), window_before.casefold()
            for key, name in _FUND_LABELS:
                found = after_l.find(key)
                if found >= 0 and found < best_pos:
                    best_pos, label = found, name
                found = before_l.rfind(key)
                if found >= 0 and len(before_l) - found - 16 < best_pos:
                    best_pos, label = len(before_l) - found - 16, name
            if not label:
                continue
            def written(value):
                if code == "INR" and value == int(value):
                    return format_inr(value)
                return "{:,.0f}".format(value) if value == int(value) else "{:,.2f}".format(value)

            shown = written(number)
            if upper is not None:
                shown = "{}\u2013{}{}".format(shown, symbol, written(upper))
            elif code != "INR" and mult in ("m", "million") and number % 1e5 == 0:
                shown = "{:g}M".format(number / 1e6)
            elif code != "INR" and mult in ("k", "thousand") and number % 100 == 0:
                shown = "{:g}K".format(number / 1e3)
            period = ""
            # A week is said of the amount itself ("$700/week", "weekly stipend of $700"), never of something nearby.
            weekly = _PER_WEEK_AFTER.match(sentence, end) or _WEEKLY_BEFORE.search(window_before)
            if weekly:
                period = " per week"
            elif re.search(r"per month|monthly|a month|/\s?month|each month", near, re.I) or _PER_MONTH_AFTER.match(sentence, end):
                period = " per month"
            elif re.search(r"per year|annual|a year|/\s?year|each year|per annum|p\.a\.|\bp\.?a\b|yearly", near, re.I):
                period = " per year"
            prefix = "Up to " if re.search(r"\bup to\s*$", window_before, re.I) else ""
            if upper is None and fact_quotes.MINIMUM_BEFORE.search(sentence[:match.start()]):
                prefix = "From "
            amount_text = "{}{}{}".format(prefix, symbol, shown)
            result = "{} {}{}".format(amount_text, label, period).strip()
            # A weekly rate is no award total to compare or sort by.
            usd = int(number) if code == "USD" and prefix != "From " and not weekly else None
            if best is None:
                best = (result, usd, clean_text(sentence))
            break
        if best:
            break
    if best:
        text_value, usd, quote = best
        if _fully_funded(text):
            text_value = "{} (fully funded)".format(text_value)
        return truncate(text_value, 80), usd, quote
    match = _fully_funded(text)
    if match:
        return "Fully funded", None, _quote_around(text, match)
    match = _TUITION_COVERED.search(text)
    if match:
        return "Tuition covered", None, _quote_around(text, match)
    match = re.search(r"\b(?:monthly|living) allowance\b", text, re.I)
    if match:
        return "Monthly allowance", None, _quote_around(text, match)
    match = _STIPEND_PROVIDED.search(text)
    if match:
        return "Stipend provided", None, _quote_around(text, match)
    return None, None, None


def _quote_around(text: str, match) -> str:
    start = max(text.rfind(".", 0, match.start()) + 1, match.start() - 160)
    end = text.find(".", match.end())
    end = match.end() + 160 if end < 0 else min(end + 1, match.end() + 160)
    return clean_text(text[start:end])


# --------------------------------------------------------------------------- #
# Application cost
# --------------------------------------------------------------------------- #
_FEE_NOUN = r"(?:application|registration|processing|submission|entry|admission)s?\s+(?:fee|charge|cost)s?"
_COST_FREE = re.compile(
    r"\bno\s+(?:" + _FEE_NOUN + r"|fee\s+(?:to|for)\s+appl\w*|cost\s+to\s+appl\w*|charge\s+to\s+appl\w*)|"
    r"\b(?:" + _FEE_NOUN + r")\s+(?:is|are)\s+(?:waived|free|\$?0|zero)\b|"
    r"\b(?:free|no[- ]cost|at no cost)\s+to\s+appl\w*|\bapplying\s+is\s+free\b|"
    r"\bapplication\s+is\s+(?:completely\s+)?free\b|\bfree\s+(?:of\s+charge\s+)?(?:application|registration)\b|"
    r"\b(?:there\s+is\s+)?no\s+(?:fee|cost)\s+(?:to|for)\s+(?:apply|applying|participate|register)", re.I)
_COST_FEE = re.compile(
    r"\b(?:" + _FEE_NOUN + r")\s*(?:of\b|is\b|are\b|:|-|\u2013)?\s*(?:[$\u20b9\u20ac\u00a3]|(?:USD|INR|EUR|GBP|Rs\.?)\s?)?\s*\d|"
    r"[$\u20b9\u20ac\u00a3]\s?\d[\d,]*(?:\.\d+)?\s+(?:non-refundable\s+)?" + _FEE_NOUN + r"|"
    r"\b(?:" + _FEE_NOUN + r")\s+(?:is|are)\s+(?:required|charged|payable|non-refundable)|"
    r"\b(?:a|an|the)\s+(?:non-refundable\s+)?" + _FEE_NOUN + r"\s+(?:is|will be)\s+(?:required|charged|payable)|"
    r"\bnon-refundable\s+" + _FEE_NOUN + r"|\bpay\s+(?:a|an|the)\s+" + _FEE_NOUN, re.I)
_COST_TRAP = re.compile(r"\b(?:tuition|fee waiver|fees? (?:are |is )?(?:covered|paid|waived by)|accommodation)\b", re.I)


def application_cost(text: str) -> Tuple[Optional[str], Optional[str]]:
    """Return ``("free"|"fee", quote)`` for explicit application-cost statements, else ``(None, None)``."""
    text = (text or "").replace("\xa0", " ")
    free = fee = None
    for sentence in _sentence_split(text):
        scrub = _COST_TRAP.sub(" ", sentence)
        quote = truncate(clean_text(sentence), 200)
        if _COST_FREE.search(scrub):
            free = free or quote
        elif _COST_FEE.search(scrub):
            fee = fee or quote
    if fee:
        return "fee", fee
    if free:
        return "free", free
    return None, None


# --------------------------------------------------------------------------- #
# Eligibility
# --------------------------------------------------------------------------- #
_ELIG_STRONG = re.compile(
    r"\b(?:eligible|eligibility|who can apply|open to|applicants? (?:must|should|need)|"
    r"you (?:must|should) be|must be (?:a |an |currently )|to be considered|citizens?|residents?|"
    r"requirements?|are encouraged to apply|candidates? (?:must|should))\b", re.I)
_ELIG_HEADING = re.compile(r"^(?:who (?:can|may) apply|eligibility(?: criteria| requirements)?|requirements?|"
                           r"who is eligible|am i eligible)\??[:.]?$", re.I)
_ELIG_JUNK = re.compile(r"cookie|click here|sign up|subscribe|privacy|\bfaq\b|read more|learn more", re.I)


def extract_eligibility(text: str, limit: int = 200) -> Tuple[Optional[str], List[str]]:
    """Return ``(clean_sentence, all_cue_sentences)`` for eligibility text."""
    sentences = [clean_text(s) for s in _sentence_split((text or "").replace("\xa0", " "))]
    cue: List[str] = []
    for index, sentence in enumerate(sentences):
        bare = sentence.rstrip(".:?! ")
        if _ELIG_HEADING.match(bare) or _ELIG_HEADING.match(sentence):
            following = [s for s in sentences[index + 1:index + 3] if len(s) > 20]
            if following:
                cue.append(" ".join(following[:1]))
            continue
        if _ELIG_STRONG.search(sentence) and 5 <= len(sentence.split()) <= 60 and not _ELIG_JUNK.search(sentence):
            cue.append(sentence)

    def score(sentence: str) -> int:
        lowered = sentence.casefold()
        points = 0
        for key in ("eligible", "who can apply", "open to", "must be", "applicants must", "to be considered", "citizen", "student"):
            points += key in lowered
        return -points
    cue = list(dict.fromkeys(cue))
    ranked = sorted(cue, key=score)
    first = ranked[0] if ranked else None
    return (truncate(first, limit) if first else None), cue[:8]


_NATIONALITY = (r"(?:u\.?s\.?|american|canadian|canada|uk|british|indian|australian|german|eu|european|"
                r"french|japanese|chinese|swiss|singapore(?:an)?|irish|new\s+zealand|south\s+african|nigerian|kenyan)")
_INTL_FALSE = re.compile(
    r"\b(?:(?:only|exclusively)\s+(?:to\s+|for\s+)?" + _NATIONALITY + r"\s+(?:citizens?|nationals?|residents?)|"
    r"(?<!not\s)(?:open|available|restricted|limited)\s+(?:only\s+)?to\s+(?:\w+\s+){0,2}(?:citizens?|nationals?|permanent\s+residents?)\b|"
    r"(?:u\.?s\.?|united states)\s+citizens?(?:\s+or\s+(?:lawful\s+)?permanent\s+residents?)?\s+only|"
    r"(?:must|need\s+to|have\s+to|should)\s+be\s+(?:a\s+|an\s+)?(?:\w+\s+){0,2}?(?:citizens?|nationals?|permanent\s+residents?)\b|"
    r"(?:\w+\s+)?citizens?(?:,|\s+or|\s+and)\s+(?:\w+\s+){0,2}(?:lawful\s+)?permanent\s+residents?\b|"
    r"\b(?:citizenship|permanent\s+residen(?:cy|ce))\s+(?:is\s+)?required|"
    r"(?:holders?\s+of\s+|hold\s+)(?:\w+\s+){0,2}citizenship|"
    r"international\s+(?:students?|applicants?)\s+(?:are\s+)?(?:not\s+eligible|ineligible)|"
    r"not\s+open\s+to\s+international|"
    r"(?:indian|u\.?s\.?|american|canadian|british|australian)\s+(?:nationals?|citizens?)\b[^.]{0,60}?\b(?:are\s+)?eligible\s+to\s+apply)", re.I)
# Strong statements that really say foreigners may apply.
_INTL_TRUE = re.compile(
    r"\b(?:international\s+(?:students?|applicants?|candidates?|scholars?)\s+(?:are\s+)?(?:welcome|eligible|encouraged|can apply|may apply)|"
    r"open\s+to\s+(?:all\s+)?international|applicants?\s+from\s+(?:any|all)\s+countr|from\s+any\s+country|"
    r"regardless\s+of\s+(?:nationality|citizenship)|open\s+worldwide|"
    r"(?:applicants?|students?|candidates?)\s+(?:from\s+)?worldwide|available\s+worldwide|"
    r"(?:students?|applicants?)\s+(?:of\s+)?any\s+nationality|all\s+nationalities)\b", re.I)
def eligibility_flags(text: str) -> Tuple[Optional[bool], List[str]]:
    text = text or ""
    # An explicit citizens / permanent-residents-only statement wins; a bare
    # "worldwide" / "international applicants" mention is not evidence (CLS: "advance
    # U.S. interests worldwide"; NSERC: "up to 15% to international applicants").
    negative = _INTL_FALSE.search(text)
    positive = _INTL_TRUE.search(text)
    if negative:
        intl: Optional[bool] = False
    elif positive:
        intl = True
    else:
        intl = None
    # Levels: one rule for every reader (core.levels), named about the applicant per sentence.
    found = {lv for sentence in fact_quotes.sentences(fact_quotes.normalise(text)) for lv in levels_rule.named(sentence)}
    return intl, [lv for lv in levels_rule.ORDER if lv in found]


# --------------------------------------------------------------------------- #
# Region / location
# --------------------------------------------------------------------------- #
_COMMON_SUFFIXES = frozenset((
    "ac.uk", "co.in", "co.jp", "co.nz", "co.uk", "com.au", "com.br", "com.cn", "com.sg",
    "edu.au", "edu.cn", "edu.tw", "gov.au", "gov.in", "gov.uk", "net.au", "org.au",
    "org.cn", "org.in", "org.uk", "ac.in", "res.in", "nic.in", "edu.in", "ac.jp", "ac.za",
    "edu.sg", "edu.hk", "ac.il", "org.nz", "ac.nz", "ac.kr", "co.za",
))


def registrable_domain(url: str) -> Optional[str]:
    try:
        host = (urlparse(str(url)).hostname or "").casefold().rstrip(".")
    except (TypeError, ValueError):
        return None
    labels = [x for x in host.split(".") if x]
    if len(labels) < 2:
        return None
    if ".".join(labels[-2:]) in _COMMON_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


_TLD_REGION = (
    ((".edu", ".gov", ".mil"), "US"),
    ((".ac.uk", ".gov.uk", ".co.uk", ".org.uk", ".uk"), "UK"),
    ((".ac.in", ".res.in", ".nic.in", ".gov.in", ".edu.in", ".co.in", ".in"), "India"),
    ((".ca",), "Canada"),
    ((".com.au", ".edu.au", ".gov.au", ".org.au", ".au"), "Australia"),
    ((".de", ".fr", ".ch", ".nl", ".es", ".it", ".se", ".dk", ".no", ".fi", ".be", ".at", ".ie",
      ".pl", ".pt", ".cz", ".eu", ".lu", ".gr", ".hu", ".ee", ".lt", ".lv", ".si", ".sk", ".hr", ".ro", ".bg"), "Europe"),
    ((".sg", ".jp", ".kr", ".cn", ".tw", ".hk", ".il", ".sa", ".ae", ".my", ".th", ".vn", ".id", ".ph", ".pk", ".bd", ".lk"), "Asia"),
    ((".za", ".ke", ".ng", ".gh", ".rw", ".ug", ".tz", ".et", ".eg", ".ma"), "Africa"),
    ((".br", ".mx", ".ar", ".cl", ".co", ".pe"), "Latin America"),
    ((".nz",), "New Zealand"),
)
_REGION_TEXT = (
    ("US", re.compile(r"\b(?:u\.?s\.?|united states|american)\s+(?:citizens?|residents?|nationals?|permanent residents?|students?|universit\w+)\b", re.I)),
    ("Canada", re.compile(r"\b(?:canadian\s+(?:citizens?|residents?|students?|universit\w+)|residents? of canada|canada)\b", re.I)),
    ("UK", re.compile(r"\b(?:uk|british|united kingdom)\s+(?:citizens?|residents?|students?|universit\w+)\b|\bresidents? of the (?:uk|united kingdom)\b", re.I)),
    ("India", re.compile(r"\b(?:indian\s+(?:citizens?|nationals?|students?|institutions?)|residents? of india|students? (?:from|in|of) india)\b", re.I)),
    ("Europe", re.compile(r"\b(?:eu|european|schengen)\s+(?:citizens?|nationals?|residents?|students?|countries|member states)\b|\bresidents? of (?:the )?(?:eu|europe)\b", re.I)),
    ("Australia", re.compile(r"\b(?:australian\s+(?:citizens?|residents?|students?)|residents? of australia)\b", re.I)),
)
_GLOBAL_TEXT = re.compile(
    r"\b(?:worldwide|global(?:ly)?\s+(?:programme|program|community|applicants?|fellows)|"
    r"open to (?:applicants|students|researchers|people) (?:from )?(?:all|any)|from (?:any|all) countr\w+|"
    r"all nationalities|anyone,? anywhere|around the world|international (?:applicants?|students?|fellows|researchers)|"
    r"open to applicants? (?:worldwide|globally|internationally)|applicants? (?:worldwide|from around the world)|"
    r"(?:applicants?|students?|candidates?) (?:of|from) any nationality)\b", re.I)
# Organisations whose programmes are not tied to the TLD of their site.
_KNOWN_ORG_REGION = (
    (("mlh.io", "ycombinator.com", "github.com", "githubstudentdeveloperpack.com", "google.com", "microsoft.com",
      "aws.amazon.com", "antler.co", "outreachy.org", "summerofcode.withgoogle.com", "openai.com",
      "mozilla.org", "linuxfoundation.org", "apache.org", "python.org", "rustfoundation.org"), "Global"),
    (("fulbright.org", "fulbrightonline.org", "nsf.gov", "thielfellowship.org", "knight-hennessy.stanford.edu"), "US"),
    (("chevening.org", "gatescambridge.org", "rhodeshouse.ox.ac.uk", "wellcome.org"), "UK"),
    (("erasmus-plus.ec.europa.eu", "marie-sklodowska-curie-actions.ec.europa.eu"), "Europe"),
)
_COUNTRY_REGION = (
    ("US", ("united states", "usa", "u.s.")),
    ("Canada", ("canada", "canadian")),
    ("UK", ("united kingdom", "england", "scotland", "wales", "britain", "british")),
    ("India", ("india", "indian")),
    ("Australia", ("australia", "australian")),
    ("Europe", ("germany", "france", "switzerland", "netherlands", "spain", "italy", "sweden", "denmark",
                "norway", "finland", "ireland", "austria", "belgium", "european union", "europe", "european")),
    ("Asia", ("japan", "korea", "singapore", "china", "hong kong", "taiwan", "malaysia", "indonesia",
              "philippines", "vietnam", "thailand", "pakistan", "bangladesh", "sri lanka")),
    ("Africa", ("nigeria", "kenya", "ghana", "south africa", "rwanda", "uganda", "tanzania", "ethiopia", "egypt")),
    ("Latin America", ("brazil", "mexico", "argentina", "chile", "colombia", "peru")),
)
_ELIGIBILITY_CUE = re.compile(r"eligib\w*|open to|must be|applicants?\s+(?:must|should|from)|residents?|citizens?", re.I)


# Region labels that name one country (ISO 3166-1 alpha-2); the others are continents or "Global".
REGION_COUNTRY = {"US": "US", "UK": "GB", "India": "IN", "Canada": "CA", "Australia": "AU", "New Zealand": "NZ"}


def region_from_host(url: str) -> Optional[str]:
    try:
        host = (urlparse(str(url)).hostname or "").casefold().rstrip(".")
    except (TypeError, ValueError):
        return None
    for domains, region in _KNOWN_ORG_REGION:
        if any(host == d or host.endswith("." + d) for d in domains):
            return region
    for suffixes, region in _TLD_REGION:
        if any(host.endswith(s) for s in suffixes):
            return region
    return None


# National country-code domains (ISO 3166-1 alpha-2, "uk" is GB). Left out on purpose: generic-use ccTLDs
# (.co, .io, .ai, .me, .tv ...: startups anywhere use them), .eu (no country) and .edu/.gov/.mil (a .edu
# site is usually but not always American: isb.edu is in India).
_CCTLD_COUNTRY = frozenset((
    "uk", "in", "ca", "au", "nz", "de", "fr", "ch", "nl", "es", "it", "se", "dk", "no", "fi", "be", "at", "ie",
    "pl", "pt", "cz", "lu", "gr", "hu", "ee", "lt", "lv", "si", "sk", "hr", "ro", "bg", "sg", "jp", "kr", "cn",
    "tw", "hk", "il", "sa", "ae", "my", "th", "vn", "id", "ph", "pk", "bd", "lk", "za", "ke", "ng", "gh", "rw",
    "ug", "tz", "et", "eg", "ma", "br", "mx", "ar", "cl", "pe",
))


def country_from_host(url: str) -> Optional[str]:
    """ISO-2 country of an official site's national country-code domain (``daad.de`` -> DE, ``ox.ac.uk`` ->
    GB), else None: a generic or organisation domain (.org, .com, .co, .eu, .edu) says nothing, nor does an
    organisation known to run its programmes everywhere (``_KNOWN_ORG_REGION``)."""
    try:
        host = (urlparse(str(url)).hostname or "").casefold().rstrip(".")
    except (TypeError, ValueError):
        return None
    if not host or any(host == d or host.endswith("." + d) for domains, _ in _KNOWN_ORG_REGION for d in domains):
        return None
    tld = host.rsplit(".", 1)[-1]
    if tld not in _CCTLD_COUNTRY:
        return None
    return "GB" if tld == "uk" else tld.upper()


def infer_region(url: str, text: str, structured: Optional[Dict] = None,
                 intl_eligible: Optional[bool] = None, remote: bool = False) -> Optional[str]:
    return infer_region_basis(url, text, structured, intl_eligible, remote)[0]


# How a region was found (infer_region_basis). Only "host" (the site's domain or TLD) is a guess a seed's own
# region_hint may replace: a .edu site is usually but not always American (isb.edu is in India).
REGION_FROM_HOST = "host"


# Region bases that are the page's own statement (``infer_region_basis``): eligibility limited to a country's
# people, the page's structured region, open-to-all or remote wording. The others (the domain, country words
# counted in the text or near an eligibility word) are guesses a seed's declared region beats.
STATED_REGION_BASES = frozenset(("restricted", "structured", "global", "remote"))


def infer_region_basis(url: str, text: str, structured: Optional[Dict] = None,
                       intl_eligible: Optional[bool] = None, remote: bool = False) -> Tuple[Optional[str], str]:
    """(region, basis): basis is "restricted" (eligibility limited to a country's people), "structured" (the
    page's stated region), "host" (domain/TLD), "global" (open-to-all wording), "text" (repeated country
    mentions), "eligibility" (a country near an eligibility cue), "remote", or "" when nothing was found."""
    structured = structured or {}
    text = text or ""
    if intl_eligible is False:
        counts = [(len(p.findall(text)), name) for name, p in _REGION_TEXT]
        counts = [item for item in counts if item[0]]
        if counts:
            return max(counts)[1], "restricted"
    hint = clean_text(structured.get("region_text", ""))
    if hint:
        for name, pattern in _REGION_TEXT:
            if pattern.search(hint + " citizens") or hint.casefold() in ("us", "usa", "united states", name.casefold()):
                return name, "structured"
        if re.search(r"worldwide|global|\bearth\b", hint, re.I):
            return "Global", "structured"
    region = region_from_host(url)
    if region:
        return region, REGION_FROM_HOST
    if intl_eligible is True or _GLOBAL_TEXT.search(text):
        return "Global", "global"
    counts = [(len(p.findall(text)), name) for name, p in _REGION_TEXT]
    counts = [item for item in counts if item[0] >= 2]
    if counts:
        return max(counts)[1], "text"
    country = country_near_eligibility(text)
    if country:
        return country, "eligibility"
    return ("Global/Remote", "remote") if remote else (None, "")


def country_near_eligibility(text: str) -> Optional[str]:
    """Region of the country most mentioned within ~160 chars of an eligibility cue."""
    text = text or ""
    scores: Dict[str, int] = {}
    for cue in _ELIGIBILITY_CUE.finditer(text):
        window = text[max(0, cue.start() - 160): cue.end() + 160].casefold()
        for region, names in _COUNTRY_REGION:
            for name in names:
                if re.search(r"(?<![a-z])" + re.escape(name) + r"(?![a-z])", window):
                    scores[region] = scores.get(region, 0) + 1
    if not scores:
        return None
    best = max(scores.values())
    leaders = [region for region, score in scores.items() if score == best]
    return leaders[0] if len(leaders) == 1 else None


def fallback_region(record: Dict) -> Optional[str]:
    """Last-resort region for a programme row that has none."""
    for key in ("official_url", "application_url"):
        region = region_from_host(record.get(key) or "")
        if region:
            return region
    if record.get("organizer_domain"):
        region = region_from_host("https://{}/".format(record["organizer_domain"]))
        if region:
            return region
    text = " ".join(str(record.get(k) or "") for k in ("eligibility", "description", "requirements", "summary"))
    if record.get("intl_eligible") is True or _GLOBAL_TEXT.search(text):
        return "Global"
    return country_near_eligibility(text)


_LOC_STOPWORDS = frozenset((
    "is", "are", "was", "were", "be", "been", "being", "designed", "will", "would", "can",
    "could", "should", "may", "must", "our", "we", "you", "your", "their", "this", "that",
    "these", "those", "which", "who", "program", "programme", "apply", "application", "offers",
    "offer", "provide", "provides", "includes", "help", "helps", "learn", "work", "works",
    "join", "has", "have", "had", "do", "does", "not", "the", "a", "an", "to", "for", "with",
    "from", "by", "at", "on", "it", "its", "as", "or", "if", "when", "while", "about", "how",
    "what", "all", "any", "more", "than", "each", "every", "also", "over", "into", "through",
))


def clean_location(value) -> Optional[str]:
    """Return a short place-like string or ``None`` for junk/prose fragments."""
    text = clean_text(value)
    if is_placeholder(text):
        return None
    if len(text) > 40 or text.endswith((".", "?", "!", ":")) or re.search(r"[@<>{}|\\/]|https?:|\d{4,}", text):
        return None
    words = re.findall(r"[^\W\d_][\w'’.-]*", text, re.UNICODE)
    if not words or len(words) > 6:
        return None
    lowered = [w.casefold().strip(".'’-") for w in words]
    # "of"/"and"/"in" appear in real places ("United States of America", "Trinidad and Tobago").
    if any(w in _LOC_STOPWORDS for w in lowered):
        return None
    if not any(w[0].isupper() for w in words):
        return None
    return text


# --------------------------------------------------------------------------- #
# Logo
# --------------------------------------------------------------------------- #
def _abs_https(value, base: str) -> Optional[str]:
    value = clean_text(value)
    if not value or value.startswith(("data:", "javascript:", "#")):
        return None
    try:
        resolved = urljoin(base or "", value)
        parsed = urlparse(resolved)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return "https://" + resolved.split("://", 1)[1]


def _icon_size(sizes: str, href: str) -> int:
    best = 0
    for match in re.finditer(r"(\d+)x(\d+)", sizes or ""):
        best = max(best, min(int(match.group(1)), int(match.group(2))))
    if not best and (sizes == "any" or href.lower().split("?")[0].endswith(".svg")):
        best = 512
    return best


_GENERIC_SITE_NAMES = frozenset((
    "home", "homepage", "welcome", "news", "blog", "index", "main", "website", "site", "official website",
    "apply", "application", "login", "sign in", "page", "untitled",
))
_HOSTLIKE = re.compile(r"^[\w.-]+\.[a-z]{2,}$", re.I)
# Hosting services: their og:site_name is the service's name ("Google Docs", "Medium"), not the organiser's.
_HOSTING_HOSTS = org_names.HOSTING_HOSTS  # one list (core.org_names)


def page_site_name(structured: Dict, base_url: str) -> Optional[str]:
    """The site's own name as its page states it (``og:site_name``), for an organiser stored only as
    a hostname ("amazon.science"). Never from an aggregator or application-platform page (their
    name is not the organiser's), never a hostname or a generic word."""
    host = aggregators.host_of(base_url)
    if not aggregators.is_official_url(base_url) or any(host == h or host.endswith("." + h) for h in _HOSTING_HOSTS):
        return None
    name = clean_text((structured.get("meta") or {}).get("og:site_name") or "")
    if not (2 <= len(name) <= 80) or _HOSTLIKE.match(name) or name.casefold() in _GENERIC_SITE_NAMES:
        return None
    if aggregators.is_unofficial_org(name):
        return None
    return name


def pick_logo(structured: Dict, base_url: str) -> Optional[str]:
    """Prefer square logos/icons; absolute https only; never a share banner (og/twitter/JSON-LD
    images are not last-resort logos: the host favicon is the fallback downstream)."""
    base = base_url or structured.get("base_url", "")
    meta = structured.get("meta", {})
    icons = structured.get("icons", [])
    apple = sorted(((_icon_size(sz, href) or 180, href) for rel, sz, href in icons if "apple-touch-icon" in rel), reverse=True)
    regular = sorted(((_icon_size(sz, href), href) for rel, sz, href in icons
                      if "icon" in rel and "apple" not in rel and "mask" not in rel), reverse=True)
    og = meta.get("og:image") or meta.get("og:image:url") or meta.get("twitter:image")
    candidates = [structured.get("logo"), structured.get("logo_nested")]
    candidates += [href for _, href in apple[:1]]
    candidates += [href for size, href in regular if size >= 64][:1]
    if og and re.search(r"logo|icon|mark", og, re.I):
        candidates.append(og)
    candidates += [href for size, href in regular[:1]]
    for candidate in candidates:
        resolved = _abs_https(candidate, base)
        if resolved and not logos.is_share_banner(resolved):
            return resolved
    return None


# --------------------------------------------------------------------------- #
# Application link
# --------------------------------------------------------------------------- #
_APPLY_STRONG = re.compile(
    r"^\W*(?:apply(?:\s+(?:now|here|today|online|for\b.*|to\b.*))?|start\s+(?:your\s+|an\s+|the\s+)?application|"
    r"application\s+(?:portal|form|link|page|system)|submit\s+(?:your\s+|an\s+|the\s+)?application|"
    r"begin\s+(?:your\s+)?application|apply\s+online|open\s+application|go\s+to\s+application\s+portal)\W*$", re.I)
_APPLY_WEAK = re.compile(r"\bapply\b|\bapplication\s+(?:portal|form)\b", re.I)
_APPLY_BAD = re.compile(r"\b(?:how\s+to|tips|guide|faq|instructions?|requirements?|checklist|login|log in|sign in|status|deadline|webinar|advice|process)\b", re.I)
_APPLY_PORTAL_HOSTS = (
    "smapply.io", "smapply.org", "fluidreview.com", "submittable.com", "airtable.com",
    "forms.gle", "docs.google.com", "typeform.com", "tfaforms.net", "slideroom.com",
    "grants.gov", "formstack.com", "jotform.com", "workable.com", "ashbyhq.com",
    "lever.co", "greenhouse.io", "apply.", "wufoo.com", "cognitoforms.com", "surveymonkey.com",
    "zohoforms", "forms.office.com", "interfolio.com", "embark.", "smartsheet.com",
) + aggregators.PLATFORM_HOSTS  # an organiser's application portal is a trusted apply target


def find_application_link(links: Iterable[Tuple[str, str]], seed_url: str,
                          final_url: Optional[str] = None, name: Optional[str] = None,
                          org: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """Return ``(label, absolute_url)`` of the best Apply link on the page. With the programme's
    ``name`` (and ``org``), a link whose label names another programme or that is the site's
    general admissions page (``core.apply_label.foreign``) is not this programme's application."""
    base = final_url or seed_url
    page_domain = registrable_domain(base) or registrable_domain(seed_url)
    seed_domain = registrable_domain(seed_url)
    best = None
    for label, href in links:
        label, href = clean_text(label), (href or "").strip()
        if not label or not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        if len(label) > 70 or _APPLY_BAD.search(label):
            continue
        if is_vacancy_text(label) or is_vacancy_text(urlparse(href).path):
            continue
        strong = bool(_APPLY_STRONG.match(label))
        if not strong and not _APPLY_WEAK.search(label):
            continue
        resolved = urljoin(base, href)
        parsed = urlparse(resolved)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        if name and apply_label.foreign(label, resolved, base, name, org):
            continue
        domain = registrable_domain(resolved)
        host = parsed.netloc.lower()
        trusted = domain in (page_domain, seed_domain) or any(
            host.endswith(p) or host.startswith(p) for p in _APPLY_PORTAL_HOSTS)
        if not trusted:
            continue
        if resolved.rstrip("/") == (final_url or seed_url).rstrip("/"):
            continue
        rank = (0 if strong else 1, 0 if domain in (page_domain, seed_domain) else 1)
        if best is None or rank < best[0]:
            best = (rank, label, resolved)
    return (best[1], best[2]) if best else None


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Applicant-facing details: requirements, duration, covers, gender, age, amount
# --------------------------------------------------------------------------- #
_REQUIREMENT_PATTERNS = (
    ("personal statement", re.compile(r"\b(?:personal|motivation|purpose) statement\b|\bstatement of (?:purpose|interest)\b|\bessays?\b|\bletter of (?:interest|motivation)\b|\bcover letter\b", re.I)),
    ("recommendation letters", re.compile(r"\b(?:letters? of )?(?:recommendation|reference)s?(?: letters?)?\b|\breferees?\b", re.I)),
    ("transcript", re.compile(r"\btranscripts?\b|\bmark ?sheets?\b|\bacademic records?\b", re.I)),
    ("CV or resume", re.compile(r"\b(?:cv|curriculum vitae|r[eé]sum[eé])\b", re.I)),
    ("research proposal", re.compile(r"\bresearch (?:proposal|plan|statement)\b|\bproject proposal\b|\bproposal\b", re.I)),
    ("interview", re.compile(r"\binterviews?\b", re.I)),
    ("test scores", re.compile(r"\bGRE\b|\bTOEFL\b|\bIELTS\b|\bGATE score\b|\btest scores?\b", re.I)),
    ("portfolio", re.compile(r"\bportfolio\b|\bwork samples?\b|\bwriting samples?\b", re.I)),
    ("proof of enrolment", re.compile(r"\bproof of (?:enrol?lment|registration|status)\b|\benrol?lment verification\b", re.I)),
)
_COVERS_PATTERNS = (
    ("housing", re.compile(r"\b(?:housing|accommodations?|lodging|on-campus (?:housing|dorm)\w*|residence)\b", re.I)),
    ("travel", re.compile(r"\b(?:travel (?:costs?|expenses?|support|allowance|funds?|reimbursement)|airfare|round-trip (?:airfare|travel)|flights?)\b", re.I)),
    ("tuition", re.compile(r"\btuition\b", re.I)),
    ("meals", re.compile(r"\b(?:meals?|food allowance|board)\b", re.I)),
    ("health insurance", re.compile(r"\b(?:health|medical) insurance\b", re.I)),
    ("visa support", re.compile(r"\bvisa (?:support|fees?|sponsorship|assistance)\b", re.I)),
    ("research funds", re.compile(r"\b(?:research (?:funds?|allowance|expenses|budget)|conference travel|book allowance)\b", re.I)),
)
_COVERS_CONTEXT = re.compile(r"\b(?:cover(?:s|ed)?|provid(?:e|es|ed|ing)|include(?:s|d)?|funded|paid|free|receive|support(?:s|ed)?|reimburse\w*|allowance|stipend|offered|benefits?)\b", re.I)
_DURATION = re.compile(
    r"(?<![\d.])(\d{1,2}(?:\s?(?:-\s?to\b[\s-]?|-|–|to)\s?\d{1,2})?)[- ]?(week|month|year|day)s?\b(?:[- ]long)?\s*(?:(?:summer|research|internship|fellowship|programme|program|residency|placement|stay)\b)?", re.I)
_DURATION_CUE = re.compile(r"\b(?:duration|lasts?|last(?:ing)?|runs?|tenure|period of|for (?:a )?(?:period|term)|-week|-month|-year|weeks|months|years)\b", re.I)
_WOMEN = r"(?:female|wom[ae]n|girls?)"
# A sentence that limits the programme to women. "We encourage women to apply" or a menu's "Women in Science" does not.
_GENDER_WOMEN = re.compile(
    r"\b(?:open|available|restricted|limited|offered|awarded|reserved|exclusive(?:ly)?|designed|intended|only)\s+"
    r"(?:only\s+|exclusively\s+|solely\s+)?(?:to|for)\s+(?:[\w-]+\s+){0,3}?" + _WOMEN + r"\b|"
    r"\b" + _WOMEN + r"[- ]only\b|\bonly\s+" + _WOMEN + r"\b|"
    r"\b(?:must|should)\s+(?:be|identify\s+as)\s+(?:an?\s+)?(?:[\w-]+\s+){0,2}?" + _WOMEN + r"\b|"
    r"\b(?:scholarships?|fellowships?|grants?|awards?|programmes?|programs?|internships?)\s+for\s+(?:[\w-]+\s+){0,2}?"
    + _WOMEN + r"\b", re.I)
_NOT_ONLY_WOMEN = re.compile(r"\b(?:encourag\w*|welcom\w*|men and women|women and men|both|all genders?|regardless|prefer\w*|"
                             r"priorit\w*|under-?represented|minorit\w*|such as|including|not (?:only|limited|restricted))\b", re.I)
_UNDERREP = re.compile(r"\bunderrepresented\b|\bunder-represented\b|\bfirst[- ]generation\b|\bhistorically (?:black|marginali[sz]ed)\b|\blow[- ]income\b|\bdisadvantaged\b", re.I)
_AGE = re.compile(
    r"\b(?:(?:aged?|age limit(?: is)?|age)\s*(?:between|:)?\s*(\d{2})\s*(?:-|–|to|and)\s*(\d{2})|"
    r"(?:under|below|less than|not (?:more|older) than|up to|maximum age(?: of)?|no older than|younger than)\s+(\d{2})\s*(?:years?(?: of age| old)?|yrs)|"
    r"(?:aged?|age)\s+(?:of\s+)?(\d{2})\s*(?:years?)?\s*(?:or (?:younger|below|under|less))|"
    r"(\d{2})\s*(?:years?)?\s*(?:of age )?(?:or (?:younger|below|under|less)))", re.I)


def extract_requirements(text: str) -> List[str]:
    """Application components, only from sentences that talk about applying."""
    found: List[str] = []
    cue = re.compile(r"\b(?:appl\w+|submit\w*|upload\w*|require\w*|include\w*|provide\w*|must|should|attach\w*|need\w*|checklist|materials?|documents?)\b", re.I)
    for sentence in _sentence_split((text or "").replace("\xa0", " ")):
        if len(sentence) > 400 or not cue.search(sentence):
            continue
        for name, pattern in _REQUIREMENT_PATTERNS:
            if name not in found and pattern.search(sentence):
                found.append(name)
    return found


def extract_covers(text: str) -> List[str]:
    found: List[str] = []
    for sentence in _sentence_split((text or "").replace("\xa0", " ")):
        if len(sentence) > 400 or not _COVERS_CONTEXT.search(sentence):
            continue
        if re.search(r"\b(?:not (?:cover|include|provide)|does not|do not|cannot|must (?:arrange|pay|cover)|responsible for|at your own|own expense)\b", sentence, re.I):
            continue
        for name, pattern in _COVERS_PATTERNS:
            if name not in found and pattern.search(sentence):
                found.append(name)
    return found


# A count of years is also how a page states its history ("for 30 years"), an age or a time window. It is a
# duration only when the sentence ties the number to the award's own length, and never above 7 years (the
# longest study programmes and research grants).
_MAX_DURATION = {"day": 366, "week": 104, "month": 84, "year": 7}
_TENURE_BEFORE = re.compile(
    r"(?:\b(?:duration|tenure|term|period|length)\b[^.;]{0,30}?|\b(?:lasts?|lasting|runs? for|awarded for|funded for|"
    r"funding for|support(?:ed)? for|appointment (?:is )?for|appointed for|for (?:a )?(?:period|term) of|for up to|"
    r"for a maximum of|up to|a maximum of|spread over|payable over)\s*)$", re.I)
_TENURE_AFTER = re.compile(
    r"^\s*(?:[- ]long\b|(?:full[- ]time |part[- ]time |funded |postdoctoral |doctoral |phd |research )?"
    r"(?:fellowships?|programme|program|grants?|awards?|appointments?|positions?|scholarships?|studentships?|"
    r"contracts?|residency|terms?|duration|period)\b|of (?:funding|support)\b)", re.I)
_PAST_TENSE_BEFORE = re.compile(
    r"\b(?:past|last|previous|next|first|every|over the|more than|for over|nearly|almost|celebrat\w+|"
    r"history of|in the)\s*$", re.I)


# A number of months or years that is not the award's length: the kind of college ("a 2- or 4-year university"), a
# look back ("lived in Texas for the past 12 months"), how long a letter is valid or a check takes, the least time to
# give ("available for a minimum of 6 weeks"), the study one comes from ("graduating from a 2-year program").
_SCHOOL_KIND_AFTER = re.compile(
    r"^s?[- ]*(?:\(?\w+\)?[- ]+){0,4}?(?:colleges?|universit(?:y|ies)|institutions?|schools?|degrees?)\b", re.I)
_YEAR_PAIR = re.compile(r"\b(?:2|two)[- ]*(?:year)?s?[- ]*(?:,\s*(?:or|and)?|or|and|/|to)[- ]*(?:a )?(?:4|four)[- ]*years?\b", re.I)
_OTHER_LENGTH_BEFORE = re.compile(
    r"\b(?:(?:past|last|previous|preceding|prior)|(?:minimum(?: of)?|at least|no less than)|"
    r"(?:graduat\w+ from|enrolled in|attend\w*|completed)\s+(?:an?|the|their))\s*$", re.I)
_RANGE_IN_WORDS_AFTER = re.compile(r"^s?\s*(?:-|–|to)\s*(?:one|two|three|a)\s+(?:full\s+)?(?:year|month)s?\b", re.I)
_OTHER_CLOCK = re.compile(r"\bvalid(?:ity)?\b|\bexpir\w+|\bverif\w+|\bprocess(?:ing|ed)?\s+(?:takes?|time)\b|"
                          r"\breview\w*\s+(?:takes?|process|period)\b|\b(?:can|may|might|could)\s+take\b", re.I)


def _other_length(sentence: str, match: "re.Match", unit: str) -> bool:
    if (_OTHER_LENGTH_BEFORE.search(sentence[:match.start(1)])
            or _RANGE_IN_WORDS_AFTER.search(sentence[match.end(2):])):
        return True
    if unit != "year":
        return False
    return bool(_SCHOOL_KIND_AFTER.search(sentence[match.end(2):])
                or any(m.start() <= match.start(1) < m.end() for m in _YEAR_PAIR.finditer(sentence)))


def _is_tenure(sentence: str, match: "re.Match", amount: str, unit: str) -> bool:
    if max(int(n) for n in amount.split("-")) > _MAX_DURATION[unit]:
        return False
    if unit != "year":
        return True
    before, after = sentence[:match.start(1)], sentence[match.end(2):]
    after = after[1:] if after[:1] == "s" else after
    if _PAST_TENSE_BEFORE.search(before):
        return False
    hyphenated = sentence[match.end(1):match.start(2)] == "-"  # "a 2-year ..." is never a history
    return bool(hyphenated or _TENURE_BEFORE.search(before) or _TENURE_AFTER.search(after))


def _length_amount(match: "re.Match") -> str:
    """The number or range of a ``_DURATION`` match: "8- to 10" and "8 – 10" are "8-10"."""
    return re.sub(r"\s*(?:-\s?to\b|-|–|to)[\s-]*", "-", match.group(1))


_NUMBER_WORDS = {word: str(n) for n, word in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), 1)}
_NUMBER_WORD = re.compile(r"\b(?:{})\b(?=[\s-]*(?:to|week|month|year|{})\b)".format(
    "|".join(_NUMBER_WORDS), "|".join(_NUMBER_WORDS)), re.I)


def states_several_lengths(text: str) -> bool:
    """The page states more than one length ("12 weeks" for spring, "8 weeks" for summer): which one is this
    round's cannot be told."""
    digits = _NUMBER_WORD.sub(lambda m: _NUMBER_WORDS[m.group(0).lower()], text or "")
    return len({value for value, _ in _length_statements(digits)}) > 1


def duration_statement(text: str) -> Optional[Tuple[str, str]]:
    """``(duration, the page's sentence)`` of the first sentence that states the programme's own length."""
    return next(_length_statements(text), None)


def _length_statements(text: str) -> Iterator[Tuple[str, str]]:
    for sentence in _sentence_split((text or "").replace("\xa0", " ")):
        if len(sentence) > 300 or not _DURATION_CUE.search(sentence):
            continue
        if re.search(r"\b(?:deadline|notif\w+|within|before|after|prior|ago|cycle|reference|older|years? of age|years? old|experience)\b", sentence, re.I):
            continue
        if _OTHER_CLOCK.search(sentence):
            continue
        for match in _DURATION.finditer(sentence):
            amount = _length_amount(match)
            unit = match.group(2).lower()
            if _other_length(sentence, match, unit) or not _is_tenure(sentence, match, amount, unit):
                continue
            if amount == "1":
                yield "1 " + unit, sentence.strip()
                continue
            if "-" not in amount and unit == "day" and int(amount) > 31:
                continue
            yield "{} {}s".format(amount, unit), sentence.strip()


def extract_duration(text: str) -> Optional[str]:
    stated = duration_statement(text)
    return stated[0] if stated else None


def plausible_duration(value: Optional[str]) -> Optional[str]:
    """A stored duration as it may be served: a value longer than any award lasts is dropped."""
    match = re.match(r"\s*(?:(\d+)\s*(?:-|–|to)\s*)?(\d+)\s*-?\s*(day|week|month|year)s?\b", str(value or ""), re.I)
    if match and int(match.group(2)) > _MAX_DURATION[match.group(3).lower()]:
        return None
    return value


# In these categories a page mostly speaks of other lengths (the degree, the kind of college, a residence rule), so
# the length must stand right after the award's own words ("for up to 4 years").
_AWARD_LENGTH_ONLY = frozenset({"scholarship", "scholarships", "grant", "grants"})


def _award_length(value: str, quote: str) -> bool:
    return any(_length_amount(m) == value.split(" ")[0] and _TENURE_BEFORE.search(quote[:m.start(1)])
               for m in _DURATION.finditer(quote))


def served_duration(row: Dict) -> Optional[str]:
    """A row's duration as it may be served: a plausible length; a scholarship's or grant's only when its stored
    sentence ties it to the award."""
    value = plausible_duration(row.get("duration"))
    if not value or str(row.get("category") or "").lower() not in _AWARD_LENGTH_ONLY:
        return value
    evidence = row.get("official_evidence")
    item = evidence.get("duration") if isinstance(evidence, dict) else None
    quote = str(item.get("quote") or "") if isinstance(item, dict) else ""
    return value if _award_length(value, quote) else None


def gender_quote(text: str) -> Optional[str]:
    """The sentence that limits the programme to women, else None."""
    for sentence in _sentence_split((text or "").replace("\xa0", " ")):
        if len(sentence) <= 300 and _GENDER_WOMEN.search(sentence) and not _NOT_ONLY_WOMEN.search(sentence):
            return sentence
    return None


def names_women(name: Optional[str]) -> bool:
    """The programme's own name says it is for women ("SBI Scholarship for Women", "Women in STEM Fellowship")."""
    return bool(re.search(r"\b(?:wom[ae]n(?:'s)?|girls?|female)\b", name or "", re.I))


def extract_underrepresented(text: str) -> bool:
    for sentence in _sentence_split((text or "").replace("\xa0", " ")):
        if _UNDERREP.search(sentence) and re.search(r"\b(?:eligible|open to|priority|prefer\w*|designed|aimed|for|target\w*|encourage\w*|seek\w*)\b", sentence, re.I) and len(sentence) < 300:
            return True
    return False


def extract_age_limit(text: str) -> Optional[str]:
    match = _AGE.search(text or "")
    if not match:
        return None
    lo, hi, under, over1, over2 = match.groups()
    if lo and hi and 14 <= int(lo) < int(hi) <= 70:
        return "{}-{} years".format(lo, hi)
    maximum = under or over1 or over2
    if maximum and 17 <= int(maximum) <= 70:
        return "up to {} years".format(maximum)
    return None


_AMOUNT_TEXT = re.compile(r"^(?:Up to )?(?P<sym>CA\$|A\$|US\$|[$€£₹]|[A-Z]{3})\s?(?P<num>[\d,]+(?:\.\d+)?)(?P<mult>[KM])?(?:\u2013(?:CA\$|A\$|US\$|[$€£₹])?(?P<num_hi>[\d,]+(?:\.\d+)?))?")
# A page of a country that calls its own money "$" means its own ("$10,000" on an .edu.au page).
_DOLLAR_OF_DOMAIN = {"au": "AUD", "nz": "NZD", "ca": "CAD", "sg": "SGD", "hk": "HKD"}
_US_DOLLARS = re.compile(r"US\s?\$|\bUSD\b|\bU\.?S\.? dollars?\b", re.I)


def page_currency(code: Optional[str], url: Optional[str], quote: Optional[str] = None) -> Optional[str]:
    """``code``, or the page's own dollar when a bare "$" was read as USD on a national domain."""
    tld = (urlparse(str(url or "")).hostname or "").rsplit(".", 1)[-1].casefold()
    if code != "USD" or tld not in _DOLLAR_OF_DOMAIN or _US_DOLLARS.search(str(quote or "")):
        return code
    return _DOLLAR_OF_DOMAIN[tld]


_SYMBOL_CODE = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "CA$": "CAD", "A$": "AUD"}


def normalise_funding(funding_text: Optional[str]) -> Dict:
    """Split the short funding text into amount/currency/period (best effort)."""
    out: Dict = {}
    match = _AMOUNT_TEXT.match(funding_text or "")
    if not match:
        return out
    sym = match.group("sym")
    code = _SYMBOL_CODE.get(sym, sym if len(sym) == 3 else None)
    if not code:
        return out
    number = float(match.group("num").replace(",", ""))
    number *= {"K": 1e3, "M": 1e6}.get(match.group("mult") or "", 1)
    out["funding_amount"] = int(number) if number == int(number) else number
    if match.group("num_hi"):
        high = float(match.group("num_hi").replace(",", ""))
        out["funding_amount_max"] = int(high) if high == int(high) else high
    out["funding_currency"] = code
    lowered = (funding_text or "").casefold()
    out["funding_period"] = next((p for p in ("week", "month", "year") if "per " + p in lowered), "total")
    return out


# Hosts that are never a programme's official source: every aggregator (core.aggregators, the one
# list) plus code hosts, forums and blogs.
_NOT_OFFICIAL_SOURCE_HOSTS = ("github.com", "githubusercontent.com", "reddit.com", "medium.com")
_AGGREGATOR_HOSTS = aggregators.AGGREGATOR_HOSTS + _NOT_OFFICIAL_SOURCE_HOSTS  # alias


def source_kind(url: str) -> str:
    domain = registrable_domain(url) or ""
    host = (urlparse(str(url)).hostname or "").casefold()
    if aggregators.is_aggregator_host(host) or any(
            host == h or host.endswith("." + h) or domain == h for h in _NOT_OFFICIAL_SOURCE_HOSTS):
        return "aggregator"
    return "official"


_MONTH_RX = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_MONTHS_NUM = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_PROGRAM_RANGE = re.compile(
    r"\b(?:program(?:me)?|internship|fellowship|summer|session|term|cohort|research|dates?|held|runs?|takes place|begins?|starts?)\b[^.\n]{0,60}?"
    r"\b(" + _MONTH_RX + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\s*(?:,?\s*(20\d{2}))?\s*(?:-|–|—|to|through|until)\s*(?:(" + _MONTH_RX + r")\.?\s+)?(\d{1,2})(?:st|nd|rd|th)?,?\s*(20\d{2})", re.I)


def extract_program_dates(text: str, today: Optional[date] = None) -> Tuple[Optional[str], Optional[str]]:
    """Explicit 'Month d - Month d, yyyy' program run dates (never deadlines)."""
    for sentence in _sentence_split((text or "").replace("\xa0", " ")):
        if re.search(r"\b(?:deadline|apply by|applications? (?:due|close))\b", sentence, re.I):
            continue
        match = _PROGRAM_RANGE.search(sentence)
        if not match:
            continue
        m1, d1, y1, m2, d2, y2 = match.groups()
        try:
            n1 = _MONTHS_NUM[m1[:3].lower()]
            n2 = _MONTHS_NUM[(m2 or m1)[:3].lower()]
            year2 = int(y2)
            year1 = int(y1) if y1 else year2 - (1 if n1 > n2 else 0)
            return date(year1, n1, int(d1)).isoformat(), date(year2, n2, int(d2)).isoformat()
        except ValueError:
            continue
    return None, None


_RECURRING = re.compile(
    r"\b(?:annual(?:ly)?|each year|every year|yearly|next (?:year|cycle|round|intake|cohort)|upcoming (?:cycle|round|intake|cohort)|"
    r"applications? (?:will )?(?:re-?open|open again|open in)|check back|stay tuned|future (?:cycles?|cohorts?|rounds?)|"
    r"(?:summer|fall|spring|winter) 20\d{2})\b", re.I)
_NEXT_CYCLE_TEXT = re.compile(
    r"\b(?:applications? (?:will )?(?:re-?open|open)(?: again)?(?: in| on)?|next (?:application )?(?:cycle|round|intake|cohort|call)[^.]{0,40}?(?:opens?|begins?|starts?|in))\s+([A-Z][a-z]+(?:\s+\d{1,2}(?:st|nd|rd|th)?,)?\s*(?:20\d{2})?)", re.I)


def next_cycle_hint(text: str, last_deadline: Optional[date], today: date) -> Optional[str]:
    """Hint for a recurring programme whose last deadline has passed."""
    match = _NEXT_CYCLE_TEXT.search(text or "")
    if match:
        return clean_text("Next cycle: applications open {}".format(match.group(1))).rstrip(",")
    if last_deadline is not None:
        year = last_deadline.year + 1
        while date(year, last_deadline.month, min(last_deadline.day, 28)) < today:
            year += 1
        return "Last deadline {}; next cycle expected around {} {}".format(
            last_deadline.isoformat(), last_deadline.strftime("%B"), year)
    return None


_DISCONTINUED = re.compile(
    r"\b(?:discontinued|no longer (?:accept|offer|available|running)|(?:has|was) (?:now )?ended|final cohort|"
    r"(?:is|be|was) the final year|sunset|cancel+ed|suspended|no plans to (?:accept|offer|run)|"
    r"will not (?:be offered|run)(?!\s+in\s+20\d\d))\b", re.I)
# "The application period has ended" closes one round, not the programme.
_ROUND_ENDED = re.compile(r"\b(?:applications?|application\s+\w+|submissions?|registration|call|deadline)\s+(?:has|was)\s+(?:now\s+)?ended\b", re.I)


def is_discontinued(text: str) -> bool:
    """The page says the programme ended for good (discontinued, final cohort ...). Never
    "final year students", and never only that one application round has ended."""
    return bool(_DISCONTINUED.search(_ROUND_ENDED.sub(" ", text or "")))


# More than two yearly cycles without a new date: not expected again from this page.
STALE_DEADLINE_DAYS = 800


def is_recurring_programme(text: str, last_deadline: Optional[date], today: date, year_stated: bool = True) -> bool:
    if is_discontinued(text):
        return False
    age = (today - last_deadline).days if last_deadline is not None else None
    if age is not None and age > STALE_DEADLINE_DAYS and year_stated:
        return False
    if age is not None and age <= 400:
        return True
    return bool(_RECURRING.search(text or ""))


CITIZENS_ONLY = "open to citizens/residents only"
INTERNATIONAL = "international applicants eligible"


def stated_access(record: Dict) -> Optional[str]:
    """Who may apply, only as an official sentence states it (``core.applicant_countries``, else the stored
    eligibility sentence). ``intl_eligible`` alone has no quote behind it and claims nothing here."""
    mode = applicant_countries.applicant_countries(record)["mode"]
    if mode == "unknown":
        mode = (applicant_countries.classify_quote(record.get("eligibility"), record.get("official_url")) or {}).get("mode")
    return {"only": CITIZENS_ONLY, "open": INTERNATIONAL}.get(mode)


def build_summary(record: Dict) -> Optional[str]:
    """Neutral 1-2 sentence summary composed only from extracted facts."""
    name, org = record.get("programme_name"), record.get("organizer")
    stated = record.get("organizer_name")
    if org_names.is_hostname(org) and isinstance(stated, dict) and stated.get("name"):
        org = stated["name"]  # the name the organiser's site states, not its host
    if not name:
        return None
    levels = [l for l in (record.get("levels") or []) if l]
    audience = {"high school": "high-school students", "undergraduate": "undergraduates", "graduate": "graduate students",
                "phd": "PhD students", "postdoc": "postdocs", "early-career": "early-career researchers"}
    who = ", ".join(audience.get(l, l) for l in levels[:3])
    first = "{} is offered by {}".format(name, org) if org and org.casefold() not in name.casefold() else name
    bits = []
    if who:
        bits.append("for {}".format(who))
    if record.get("region") and record["region"] != "Global":
        bits.append("in {}".format(record["region"]))
    elif record.get("region") == "Global":
        bits.append("open worldwide" if record.get("intl_eligible") is not False else "")
    sentence = (first + (" " + " ".join(b for b in bits if b) if any(bits) else "")).strip() + "."
    facts = []
    if record.get("funding") and not is_placeholder(record["funding"]):
        facts.append("Funding: {}".format(record["funding"]))
    if record.get("duration"):
        facts.append("duration {}".format(record["duration"]))
    if record.get("deadline"):
        facts.append("deadline {}".format(record["deadline"]))
    elif record.get("next_cycle_hint"):
        facts.append(record["next_cycle_hint"][0].lower() + record["next_cycle_hint"][1:])
    access = stated_access(record)
    if access:
        facts.append(access)
    if facts:
        sentence += " " + "; ".join(facts)[0].upper() + "; ".join(facts)[1:] + "."
    return truncate(sentence, 320)


def extract_details(text: str, today: Optional[date] = None) -> Dict:
    """All applicant-facing detail fields we can pull from visible text."""
    out: Dict = {}
    reqs = extract_requirements(text)
    if reqs:
        out["requirements"] = reqs
    covers = extract_covers(text)
    if covers:
        out["covers"] = covers
    stated = duration_statement(text)
    if stated:
        out["duration"], out["_duration_quote"] = stated
    women = gender_quote(text)
    if women:
        out["gender"], out["_gender_quote"] = "women", women
    if extract_underrepresented(text):
        out["underrepresented"] = True
    age = extract_age_limit(text)
    if age:
        out["age_limit"] = age
    start, end = extract_program_dates(text, today)
    if start and end:
        out["start_date"], out["end_date"] = start, end
    return out


def quoted_facts(out: Dict, text: str) -> None:
    """Eligibility and funding backed by a statement quote (``core.fact_quotes``).

    An extracted eligibility quote that does not state who can apply, or a funding
    quote that is a fragment or an organisation's total, gives way to the page's own
    statement sentence; with none, a fragment or total is dropped (a wrong fact is
    worse than none) and any other extracted value stays. The value then comes from
    the quote: eligibility is the sentence, funding is ``extract_funding`` of it."""
    legacy = out.get("_eligibility_quote")
    if not (legacy and fact_quotes.eligibility_ok(legacy)):
        quote = fact_quotes.eligibility_quote(text)
        if quote:
            out["eligibility"], out["_eligibility_quote"] = truncate(quote, 200), quote
        elif legacy and fact_quotes.is_fragment(legacy):
            out.pop("eligibility", None)
            out.pop("_eligibility_quote", None)
    legacy = out.get("_funding_quote")
    if legacy and (fact_quotes.is_fragment(legacy) or fact_quotes.not_an_award(legacy)):
        for key in ("funding", "_funding_quote", "funding_amount_usd"):
            out.pop(key, None)
    if fact_quotes.one_application_for_many(text):
        return  # each award has its own amount
    box = fact_quotes.labelled_award(text)  # the page's own "Award value" box says it best
    value, usd, _ = extract_funding("Award " + box) if box else (None, None, None)
    if value:
        out.update({"funding": value, "_funding_quote": box, "_funding_box": True, "funding_amount_usd": usd})
    if not out.get("funding"):
        quote = fact_quotes.funding_quote(text)
        value, usd, _ = extract_funding(quote) if quote else (None, None, None)
        if value:
            out["funding"], out["_funding_quote"] = value, quote
            if usd:
                out["funding_amount_usd"] = usd


def experience_quote(text: str, html: str = "", name: Optional[str] = None) -> Optional[str]:
    """The page's own sentence that makes the programme experienced-only (``core.audience.experience_statement``:
    N years of professional experience, mid-career / established, working professionals / journalists /
    investors, a doctorate already held), else None. Only complete statements on their own line or sentence
    (never a menu item or a first-person story), never one from a partner country's section of a
    multi-country page. Stored as ``official_evidence.experience``, read again at serving time."""
    sentences = [s for s in audience_rules._sentences(text or "")
                 if fact_quotes._statement(s) and not fact_quotes._not_a_rule(s)]
    found = audience_rules.experience_statement(sentences, name)
    if not found or (html and page_sections.section_country(html, found.quote)):
        return None
    return found.quote


APPLICANTS_QUOTE_MAX = applicant_countries.QUOTE_MAX


def applicants_quote(text: str, html: str = "", url: str = "") -> Optional[str]:
    """The page's own sentence on who may apply by citizenship or residence ("open to applicants of any
    nationality", "Applicants must be U.S. citizens or permanent residents"), judged by the one rule
    ``core.applicant_countries.classify_quote``, from the page's main content (never site chrome). Sentences
    in one partner country's section of a multi-country page are not the programme's rule. When the page's
    sentences disagree (one says open, another restricts) there is none: a wrong verdict hides real
    opportunities, so the row keeps no statement."""
    first: Optional[str] = None
    modes = set()
    for sentence in fact_quotes.sentences(fact_quotes.normalise(text)):
        if len(sentence) > APPLICANTS_QUOTE_MAX:
            continue
        verdict = applicant_countries.classify_quote(sentence, url)
        if not verdict or (html and page_sections.section_country(html, sentence)):
            continue
        modes.add(verdict["mode"])
        first = first or sentence
    return first if len(modes) == 1 else None


# Delivery the page states: the whole programme runs online (open to any location).
_REMOTE_PROGRAMME = re.compile(
    # The programme itself, never an info session or a step ("The webinar will be held online").
    r"\b(?:fully\s+remote|remote\s+program|virtual\s+program|online\s+program|100%\s+(?:remote|online)|"
    r"(?:program(?:me)?|fellowship|internship|course|school|camp|cohort|mentorship|bootcamp|accelerator)\s+"
    r"(?:is|are|will\s+be)\s+(?:(?:held|run|conducted|delivered|hosted|offered)\s+)?"
    r"(?:entirely\s+|fully\s+|completely\s+|exclusively\s+)?(?:online|virtual(?:ly)?|remote)\b)", re.I)


ENRICH_KEYS = ("description", "funding", "eligibility", "location", "region", "logo_url",
               "organizer_domain", "application_url", "funding_amount_usd", "intl_eligible",
               "levels", "deadline_basis", "start_date", "end_date") + (
    "requirements", "duration", "covers", "gender", "age_limit", "underrepresented",
    "funding_currency", "funding_amount", "funding_period", "source_kind", "opening_date",
    "summary", "next_cycle_hint", "last_deadline")


def enrich_fields(html: str, text: str, url: str, final_url: Optional[str] = None,
                  links: Optional[List[Tuple[str, str]]] = None,
                  structured: Optional[Dict] = None, name: Optional[str] = None, org: Optional[str] = None) -> Dict:
    """Return only the fields we could extract (never placeholders). ``name``: the programme's
    name, a level source only where the page writes it out (``core.level_proof.read_page``)."""
    base = final_url or url
    structured = structured or parse_structured(html, base)
    out: Dict = {}
    description = extract_description(html, structured)
    if description:
        out["description"] = description
    funding, usd, funding_quote = extract_funding(text)
    if structured.get("funding") and not funding:
        funding, usd, funding_quote = structured["funding"], structured.get("funding_usd"), None
    if funding:
        out["funding"] = funding
        if usd:
            out["funding_amount_usd"] = usd
        if funding_quote:
            out["_funding_quote"] = funding_quote
    cost, cost_quote = application_cost(text)
    if cost:
        out["application_cost"] = cost
        out["_application_cost_quote"] = cost_quote
    eligibility, cues = extract_eligibility(text)
    if eligibility and not fact_quotes.not_an_entry_rule(eligibility):
        out["eligibility"] = eligibility
        out["_eligibility_quote"] = eligibility
    quoted_facts(out, text)
    lists_awards = level_proof.lists_awards(text, name, org)
    if lists_awards and out.get("_eligibility_quote") and level_proof.of_sentence(out["_eligibility_quote"]).all:
        # On a list of awards, one award's level rule is not the page's.
        out.pop("eligibility", None)
        out.pop("_eligibility_quote", None)
    # ``text`` keeps the page's blocks apart; text joined across them runs a list into one long sentence.
    applicants = applicants_quote(text, html, base)
    if applicants:
        out["_applicants_quote"] = applicants
    experience = experience_quote(text, html, name)
    if experience:
        out["_experience_quote"] = experience
    if out.get("_eligibility_quote") and page_sections.section_country(html, out["_eligibility_quote"]):
        # One partner country's rule on a multi-country page is not the programme's eligibility.
        out.pop("eligibility", None)
        out.pop("_eligibility_quote", None)
    # The page's own list of entry conditions, when it has one, is the eligibility: one sentence of it is not.
    listed = None if lists_awards else eligibility_list.read(html, name, org)
    if listed:
        out["eligibility"] = out["_eligibility_quote"] = listed.text
        out["_eligibility_list"] = True
    flag_text = " ".join(cues + [structured.get("audience", ""), out.get("description", "")])
    intl, _ = eligibility_flags(flag_text if flag_text.strip() else "")
    if intl is None:
        # Whole-page fallback for explicit statements only.
        intl, _ = eligibility_flags(text)
    if intl is not None:
        out["intl_eligible"] = intl
    # Levels only from a page sentence about the applicants (or the name as the page writes it),
    # kept with that sentence as the level's quote.
    from_list = level_proof.read_listed(listed.items, name, org, text) if listed else None
    levels, level_quote = from_list if from_list is not None else level_proof.read_page(text, name, html, org)
    if levels:
        out["levels"], out["_level_quote"] = levels, level_quote
        if from_list is not None:
            out["_level_list"] = True
    remote_match = _REMOTE_PROGRAMME.search(text)
    remote = bool(remote_match)
    # The region is never read from site chrome: a menu listing "SWE Around the World: Africa, Europe,
    # India" says where the organiser has affiliates, not where this programme is.
    region, basis = infer_region_basis(base, " ".join(cues) or (content_text(html) or text)[:4000],
                                       structured, intl, remote)
    if region:
        out["region"] = region
        out["_region_basis"] = basis
    location = clean_location(structured.get("location_text"))
    page = [fact_quotes.normalise(text)]
    if location:
        out["location"] = location
        location_quote = page_facts.place_quote(page, location)
    elif remote:
        out["location"] = "Remote"
        out["remote"] = True
        location_quote = page_facts.place_quote(page, remote_match.group(0))
    else:
        location_quote = None
    if location_quote:
        # The page writes the place out: the quote for the location fact.
        out["_location_quote"] = location_quote
    site_name = page_site_name(structured, base)
    if site_name:
        out["site_name"] = site_name
    logo = pick_logo(structured, base)
    if logo:
        out["logo_url"] = logo
    domain = registrable_domain(base) or registrable_domain(url)
    if domain:
        out["organizer_domain"] = domain
    named = org_names.page_name(html, base)
    if named:
        # The organiser's name as the page states it about its own site (og:site_name / JSON-LD).
        out["_organizer_name"] = {"name": named[0], "source": "page_" + named[1], "url": base}
    for key in ("start_date", "end_date"):
        if structured.get(key):
            out[key] = structured[key]
    # Never from site chrome: a menu's "Women in Science" says nothing about this programme.
    details = extract_details(content_text(html) or text)
    for key, value in details.items():
        if key in ("start_date", "end_date") and out.get(key):
            continue
        out.setdefault(key, value)
    out.update(normalise_funding(out.get("funding")))
    if out.get("funding_currency"):
        out["funding_currency"] = page_currency(out["funding_currency"], base,
                                                "{} {}".format(out.get("funding"), out.get("_funding_quote") or ""))
    out["source_kind"] = source_kind(url)
    if links:
        apply_link = find_application_link(links, url, final_url, name=name)
        # No Apply link: the official page stays the action link. A PDF found by its label
        # (holiday notices, director appointments, passport guides) is never the application.
        if apply_link:
            out["application_url"] = apply_link[1]
            out["_application_label"] = apply_link[0]
    return out
