"""Official-link finder: candidates from an aggregator listing, and confirmation (pure, no I/O).

Truth rule: an aggregator (Unstop, Devpost, Devfolio, ...) is discovery only. A link found on an
aggregator's listing is a *candidate*; it becomes the row's official link only after the
candidate's own page is read and ``confirm`` finds there both this opportunity (its title) and
its organiser. ``pipeline/official_links.py`` does the fetching; this module only decides.

  * ``extract_candidates(html)``: absolute links from anchors, JSON-LD (``url``, ``sameAs``,
    ``organizer.url``, ...) and meta tags, minus aggregator hosts (``core/aggregators``, the one
    list) and the excluded hosts in ``data/official_link_rules.json`` (socials, forms, video,
    link shorteners, generic platforms).
  * ``rank_candidates(candidates, organiser, organiser_domain, title)``: keeps candidates whose
    registrable domain is the organiser's declared domain, carries an organiser name token, or
    carries a distinctive title token (an event's own domain); JSON-LD organiser links rank
    first. ``find_official_site`` is the best-ranked candidate.
  * ``confirm(page, title, organiser, candidate_url)``: evidence or None. The page must name the
    opportunity (enough distinctive title tokens, see ``_title_needed``) AND the organiser
    (a name token on the page, or the candidate's domain matching the organiser / declared domain /
    a title token). A parked or for-sale domain page (``is_parked``) never confirms. Evidence is
    a quote of at most 300 characters from the page, the URL, and a deadline the page states next
    to deadline words (``core/opportunity_text``), when there is one.
"""
from __future__ import annotations

import html as _html
import json
import math
import os
import re
from datetime import date
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlsplit, urlunsplit

from core import aggregators, jobmeta, opportunity_text, pagetext

RULES_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "official_link_rules.json")
QUOTE_MAX = 300
MIN_TOKEN = 3            # shortest distinctive title token
MIN_ORG_TOKEN = 4        # shortest organiser name token (as in the hackathon site finder)
TITLE_RATIO = 0.6        # share of distinctive title tokens the page must carry (3+ tokens)
MIN_EVENT_NAME = 5       # shortest event name that can identify a sub-domain or path


def _load_rules(path: str = RULES_PATH) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


_RULES = _load_rules()
EXCLUDED_HOSTS = frozenset(h for group in _RULES["excluded_hosts"].values() for h in group)
FREE_MAIL_DOMAINS = frozenset(_RULES["free_mail_domains"])
GENERIC_ORG_WORDS = frozenset(_RULES["generic_org_words"])
TITLE_STOP_WORDS = frozenset(_RULES["title_stop_words"])
PARKED_PHRASES = tuple(_RULES["parked_page_phrases"])

_TRACKING_PARAMS = ("utm_", "ref=", "fbclid", "gclid", "source=", "mc_")
_HREF = re.compile(r'<a\b[^>]*?\shref\s*=\s*["\']([^"\']+)["\']', re.I)
_META = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR = re.compile(r'([a-zA-Z:_-]+)\s*=\s*["\']([^"\']*)["\']')
_LD = re.compile(r'<script\b[^>]*type\s*=\s*["\']application/ld\+json["\'][^>]*>(.*?)</script\s*>', re.I | re.S)
_TITLE_TAG = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.I | re.S)
_WORD = re.compile(r"[a-z0-9]+")
_YEAR = re.compile(r"^(19|20)\d\d$")
_ACADEMIC = re.compile(r"\.(edu|ac)(\.[a-z]{2})?$")
_REFERRAL = re.compile(r"/referral\b|^/r/[^/]+/?$", re.I)
_TEXT_URL = re.compile(r"""(?<![="'\w/])https?://[^\s<>"'()\[\]{},]+""", re.I)
_ORG_KEYS = ("organizer", "organiser", "hiringOrganization", "publisher", "sponsor", "funder", "provider")


# --------------------------------------------------------------------------- hosts and urls
def registrable(host_or_url: Any) -> str:
    """Registrable domain of a host or URL (``hack.iiitb.ac.in`` -> ``iiitb.ac.in``); '' if none."""
    text = str(host_or_url or "")
    host = aggregators.host_of(text) if ("/" in text or ":" in text) else text.lower().strip(".")
    return jobmeta.registrable_domain(host[4:] if host.startswith("www.") else host) or ""


def is_excluded_host(host: Any) -> bool:
    """Aggregator, social, form, video, shortener or generic platform: never an official site."""
    host = str(host or "").lower().strip(".")
    host = host[4:] if host.startswith("www.") else host
    if not host or aggregators.is_aggregator_host(host):
        return True
    return any(host == h or host.endswith("." + h) for h in EXCLUDED_HOSTS)


def clean_url(url: Any) -> Optional[str]:
    """Absolute http(s) URL without tracking parameters or fragment; None when not usable."""
    if not isinstance(url, str):
        return None
    url = _html.unescape(url).strip()
    if url.startswith("//"):
        url = "https:" + url
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return None
    except ValueError:  # a malformed link on a page ("http://[..."): no link
        return None
    query = "&".join(p for p in parts.query.split("&") if p and not p.lower().startswith(_TRACKING_PARAMS))
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, query, ""))


def same_url(a: Any, b: Any) -> bool:
    ca, cb = clean_url(a), clean_url(b)
    if not ca or not cb:
        return False
    norm = lambda u: (aggregators.host_of(u), urlsplit(u).path.rstrip("/"), urlsplit(u).query)
    return norm(ca) == norm(cb)


# --------------------------------------------------------------------------- tokens
def _words(text: Any) -> List[str]:
    return _WORD.findall(str(text or "").casefold())


def organiser_tokens(organiser: Any) -> List[str]:
    """Distinctive name tokens (>= 4 letters, not generic) plus the squashed full name."""
    if aggregators.is_aggregator_name(organiser):
        return []
    out: List[str] = []
    full = "".join(_words(organiser))
    if len(full) >= MIN_ORG_TOKEN:
        out.append(full)
    for w in _words(organiser):
        if len(w) >= MIN_ORG_TOKEN and w not in GENERIC_ORG_WORDS and w not in out:
            out.append(w)
    return out


def title_tokens(title: Any, organiser: Any = None) -> List[str]:
    """Distinctive title tokens: no stop-words, years or short words. Organiser words are dropped
    (they are checked separately) unless nothing else is left."""
    words = [w for w in dict.fromkeys(_words(title))
             if len(w) >= MIN_TOKEN and w not in TITLE_STOP_WORDS and not _YEAR.match(w)]
    org = set(_words(organiser)) | set(organiser_tokens(organiser))
    rest = [w for w in words if w not in org]
    return rest or words


def _title_needed(n: int) -> int:
    """Tokens the page must carry: all of 1 or 2, else 60% (at least 2)."""
    return n if n <= 2 else max(2, math.ceil(TITLE_RATIO * n))


def _label_matches(reg: str, tokens: Iterable[str]) -> bool:
    label = reg.split(".")[0] if reg else ""
    return bool(label) and any(len(t) >= MIN_ORG_TOKEN and (t == label or t in label) for t in tokens)


def is_referral_url(url: Any) -> bool:
    """A personal referral or invite link (``/r/CODE``, ``/auth/referral``): never an official page."""
    return bool(_REFERRAL.search(urlsplit(str(url or "")).path))


def _named_in_url(url: str, tokens: Iterable[str]) -> bool:
    """A distinctive title token sits in the host or path (candidate ranking only, never evidence)."""
    parts = urlsplit(url)
    target = _squash((parts.hostname or "") + parts.path)
    return any(len(t) >= MIN_EVENT_NAME and t in target for t in tokens)


def _declared(organiser_domain: Any) -> str:
    reg = registrable(str(organiser_domain or "").lstrip("@"))
    if not reg or reg in FREE_MAIL_DOMAINS or is_excluded_host(reg):
        return ""
    return reg


# --------------------------------------------------------------------------- candidates
def _ld_nodes(blocks: Iterable[str]) -> List[Any]:
    nodes: List[Any] = []
    for raw in blocks:
        try:
            nodes.append(json.loads(_html.unescape(raw.strip())))
        except ValueError:
            continue
    return nodes


def _ld_urls(node: Any, kind: str, out: List[tuple]) -> None:
    if isinstance(node, list):
        for item in node:
            _ld_urls(item, kind, out)
        return
    if not isinstance(node, dict):
        return
    for key in ("url", "sameAs", "@id"):
        value = node.get(key)
        for v in (value if isinstance(value, list) else [value]):
            if isinstance(v, str):
                out.append((v, kind))
    for key, value in node.items():
        if key in _ORG_KEYS:
            _ld_urls(value, "jsonld_organizer", out)
        elif isinstance(value, (dict, list)) and key != "sameAs":
            _ld_urls(value, kind, out)


def extract_candidates(html: Any) -> List[Dict[str, str]]:
    """Every usable, non-excluded absolute link on a listing page, first occurrence first.

    Each candidate is ``{"url", "via"}`` with ``via`` one of ``jsonld_organizer``, ``jsonld``,
    ``meta``, ``anchor``, ``text`` (a URL written out in the text)."""
    if not isinstance(html, str) or not html:
        return []
    found: List[tuple] = []
    for node in _ld_nodes(_LD.findall(html)):
        _ld_urls(node, "jsonld", found)
    for tag in _META.findall(html):
        attrs = {k.lower(): v for k, v in _ATTR.findall(tag)}
        if attrs.get("content", "").strip().lower().startswith(("http://", "https://", "//")):
            found.append((attrs["content"], "meta"))
    found.extend((u, "anchor") for u in _HREF.findall(html))
    found.extend((u.rstrip(".;:!"), "text") for u in _TEXT_URL.findall(html))
    out: Dict[str, Dict[str, str]] = {}
    for raw, via in found:
        url = clean_url(raw)
        if not url or is_excluded_host(aggregators.host_of(url)):
            continue
        key = url.rstrip("/")
        if key not in out:
            out[key] = {"url": url, "via": via}
        elif via == "jsonld_organizer":
            out[key]["via"] = via
    return list(out.values())


def _squash(text: str) -> str:
    return "".join(_words(text))


def event_host_basis(url: Any, names: Iterable[str]) -> Optional[str]:
    """The URL itself belongs to an event called one of ``names`` (squashed, 5+ characters):
    ``event_subdomain`` when a sub-domain label is the name (``electrothon.nith.ac.in``), ``event_path``
    when a path segment is the name on an academic domain (``gdg.nith.ac.in/peakhacks``); else None."""
    wanted = {n for n in names if len(n) >= MIN_EVENT_NAME}
    host, reg = aggregators.host_of(url), registrable(url)
    if not wanted or not host or not reg:
        return None
    if host != reg and host.endswith("." + reg):
        if any(_squash(label) in wanted for label in host[:-len(reg) - 1].split(".")):
            return "event_subdomain"
    if _ACADEMIC.search(reg) and any(_squash(s) in wanted for s in urlsplit(str(url)).path.split("/")):
        return "event_path"
    return None


def rank_candidates(candidates: Iterable[Any], organiser: Any = None, organiser_domain: Any = None,
                    title: Any = None) -> List[Dict[str, Any]]:
    """Candidates that plausibly belong to the organiser, best first (stable for ties).

    Score: declared organiser domain 3, organiser name in the domain 2, a distinctive title token
    in the domain (the event's own site) or in its sub-domain or path 1, plus 1 for a JSON-LD organiser link (which alone
    scores 2). Unmatched candidates are dropped."""
    declared = _declared(organiser_domain)
    org = organiser_tokens(organiser)
    titles = [t for t in title_tokens(title, organiser) if len(t) >= MIN_ORG_TOKEN]
    scored = []
    for index, cand in enumerate(candidates):
        if isinstance(cand, str):
            cand = {"url": cand, "via": "stored"}
        url = clean_url(cand.get("url"))
        if not url or is_excluded_host(aggregators.host_of(url)):
            continue
        reg = registrable(url)
        score = 3 if declared and reg == declared else 2 if _label_matches(reg, org) else \
            1 if _label_matches(reg, titles) or _named_in_url(url, titles) else 0
        if cand.get("via") == "jsonld_organizer":
            score = max(score + 1, 2)
        if score:
            scored.append((-score, index, {"url": url, "via": cand.get("via", "anchor"), "score": score}))
    scored.sort(key=lambda item: item[:2])
    seen, out = set(), []
    for _s, _i, cand in scored:
        key = cand["url"].rstrip("/")
        if key not in seen:
            seen.add(key)
            out.append(cand)
    return out


def find_official_site(html: Any, organizer: Any = None, organizer_domain: Any = None,
                       title: Any = None) -> Optional[str]:
    """Best organiser-site candidate on a listing page (or a listing's details HTML), else None.
    A candidate only: it is served once ``confirm`` passes on its own page."""
    ranked = rank_candidates(extract_candidates(html), organizer, organizer_domain, title)
    return ranked[0]["url"] if ranked else None


# --------------------------------------------------------------------------- confirmation
def names_title(page: Any, title: Any, organiser: Any = None) -> List[str]:
    """The distinctive title tokens a page carries when it names the opportunity (the fixed
    threshold ``confirm`` uses), else []. ``page`` is HTML, plain text or a set of page words."""
    tokens = title_tokens(title, organiser)
    if not tokens:
        return []
    words = page if isinstance(page, (set, frozenset)) else set(_words(_page_text(str(page or ""))))
    matched = [t for t in tokens if t in words]
    return matched if len(matched) >= _title_needed(len(tokens)) else []


def _page_text(page: str) -> str:
    if "<" not in page:
        return page
    heads = []
    m = _TITLE_TAG.search(page)
    if m:
        heads.append(_html.unescape(m.group(1)))
    for tag in _META.findall(page):
        attrs = {k.lower(): v for k, v in _ATTR.findall(tag)}
        if (attrs.get("property") or attrs.get("name") or "").lower() in ("og:title", "og:site_name", "description",
                                                                          "og:description"):
            heads.append(_html.unescape(attrs.get("content", "")))
    return "\n".join([" ".join(h.split()) for h in heads if h.strip()] + [pagetext.to_text(page)])


def _quote(text: str, tokens: List[str]) -> str:
    """The page line carrying the most title tokens, trimmed to QUOTE_MAX around the first match."""
    best, best_hits = "", 0
    for line in text.split("\n"):
        hits = len(set(_words(line)) & set(tokens))
        if hits > best_hits:
            best, best_hits = line, hits
    if len(best) <= QUOTE_MAX:
        return best
    low = best.casefold()
    first = min((low.find(t) for t in tokens if low.find(t) >= 0), default=0)
    start = max(0, min(first - 60, len(best) - QUOTE_MAX))
    return best[start:start + QUOTE_MAX].strip()


def _deadline(text: str, today: Optional[date]) -> Optional[Dict[str, str]]:
    for window in opportunity_text.detect_applicant_windows(text, today):
        if window.get("deadline_cue") and window.get("end"):
            return {"date": window["end"].isoformat(), "quote": str(window.get("quote") or "")[:QUOTE_MAX]}
    return None


def is_parked(page: Any) -> bool:
    """A parked, for-sale or expired domain page (phrases in the rules file): never an official page."""
    text = " ".join(_page_text(str(page or "")).casefold().split())
    return any(p in text for p in PARKED_PHRASES)


def confirm(page: Any, title: Any, organiser: Any, candidate_url: Any, organiser_domain: Any = None,
            today: Optional[date] = None, event_names: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
    """Evidence that ``candidate_url``'s page is this opportunity's official page, else None.

    Needs (1) the title: ``_title_needed`` of its distinctive tokens appear on the page, and
    (2) the organiser: a name token on the page, or the candidate's registrable domain matching
    the declared organiser domain, an organiser token or a distinctive title token. Aggregator,
    excluded (including domain marketplaces) and parked pages are never confirmed. ``event_names`` also lets
    ``event_host_basis`` stand for the organiser (events only, see ``event_domains.confirm_event``).
    Deterministic; no per-site rules."""
    url = clean_url(candidate_url)
    if not url or not isinstance(page, str) or not page.strip() or is_excluded_host(aggregators.host_of(url)) \
            or is_referral_url(url):
        return None
    if is_parked(page):
        return None
    tokens = title_tokens(title, organiser)
    text = _page_text(page)
    page_words = set(_words(text))
    matched = names_title(page_words, title, organiser)
    if not matched:
        return None
    reg = registrable(url)
    org = organiser_tokens(organiser)
    declared = _declared(organiser_domain)
    if declared and reg == declared:
        basis = "organiser_domain"
    elif _label_matches(reg, org):
        basis = "organiser_in_domain"
    elif any(t in page_words for t in org):
        basis = "organiser_on_page"
    elif _label_matches(reg, [t for t in tokens if len(t) >= MIN_ORG_TOKEN]):
        basis = "event_domain"
    else:
        basis = event_host_basis(url, event_names)
        if not basis:
            return None
    quote = _quote(text, matched)
    if not quote:
        return None
    evidence: Dict[str, Any] = {"url": url, "quote": quote, "title_tokens": "%d/%d" % (len(matched), len(tokens)),
                                "organiser_basis": basis}
    deadline = _deadline(text, today)
    if deadline:
        evidence["deadline"] = deadline
    return evidence
