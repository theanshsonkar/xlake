"""Country sections of a multi-country page (pure, no I/O).

Some official pages list one programme for many partner countries, one section per
country ("Taiwan - 2027 Cohort Eligibility", "India", "Mexico" ...), each with its own
eligibility. A sentence from one such section ("Applicants must be Taiwanese citizens
enrolled ... at a Taiwanese University") is that country's rule, not the programme's.

``section_country(html, quote)`` returns the ISO-2 code of the country section that
holds ``quote`` when the page has at least ``MIN_COUNTRY_SECTIONS`` section labels
(h2-h6 or an accordion ``<summary>``) that each name exactly one country, at least
that many different countries among them, the nearest label before the quote is one
of them, and the quote itself names that country; else None. The collector then keeps no eligibility from that quote (``programme_enrich``): a missing
fact is better than a wrong one.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from core import applicant_countries, name_match, page_subject

MIN_COUNTRY_SECTIONS = 3
_LABEL_TAGS = frozenset(("h2", "h3", "h4", "h5", "h6", "summary"))
_SKIP_TAGS = frozenset(("script", "style", "noscript", "template"))


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").casefold())


class _Stream(HTMLParser):
    """Document-order text with section labels marked: [(is_label, text)]."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: List[Tuple[bool, str]] = []
        self._label: Optional[str] = None
        self._buffer: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _LABEL_TAGS and self._label is None:
            self._label, self._buffer = tag, []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag == self._label:
            self.items.append((True, " ".join(self._buffer)))
            self._label, self._buffer = None, []

    def handle_data(self, data):
        if self._skip or not data.strip():
            return
        if self._label is not None:
            self._buffer.append(data.strip())
        else:
            self.items.append((False, data.strip()))


def _country(label: str) -> Optional[str]:
    codes = [c for c in applicant_countries.countries_named(label)]
    return codes[0] if len(codes) == 1 else None


def section_country(html: str, quote: object) -> Optional[str]:
    """ISO-2 code of the country section holding ``quote`` on a multi-country page, else None."""
    needle = _key(quote)[:60]
    if len(needle) < 20 or not html:
        return None
    stream = _Stream()
    try:
        stream.feed(html)
        stream.close()
    except (TypeError, ValueError):
        return None
    labels = [_country(text) for is_label, text in stream.items if is_label]
    countries = [c for c in labels if c]
    if len(set(countries)) < MIN_COUNTRY_SECTIONS:
        return None
    # Find the quote in the running body text; the label in force there is its section.
    current: Optional[str] = None
    body = ""
    for is_label, text in stream.items:
        if is_label:
            current, body = _country(text), ""
            continue
        body += _key(text)
        if needle in body:
            # The quote itself must name its section's country ("Taiwanese citizens").
            return current if current and current in applicant_countries.countries_named(quote) else None
    return None


_AWARD_NOUNS = frozenset(name_match.tokens(
    "scholarship fellowship studentship bursary award prize grant internship"))


def other_award_section(html: str, quote: object, name: object, org: object = None) -> bool:
    """A page that lists several awards dates each in its own section. True when ``quote`` sits under a
    heading that names another award (a programme noun, and none of this programme's distinctive words)
    while some other heading of the page carries all of them: this programme has its own section, and
    the quote is not in it. A quote under a generic heading ("Key dates", "How to apply") is never judged."""
    needle = _key(quote)[:60]
    own = set(page_subject.name_words(name)) - set(name_match.tokens(org))  # a heading rarely repeats the organiser
    if len(needle) < 20 or not own or not html:
        return False
    stream = _Stream()
    try:
        stream.feed(html)
        stream.close()
    except (TypeError, ValueError):
        return False
    labels = [set(name_match.tokens(text)) for is_label, text in stream.items if is_label]
    if not any(own <= words for words in labels):
        return False
    heading, body, found = "", "", []
    for is_label, text in stream.items:
        if is_label:
            heading, body = text, ""
            continue
        body += _key(text)
        if needle in body:
            found.append(heading)
            body = ""
    # Every place the quote appears is another award's section.
    return bool(found) and all(
        set(name_match.tokens(h)) & _AWARD_NOUNS and page_subject.name_words(h)
        and not own & set(name_match.tokens(h)) for h in found)


_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"))


class _Cards(HTMLParser):
    """Blocks that open with a link to another page: [(title, path, text)]. A card is one of two or more neighbours
    of the same tag and class."""

    def __init__(self, own: str):
        super().__init__(convert_charrefs=True)
        self.own = own
        self.cards: List[Tuple[str, str, str]] = []
        self._stack: List[dict] = [self._node("", "")]
        self._skip = 0

    @staticmethod
    def _node(tag: str, kind: str) -> dict:
        return {"tag": tag, "kind": kind, "text": "", "title": "", "path": None, "href": None, "children": []}

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        if tag in _VOID or self._skip:
            return
        a = dict(attrs)
        node = self._node(tag, "{}.{}".format(tag, a.get("class") or ""))
        node["href"] = a.get("href") if tag == "a" else None
        self._stack.append(node)

    def handle_data(self, data):
        if self._skip or not data.strip():
            return
        href = next((n["href"] for n in reversed(self._stack) if n["href"]), None)
        for node in self._stack:
            if not node["text"]:  # the block's first words: its title when they are a link
                node["path"], node["title"] = href, data.strip()
            node["text"] += " " + data.strip()

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip or not any(n["tag"] == tag for n in self._stack[1:]):
            return
        while len(self._stack) > 1:
            node = self._stack.pop()
            self._close(node)
            self._stack[-1]["children"].append(node)
            if node["tag"] == tag:
                break

    def finish(self):
        while len(self._stack) > 1:
            node = self._stack.pop()
            self._close(node)
            self._stack[-1]["children"].append(node)
        self._close(self._stack[0])

    def _close(self, node: dict) -> None:
        kinds = [c["kind"] for c in node["children"]]
        for child in node["children"]:
            if child["path"] and kinds.count(child["kind"]) > 1 and self._elsewhere(child["path"]):
                self.cards.append((child["title"], child["path"], child["text"]))
        node["children"] = []

    def _elsewhere(self, href: str) -> bool:
        """Another page of this site that is not beneath this one: "/amplify/how-to-apply" and an outside application
        portal are still the page's own programme."""
        target, own = urlsplit(urljoin(self.own, href)), urlsplit(self.own)
        return target.netloc == own.netloc and not (target.path.rstrip("/") + "/").startswith(own.path.rstrip("/") + "/")


def other_programme_card(html: str, quote: object, name: object, url: str, org: object = None) -> bool:
    """A page ends with cards of other programmes, each a linked title and that programme's deadline. True when
    every place ``quote`` appears is inside such a card, whose title shares no distinctive word with ``name``."""
    needle = _key(quote)[:60]
    own = set(page_subject.name_words(name)) - set(name_match.tokens(org))
    if len(needle) < 12 or not own or not html:
        return False
    parser = _Cards(url)
    try:
        parser.feed(html)
        parser.close()
        parser.finish()
    except (TypeError, ValueError):
        return False
    whole = _key("".join(text for _, text in _items(html)))
    held = [title for title, _, text in parser.cards
            if needle in _key(text) and page_subject.name_words(title) and not own & set(name_match.tokens(title))]
    return bool(held) and whole.count(needle) <= len(held)


def _items(html: str) -> List[Tuple[bool, str]]:
    stream = _Stream()
    stream.feed(html)
    stream.close()
    return stream.items
