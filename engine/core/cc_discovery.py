"""Common Crawl URL index -> candidate programme pages: pure logic (no I/O).

Common Crawl publishes, per crawl, a URL index of every page it fetched (CDXJ lines ``<surt> <timestamp> <json>``,
sorted by SURT key, gzipped in blocks of 3,000 lines) and a small ``cluster.idx`` that names the first key, file,
byte offset and length of every block. The public CDX server (index.commoncrawl.org) answers queries from those
same files; on 2026-12-16 it answered 504 or reset the connection on almost every request, and Common Crawl asks
bulk users not to load it. So this module plans byte-range reads of the index files themselves
(data.commoncrawl.org, static files on CloudFront): a whole academic suffix (``*.edu`` is ~6,500 blocks) or one
organisation's domain (``*.mit.edu``) is one contiguous SURT range, so it costs a handful of range requests.

Steps kept here, all offline-testable:
  1. ``surt_range`` / ``blocks_for`` / ``range_requests``: which blocks of the index cover a SURT range, grouped
     into contiguous byte-range reads.
  2. ``parse_cdx_lines``: the HTML pages of status 200 in a block's lines.
  3. ``prefilter``: the URL alone (no fetch): a programme word routes the page to a category; no past year; not a
     news, blog, event, archive, file, login, people, campus-only or job page (the shared ``seed_filters`` and
     ``university_programmes`` URL rules). Programmes in every field pass (owner decision 2026-12-19); a tech word
     in the host or path (``has_tech_word``) only puts the page earlier in the queue (``best_per_host``,
     ``take_pending``).
  4. ``tech_reason``: the page-level tech signal (a ranking hint stored as the seed's ``tech_ok``, never a gate).
  5. Seeds and the judged-URL cache (``cache_*``).

A URL is a lead, never a fact: only a page that the shared gate admits becomes a seed, and the category collector
then reads that page and decides status and deadline from its own words.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import zlib
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from core import audience, no_read, org_names, seed_filters
from core import university_programmes as up

SEED_ORIGIN = "common_crawl"
# Bump when the URL pre-filter admits more pages: index ranges already scanned under an older version are read
# again (2: programmes in every field, 2026-12-19).
PREFILTER_VERSION = 2


def progress_key(crawl: str) -> str:
    """The scan-progress key of a crawl under the current pre-filter."""
    return "{}#prefilter{}".format(crawl, PREFILTER_VERSION)
SEED_PREFIX = "cc_"
DATA_HOST = "https://data.commoncrawl.org"
INDEX_DIR = DATA_HOST + "/cc-index/collections/{crawl}/indexes/"

# Academic suffixes scanned whole, smallest first so a run's budget reaches several countries before ``*.edu``
# (~6,500 blocks); SURT order of the labels: ``uk,ac`` is ``*.ac.uk``.
ACADEMIC_SUFFIXES = ("ac.in", "edu.in", "res.in", "ac.nz", "edu.au", "edu.sg", "ac.uk", "edu", "ac.jp", "ac.kr",
                     "edu.hk", "ac.za", "ac.il")


# --------------------------------------------------------------------------- SURT ranges and blocks
def surt_host(host: str) -> str:
    """``cs.mit.edu`` -> ``edu,mit,cs`` (``www.`` dropped, as Common Crawl's SURT keys do)."""
    labels = [label for label in (host or "").lower().strip(".").split(".") if label]
    if labels and labels[0] == "www":
        labels = labels[1:]
    return ",".join(reversed(labels))


def surt_range(target: str) -> Tuple[str, str]:
    """[start, end) of the SURT keys of a domain and all its subdomains. A target is a domain (``mit.edu``) or a
    suffix (``ac.uk``); both are the keys from ``<surt>)`` (the domain's own pages) up to ``<surt>-``: ``,``
    (0x2C, subdomains) sorts just below ``-`` (0x2D), and no host label holds a character between ``)`` and ``,``."""
    surt = surt_host(target)
    return surt + ")", surt + "-"


def parse_cluster_line(line: str) -> Optional[Tuple[str, str, int, int]]:
    """``(first key, file, offset, length)`` of one ``cluster.idx`` line, or None."""
    parts = (line or "").rstrip("\n").split("\t")
    if len(parts) < 4:
        return None
    try:
        return parts[0].split(" ", 1)[0], parts[1], int(parts[2]), int(parts[3])
    except ValueError:
        return None


def parse_cluster(text: str) -> List[Tuple[str, str, int, int]]:
    return [b for b in (parse_cluster_line(line) for line in (text or "").splitlines()) if b]


def blocks_for(keys: Sequence[str], start: str, end: str) -> Tuple[int, int]:
    """Indices [first, last) of the blocks that can hold keys in [start, end). ``keys`` are the blocks' first keys
    (sorted). The block before the first one whose key is >= start may hold the range's first keys."""
    import bisect
    lo = max(bisect.bisect_left(keys, start) - 1, 0)
    hi = bisect.bisect_left(keys, end)
    return lo, max(hi, lo)


def range_requests(blocks: Sequence[Tuple[str, str, int, int]], first: int, last: int,
                   max_blocks: int = 24) -> List[Tuple[str, int, int, int, int]]:
    """Byte-range reads for blocks [first, last): ``(file, offset, length, block_from, block_to)``. Neighbouring
    blocks in one file are joined (at most ``max_blocks`` per read, ~7 MB)."""
    out: List[Tuple[str, int, int, int, int]] = []
    i = first
    while i < last:
        name, offset, length = blocks[i][1], blocks[i][2], blocks[i][3]
        j = i + 1
        while (j < last and j - i < max_blocks and blocks[j][1] == name
               and blocks[j][2] == offset + length):
            length += blocks[j][3]
            j += 1
        out.append((name, offset, length, i, j))
        i = j
    return out


def gunzip_members(data: bytes) -> str:
    """Text of concatenated gzip members (one per index block); a truncated tail is dropped."""
    out: List[bytes] = []
    while data:
        d = zlib.decompressobj(31)
        try:
            out.append(d.decompress(data))
        except zlib.error:
            break
        if not d.eof:
            break
        data = d.unused_data
    return b"".join(out).decode("utf-8", "replace")


def parse_cdx_lines(text: str, start: str = "", end: str = "") -> List[str]:
    """URLs of the HTML pages with status 200 among CDXJ lines, only keys in [start, end) when given."""
    urls: List[str] = []
    for line in (text or "").splitlines():
        key, _sep, rest = line.partition(" ")
        if (start and key < start) or (end and key >= end):
            continue
        brace = rest.find("{")
        if brace < 0:
            continue
        try:
            rec = json.loads(rest[brace:])
        except ValueError:
            continue
        if str(rec.get("status")) != "200":
            continue
        mime = str(rec.get("mime-detected") or rec.get("mime") or "")
        if mime and "html" not in mime:
            continue
        if rec.get("url"):
            urls.append(str(rec["url"]))
    return urls


# --------------------------------------------------------------------------- URL pre-filter
# Programme words in a URL path, in routing order: the first match decides the category.
ROUTES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("research", re.compile(
        r"summer-?research|undergraduate-?research|research-?(?:intern(?:ship)?s?|experiences?|program(?:me)?s?|"
        r"scholars?)(?:$|[/_.-])|(?:^|[/_-])(?:reu|surf|srfp?)(?:$|[/_.-])|visiting-?(?:student|research)|"
        r"summer-?schools?|summer-?(?:student|undergraduate)-?program", re.I)),
    ("internship_programmes", re.compile(
        r"internship-?program(?:me)?s?|summer-?internships?(?:-?program(?:me)?s?)?(?:$|[/_.-])|"
        r"student-?internships?(?:$|[/_.-])", re.I)),
    ("community", re.compile(r"(?:student|campus)-?ambassadors?|ambassador-?program(?:me)?s?|"
                             r"student-?(?:developer|tech)-?(?:club|program)", re.I)),
    ("fellowships", re.compile(r"fellowships?(?:$|[/_.-])|[a-z]-scholars(?:-program(?:me)?)?(?:$|[/_.-])", re.I)),
    ("scholarships", re.compile(r"scholarships?(?:$|[/_.-])", re.I)),
)
CATEGORIES = tuple(name for name, _rx in ROUTES)
# Categories whose pages must be one programme, not a list of a unit's awards (``university_programmes.list_reason``).
LIST_CATEGORIES = ("scholarships", "fellowships")
# A research programme page says research (its route may come from "visiting-student" alone).
RESEARCH_WORD = re.compile(r"\bresearch", re.I)
# A tech word in the host labels or the path tokens (whole tokens, so "ai" never matches "aid"). Words common in
# other slugs ("security" in food security, "it", "vision", "digital") are left out.
TECH_TOKENS = frozenset("""
cs cse eecs ece ee eee cis csc compsci computer computers computing computational computation software
engineering engineer engineers eng engr seas soe coe ai ml artificial-intelligence machine-learning data
datascience data-science analytics robotics robot robots cyber cybersecurity infosec quantum physics
astrophysics math maths mathematics statistics stats informatics bioinformatics stem steam electrical
electronics mechanical mechatronics aerospace aeronautics nanotechnology nano hpc supercomputing ict
technology tech semiconductor semiconductors vlsi photonics optics nlp graphics hci
""".split())
TECH_PHRASES = re.compile(r"computer-?science|machine-?learning|artificial-?intelligence|data-?science|"
                          r"cyber-?security|deep-?learning|high-?performance-?computing", re.I)
# Strong tech words for the page-level check (whole words).
STRONG_TECH = re.compile(
    r"\b(?:computer science|computing|computational|software|engineering|artificial intelligence|machine learning|"
    r"deep learning|data science|robotics|cyber ?security|quantum|physics|mathematics|maths|statistics|"
    r"informatics|bioinformatics|electrical|electronics|STEM|algorithms?|programming|coding|semiconductors?|"
    r"astrophysics|aerospace|nanotechnology|high[- ]performance computing)\b", re.I)


def host_of(url: str) -> str:
    host = (urllib.parse.urlsplit(url or "").hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def url_key(url: str) -> str:
    """A page's identity for dedupe: host without ``www.``, then the lower-case path without a trailing slash
    (scheme, query and fragment dropped) -- the same key ``pipeline.find_programmes.url_key`` uses."""
    try:
        p = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return ""
    return host_of(url) + (p.path or "/").rstrip("/").lower()


def _tokens(text: str) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t]


def named_routes(text: str) -> Tuple[str, ...]:
    """Every category a hyphenated text names, in routing order (``route_words`` takes the first)."""
    return tuple(name for name, rx in ROUTES if rx.search(text or ""))


def route_words(text: str) -> Optional[str]:
    """The category a hyphenated text names (a URL path, or a programme name slugged as one: "Google PhD
    Fellowship" -> "google-phd-fellowship"), or None. The one programme-word -> category rule, shared with the
    programme hubs' per-programme routing (``core.programme_hubs.category_of``)."""
    named = named_routes(text)
    return named[0] if named else None


def route(url: str) -> Optional[str]:
    """The category a URL's path names, or None."""
    return route_words(urllib.parse.urlsplit(url or "").path)


def has_tech_word(url: str) -> bool:
    parts = urllib.parse.urlsplit(url or "")
    host_labels = (parts.hostname or "").lower().split(".")[:-1]
    if TECH_PHRASES.search(parts.path or ""):
        return True
    return bool(TECH_TOKENS & (set(host_labels) | set(_tokens(parts.path))))


def prefilter(url: str) -> Tuple[Optional[str], str]:
    """(category, "") when the URL alone may be a programme page worth one fetch, else (None, reason)."""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return None, "bad_url"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None, "bad_url"
    if parts.query:
        return None, "query"
    if no_read.stopped(url):
        return None, no_read.SOURCE_TERMS
    if seed_filters.link_trust_reason(url) or seed_filters.non_page_host_reason(url):
        return None, "untrusted_host"
    category = route(url)
    if not category:
        return None, "no_programme_word"
    why = up.url_reason(url, parts.hostname, "programme")  # the university crawler's path negatives
    if why and why not in ("no_programme_word", "home"):
        return None, why
    if why == "home":
        return None, "home"
    if seed_filters._admission_is_stale_year("", "", url):
        return None, "past_year"
    if seed_filters.is_job_posting_url(url):
        return None, "job_posting"
    return category, ""


def best_per_host(candidates: Iterable[Tuple[str, str]], per_host: int) -> List[Tuple[str, str]]:
    """At most ``per_host`` candidates per host (tech URLs first, then shortest external-facing paths, ``up.rank``);
    one per page."""
    by_host: Dict[str, Dict[str, Tuple[str, str]]] = {}
    for url, category in candidates:
        key = url_key(url)
        pages = by_host.setdefault(host_of(url), {})
        old = pages.get(key)
        if old is None or (old[0].startswith("http:") and url.startswith("https:")):
            pages[key] = (url, category)
    out: List[Tuple[str, str]] = []
    for host in sorted(by_host):
        ranked = sorted(by_host[host].values(), key=lambda c: (not has_tech_word(c[0]), up.rank(c[0])))
        out.extend(ranked[:per_host])
    return out


# --------------------------------------------------------------------------- page-level tech check
def tech_reason(name: str, title: str, url: str, text: str) -> str:
    """'' when the page is about a tech subject: a strong tech word in its name, title or URL, or at least three
    different strong tech words in its text; else ``no_tech_subject``."""
    if STRONG_TECH.search(" ".join((name or "", title or ""))) or has_tech_word(url):
        return ""
    found = {m.group(0).lower() for m in STRONG_TECH.finditer((text or "")[:20000])}
    return "" if len(found) >= 3 else "no_tech_subject"


# --------------------------------------------------------------------------- page name
# Programme words a name must hold, per category (the university crawler's PROGRAMME_NAME covers research,
# scholarships and fellowships; internship programmes and student communities have their own nouns).
CATEGORY_NAME = {
    "internship_programmes": re.compile(r"\b(?:internships?|interns?)\b", re.I),
    "community": re.compile(r"\b(?:ambassadors?|clubs?|chapters?|student (?:developer|tech)\w*|community)\b", re.I),
}


def page_name(title: str, h1: str, organiser: str, admit_name: str, category: str) -> Tuple[str, str]:
    """(name, '') or ('', reason). The h1 or first title part that names a programme
    (``university_programmes.programme_name``); else the admission gate's name when it holds the category's
    programme word. A site or department name ("MIT EECS") is never a programme name. The university crawler's
    name rules (news, internal, guide, clinical and generic names) apply to both."""
    name = up.programme_name(title, h1, organiser)
    if not name:
        rx = CATEGORY_NAME.get(category, up.PROGRAMME_NAME)
        candidate = re.sub(r"\s+", " ", admit_name or "").strip()
        name = candidate if candidate and rx.search(candidate) else ""
    why = up.name_reason(name, organiser)
    return ("", why) if why else (name, "")


# --------------------------------------------------------------------------- programmes we already read
_NAME_STOP = frozenset("the of for and in at to a an on with programme program programs programmes".split())


def name_words(name: str) -> frozenset:
    return frozenset(w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if w not in _NAME_STOP)


def known_programme(name: str, known_names: Iterable[frozenset], min_words: int = 4) -> bool:
    """True when every word of ``name`` (at least ``min_words`` of them) is in a seeded programme's name: a page
    elsewhere about a programme we already read from its organiser ("DAAD-Research Internships in Science and
    Engineering" on a university advising office's site), not a new programme."""
    words = name_words(name)
    return len(words) >= min_words and any(words <= known for known in known_names)


# --------------------------------------------------------------------------- seeds
_ORG_WORD = re.compile(r"universit|institut|college|school|academy|foundation|society|council|laborator|centre|"
                       r"center|department|faculty|association|trust|agency|ministry|council", re.I)
_TITLE_SPLIT = re.compile(r"\s+(?:\||-|–|—|::|·|»)\s+")


def organiser_name(title: str, site_name: str, url: str) -> str:
    """The organisation's name: ``og:site_name`` (``core.org_names.accept``), else the last title part that reads as an organisation, else the
    site's registrable domain."""
    stated = org_names.accept(site_name, host_of(url), need_host=False) if site_name else None
    if stated:  # never a generic label ("Home"), a CMS default, an aggregator or a bare host
        return stated
    parts = [p.strip() for p in _TITLE_SPLIT.split(title or "") if p.strip()]
    for part in reversed(parts[1:]):
        if _ORG_WORD.search(part) and len(part) <= 90:
            return part
    return up.site_domain(host_of(url))


def seed_for(url: str, name: str, category: str, organiser: str, region: str, crawl: str,
             today: str, tech_ok: bool = False, scope: str = audience.SCOPE_OPEN) -> Optional[Dict[str, Any]]:
    """The generated seed of an admitted page, or None when the durable seed filters reject its name or link.
    ``tech_ok``: the page passed the tech signal (``tech_reason``), weak evidence for ``core.tech_field``.
    ``scope``: who may apply (``core.audience.SCOPES``; ``institution_entrants`` for a university's own entrants)."""
    name = seed_filters._clean_seed_name(name)[:140]
    if not name or seed_filters._merge_seed_filter_reason(category, name, url):
        return None
    host = host_of(url)
    slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")[:40]
    digest = hashlib.sha1(url_key(url).encode("utf-8")).hexdigest()[:8]
    return {
        "source_id": "cc-{}-{}-{}".format(category, slug, digest),
        "programme_id": "{}-cc-{}-{}".format(category, slug, digest),
        "programme_name": name,
        "organizer": (organiser or host)[:120],
        "official_url": url,
        "allowed_path_hints": [(urllib.parse.urlsplit(url).path or "/").strip("/")],
        "check_cadence": "monthly",
        "region_hint": region or "Global",
        "seed_origin": SEED_ORIGIN,
        "source_kind": "official",
        "discovered_from": "common_crawl:" + crawl,
        "first_seen": today,
        "scope": audience.normalise_scope(scope),
        **({"tech_ok": True} if tech_ok else {}),
    }


# --------------------------------------------------------------------------- judged-URL cache
REJUDGE_AFTER_DAYS = 180  # a rejected page is judged again after this long (pages change between cycles)
MAX_TRIES = 3  # a page that cannot be read this many runs is set aside (never a verdict about the programme)


def empty_cache() -> Dict[str, Any]:
    return {"crawl": "", "progress": {}, "pending": [], "judged": {}}


def normalise_cache(cache: Any) -> Dict[str, Any]:
    base = empty_cache()
    if isinstance(cache, dict):
        for key, default in base.items():
            value = cache.get(key, default)
            base[key] = value if isinstance(value, type(default)) else default
    return base


def is_judged(cache: Dict[str, Any], url: str, today: date) -> bool:
    """True when the page needs no fetch now: admitted once, or rejected less than ``REJUDGE_AFTER_DAYS`` ago."""
    rec = cache["judged"].get(url_key(url))
    if not rec:
        return False
    if rec.get("v") == "admit":
        return True
    try:
        at = date.fromisoformat(rec.get("at", ""))
    except ValueError:
        return False
    return today - at < timedelta(days=REJUDGE_AFTER_DAYS)


def record(cache: Dict[str, Any], url: str, verdict: str, reason: str, category: str, today: date) -> None:
    cache["judged"][url_key(url)] = {"v": verdict, "r": reason, "c": category, "at": today.isoformat()}


def add_pending(cache: Dict[str, Any], candidates: Iterable[Tuple[str, str]], known: Iterable[str],
                today: date, per_host: Optional[int] = None) -> int:
    """Queue new candidates (not judged, not already a seed, not queued, at most ``per_host`` queued pages per
    host); returns how many were added."""
    known_keys = set(known)
    queued = {url_key(p["url"]) for p in cache["pending"]}
    hosts: Dict[str, int] = {}
    for p in cache["pending"]:
        hosts[host_of(p["url"])] = hosts.get(host_of(p["url"]), 0) + 1
    added = 0
    for url, category in candidates:
        key = url_key(url)
        host = host_of(url)
        if key in known_keys or key in queued or is_judged(cache, url, today):
            continue
        if per_host is not None and hosts.get(host, 0) >= per_host:
            continue
        hosts[host] = hosts.get(host, 0) + 1
        cache["pending"].append({"url": url, "c": category})
        queued.add(key)
        added += 1
    return added


# Queue order: categories whose university pages most often pass the scope rule first; within a category, pages
# whose path names a programme shape (internship program, high school, summer, international, visiting) and US
# hosts (*.edu) come first.
QUEUE_CATEGORY_ORDER = ("internship_programmes", "research", "scholarships", "fellowships", "community")
QUEUE_SHAPE = re.compile(r"internship-?program|high-?school|research-?program|summer|international|visiting", re.I)
# Categories Common Crawl discovery does not judge (their pages stay queued): community pages on university sites
# are campus roles (ambassadors, clubs) for the university's own students; they stay queued until a rule for them exists.
PAUSED_CATEGORIES = frozenset({"community"})


def queue_key(item: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """Sort key of a queued page: category (``QUEUE_CATEGORY_ORDER``), US host, URL shape (``QUEUE_SHAPE``), tech."""
    url, category = item["url"], item.get("c", "")
    rank = QUEUE_CATEGORY_ORDER.index(category) if category in QUEUE_CATEGORY_ORDER else len(QUEUE_CATEGORY_ORDER)
    path = urllib.parse.urlsplit(url).path
    return (rank, 0 if host_of(url).endswith(".edu") else 1, 0 if QUEUE_SHAPE.search(path) else 1,
            0 if has_tech_word(url) else 1)


def take_pending(cache: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
    """The next ``limit`` queued candidates, spread over hosts (one per host per round, so a run never spends its
    fetch budget on one site), best first by ``queue_key``: within a host, and hosts by their best page in each
    round. Pages of ``PAUSED_CATEGORIES`` are never taken."""
    by_host: Dict[str, List[Dict[str, Any]]] = {}
    for item in cache["pending"]:
        if item.get("c") in PAUSED_CATEGORIES:
            continue
        by_host.setdefault(host_of(item["url"]), []).append(item)
    for items in by_host.values():
        items.sort(key=queue_key)  # stable: queue order kept among equals
    picked: List[Dict[str, Any]] = []
    while len(picked) < limit and by_host:
        for host in sorted(by_host, key=lambda h: (queue_key(by_host[h][0]), h)):
            if len(picked) >= limit:
                break
            picked.append(by_host[host].pop(0))
            if not by_host[host]:
                del by_host[host]
    return picked
