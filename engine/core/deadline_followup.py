"""Deadline follow-up: pure rules for reading a programme's own date page (no I/O).

A served programme row with no deadline often has its dates on a linked page of the SAME
official site ("Key dates", "Timeline", "How to apply", "FAQ"). ``programme_core._follow_hops``
reads at most ``DATE_PAGES`` such pages per row; this module decides which links qualify,
whether a page is about the programme, and when a row is due again.

- ``date_links``: links on the same site (same host, or the same registrable domain unless
  that domain is a generic public suffix such as ``go.kr``) whose anchor text or URL path
  names dates, deadlines, a timeline, applying or an FAQ; never a news, blog, press, event,
  people or file path (``is_news_path``). Date words rank before apply words, apply words before FAQ.
- ``pdf_links``: same-site PDF links (``.pdf`` path, or "pdf" in the anchor) whose anchor text
  or file name is a call ("notification", "advertisement", "call for applications"), dates
  ("important dates", "schedule", "last date") or a guide ("guidelines", "brochure",
  "prospectus"); never a news, press, tender, result, merit-list or answer-key file
  (``PDF_EXCLUDE``) nor a file in a press, event, people, tender or results folder.
- ``followup_links``: both, within one limit: HTML date pages, then dated or call PDFs, then
  apply pages, guide PDFs, FAQ pages (pages under the official page's own path first).
- ``pdf_names_programme``: the PDF's first pages carry the distinctive name words (all of
  one or two, else 60%, as ``official_link`` titles).
- ``names_programme``: the page's title, og:title or first h1 carries a distinctive word of
  the programme's name, or the page sits under the official page's own path on the same host,
  or its last path segment extends the official page's own slug of two or more words
  ("/research-fellowships" -> "/research-fellowships-faq"), or the host is the programme's own
  site (``core.programme_site``): ``same_programme_url``.
- ``due`` / ``next_record``: per-row retry state. Found -> read again next day (the row's
  dates stay confirmed); nothing found -> ``NOT_FOUND_DAYS``; a failed or refused read ->
  1 day doubling up to ``FAILED_MAX_DAYS``. A failed read never closes or changes anything.
"""
from __future__ import annotations

import html as _html
import math
import re
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlsplit

from core import official_link as ol
from core import programme_site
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
# PDF link words (anchor text or file name), by rank: dates, then a call, then a guide.
_PDF_DATE_WORDS = re.compile(r"\b(?:deadlines?|last\s+dates?|key\s+dates|important\s+dates|timelines?|schedule)\b", re.I)
_PDF_CALL_WORDS = re.compile(r"\b(?:notifications?|notice|advertisements?|advt|adv|calls?\s+for\s+(?:applications?|proposals?"
                             r"|nominations?)|call|applications?\s+invited|invitation|announcements?)\b", re.I)
_PDF_GUIDE_WORDS = re.compile(r"\b(?:guidelines?|brochure|prospectus|information\s+bulletin|bulletin|scheme"
                              r"|application\s+forms?)\b", re.I)
# Never a PDF about the call itself: stories, procurement, outcomes of a past round.
PDF_EXCLUDE = re.compile(r"\b(?:news|newsletters?|press|tenders?|quotations?|bids?|e\s?procurement|results?|merit"
                         r"|selected|selection\s+list|shortlist(?:ed)?|provisional\s+list|wait\s?list|answer\s+keys?"
                         r"|admit\s+cards?|hall\s+tickets?|minutes|annual\s+reports?|rti|budget|corrigendum\s+to\s+tender)\b",
                         re.I)
_PDF_FILE = re.compile(r"\.pdf$", re.I)
_PDF_BAD_FOLDER = re.compile(r"(?:^|[-_])(?:press|blogs?|stories|story|events?|webinars?|media|people|person|profiles?"
                             r"|faculty|staff|alumni|tenders?|results?)(?:[-_]|$)", re.I)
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


def _link_target(base_url: str, href: str) -> Optional[str]:
    href = (href or "").strip()
    if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
        return None
    target = urlsplit(urljoin(base_url, href))
    if target.scheme.lower() not in ("http", "https") or not target.hostname:
        return None
    return target._replace(fragment="").geturl()


def _file_words(url: str) -> str:
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    return re.sub(r"[-_+.]+|(?<=[a-z])(?=[A-Z])", " ", _PDF_FILE.sub("", name))


def is_pdf_link(url: str, anchor: str = "") -> bool:
    """A link to a PDF: a ``.pdf`` path, or an anchor that says PDF."""
    return bool(_PDF_FILE.search(urlsplit(url or "").path) or re.search(r"\bpdf\b", anchor or "", re.I))


def pdf_rank(url: str, anchor: str) -> Optional[int]:
    """Rank of a PDF link by its anchor text and file name (dates 0, call 1, guide 2);
    None when it names none, or names news, a tender, results or a merit list."""
    hay = "{} {}".format(anchor or "", _file_words(url))
    if PDF_EXCLUDE.search(hay):
        return None
    for rank, words in enumerate((_PDF_DATE_WORDS, _PDF_CALL_WORDS, _PDF_GUIDE_WORDS)):
        if words.search(hay):
            return rank
    return None


def _pdf_folder_excluded(url: str) -> bool:
    """A PDF in a press, blog, event or people folder. A plain "news" folder is allowed: many
    official sites file their calls there (``/Resources/News/SRFP2027_Announcement.pdf``); a
    news PDF is still refused by its own anchor or file name (``PDF_EXCLUDE``)."""
    folder = urlsplit(url).path.rsplit("/", 1)[0]
    return any(_PDF_BAD_FOLDER.search(seg) for seg in folder.split("/") if seg)


def _candidates(links: Iterable[Tuple[str, str]], base_url: str) -> List[Tuple]:
    """Sorted (not_under, tier, path length, page order, url, kind) of every follow-up link.
    Tiers: HTML dates 0, PDF dates or call 1, HTML apply 2, PDF guide 3, HTML FAQ 4; pages
    under the official page's own path first (a site-wide menu links other programmes'
    schedules). For HTML links alone this is the ``date_links`` order."""
    base = urlsplit(base_url or "")
    if base.scheme.lower() not in ("http", "https") or not base.hostname:
        return []
    own = base._replace(fragment="").geturl()
    scored, seen = [], set()
    for index, (anchor, href) in enumerate(links):
        url = _link_target(base_url, href)
        if not url or url == own or url in seen or not same_site(url, base_url):
            continue
        if is_pdf_link(url, anchor):
            if _pdf_folder_excluded(url):
                continue
            rank, kind = pdf_rank(url, anchor), "pdf"
            tier = None if rank is None else (1 if rank < 2 else 3)
        else:
            if is_news_path(url):
                continue
            rank, kind = _rank(url, anchor), "page"
            tier = None if rank is None else 2 * rank
        if tier is None:
            continue
        seen.add(url)
        scored.append((not _under(url, base_url), tier, len(urlsplit(url).path or "/"), index, url, kind))
    scored.sort()
    return scored


def pdf_links(links: Iterable[Tuple[str, str]], base_url: str, limit: int = DATE_PAGES) -> List[str]:
    """Up to ``limit`` same-site PDF links (from (anchor, href) pairs) named as dates, a call
    or a guide (``pdf_rank``), in ``_candidates`` order. Deterministic."""
    return [c[4] for c in _candidates(links, base_url) if c[5] == "pdf"][:max(0, limit)]


def followup_links(links: Iterable[Tuple[str, str]], base_url: str, limit: int = DATE_PAGES) -> List[Tuple[str, str]]:
    """Up to ``limit`` (url, kind) to read, kind ``page`` or ``pdf``, in ``_candidates`` order:
    HTML date pages, then dated or call PDFs, then apply pages, guide PDFs, FAQ pages."""
    return [(c[4], c[5]) for c in _candidates(links, base_url)][:max(0, limit)]


def date_links(links: Iterable[Tuple[str, str]], base_url: str, limit: int = DATE_PAGES) -> List[str]:
    """Up to ``limit`` same-site HTML links (from (anchor, href) pairs) that name dates,
    applying or an FAQ (never news, blog, press, event, people or file paths). Pages under the
    official page's own path come first, then best rank, shortest path, page order."""
    return [c[4] for c in _candidates(links, base_url) if c[5] == "page"][:max(0, limit)]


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


SIBLING_SLUG_WORDS = 2  # words the official page's own slug needs to name a page family


def _sibling_slug(url: str, official_url: str) -> bool:
    """Same host, and the page's last path segment extends the official page's own last
    segment of at least ``SIBLING_SLUG_WORDS`` words ("/research-fellowships" ->
    "/research-fellowships-frequently-asked-questions"): the site names it as a page of
    the same programme. A one-word slug ("/scholarships") names no one programme."""
    if _host(url) != _host(official_url):
        return False
    own = [seg for seg in (urlsplit(official_url or "").path or "").lower().split("/") if seg]
    page = [seg for seg in (urlsplit(url or "").path or "").lower().split("/") if seg]
    if not own or not page:
        return False
    slug = re.sub(r"\.(?:html?|php|aspx?)$", "", own[-1])
    if len([w for w in re.split(r"[-_]+", slug) if w]) < SIBLING_SLUG_WORDS:
        return False
    return page[-1] != own[-1] and re.match(re.escape(slug) + r"[-_]", page[-1]) is not None


def _under(url: str, official_url: str) -> bool:
    a, b = urlsplit(url or ""), urlsplit(official_url or "")
    root = (b.path or "/").rstrip("/")
    return (_host(url) == _host(official_url) and bool(root)
            and ((a.path or "/") == root or (a.path or "/").startswith(root + "/")))


def same_programme_url(url: str, official_url: str, name: str = "", organiser: str = "",
                       category: str = "") -> bool:
    """The URL alone shows a page of this programme: under the official page's own path on the
    same host, a sibling page extending its slug (``_sibling_slug``), or any page of a host that
    is the programme's own site (``core.programme_site``, e.g. master-cne.eu). The one
    same-programme URL check of the follow-up and the info hops."""
    if _under(url, official_url) or _sibling_slug(url, official_url):
        return True
    return (bool(_host(url)) and _host(url) == _host(official_url)
            and programme_site.is_programme_site(official_url, name, organiser, category))


def names_programme(page: str, url: str, name: str, organiser: str, official_url: str,
                    category: str = "") -> bool:
    """The page is about this programme: its title / og:title / h1 carries a distinctive name
    word, or its URL is one of the programme's (``same_programme_url``)."""
    if same_programme_url(url, official_url, name, organiser, category):
        return True
    words = set(_WORD.findall(page_heads(page).casefold()))
    return any(t in words for t in name_tokens(name, organiser))


def pdf_names_programme(head: str, name: str, organiser: str) -> bool:
    """The PDF is about this programme: its first pages (``head``) carry the distinctive name
    words, all of one or two, else ``official_link.TITLE_RATIO`` of them (at least two)."""
    tokens = name_tokens(name, organiser)
    if not tokens:
        return False
    words = set(_WORD.findall((head or "").casefold()))
    needed = len(tokens) if len(tokens) <= 2 else max(2, math.ceil(ol.TITLE_RATIO * len(tokens)))
    return sum(t in words for t in tokens) >= needed


# Version of what a follow-up reads. A "not_found" from an older method is due again at once,
# so a new reader (2: official call PDFs) is tried without waiting out the old retry date.
METHOD = 2


def due(record: Optional[Dict], today: date) -> bool:
    """A row is followed up when it has no record, its retry date has come, or it was last
    not found by an older follow-up method (``METHOD``)."""
    if not record:
        return True
    if record.get("outcome") == "not_found" and int(record.get("method") or 1) < METHOD:
        return True
    return str(record.get("retry_after") or "") <= today.isoformat()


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
              "retry_after": (today + timedelta(days=days)).isoformat(), "method": METHOD}
    if fails:
        record["fail_count"] = fails
    if url:
        record["url"] = url
    return record
