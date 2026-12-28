"""A page's own content: its HTML without site chrome (pure, no I/O).

A site prints the same menus, sidebars and footers on every page. They name other programmes and
their dates ("28 February 2027 · ANSO PhD Scholarship"), audiences ("Women in Science") and places,
so a fact read from them is not this page's. ``of(html)`` returns the page without them; every fact
of a programme page is read from it.

Chrome is what the page itself marks as such: ``<nav>``, ``<footer>``, ``<aside>``, the ARIA roles
navigation / contentinfo / complementary, or an element whose class or id is a chrome word ("sidebar",
"main-menu"), compared word by word, or a block of news cards ("related-posts", "elementor-posts-container"). ``<html>``, ``<body>``, ``<main>``, ``<article>`` and headings are
never chrome, whatever their class. ``<header>`` is kept: it often holds the page's title and dates. A box
named as this page's own facts ("at-a-glance", "key-facts") is kept inside a sidebar too, never inside a
menu, a footer or news cards.

The whole page is returned unchanged when what is left could not be the page: its first ``<h1>`` is
gone, or fewer than ``MIN_CHARS`` characters of text are left (a page that marks everything as a menu,
or never closes one).
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import List, Tuple

MIN_CHARS = 400
# Where the reader stands: in the page's own content, in a sidebar (a fact box may follow), in other chrome.
KEPT, SIDE, CHROME = "kept", "side", "chrome"
_TAGS = frozenset(("nav", "footer", "aside"))
_ROLES = frozenset(("navigation", "contentinfo", "complementary", "menu", "menubar"))
_NEVER = frozenset(("html", "head", "body", "main", "article", "h1", "h2", "h3", "table", "tbody", "tr", "td", "title"))
_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"))
_CHROME_WORDS = frozenset(("sidebar", "menu", "submenu", "megamenu", "navbar", "nav", "navigation", "breadcrumb",
                           "breadcrumbs", "footer", "cookie", "cookies"))
# "has-sidebar", "with-menu", "content-no-sidebar": the element beside the chrome, not the chrome.
_BESIDE = frozenset(("has", "with", "without", "no", "content", "page", "layout", "wrapper", "container", "body"))
# Cards of other pages under the text: "Read more" teasers that carry another programme's name and dates.
_CARDS = re.compile(r"(?:^|\s)(?:elementor-posts(?:-container)?|et_pb_blog_grid(?:_wrapper)?|(?:related|recent|latest)-(?:posts|news)|"
                    r"(?:(?:related|similar|other|more)-(?:programs?|programmes?|opportunit(?:y|ies)|grants?|awards?|scholarships?|fellowships?|funding|events?))|"
                    r"(?:[a-z]+-)?(?:tease|teaser)s?)(?=\s|$)", re.I)
# The page's own fact box beside its text.
_FACT_BOX = re.compile(r"(?:^|[\s_-])(?:at-a-glance|(?:key|quick|fast)-(?:facts|dates|info)|fact-?box)(?=[\s_-]|$)", re.I)
_SIDE = frozenset(("sidebar",))
_WORDS = re.compile(r"[A-Za-z][a-z]*|[A-Z]+")


def _marked(value: str) -> bool:
    if _CARDS.search(value or ""):
        return True
    for name in (value or "").split():
        words = {w.casefold() for w in _WORDS.findall(name)}
        if words & _CHROME_WORDS and not words & _BESIDE:
            return True
    return False


def _side_only(tag: str, attrs: dict) -> bool:
    """Whether an element is chrome only as a sidebar, where a page may put its own fact box."""
    if _CARDS.search(attrs.get("class") or "") or (attrs.get("role") or "").casefold() in _ROLES - {"complementary"}:
        return False
    names = {w.casefold() for w in _WORDS.findall("{} {}".format(attrs.get("class") or "", attrs.get("id") or ""))}
    return tag not in ("nav", "footer") and not names & (_CHROME_WORDS - _SIDE)


class _Stripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.out: List[str] = []
        self.chars = 0
        self.h1 = False
        self._raw = 0  # inside script / style
        self._stack: List[Tuple[str, str]] = []  # (tag, the state outside it)
        self._state = KEPT

    def _emit(self, text: str) -> None:
        if self._state == KEPT:
            self.out.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in _VOID:
            self._emit(self.get_starttag_text() or "")
            return
        a = dict(attrs)
        skip = tag not in _NEVER and (tag in _TAGS or (a.get("role") or "").casefold() in _ROLES
                                      or _marked(a.get("class") or "") or _marked(a.get("id") or ""))
        self._stack.append((tag, self._state))
        if skip and self._state != CHROME:
            self._state = SIDE if _side_only(tag, a) else CHROME
        elif self._state == SIDE and _FACT_BOX.search(a.get("class") or ""):
            self._state = KEPT
        self._raw += tag in ("script", "style")
        self.h1 = self.h1 or (tag == "h1" and self._state == KEPT)
        self._emit(self.get_starttag_text() or "")

    def handle_startendtag(self, tag, attrs):
        self._emit(self.get_starttag_text() or "")

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                self._emit("</{}>".format(tag))
                self._state = self._stack[i][1]
                self._raw -= sum(t in ("script", "style") for t, _ in self._stack[i:])
                del self._stack[i:]
                return

    def handle_data(self, data):
        if self._state == KEPT and not self._raw:
            self.chars += len(data.strip())
        self._emit(data)

    def handle_entityref(self, name):
        self._emit("&{};".format(name))

    def handle_charref(self, name):
        self._emit("&#{};".format(name))


def of(html: str) -> str:
    """``html`` without its site chrome, or ``html`` itself when that would not leave the page."""
    parser = _Stripper()
    try:
        parser.feed(html or "")
        parser.close()
    except (ValueError, TypeError, AssertionError):
        return html
    if parser.chars < MIN_CHARS or (not parser.h1 and re.search(r"<h1[\s>]", html or "", re.I)):
        return html
    return "".join(parser.out)
