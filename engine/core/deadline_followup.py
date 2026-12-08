"""Deadline follow-up: pure rules for reading a programme's own date page (no I/O).

A served programme row with no deadline often has its dates on a linked page of the SAME
official site ("Key dates", "Timeline", "How to apply", "FAQ"). ``programme_core._follow_hops``
reads at most ``DATE_PAGES`` such pages per row; this module decides which links qualify,
whether a page is about the programme, and when a row is due again.

- ``date_links``: links on the same site (same host, or the same registrable domain unless
  that domain is a generic public suffix such as ``go.kr``) whose anchor text or URL path
  names dates, deadlines, a timeline, applying or an FAQ; never a news, blog, press, event,
  people or file path (``is_news_path``). Date words rank before apply words, apply words before FAQ.
- ``names_programme``: the page's title, og:title or first h1 carries a distinctive word of
  the programme's name, or the page sits under the official page's own path on the same host.
- ``due`` / ``next_record``: per-row retry state. Found -> read again next day (the row's
  dates stay confirmed); nothing found -> ``NOT_FOUND_DAYS``; a failed or refused read ->
  1 day doubling up to ``FAILED_MAX_DAYS``. A failed read never closes or changes anything.
"""
from __future__ import annotations

import html as _html
import re
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from core import official_link as ol
from core.reu_leads import is_bad_path

DATE_PAGES = 2            # date pages read per row and read
NOT_FOUND_DAYS = 14       # nothing dated found: look again in two weeks
FOUND_DAYS = 1            # found: keep confirming on every daily read
FAILED_MAX_DAYS = 14      # fetch failed / refused: 1, 2, 4, 8, 14 days
OUTCOMES = ("found", "not_found", "fetch_failed", "blocked")

# Link words (anchor text or URL path), by rank: dates first, then applying, then FAQ.
_DATE_WORDS = re.compile(r"\b(?:deadlines?|key\s+dates|important\s+dates|dates|timelines?|schedule)\b", re.I)
_APPLY_WORDS = re.compile(r"\b(?:how\s+to\s+apply|apply|applications?|applying)\b", re.I)
_FAQ_WORDS = re.compile(r"\b(?:faqs?|frequently\s+asked\s+questions)\b", re.I)
# Second-level labels that are a public suffix, never one organisation's site.
_GENERIC_SECOND_LEVEL = frozenset(("ac", "co", "com", "edu", "gc", "go", "gob", "gouv", "gov", "govt", "mil",
                                   "ne", "net", "nic", "or", "org"))
# Name words too common to show a page is about one programme.
GENERIC_NAME_WORDS = frozenset((
    "programme", "program", "programs", "programmes", "scholarship", "scholarships", "scholars", "scholar",
    "fellowship", "fellowships", "fellows", "fellow", "grant", "grants", "award", "awards", "prize",
    "research", "summer", "student", "students", "undergraduate", "graduate", "postgraduate", "international",
    "global", "national", "foundation", "excellence", "government", "institute", "university", "internship",
    "internships", "school", "college", "masters", "master", "doctoral", "postdoctoral", "phd", "early",
    "career", "science", "sciences", "leaders", "leadership",
))
# Path segments of news, blog, press and event pages ("/events-and-news/...", "/blog-post-x"):
# a date there is a story's date, never the programme's deadline.
_NEWS_SEGMENT = re.compile(r"(?:^|[-_])(?:news|newsroom|blogs?|press|stories|story|events?|webinars?|articles?"
                           r"|announcements?|media)(?:[-_]|$)", re.I)
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.I | re.S)
_H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1\s*>", re.I | re.S)
_META = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR = re.compile(r'([a-zA-Z:_-]+)\s*=\s*["\']([^"\']*)["\']')
_TAG = re.compile(r"<[^>]+>")
_WORD = re.compile(r"[a-z0-9]+")


def _host(url: str) -> str:
    host = (urlsplit(url or "").hostname or "").lower().strip(".")
    return host[4:] if host.startswith("www.") else host


def same_site(url: str, other: str) -> bool:
    """Same host (``www.`` ignored), or the same registrable domain when that domain belongs
    to one organisation (``surge.iitk.ac.in`` ~ ``www.iitk.ac.in``; not ``*.go.kr``)."""
    a, b = _host(url), _host(other)
    if not a or not b:
        return False
    if a == b:
        return True
    reg = ol.registrable(a)
    return bool(reg) and reg == ol.registrable(b) and reg.split(".")[0] not in _GENERIC_SECOND_LEVEL


def is_news_path(url: str) -> bool:
    """A news, event, people or file path (``core.reu_leads.is_bad_path``), or any path segment
    naming news, a blog, press, stories, events or media."""
    return is_bad_path(url) or any(_NEWS_SEGMENT.search(seg) for seg in urlsplit(url).path.split("/") if seg)


def _rank(href: str, anchor: str) -> Optional[int]:
    path = re.sub(r"[-_/+.]+", " ", urlsplit(href).path)
    hay = "{} {}".format(anchor or "", path)
    for rank, words in enumerate((_DATE_WORDS, _APPLY_WORDS, _FAQ_WORDS)):
        if words.search(hay):
            return rank
    return None


def date_links(links: Iterable[Tuple[str, str]], base_url: str, limit: int = DATE_PAGES) -> List[str]:
    """Up to ``limit`` same-site links (from (anchor, href) pairs) that name dates, applying
    or an FAQ. Pages under the official page's own path come first (a site-wide menu links
    other programmes' schedules), then best rank, shortest path, page order. Deterministic."""
    base = urlsplit(base_url or "")
    if base.scheme.lower() not in ("http", "https") or not base.hostname:
        return []
    own = base._replace(fragment="").geturl()
    scored, seen = [], set()
    for index, (anchor, href) in enumerate(links):
        href = (href or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        target = urlsplit(urljoin(base_url, href))
        if target.scheme.lower() not in ("http", "https") or not target.hostname:
            continue
        url = target._replace(fragment="").geturl()
        if url == own or url in seen or not same_site(url, base_url) or is_news_path(url):
            continue
        rank = _rank(url, anchor)
        if rank is None:
            continue
        seen.add(url)
        scored.append((not _under(url, base_url), rank, len(target.path or "/"), index, url))
    scored.sort()
    return [item[-1] for item in scored[:max(0, limit)]]


def name_tokens(name: str, organiser: str = "") -> List[str]:
    """Distinctive words of a programme name (``official_link.title_tokens`` minus generic words)."""
    tokens = [t for t in ol.title_tokens(name, organiser) if t not in GENERIC_NAME_WORDS]
    return tokens or [t for t in ol.title_tokens(name) if t not in GENERIC_NAME_WORDS]


def page_heads(page: str) -> str:
    """The page's title, og:title and first h1 as plain text."""
    heads = []
    for pattern in (_TITLE, _H1):
        m = pattern.search(page or "")
        if m:
            heads.append(_TAG.sub(" ", m.group(1)))
    for tag in _META.findall(page or ""):
        attrs = {k.lower(): v for k, v in _ATTR.findall(tag)}
        if (attrs.get("property") or attrs.get("name") or "").lower() == "og:title":
            heads.append(attrs.get("content", ""))
    return " ".join(_html.unescape(" ".join(heads)).split())


def _under(url: str, official_url: str) -> bool:
    a, b = urlsplit(url or ""), urlsplit(official_url or "")
    root = (b.path or "/").rstrip("/")
    return (_host(url) == _host(official_url) and bool(root)
            and ((a.path or "/") == root or (a.path or "/").startswith(root + "/")))


def names_programme(page: str, url: str, name: str, organiser: str, official_url: str) -> bool:
    """The page is about this programme: its title / og:title / h1 carries a distinctive name
    word, or it sits under the official page's own path on the same host."""
    if _under(url, official_url):
        return True
    words = set(_WORD.findall(page_heads(page).casefold()))
    return any(t in words for t in name_tokens(name, organiser))


def due(record: Optional[Dict], today: date) -> bool:
    """A row is followed up when it has no record or its retry date has come."""
    return not record or str(record.get("retry_after") or "") <= today.isoformat()


def next_record(outcome: str, today: date, previous: Optional[Dict] = None, url: Optional[str] = None) -> Dict:
    """The state record after a follow-up with ``outcome`` (one of ``OUTCOMES``)."""
    if outcome not in OUTCOMES:
        raise ValueError(outcome)
    fails = 0
    if outcome == "found":
        days = FOUND_DAYS
    elif outcome == "not_found":
        days = NOT_FOUND_DAYS
    else:
        fails = int((previous or {}).get("fail_count") or 0) + 1
        days = min(2 ** (fails - 1), FAILED_MAX_DAYS)
    record = {"outcome": outcome, "checked_on": today.isoformat(),
              "retry_after": (today + timedelta(days=days)).isoformat()}
    if fails:
        record["fail_count"] = fails
    if url:
        record["url"] = url
    return record
