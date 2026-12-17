"""HTML anchors of a hub page as ``(href, text)`` pairs, in page order (pure, no I/O).

One parser for every hub harvester (``categories.research.harvest``,
``categories.startup_founder.harvest``): a hub row's programme name is the text of
its link, so the text must be exactly the text inside that ``<a>``.

HTML never nests anchors, so ``</a>`` always ends the open anchor, and a new ``<a>``
ends an unclosed one. No element depth is counted: void elements (``<img>``,
``<br>``, ``<source>`` ...) have no end tag, and counting them once kept an anchor
open past its ``</a>``, so a logo link took the next list item's title ("Hawaii
Promise Scholarship" on the Georgia link, and so on down a state-by-state list).
An anchor's image ``alt`` is not its text: a logo's alt names the organisation,
not the programme.
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import List, Optional, Tuple


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


class AnchorParser(HTMLParser):
    """Collect HTML anchors while preserving their first-seen order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[Tuple[str, str]] = []
        self._active_href: Optional[str] = None
        self._active_text: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "a":
            return
        if self._active_href is not None:
            self._finish_anchor()
        self._active_href = dict(attrs).get("href")
        self._active_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._active_href is not None:
            self._finish_anchor()

    def handle_data(self, data: str) -> None:
        if self._active_href is not None:
            self._active_text.append(data)

    def close(self) -> None:
        super().close()
        if self._active_href is not None:
            self._finish_anchor()

    def _finish_anchor(self) -> None:
        if self._active_href is not None:
            self.links.append((self._active_href, _clean(" ".join(self._active_text))))
        self._active_href = None
        self._active_text = []


def parse_html_links(text: str) -> List[Tuple[str, str]]:
    parser = AnchorParser()
    parser.feed(text or "")
    parser.close()
    return parser.links
