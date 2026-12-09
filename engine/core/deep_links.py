"""Deep links for benchmark items: find a programme's OWN page on the organiser's site (pure, no I/O).

A benchmark item whose only URL is an organisation front page, an academic root or a shared portal
(``benchmark_seeds`` reason ``needs_deep_link``) cannot be read safely: a front page can yield a row from an
unrelated notice. This module ranks candidate URLs taken from the organiser's own sitemaps and front-page links
and decides whether a fetched page IS the programme's page; ``pipeline/deep_links`` does the fetching, keeps the
per-item outcome and hands confirmed URLs to ``benchmark_seeds`` as an override map.

Rules (no per-site code):
  * Candidates are ranked by the name's words in the URL path and link text (a run-together slug such as
    ``dreamaward`` is the whole name); the host name is not scored, and a variant that is the organiser's own
    name is never used.
  * Only the item's own domains (``official_url`` host, ``domain``, ``extra_domains``); aggregators and excluded
    hosts never count (``core.official_link.is_excluded_host``).
  * A page is confirmed only when its title, h1 or og:title names the programme (``official_link.names_title``: all
    distinctive tokens of the name, an alias or an acronym) AND ``official_link.confirm`` finds the organiser and
    a quote of at most 300 characters, AND the page is a programme page: not a news, press, event, tender, PDF or
    people page (URL rules shared with ``core.reu_leads``, heading rules here), not a bare homepage, and it
    carries an applicant cue (apply, eligibility, deadline, ...).
  * Outcomes per item: confirmed / not_found / blocked / fetch_failed, each with a retry date (``core.reu_leads``
    ``next_retry`` and ``due``); a failed or blocked read never counts as "not found".
"""

from __future__ import annotations

import html as _html
import re
import urllib.parse
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import official_link as ol
from core import pagetext
from core import reu_leads as rl

OUTCOMES = ("confirmed", "not_found", "blocked", "fetch_failed")
MIN_SCORE = 0.5          # share of a name variant's tokens a candidate URL/anchor must carry to be fetched
MAX_HUBS = 2             # front-page links followed one level down

_WORD = re.compile(r"[a-z0-9]+")
_ANCHOR = re.compile(r'<a\b[^>]*?\shref\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a\s*>', re.I | re.S)
_H1 = re.compile(r"<h1\b[^>]*>(.*?)</h1\s*>", re.I | re.S)
# Paths that are never one programme's page, on top of core.reu_leads.is_bad_path.
_BAD_EXTRA = re.compile(r"/(?:tenders?|rfps?|notices?|notifications?|circulars?|press[-_ ]?releases?|media|"
                        r"gallery|vacanc\w*|careers?|jobs?|login|search|sitemap|contact|about(?:-[a-z0-9-]+)?)(?:/|$)|"
                        r"(?:^|/)(?:our-)?history(?:/|$|-of-)|"
                        r"(?:finalists?|winners?|recipients?|archives?|alumni|testimonials?|faqs?)(?:/|$|[-_.])", re.I)
_NOT_PROGRAMME_HEADING = re.compile(
    r"\b(?:finalists?|alumni|news|press release|tender|rfp|webinar|winners?|recipients?|announced|announcement|congratulat\w*|"
    r"meet our|story|stories|blog|event|events|notification|circular|vacanc\w*|careers?)\b", re.I)
_APPLICANT_CUE = re.compile(r"\b(?:appl(?:y|ication|ications|icants?)|eligib\w+|deadline|nominat\w+|"
                            r"how to apply|last date|closing date)\b", re.I)
_HUB_WORDS = frozenset({"scholarship", "fellowship", "programme", "program", "scheme", "grant", "funding", "award",
                        "research", "opportunity", "initiative", "offering"})
# Words a page may spell differently (programme/program) or omit: not required in the heading.
_KINDS = frozenset({"programme", "program", "scheme", "scholarship", "fellowship", "award", "grant"})
_GENERIC = _KINDS | frozenset({"the", "and", "for", "of", "in", "at", "to", "with", "from"})
# A one-word name or acronym only counts on a page whose heading also says what kind of thing it is.
_KIND_WORD = re.compile(r"\b(?:programmes?|programs?|schemes?|scholarships?|fellowships?|fellows|awards?|grants?|"
                        r"internships?|training|prizes?|challenge|accelerator|bursary|studentships?|corps|yojana)\b", re.I)
_LANG = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2})?$", re.I)
_INDEX = re.compile(r"^(?:[a-z]{2}(?:[-_][a-z]{2})?/)?(?:index|default|home)\.(?:html?|php|aspx?|jsp)$", re.I)


# --------------------------------------------------------------------------- items
def item_key(item: Dict[str, Any]) -> str:
    """The stable key of a benchmark item in the state file and the override map (a name may repeat across hosts)."""
    host = (urllib.parse.urlsplit(str(item.get("official_url") or "")).hostname or "").lower().removeprefix("www.")
    return "%s|%s|%s" % (item.get("category"), " ".join(str(item.get("name") or "").casefold().split()), host)


def item_hosts(item: Dict[str, Any]) -> List[str]:
    """The item's own hosts, official_url host first (www kept as given); aggregators and excluded hosts dropped."""
    raw = [urllib.parse.urlsplit(str(item.get("official_url") or "")).hostname or ""]
    raw += [str(d or "") for d in [item.get("domain")] + list(item.get("extra_domains") or [])]
    hosts: List[str] = []
    for h in raw:
        h = h.lower().strip(".")
        if h and not ol.is_excluded_host(h) and h.removeprefix("www.") not in {x.removeprefix("www.") for x in hosts}:
            hosts.append(h)
    return hosts


def own_domains(item: Dict[str, Any]) -> frozenset:
    return frozenset(r for r in (ol.registrable(h) for h in item_hosts(item)) if r)


def variants(item: Dict[str, Any]) -> List[str]:
    """Names a page may use for the programme: the name, each alias, and parenthesised acronyms. A variant with
    one short token (under 4 letters) is dropped: it names nothing reliably. A name or alias that is only the
    organiser's name ("Scholarship America" for Scholarship America) or only its own words is not a programme name."""
    out: List[str] = []
    org_seq = _plain(item.get("organiser"))
    for n, text in enumerate([item.get("name")] + list(item.get("aliases") or [])):
        text = str(text or "")
        for v in [re.sub(r"\([^)]*\)", " ", text)] + re.findall(r"\(([^)]*)\)", text):
            toks = ol.title_tokens(v, item.get("organiser"))
            if not toks or (len(toks) == 1 and len(toks[0]) < 4):
                continue
            if n and not set(_stems(v)) - set(_stems(item.get("organiser"))) - _GENERIC and not set(_stems(v)) & _GENERIC:
                continue  # an alias made only of the organiser's own words ("Truman") names the organisation
            if org_seq and _plain(v) == org_seq:
                continue  # the organiser's own name: every page on its site would "name" it
            v = " ".join(v.split())
            if v and v not in out:
                out.append(v)
    return out


# --------------------------------------------------------------------------- candidates
def _stem(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") else word


def _stems(text: Any) -> List[str]:
    out = [_stem(w) for w in _WORD.findall(str(text or "").casefold()) if len(w) >= 3]
    return ["programme" if w == "program" else w for w in out]


def _plain(text: Any) -> List[str]:
    """Lower-case words without "the": "The Ford Family Foundation" == "Ford Family Foundation"."""
    return [w for w in _WORD.findall(str(text or "").casefold()) if w != "the"]


def _run_together(variant: str) -> str:
    """The variant's words written as one ("dreamaward"), when it has two or more; else ""."""
    words = _plain(variant)
    return "".join(words) if len(words) >= 2 else ""


def _words(text: Any) -> List[str]:
    return [_stem(w) for w in _WORD.findall(urllib.parse.unquote(str(text or "")).casefold())]


def is_homepage(url: str) -> bool:
    p = urllib.parse.urlsplit(url)
    path = (p.path or "/").strip("/")
    return (path == "" or bool(_LANG.match(path)) or bool(_INDEX.match(path))) and not p.query


def is_candidate_url(url: str, item: Dict[str, Any]) -> bool:
    """Same-domain, not a homepage, not the item's own front page, not a news/event/file path."""
    clean = ol.clean_url(url)
    if not clean or ol.registrable(clean) not in own_domains(item) or is_homepage(clean):
        return False
    path = urllib.parse.urlsplit(clean).path
    return not (rl.is_bad_path(clean) or _BAD_EXTRA.search(path) or ol.same_url(clean, item.get("official_url")))


def extract_anchors(html: Any, base: str) -> List[Tuple[str, str]]:
    """(absolute url, anchor text) per link, first occurrence of each URL."""
    if not isinstance(html, str):
        return []
    out: Dict[str, str] = {}
    for href, inner in _ANCHOR.findall(html):
        href = _html.unescape(href).strip()
        if href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        url = ol.clean_url(urllib.parse.urljoin(base, href))
        if url and url not in out:
            out[url] = " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", inner)).split())[:200]
    return list(out.items())


def score_url(url: str, text: str, item: Dict[str, Any], vs: Optional[List[str]] = None) -> Tuple[float, int, int]:
    """(best share of one name variant's tokens found in the URL path words and anchor text, tokens hit, name
    words of any kind hit: breaks ties toward the page that spells out the whole name). A path or anchor word
    that is the whole variant run together ("/scholarship/dreamaward/") carries every word of it. The host name
    is not scored: it is the same for every URL on the site, so it would lift them all over ``MIN_SCORE``."""
    raw = set(_WORD.findall(urllib.parse.unquote(urllib.parse.urlsplit(url).path).casefold())) | \
        set(_WORD.findall(str(text or "").casefold()))
    words = {_stem(w) for w in raw}
    best = (0.0, 0, 0)
    for v in vs if vs is not None else variants(item):
        toks = {_stem(t) for t in ol.title_tokens(v, item.get("organiser"))}
        vwords = set(_words(v))
        if _run_together(v) in raw:
            hit_toks, hit_words = toks, vwords
        else:
            hit_toks, hit_words = toks & words, vwords & words
        if toks and hit_toks:
            best = max(best, (len(hit_toks) / len(toks), len(hit_toks), len(hit_words)))
    return best


def rank(pairs: Iterable[Tuple[str, str]], item: Dict[str, Any], limit: int = 3) -> List[Tuple[str, Tuple[float, int, int]]]:
    """Candidate (url, score) pairs, best first: token share, then tokens hit, then the shortest path. Pure."""
    vs = variants(item)
    known = _known_words(item)
    best: Dict[str, Tuple[float, int, int]] = {}
    for url, text in pairs:
        if not is_candidate_url(url, item) or not _url_is_the_page(url, known):
            continue  # a page whose URL is a story slug would fail confirmation: do not spend a request on it
        score = score_url(url, text, item, vs)
        if score[0] >= MIN_SCORE and score[1] >= 1:
            key = ol.clean_url(url)
            best[key] = max(best.get(key, (0.0, 0, 0)), score)
    ordered = sorted(best.items(), key=lambda kv: (tuple(-x for x in kv[1]), len(urllib.parse.urlsplit(kv[0]).path), kv[0]))
    return ordered[:limit]


def hub_links(anchors: Iterable[Tuple[str, str]], item: Dict[str, Any], limit: int = MAX_HUBS) -> List[str]:
    """Front-page links likely to list programmes (scholarships, programmes, schemes ...), same domain."""
    scored = []
    for url, text in anchors:
        clean = ol.clean_url(url)
        if not clean or ol.registrable(clean) not in own_domains(item) or is_homepage(clean) \
                or rl.is_bad_path(clean) or _BAD_EXTRA.search(urllib.parse.urlsplit(clean).path):
            continue
        hits = len(_HUB_WORDS & (set(_words(urllib.parse.urlsplit(clean).path)) | set(_words(text))))
        if hits:
            scored.append((-hits, len(urllib.parse.urlsplit(clean).path), clean))
    return [u for _h, _l, u in sorted(set(scored))[:limit]]


# --------------------------------------------------------------------------- confirming
_SEG_STOP = _GENERIC | frozenset({"our", "your", "welcome", "home", "official", "website", "site", "page", "apply",
                                  "application", "overview", "about", "details", "info", "html", "htm", "aspx", "php",
                                  "index", "new", "on", "is", "to", "a", "an"})
_SEGMENT_SPLIT = re.compile(r"\s[|\u2013\u2014\u00b7\u00bb/-]\s|\s-\s|\s*\|\s*|\n")
# Posts, not programme pages (a plain og:type "article" is not used: some sites mark every page that way).
_ARTICLE = re.compile(r"article:published_time|[\"']@type[\"']\s*:\s*[\"'](?:NewsArticle|BlogPosting)[\"']", re.I)
MAX_EXTRA_WORDS = 2      # words in a heading segment beyond the programme's name (a title is the name, not a story); 0 when the name has no kind word
MAX_EXTRA_URL_WORDS = 1  # same for the last URL path segment


def required_tokens(variant: str, organiser: Any) -> Tuple[List[str], bool]:
    """(words a programme page's heading must carry, whether they are all the organiser's own words). The name's
    words of 3+ letters except generic ones (programme, scheme, ...) and the organiser's own words, unless nothing
    else is left (then ``org_only``). Unlike ``official_link.title_tokens`` it keeps seasons ("Summer Research" is
    not "Research")."""
    words = [w for w in dict.fromkeys(_stems(variant)) if not w.isdigit() and w not in _GENERIC]
    org = set(_stems(organiser))
    rest = [w for w in words if w not in org]
    return (rest, False) if rest else (words, True)


def _known_words(item: Dict[str, Any]) -> frozenset:
    out = set(_stems(item.get("organiser")))
    out |= {w for d in own_domains(item) for w in _stems(d.split(".")[0])}  # the site's short name (zias.ac.in)
    for v in variants(item):
        out |= set(_stems(v))
        if _run_together(v):
            out.add(_run_together(v))  # a slug that is the name run together ("dreamaward") is the name
    return frozenset(out)


def _side_by_side(phrase: List[str], words: List[str]) -> bool:
    phrase = [w for w in phrase if w != "the"]
    return bool(phrase) and any(words[i:i + len(phrase)] == phrase for i in range(len(words) - len(phrase) + 1))


def _segments(page: str) -> List[str]:
    out: List[str] = []
    for line in headings(page).split("\n"):
        out += [seg.strip() for seg in _SEGMENT_SPLIT.split(line) if seg.strip()]
    return out


def _segment_names(seg: str, variant: str, item: Dict[str, Any], known: frozenset, url: str) -> bool:
    """One heading segment IS this name: all its distinctive words, at most MAX_EXTRA_WORDS other words, and, for
    a name built on the organiser's words or on a single word, the name's words side by side (so "Inlaks
    Scholarship" is not "Inlaks-Weidenfeld-Hoffmann Scholarship" and "Azim Premji Fellowship" is not "Azim Premji
    Foundation"); a one-word name without a kind word ("Erasmus+") needs the word in the URL and a kind word."""
    words = [w for w in _stems(seg) if not w.isdigit()]
    need, org_only = required_tokens(variant, item.get("organiser"))
    if not need or sum(1 for t in need if t not in words) > (1 if len(need) >= 5 else 0):
        return False
    own = _stems(variant)
    allowed = MAX_EXTRA_WORDS if set(own) & _KINDS else 0  # a name without a kind word must be the whole title
    if len([w for w in words if w not in known and w not in _SEG_STOP]) > allowed:
        return False
    if set(own) & _KINDS and not set(words) & _KINDS:
        return False  # "Summer Students Shine at CERN" is not "CERN Summer Student Programme"
    if _qualified(own, words):
        return False  # "Fulbright-Nehru Master's Fellowships" is one of the "Fulbright-Nehru Fellowships"
    if org_only or len(need) == 1:
        if set(own) & _GENERIC or org_only:
            return _side_by_side(own, words)
        return need[0] in set(_words(urllib.parse.urlsplit(url).path)) and bool(_KIND_WORD.search(seg))
    return True


def _qualified(own: List[str], words: List[str]) -> bool:
    """A word that is not the name's sits between the name's words in the heading: it names one programme of a
    family (in any order, so "France Excellence Eiffel Scholarship" still names "Eiffel Excellence Scholarship")."""
    names = set(own)
    present = names & set(words)
    if len(present) < 2:
        return False
    windows = []  # every shortest stretch of the heading, from each start, that holds all the name's words
    for i in range(len(words)):
        if words[i] in present:
            for j in range(i, len(words)):
                if present <= set(words[i:j + 1]):
                    windows.append(words[i:j + 1])
                    break
    span = min(windows, key=len)
    return any(w not in names and w not in _SEG_STOP for w in span)


def site_names(home: Any) -> frozenset:
    """The heading segments of a site's homepage, normalised: names every page of the site carries (the site or
    organisation name), so they never identify one page."""
    return frozenset(" ".join(_stems(seg)) for seg in _segments(home)) if isinstance(home, str) else frozenset()


def _url_is_the_page(url: str, known: frozenset) -> bool:
    """The last path segment is the programme's name, not a story: at most one word that is not part of it."""
    segs = [x for x in urllib.parse.urlsplit(url).path.split("/") if x]
    words = [w for w in _WORD.findall(urllib.parse.unquote(re.sub(r"\.\w{2,5}$", "", segs[-1])).casefold())
             if not w.isdigit()] if segs else []
    return len([_stem(w) for w in words if _stem(w) not in known and _stem(w) not in _SEG_STOP]) <= MAX_EXTRA_URL_WORDS


def headings(page: str) -> str:
    """The page's own identity, one per line: <title>, og:title, and every <h1>."""
    parts = [ol._page_text(page).split("\n", 1)[0]] if "<title" in page.lower() else []
    for tag in ol._META.findall(page):
        attrs = {k.lower(): v for k, v in ol._ATTR.findall(tag)}
        if (attrs.get("property") or attrs.get("name") or "").lower() == "og:title":
            parts.append(_html.unescape(attrs.get("content", "")))
    parts += [" ".join(_html.unescape(pagetext.to_text(h)).split()) for h in _H1.findall(page)]
    return "\n".join(p for p in parts if p.strip())


def confirm_page(page: Any, item: Dict[str, Any], url: str, today: Optional[date] = None,
                 site: frozenset = frozenset()) -> Optional[Dict[str, Any]]:
    """Evidence that ``url`` is the programme's own page on the organiser's site, else None. ``site`` is
    ``site_names`` of the host's homepage: a heading segment the homepage also carries is the site's name, not
    this page's subject ("Critical Language Scholarship Program | Languages Offered")."""
    if not isinstance(page, str) or not page.strip() or not is_candidate_url(url, item) or _ARTICLE.search(page):
        return None
    head = headings(page)
    known = _known_words(item)
    if not head or _NOT_PROGRAMME_HEADING.search(head) or not _APPLICANT_CUE.search(ol._page_text(page)) \
            or not _url_is_the_page(url, known):
        return None
    segments = [seg for seg in _segments(page) if " ".join(_stems(seg)) not in site]
    for variant in variants(item):
        if not any(_segment_names(seg, variant, item, known, url) for seg in segments):
            continue  # (official_link.confirm below applies names_title to the whole page)
        evidence = ol.confirm(page, variant, item.get("organiser"), url, organiser_domain=item.get("domain"),
                              today=today)
        if evidence:
            evidence["matched_name"] = variant
            return evidence
    return None


# --------------------------------------------------------------------------- state
def due(record: Optional[Dict[str, Any]], item: Dict[str, Any], today: date) -> bool:
    """Read an item with no record, a record made for another front-page URL, or a non-confirmed record whose
    retry date has come. A confirmed record stands until the item's URL changes."""
    if record and record.get("from_url") != item.get("official_url"):
        return True
    return rl.due(record, today)


def make_record(item: Dict[str, Any], outcome: str, today: date, evidence: Optional[Dict[str, Any]] = None,
                previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if outcome not in OUTCOMES:
        raise ValueError("unknown outcome %r" % outcome)
    rec: Dict[str, Any] = {"outcome": outcome, "checked_at": today.isoformat(), "from_url": item["official_url"],
                           "name": item["name"], "category": item["category"]}
    if outcome == "confirmed" and evidence:
        rec.update({"url": evidence["url"], "quote": evidence["quote"][:ol.QUOTE_MAX],
                    "matched_name": evidence.get("matched_name", ""), "basis": evidence["organiser_basis"]})
    else:
        rec["retry_after"], fails = rl.next_retry(outcome, today, previous)
        if fails:
            rec["fail_count"] = fails
    return rec


def overrides(state: Dict[str, Any], items: Iterable[Dict[str, Any]]) -> Dict[str, str]:
    """{item_key: confirmed deep-link URL} for confirmed records that still belong to the item's current URL."""
    recs = (state or {}).get("items") or {}
    out: Dict[str, str] = {}
    for item in items:
        rec = recs.get(item_key(item))
        if rec and rec.get("outcome") == "confirmed" and rec.get("from_url") == item.get("official_url") \
                and ol.clean_url(rec.get("url")):
            out[item_key(item)] = rec["url"]
    return out
