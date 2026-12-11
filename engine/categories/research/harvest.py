"""Research-only external directory harvester.

This module is intentionally category-local: it reads a small research hub
 directory, discovers links, and writes only the requested output records. It
never writes the lake, S3, Supabase, operations data, or any shared collector
state. The category is sourced from each hub entry rather than hard-coded into
record construction so the harvester can be reused for another valid directory
of category-local hubs.

The CLI is a dry-run by design. Its default output is /tmp/research_dryrun.json;
repository, lake, and S3 destinations are rejected. It uses only Python's
standard library and does not call categories.research.research or any
programme_core collection/merge method.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import html
import io
import json
import os
import re
import sys
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from core import robots
from core.url_clean import clean_url


REPO_ROOT = Path(__file__).resolve().parents[3]
HUBS_PATH = Path(__file__).with_name("research_hubs.json")
DEFAULT_OUTPUT = Path("/tmp/research_dryrun.json")
USER_AGENT = (
    "OpportunityRadarResearchHarvester/1.0 "
    "(+https://github.com/theanshsonkar/xlake; "
    "contact: anshsonkar@users.noreply.github.com)"
)
REQUEST_CAP = int(os.environ.get("XLAKE_HUB_MAX_PAGES", "150"))
REQUEST_HOST_CAP = int(os.environ.get("XLAKE_HUB_MAX_PAGES_PER_HOST", "0"))
REQUEST_TIMEOUT_SECONDS = 20
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5

# These are intentionally conservative domain proxies, not claims about the
# ownership of a domain. They prevent common navigational and social links from
# becoming opportunity records.
EXCLUDED_REGISTERED_DOMAINS = {
    "api.github.com",
    "bing.com",
    "duckduckgo.com",
    "facebook.com",
    "glassdoor.com",
    "github.com",
    "google.com",
    "indeed.com",
    "instagram.com",
    "jooble.org",
    "linkedin.com",
    "medium.com",
    "naukri.com",
    "raw.githubusercontent.com",
    "reddit.com",
    "simplyhired.com",
    "tiktok.com",
    "twitter.com",
    "unstop.com",
    "wikipedia.org",
    "x.com",
    "youtube.com",
    "ziprecruiter.com",
}

# A small explicit public-suffix approximation. This is not a PSL and is only
# used for dedupe/exclusion metrics, which are labelled as proxies in output.
COMMON_MULTI_PART_SUFFIXES = {
    "ac.uk",
    "co.in",
    "co.jp",
    "co.nz",
    "co.uk",
    "com.au",
    "com.br",
    "com.cn",
    "com.sg",
    "edu.au",
    "edu.cn",
    "gov.au",
    "gov.in",
    "gov.uk",
    "net.au",
    "org.au",
    "org.cn",
    "org.in",
    "org.uk",
}

CANDIDATE_TERMS = re.compile(
    r"(?:research|reu|fellowship|summer[\s_-]*research|internship|"
    r"undergraduate[\s_-]*research)",
    re.IGNORECASE,
)
TRACKING_PARAMETER = re.compile(r"^(?:utm_.+|mc_.+|fbclid|gclid)$", re.IGNORECASE)
VALID_SCHEMES = {"http", "https"}


@dataclass
class FetchResult:
    """A fetch outcome with enough state to keep blocked separate from failed."""

    state: str
    status: Optional[int] = None
    url: str = ""
    final_url: str = ""
    body: str = ""
    reason: str = ""
    response_headers: Dict[str, str] = field(default_factory=dict)


@dataclass
class Candidate:
    url: str
    memberships: Dict[str, Tuple[str, str]] = field(default_factory=dict)


class AnchorParser(HTMLParser):
    """Collect HTML anchors while preserving their first-seen order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[Tuple[str, str]] = []
        self._active_href: Optional[str] = None
        self._active_text: List[str] = []
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "a":
            if self._active_href is not None:
                self._depth += 1
            return
        if self._active_href is not None:
            self._finish_anchor()
        href = dict(attrs).get("href")
        self._active_href = href
        self._active_text = []
        self._depth = 0

    def handle_endtag(self, tag: str) -> None:
        if self._active_href is None:
            return
        if tag.lower() == "a" and self._depth == 0:
            self._finish_anchor()
        elif self._depth:
            self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._active_href is not None:
            self._active_text.append(data)

    def close(self) -> None:
        super().close()
        if self._active_href is not None:
            self._finish_anchor()

    def _finish_anchor(self) -> None:
        if self._active_href is not None:
            self.links.append((self._active_href, clean_text(" ".join(self._active_text))))
        self._active_href = None
        self._active_text = []
        self._depth = 0


class NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Expose redirect responses so each destination can pass robots checks."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


class Fetcher:
    """One bounded, robots-aware urllib client shared by the whole run."""

    def __init__(
        self,
        request_cap: int | None = None,
        request_host_cap: int | None = None,
    ) -> None:
        self.total_requests = 0
        self.request_cap = REQUEST_CAP if request_cap is None else request_cap
        self.request_host_cap = REQUEST_HOST_CAP if request_host_cap is None else request_host_cap
        self._requests_by_host: Dict[str, int] = {}
        self._last_request_by_origin: Dict[str, float] = {}
        self._opener = urllib_request.build_opener(NoRedirectHandler())

    def fetch(self, url: str, headers: Optional[Dict[str, str]] = None) -> FetchResult:
        """Fetch content, checking robots before every hop and every origin."""
        if self.request_cap is not None and self.total_requests >= self.request_cap:
            return FetchResult(
                "failed", url=url, final_url=url,
                reason="HTTP request cap of {} reached".format(self.request_cap),
            )
        current = url
        seen: Set[str] = set()
        robots_reasons: List[str] = []
        request_headers = {"User-Agent": USER_AGENT, "Accept": "text/html, text/plain;q=0.9, */*;q=0.5"}
        if headers:
            request_headers.update(headers)

        for redirect_number in range(MAX_REDIRECTS + 1):
            parsed = parse_http_url(current)
            if parsed is None:
                return FetchResult("failed", url=url, final_url=current, reason="invalid redirect URL")
            allowed, robots_reason = self._robots_allows(current)
            robots_reasons.append(robots_reason)
            if not allowed:
                return FetchResult("blocked", url=url, final_url=current, reason=robots_reason)
            if current in seen:
                return FetchResult("failed", url=url, final_url=current, reason="redirect loop")
            seen.add(current)
            response = self._request_once(current, request_headers)
            if response.state == "failed":
                response.url = url
                response.final_url = current
                response.reason = self._with_robots_reason(response.reason, robots_reasons)
                return response
            status = response.status or 0
            if status in {301, 302, 303, 307, 308}:
                if redirect_number >= MAX_REDIRECTS:
                    return FetchResult("dead", status=status, url=url, final_url=current, reason=self._with_robots_reason("redirect limit", robots_reasons))
                location = response.reason
                if not location:
                    return FetchResult("failed", status=status, url=url, final_url=current, reason=self._with_robots_reason("redirect missing Location", robots_reasons))
                current = urllib_parse.urljoin(current, location)
                continue
            response.url = url
            response.final_url = current
            response.reason = self._with_robots_reason(response.reason or ("HTTP status" if status != 200 else ""), robots_reasons)
            if status == 200:
                return response
            return FetchResult("dead", status=status, url=url, final_url=current, body=response.body, reason=response.reason, response_headers=response.response_headers)
        return FetchResult("failed", url=url, final_url=current, reason="unreachable redirect loop")

    @staticmethod
    def _with_robots_reason(reason: str, robots_reasons: Sequence[str]) -> str:
        visible = ",".join(dict.fromkeys(robots_reasons))
        if reason and visible:
            return "{}; {}".format(reason, visible)
        return reason or visible

    def _robots_allows(self, url: str) -> Tuple[bool, str]:
        parsed = parse_http_url(url)
        if parsed is None:
            return False, "invalid URL"
        return robots.allowed(url)

    def _request_once(self, url: str, headers: Dict[str, str]) -> FetchResult:
        parsed = parse_http_url(url)
        if parsed is None:
            return FetchResult("failed", url=url, final_url=url, reason="invalid URL")
        if self.request_cap is not None and self.total_requests >= self.request_cap:
            return FetchResult(
                "failed", url=url, final_url=url,
                reason="HTTP request cap of {} reached".format(self.request_cap),
            )
        host = host_key_for(parsed)
        if self.request_host_cap > 0 and self._requests_by_host.get(host, 0) >= self.request_host_cap:
            return FetchResult("failed", url=url, final_url=url, reason="HTTP request host cap of {} reached for {}".format(self.request_host_cap, host))
        if robots.is_rate_limited(url):
            return FetchResult("failed", url=url, final_url=url, reason="rate_limited_backoff")
        origin = origin_key_for(parsed)
        previous = self._last_request_by_origin.get(origin)
        if previous is not None:
            wait = robots.crawl_delay(url) - (time.monotonic() - previous)
            if wait > 0:
                time.sleep(wait)
        self._last_request_by_origin[origin] = time.monotonic()
        self.total_requests += 1
        self._requests_by_host[host] = self._requests_by_host.get(host, 0) + 1
        request = urllib_request.Request(url, headers=headers, method="GET")
        try:
            with self._opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                body = response.read(MAX_BODY_BYTES + 1)
                response_headers = {key.lower(): value for key, value in response.headers.items()}
                if len(body) > MAX_BODY_BYTES:
                    return FetchResult("failed", status=response.getcode(), final_url=url, reason="response too large", response_headers=response_headers)
                return FetchResult(
                    "live",
                    status=response.getcode(),
                    final_url=response.geturl() or url,
                    body=body.decode("utf-8", errors="replace"),
                    response_headers=response_headers,
                )
        except urllib_error.HTTPError as exc:
            try:
                body = exc.read(MAX_BODY_BYTES + 1)
            except Exception:
                body = b""
            location = exc.headers.get("Location", "") if exc.headers else ""
            response_headers = {
                key.lower(): value for key, value in exc.headers.items()
            } if exc.headers else {}
            if exc.code == 429:
                robots.note_rate_limited(
                    url, exc.headers.get("Retry-After") if exc.headers else None
                )
                location = "rate_limited_429"
            return FetchResult(
                "dead",
                status=exc.code,
                final_url=url,
                body=body[:MAX_BODY_BYTES].decode("utf-8", errors="replace"),
                reason=location,
                response_headers=response_headers,
            )
        except (urllib_error.URLError, TimeoutError, OSError, ValueError) as exc:
            return FetchResult("failed", final_url=url, reason=type(exc).__name__)


class RequestCapExceeded(RuntimeError):
    """Raised before a request could breach the global cap."""


def parse_http_url(url: str) -> Optional[urllib_parse.SplitResult]:
    try:
        parsed = urllib_parse.urlsplit(url)
        if parsed.scheme.lower() not in VALID_SCHEMES or not parsed.hostname:
            return None
        if parsed.username or parsed.password:
            return None
        parsed.port  # Validate malformed ports.
        return parsed
    except (ValueError, UnicodeError):
        return None


def host_key_for(parsed: urllib_parse.SplitResult) -> str:
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        port = None
    default = 443 if parsed.scheme.lower() == "https" else 80
    return host if port in {None, default} else "{}:{}".format(host, port)


def origin_key_for(parsed: urllib_parse.SplitResult) -> str:
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        port = None
    default = 443 if parsed.scheme.lower() == "https" else 80
    effective_port = default if port is None else port
    return "{}://{}:{}".format(parsed.scheme.lower(), host, effective_port)


def registered_domain(host: str) -> str:
    """Return an approximate registered-domain proxy, never an entity claim."""
    value = host.lower().rstrip(".").split(":", 1)[0]
    labels = [part for part in value.split(".") if part]
    if len(labels) <= 2:
        return ".".join(labels)
    suffix = ".".join(labels[-2:])
    if suffix in COMMON_MULTI_PART_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


def normalize_url(url: str) -> Optional[str]:
    parsed = parse_http_url(url)
    if parsed is None:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")
        port = parsed.port
    except (UnicodeError, ValueError):
        return None
    default = 443 if parsed.scheme.lower() == "https" else 80
    netloc = host if port in {None, default} else "{}:{}".format(host, port)
    path = parsed.path or "/"
    query_pairs = urllib_parse.parse_qsl(parsed.query, keep_blank_values=True)
    kept = [pair for pair in query_pairs if not TRACKING_PARAMETER.match(pair[0])]
    kept.sort()
    query = urllib_parse.urlencode(kept, doseq=True)
    return urllib_parse.urlunsplit((parsed.scheme.lower(), netloc, path, query, ""))


def github_repo_parts(url: str) -> Optional[Tuple[str, str]]:
    parsed = parse_http_url(url)
    if parsed is None or (parsed.hostname or "").lower() != "github.com":
        return None
    pieces = [urllib_parse.unquote(piece) for piece in parsed.path.split("/") if piece]
    if len(pieces) != 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", piece) for piece in pieces):
        return None
    return pieces[0], pieces[1].removesuffix(".git")


def is_github_repo(url: str) -> bool:
    return github_repo_parts(url) is not None


def github_readme_url(url: str) -> str:
    owner, repo = github_repo_parts(url) or ("", "")
    return "https://api.github.com/repos/{}/{}/readme".format(
        urllib_parse.quote(owner, safe=""), urllib_parse.quote(repo, safe="")
    )


def github_repo_api_url(url: str) -> str:
    owner, repo = github_repo_parts(url) or ("", "")
    return "https://api.github.com/repos/{}/{}".format(
        urllib_parse.quote(owner, safe=""), urllib_parse.quote(repo, safe="")
    )


def github_readme_metadata(text: str) -> Optional[Dict[str, object]]:
    try:
        value = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def github_decode_metadata(metadata: Dict[str, object]) -> Optional[str]:
    content = metadata.get("content")
    if not isinstance(content, str) or metadata.get("encoding") != "base64":
        return None
    compact = re.sub(r"\s+", "", content)
    try:
        decoded = base64.b64decode(compact, validate=True)
        return decoded.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def github_safe_path(path: object) -> Optional[str]:
    if not isinstance(path, str) or not path or path.startswith("/"):
        return None
    pieces = path.split("/")
    if any(piece in {"", ".", ".."} for piece in pieces):
        return None
    return "/".join(urllib_parse.quote(piece, safe="") for piece in pieces)


def github_raw_url(owner: str, repo: str, branch: str, path: str) -> Optional[str]:
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", value) for value in (owner, repo)):
        return None
    if not isinstance(branch, str) or not branch or "\x00" in branch:
        return None
    safe_path = github_safe_path(path)
    if safe_path is None:
        return None
    return "https://raw.githubusercontent.com/{}/{}/{}/{}".format(
        urllib_parse.quote(owner, safe=""),
        urllib_parse.quote(repo, safe=""),
        urllib_parse.quote(branch, safe=""),
        safe_path,
    )


def github_readme_base(
    repo_url: str, metadata: Optional[Dict[str, object]], branch: str, path: str
) -> str:
    html_url = metadata.get("html_url") if metadata else None
    if isinstance(html_url, str) and parse_http_url(html_url):
        parsed = urllib_parse.urlsplit(html_url)
        if (parsed.hostname or "").lower() == "github.com":
            return html_url
    owner, repo = github_repo_parts(repo_url) or ("", "")
    safe_path = github_safe_path(path) or "README.md"
    return "https://github.com/{}/{}/blob/{}/{}".format(
        urllib_parse.quote(owner, safe=""), urllib_parse.quote(repo, safe=""),
        urllib_parse.quote(branch, safe=""), safe_path,
    )


def is_github_raw_response(result: FetchResult) -> bool:
    content_type = result.response_headers.get("content-type", "").lower()
    return "json" not in content_type and not result.body.lstrip().startswith("{")


def parse_html_links(text: str) -> List[Tuple[str, str]]:
    parser = AnchorParser()
    parser.feed(text)
    parser.close()
    return parser.links


_GENERIC_LINK_ANCHOR = re.compile(
    r"^(?:apply(?: now| here)?|link|website|site|url|here|visit|more(?: info)?|details|info|click here|learn more|page|official(?: site| website| page)?)$",
    re.IGNORECASE,
)


def _table_cells(line: str) -> Optional[List[str]]:
    """Split a markdown table row into cells, or None when it is not one."""
    stripped = line.strip()
    if stripped.count("|") < 2 or not stripped.startswith("|"):
        return None
    cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", stripped.strip("|"))]
    if all(re.fullmatch(r":?-{2,}:?", cell) or not cell for cell in cells):
        return []  # header separator row
    return cells


def _table_row_name(cells: Sequence[str], skip: str = "") -> str:
    """First cell that reads like a programme name (not a URL, date or label)."""
    for cell in cells:
        text = re.sub(r"<[^>]*>", " ", cell)
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
        text = clean_text(text.replace("**", "").replace("__", ""))
        if not text or (skip and skip in cell) or _BARE_HTTP_URL.search(text):
            continue
        if _GENERIC_LINK_ANCHOR.match(text) or not re.search(r"[A-Za-z]{3,}", text):
            continue
        return text
    return ""


def _bare_url_title(text: str, start: int, end: int) -> str:
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end < 0:
        line_end = len(text)
    line = text[line_start:line_end]
    cells = _table_cells(line)
    if cells:
        # One table row is several cells; the name is the first descriptive one.
        url_text = text[start:end]
        return _table_row_name(cells, url_text)
    relative_start = start - line_start
    relative_end = end - line_start
    title = line[:relative_start] + " " + line[relative_end:]
    title = re.sub(r"<[^>]*>", " ", title)
    title = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", title)
    title = re.sub(r"^\s*(?:[-*+] |\d+[.)] )", "", title)
    title = title.replace("|", " ")
    title = clean_text(title)
    return title.strip(" -–—:;,.")


def parse_markdown_links(text: str) -> List[Tuple[str, str]]:
    """Extract markdown links, HTML anchors, and bare URLs from markdown."""
    links: List[Tuple[str, str]] = []
    seen: Set[str] = set()

    def add(target: str, title: str) -> None:
        target = clean_url(clean_text(target))
        if target and target not in seen:
            seen.add(target)
            links.append((target, clean_text(title)))

    pattern = re.compile(
        r"(?<!!)(?:\[([^\]]+)\])\(\s*(?:<([^>]+)>|((?:[^\s()]|\([^\s()]*\))+))[^)]*\)",
        re.MULTILINE,
    )
    for match in pattern.finditer(text or ""):
        title = match.group(1) or ""
        if _GENERIC_LINK_ANCHOR.match(clean_text(title)):
            row_start = (text or "").rfind("\n", 0, match.start()) + 1
            row_end = (text or "").find("\n", match.end())
            cells = _table_cells((text or "")[row_start:row_end if row_end >= 0 else len(text)])
            if cells:
                title = _table_row_name(cells, match.group(0)) or title
        add(match.group(2) or match.group(3) or "", title)
    for target, title in parse_html_links(text or ""):
        add(target, title)
    for match in _BARE_HTTP_URL.finditer(text or ""):
        target = clean_url(match.group(0))
        add(target, _bare_url_title(text or "", match.start(), match.end()))
    return links


_BARE_HTTP_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def parse_bare_urls(text: str) -> List[Tuple[str, str]]:
    """Extract bare HTTP(S) URLs from plain-text hub bodies."""
    links: List[Tuple[str, str]] = []
    for match in _BARE_HTTP_URL.finditer(text or ""):
        target = clean_url(match.group(0))
        if target:
            links.append((target, ""))
    return links


def parse_csv_links(text: str) -> List[Tuple[str, str]]:
    """Extract URL cells from CSV rows, using each row's name as its title."""
    try:
        rows = list(csv.reader(io.StringIO(text or "")))
    except (csv.Error, TypeError):
        return parse_bare_urls(text)
    if not rows:
        return []
    headers = [clean_text(value).casefold() for value in rows[0]]
    name_index = next(
        (index for index, value in enumerate(headers)
         if value in {"name", "title", "fellowship", "programme", "program"}),
        None,
    )
    links: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    for row in rows:
        url_cells = [cell or "" for cell in row]
        title = clean_text(row[name_index]) if name_index is not None and name_index < len(row) else clean_text(
            " ".join(cell for cell in url_cells if not _BARE_HTTP_URL.search(cell))
        )
        for cell in url_cells:
            for match in _BARE_HTTP_URL.finditer(cell):
                target = clean_url(match.group(0))
                if target and target not in seen:
                    seen.add(target)
                    links.append((target, title))
    return links


def parse_document_links(text: str, url: str) -> List[Tuple[str, str]]:
    """Extract links from HTML or a raw document, including extensionless raw URLs."""
    parsed = urllib_parse.urlsplit(url)
    path = parsed.path.casefold()
    host = (parsed.hostname or "").casefold().rstrip(".")
    if path.endswith(".csv"):
        return parse_csv_links(text)
    if path.endswith((".md", ".markdown")):
        return parse_markdown_links(text)
    if path.endswith(".txt"):
        return parse_bare_urls(text)
    # GitHub and Gist raw endpoints commonly end in /raw with no filename.
    # They are documents, not HTML pages; keep this local to known raw hosts
    # rather than weakening HTML parsing or robots policy for arbitrary URLs.
    if host in {"raw.githubusercontent.com", "gist.githubusercontent.com"}:
        return parse_markdown_links(text)
    return parse_html_links(text)


def candidate_flag(anchor: str, url: str) -> bool:
    return bool(CANDIDATE_TERMS.search(anchor) or CANDIDATE_TERMS.search(url))


def excluded_domain(host: str) -> bool:
    domain = registered_domain(host)
    return domain in EXCLUDED_REGISTERED_DOMAINS


def candidate_from_link(
    hub_url: str,
    raw_href: str,
    anchor: str,
    *,
    candidate_terms: Optional[re.Pattern[str]] = None,
    allow_same_origin: bool = False,
) -> Optional[str]:
    """Return a flagged candidate, with category-local origin policy.

    The default remains the Research policy: directory links must leave the
    hub's registered domain.  Authoritative category hubs may opt into
    same-origin programme/application links explicitly; callers still supply
    their own discovery terms rather than changing the global research terms.
    """
    if not raw_href:
        return None
    absolute = urllib_parse.urljoin(hub_url, html.unescape(raw_href.strip()))
    normalized = normalize_url(absolute)
    if normalized is None:
        return None
    parsed = urllib_parse.urlsplit(normalized)
    hub_parsed = urllib_parse.urlsplit(hub_url)
    if parsed.scheme not in VALID_SCHEMES:
        return None
    same_origin = host_key_for(parsed) == host_key_for(hub_parsed)
    same_registered_domain = registered_domain(parsed.hostname or "") == registered_domain(hub_parsed.hostname or "")
    if same_origin and not allow_same_origin:
        return None
    # A same-origin authoritative link is allowed; a sibling host on the hub's
    # registered domain is still not an official candidate boundary.
    if same_registered_domain and not same_origin:
        return None
    if excluded_domain(parsed.hostname or ""):
        return None
    terms = candidate_terms or CANDIDATE_TERMS
    if not (terms.search(anchor) or terms.search(normalized)):
        return None
    return normalized


def fallback_name(url: str) -> str:
    parsed = urllib_parse.urlsplit(url)
    label = (parsed.path.rstrip("/").split("/")[-1] or parsed.hostname or "").strip()
    label = urllib_parse.unquote(label).replace("_", " ").replace("-", " ")
    label = clean_text(label)
    return label or (parsed.hostname or url)


def load_hubs(
    path: Path = HUBS_PATH,
    *,
    category: str = "research",
    exact_count: Optional[int] = None,
    min_hubs: int = 1,
    max_hubs: int = 200,
    allow_authoritative: bool = True,
) -> List[Dict[str, object]]:
    """Load and validate a category-local hub directory.

    Research accepts optional authoritative provenance for both its legacy
    records and the newer explicit schema, while retaining strict field,
    category, URL, and timestamp validation. Category wrappers can narrow the
    bounds and field policy explicitly (Open Source, for example, remains at
    its own 50-hub cap).
    """
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("cannot load {}: {}".format(path, exc)) from exc
    if not isinstance(value, list):
        raise ValueError("{} must contain a JSON list of hub objects".format(path))
    if exact_count is not None and len(value) != exact_count:
        raise ValueError("{} must contain exactly {} hub objects".format(path, exact_count))
    if len(value) < min_hubs or len(value) > max_hubs:
        raise ValueError("{} must contain between {} and {} hub objects".format(path, min_hubs, max_hubs))
    required = {"hub_id", "url", "category", "type", "added_at"}
    allowed = required | ({"authoritative"} if allow_authoritative else set())
    hubs: List[Dict[str, object]] = []
    seen_ids: Set[str] = set()
    seen_urls: Set[str] = set()
    for index, item in enumerate(value, 1):
        if not isinstance(item, dict) or not set(item).issubset(allowed) or not required.issubset(item):
            fields = ", ".join(sorted(allowed))
            raise ValueError("hub {} must have only these fields and all required fields: {}".format(index, fields))
        if not all(isinstance(item[key], str) and item[key].strip() for key in required):
            raise ValueError("hub {} required fields must be non-empty strings".format(index))
        if allow_authoritative and "authoritative" in item and not isinstance(item["authoritative"], bool):
            raise ValueError("hub {} authoritative must be boolean".format(index))
        if item["category"] != category or item["type"] != "hub":
            raise ValueError("hub {} must have category={} and type=hub".format(index, category))
        normalized = normalize_url(item["url"])
        if normalized is None:
            raise ValueError("hub {} has a malformed HTTP(S) URL: {}".format(index, item["url"]))
        if item["hub_id"] in seen_ids or normalized in seen_urls:
            raise ValueError("hub {} duplicates a hub id or URL".format(index))
        try:
            parsed_date = datetime.fromisoformat(item["added_at"].replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("hub {} has malformed added_at".format(index)) from exc
        if parsed_date.tzinfo is None or parsed_date.utcoffset() is None:
            raise ValueError("hub {} added_at must be timezone-aware ISO-8601".format(index))
        normalized_item = dict(item)
        if allow_authoritative:
            normalized_item.setdefault("authoritative", False)
        seen_ids.add(item["hub_id"])
        seen_urls.add(normalized)
        hubs.append(normalized_item)
    return hubs


def resolve_links(links: Iterable[Tuple[str, str]], base_url: str) -> List[Tuple[str, str]]:
    return [
        (urllib_parse.urljoin(base_url, html.unescape(href.strip())), anchor)
        for href, anchor in links
        if href
    ]


def fetch_hub(fetcher: Fetcher, hub: Dict[str, str]) -> Tuple[str, List[Tuple[str, str]], str]:
    """Return (state, links, reason), keeping a failed hub distinct from empty."""
    hub_url = hub["url"]
    if is_github_repo(hub_url):
        api_result = fetcher.fetch(
            github_readme_url(hub_url),
            {"Accept": "application/vnd.github.raw", "X-GitHub-Api-Version": "2022-11-28"},
        )
        api_metadata = github_readme_metadata(api_result.body) if api_result.state == "live" else None
        markdown: Optional[str] = None
        if api_result.state == "live" and api_result.status == 200:
            if api_metadata is not None:
                markdown = github_decode_metadata(api_metadata)
            elif is_github_raw_response(api_result):
                markdown = api_result.body
        api_reason = api_result.reason or api_result.state

        repo_metadata: Optional[Dict[str, object]] = None
        repo_reason = ""
        needs_repo = markdown is not None and not (
            api_metadata and isinstance(api_metadata.get("html_url"), str)
        )
        if markdown is None or needs_repo:
            repo_result = fetcher.fetch(
                github_repo_api_url(hub_url),
                {"Accept": "application/vnd.github+json"},
            )
            if repo_result.state == "live" and repo_result.status == 200:
                try:
                    value = json.loads(repo_result.body)
                    if isinstance(value, dict):
                        repo_metadata = value
                    else:
                        repo_reason = "github repository metadata invalid"
                except json.JSONDecodeError:
                    repo_reason = "github repository metadata invalid JSON"
            else:
                repo_reason = repo_result.reason or repo_result.state

        if markdown is not None:
            branch = "HEAD"
            if repo_metadata and isinstance(repo_metadata.get("default_branch"), str):
                branch = repo_metadata["default_branch"]
            path = "README.md"
            if api_metadata and isinstance(api_metadata.get("path"), str):
                path = api_metadata["path"]
            base = github_readme_base(hub_url, api_metadata, branch, path)
            return "processed", resolve_links(parse_document_links(markdown, path), base), "github_api_readme; {}".format(api_reason)

        branch = repo_metadata.get("default_branch") if repo_metadata else None
        path = api_metadata.get("path") if api_metadata else None
        if not isinstance(branch, str) or not branch:
            branch = ""
        if not isinstance(path, str) or not path:
            path = "README.md"
        owner_repo = github_repo_parts(hub_url)
        raw_url = github_raw_url(owner_repo[0], owner_repo[1], branch, path) if owner_repo and branch else None
        raw_result: Optional[FetchResult] = None
        if raw_url:
            raw_result = fetcher.fetch(raw_url, {"Accept": "text/plain"})
            if raw_result.state == "live" and raw_result.status == 200:
                base = github_readme_base(hub_url, api_metadata, branch, path)
                return "processed", resolve_links(parse_document_links(raw_result.body, path), base), "github_raw_fallback; {}".format(raw_result.reason or "robots_allow")

        fallback = fetcher.fetch(hub_url, {"Accept": "text/html, text/plain;q=0.9"})
        if fallback.state == "live" and fallback.status == 200:
            try:
                return "processed", parse_html_links(fallback.body), "github_html_fallback; {}".format(fallback.reason or "robots_allow")
            except (TypeError, ValueError) as exc:
                return "failed", [], "github HTML parse failed: {}".format(exc)
        reasons = [api_reason]
        if repo_reason:
            reasons.append("repository metadata: " + repo_reason)
        if raw_result is not None:
            reasons.append("raw fallback: " + (raw_result.reason or raw_result.state))
        reasons.append("HTML fallback: " + (fallback.reason or fallback.state))
        reason = "; ".join(reasons)
        if any(result.state == "blocked" for result in (api_result, raw_result, fallback) if result is not None):
            return "blocked", [], reason
        return "failed", [], reason

    result = fetcher.fetch(hub_url, {"Accept": "text/html, text/plain;q=0.9"})
    if result.state == "blocked":
        return "blocked", [], result.reason
    if result.state != "live" or result.status != 200:
        return "failed", [], result.reason or result.state
    try:
        links = parse_document_links(result.body, result.final_url or hub_url)
        document_path = urllib_parse.urlsplit(result.final_url or hub_url).path.casefold()
        document_host = (urllib_parse.urlsplit(result.final_url or hub_url).hostname or "").casefold().rstrip(".")
        if (document_path.endswith((".csv", ".md", ".markdown", ".txt"))
                or document_host in {"raw.githubusercontent.com", "gist.githubusercontent.com"}):
            reason_prefix = "document links"
        else:
            reason_prefix = "HTML anchors"
        return "processed", links, "{}; {}".format(reason_prefix, result.reason or "robots_allow")
    except (TypeError, ValueError) as exc:
        return "failed", [], "document parse failed: {}".format(exc)


def discover_candidates(
    hubs: Sequence[Dict[str, object]],
    fetcher: Fetcher,
    *,
    candidate_terms: Optional[re.Pattern[str]] = None,
    authoritative_same_origin: bool = False,
) -> Tuple[List[Candidate], Dict[str, str], Dict[str, str], Dict[str, Optional[int]], int, int]:
    """Discover deduplicated candidates using explicit category-local policy."""
    candidates: "OrderedDict[str, Candidate]" = OrderedDict()
    hub_states: Dict[str, str] = {}
    hub_reasons: Dict[str, str] = {}
    counts: Dict[str, Optional[int]] = {}
    failures = 0
    blocks = 0
    for hub in hubs:
        hub_id = str(hub["hub_id"])
        state, links, reason = fetch_hub(fetcher, hub)  # type: ignore[arg-type]
        hub_states[hub_id] = state
        hub_reasons[hub_id] = reason
        if state == "failed":
            failures += 1
        elif state == "blocked":
            blocks += 1
        local: Set[str] = set()
        allow_same_origin = authoritative_same_origin and bool(hub.get("authoritative", False))
        for raw_href, anchor in links:
            candidate_url = candidate_from_link(
                str(hub["url"]), raw_href, anchor,
                candidate_terms=candidate_terms,
                allow_same_origin=allow_same_origin,
            )
            if candidate_url is None:
                continue
            local.add(candidate_url)
            candidate = candidates.setdefault(candidate_url, Candidate(candidate_url))
            candidate.memberships.setdefault(hub_id, (str(hub["url"]), clean_text(anchor)))
        counts[hub_id] = len(local) if state == "processed" else None
    return list(candidates.values()), hub_states, hub_reasons, counts, failures, blocks


def liveness_sample(candidates: Sequence[Candidate], hubs: Sequence[Dict[str, str]]) -> List[str]:
    queues: Dict[str, List[str]] = {hub["hub_id"]: [] for hub in hubs}
    for candidate in candidates:
        for hub_id in candidate.memberships:
            queues[hub_id].append(candidate.url)
    result: List[str] = []
    used: Set[str] = set()
    while len(result) < 20:
        added = False
        for hub in hubs:
            for url in queues[hub["hub_id"]]:
                if url not in used:
                    used.add(url)
                    result.append(url)
                    added = True
                    break
        if not added:
            break
    return result


def build_corroborating_hubs(
    candidate: Candidate, hubs: Sequence[Dict[str, object]]
) -> List[Dict[str, object]]:
    """Return deterministic hub evidence for one candidate URL.

    Memberships are normally keyed by configured hub ID.  The URL fallback
    keeps this helper compatible with membership data that only retained a
    hub URL, while still resolving the configured ID when possible.
    """
    hub_order = {hub["hub_id"]: index for index, hub in enumerate(hubs)}
    hubs_by_id = {hub["hub_id"]: hub for hub in hubs}
    hubs_by_url = {hub["url"]: hub for hub in hubs}
    ordered_memberships = sorted(
        candidate.memberships,
        key=lambda value: (hub_order.get(value, len(hubs)), value),
    )
    corroborating: List[Dict[str, Optional[str]]] = []
    seen_hubs: Set[str] = set()
    for membership_id in ordered_memberships:
        source_hub, anchor = candidate.memberships[membership_id]
        configured = hubs_by_id.get(membership_id) or hubs_by_url.get(source_hub)
        hub_id = configured["hub_id"] if configured else membership_id
        hub_url = configured["url"] if configured else source_hub
        dedupe_key = configured["hub_id"] if configured else (source_hub or membership_id)
        if dedupe_key in seen_hubs:
            continue
        seen_hubs.add(dedupe_key)
        evidence: Dict[str, object] = {
            "hub_id": hub_id,
            "hub_url": hub_url,
            "anchor_text": anchor,
        }
        if configured is not None and "authoritative" in configured:
            evidence["authoritative"] = bool(configured.get("authoritative"))
        corroborating.append(evidence)
    return corroborating


def build_records(candidates: Sequence[Candidate], hubs: Sequence[Dict[str, str]], checked_at: str) -> List[Dict[str, object]]:
    hub_order = {hub["hub_id"]: index for index, hub in enumerate(hubs)}
    records: List[Dict[str, object]] = []
    for candidate in sorted(candidates, key=lambda item: item.url):
        winner_id = min(candidate.memberships, key=lambda value: (hub_order[value], value))
        source_hub, anchor = candidate.memberships[winner_id]
        name = anchor or fallback_name(candidate.url)
        digest = hashlib.sha256(candidate.url.encode("utf-8")).hexdigest()[:20]
        corroborating_hubs = build_corroborating_hubs(candidate, hubs)
        records.append(
            {
                "record_type": "programme",
                "category": next(hub["category"] for hub in hubs if hub["hub_id"] == winner_id),
                "opportunity_type": "research_programme",
                "programme_id": "research-programme-" + digest,
                "programme_name": clean_text(name),
                "official_url": candidate.url,
                "programme_status": "needs_confirmation",
                "deadline": None,
                "eligibility": "needs_confirmation",
                "funding": "not_stated",
                "official_evidence": {
                    "source_hub": source_hub,
                    "anchor_text": anchor,
                    "corroborating_hubs": corroborating_hubs,
                    "source_count": len(corroborating_hubs),
                },
                "last_checked_at": checked_at,
            }
        )
    return records


def liveness_counts(sample: Sequence[str], fetcher: Fetcher) -> Dict[str, int]:
    counts = {"live": 0, "blocked": 0, "dead": 0, "failed": 0}
    for url in sample:
        try:
            result = fetcher.fetch(url, {"Accept": "text/html, text/plain;q=0.9"})
        except RequestCapExceeded:
            counts["failed"] += 1
            continue
        if result.state == "live" and result.status == 200:
            counts["live"] += 1
        elif result.state in counts:
            counts[result.state] += 1
        else:
            counts["failed"] += 1
    return counts


def guarded_output_path(value: str) -> Path:
    output = Path(value).expanduser()
    resolved = output.resolve()
    try:
        resolved.relative_to(REPO_ROOT)
    except ValueError:
        pass
    else:
        raise ValueError("output path must not be inside the repository")
    if any(part.lower() == "lake" for part in resolved.parts):
        raise ValueError("output path must not contain a lake path component")
    return output.absolute()


def write_records(path: Path, records: Sequence[Dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Optional[str] = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(list(records), handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def print_stats(
    hubs: Sequence[Dict[str, str]],
    hub_states: Dict[str, str],
    hub_reasons: Dict[str, str],
    hub_counts: Dict[str, Optional[int]],
    failures: int,
    blocks: int,
    candidates: Sequence[Candidate],
    records: Sequence[Dict[str, object]],
    live: Dict[str, int],
    fetcher: Fetcher,
) -> None:
    print("hubs processed: {} (failures={}, blocks={})".format(len(hubs), failures, blocks))
    reason_counts: Dict[str, int] = {}
    for hub in hubs:
        hub_id = hub["hub_id"]
        count = hub_counts[hub_id]
        count_text = str(count) if count is not None else "unavailable"
        reason = hub_reasons[hub_id]
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
        print("hub {}: state={}, candidates={}, reason={}".format(
            hub_id, hub_states[hub_id], count_text, reason
        ))
    print("reason summary: {}".format("; ".join(
        "{} x{}".format(reason, count) for reason, count in sorted(reason_counts.items())
    )))
    domains = {registered_domain(urllib_parse.urlsplit(candidate.url).hostname or "") for candidate in candidates}
    print("total unique opportunities: {}".format(len(records)))
    print("registered-domain proxies: {}".format(len(domains)))
    print("liveness sample (live/blocked/dead/failed): {}/{}/{}/{}".format(
        live["live"], live["blocked"], live["dead"], live["failed"]
    ))
    print("total HTTP requests: {} (cap={})".format(fetcher.total_requests, REQUEST_CAP))
    print("samples:")
    for record in list(records)[:6]:
        print(json.dumps({"programme_name": record["programme_name"], "official_url": record["official_url"]}, ensure_ascii=False, sort_keys=True))


def run(output: Path) -> int:
    hubs = load_hubs()
    fetcher = Fetcher()
    try:
        candidates, states, reasons, counts, failures, blocks = discover_candidates(hubs, fetcher)
        sample = liveness_sample(candidates, hubs)
        live = liveness_counts(sample, fetcher)
    except RequestCapExceeded as exc:
        raise RuntimeError(str(exc)) from exc
    checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    records = build_records(candidates, hubs, checked_at)
    write_records(output, records)
    print_stats(hubs, states, reasons, counts, failures, blocks, candidates, records, live, fetcher)
    print("output: {}".format(output))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Dry-run research hub directory harvester")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="JSON output path (default: /tmp/research_dryrun.json)")
    args = parser.parse_args(argv)
    try:
        output = guarded_output_path(args.output)
        return run(output)
    except (ValueError, OSError, RuntimeError) as exc:
        print("harvest error: {}".format(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
