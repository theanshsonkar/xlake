"""Polite, browser-compatible page fetch for programme categories.

Stdlib only. One entry point, `fetch_page(url)`, returning
(status, final_url, html, error) like pipeline.resolve._fetch_page, plus
`fetch_html(url)` returning (html, final_url) and raising on failure (the shape
programme_core.collect expects).

Behaviour:
  - honest-but-compatible UA (Chrome-like, with an XlakeBot contact token);
  - on 403 with that UA, one retry with the plain, honest bot UA (robots.UA), only if
    robots.txt allows the path. Never a disguised browser UA: a 403 to an identified bot
    is bot protection, and the rules say respect it (2026-12-16);
  - redirects 301/302/303/307/308 followed manually (max 5), final URL kept;
  - 429/503: honour Retry-After (capped at 20s), up to 2 retries with backoff;
  - non-ASCII URL parts percent-encoded; seeds containing "…" or ")(" rejected;
  - TLS: verifying context from core.tls (system roots plus shipped public
    intermediates for servers that omit theirs); on a TLS error, retry once on
    the www./non-www variant. Verification is never disabled;
  - per-host politeness delay via adapters.boards._throttle;
  - ``read_pdf=True``: a PDF response is returned as its text (core.pdftext), a PDF over
    5 MB or without text is the error ``pdf_skip:<reason>``.
"""

from __future__ import annotations

import gzip
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from typing import Callable, Optional, Tuple

from core import pdftext, robots, tls

CHROME = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BOT_UA = CHROME + " (compatible; XlakeBot/1.0; +https://xlake.site/about)"

MAX_REDIRECTS = 5
MAX_RETRIES = 2
RETRY_AFTER_CAP = 20.0
TIMEOUT = 15
MAX_BYTES = 4_000_000
REDIRECT_CODES = (301, 302, 303, 307, 308)


class InvalidSeedURL(ValueError):
    pass


def headers(user_agent: str = BOT_UA) -> dict:
    return {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip",
        "Upgrade-Insecure-Requests": "1",
    }


def normalize_url(url: str) -> str:
    """Percent-encode non-ASCII characters; reject garbage seeds."""
    if not isinstance(url, str) or not url.strip():
        raise InvalidSeedURL("invalid_seed_url: empty")
    url = url.strip()
    if "…" in url or ")(" in url or "..." in url:
        raise InvalidSeedURL("invalid_seed_url: truncated or malformed")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise InvalidSeedURL("invalid_seed_url: not http(s)")
    netloc = parts.netloc
    try:
        netloc.encode("ascii")
    except UnicodeEncodeError:
        try:
            netloc = netloc.encode("idna").decode("ascii")
        except UnicodeError:
            raise InvalidSeedURL("invalid_seed_url: bad host")
    safe = "/%:@!$&'()*+,;=~-._"
    path = urllib.parse.quote(parts.path, safe=safe)
    query = urllib.parse.quote(parts.query, safe=safe + "?")
    return urllib.parse.urlunsplit((parts.scheme, netloc, path, query, ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # noqa: D401
        return None


def _default_opener(req, timeout):
    return urllib.request.build_opener(_NoRedirect, tls.https_handler()).open(req, timeout=timeout)


def _decode(raw: bytes, enc: str) -> bytes:
    enc = (enc or "").lower()
    try:
        if "gzip" in enc:
            return gzip.decompress(raw)
        if "deflate" in enc:
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:  # noqa: BLE001
        pass
    return raw


def _read(resp) -> str:
    raw = resp.read(MAX_BYTES)
    hdrs = getattr(resp, "headers", None) or getattr(resp, "info", lambda: {})()
    raw = _decode(raw, hdrs.get("Content-Encoding", "") if hdrs else "")
    return raw.decode("utf-8", errors="replace")


def _read_any(resp, pdf_max: int) -> Tuple[str, Optional[str]]:
    """(page, error) of a response that may be a PDF (``read_pdf``): a PDF (by Content-Type
    or ``%PDF-`` bytes) becomes its text as ``pdftext.to_html``; a PDF over ``pdf_max``
    bytes, or one with no readable text, is ``("", "pdf_skip:<reason>")`` (never read in
    part). Anything else reads like ``_read``."""
    hdrs = getattr(resp, "headers", None) or getattr(resp, "info", lambda: {})()
    ctype = str(hdrs.get("Content-Type", "") if hdrs else "").lower()
    try:
        declared = int(hdrs.get("Content-Length") or 0) if hdrs else 0
    except (TypeError, ValueError):
        declared = 0
    if "pdf" in ctype and declared > pdf_max:
        return "", pdftext.SKIP_PREFIX + "too_large"
    raw = _decode(resp.read(max(MAX_BYTES, pdf_max) + 1), hdrs.get("Content-Encoding", "") if hdrs else "")
    if "pdf" in ctype or pdftext.looks_like_pdf(raw):
        result = pdftext.extract(raw, max_bytes=pdf_max)
        if not result.ok:
            return "", pdftext.SKIP_PREFIX + result.reason
        return pdftext.to_html(result.text), None
    return raw[:MAX_BYTES].decode("utf-8", errors="replace"), None


def _retry_after(hdrs, attempt: int) -> float:
    value = hdrs.get("Retry-After") if hdrs else None
    try:
        wait = float(str(value).strip())
    except (TypeError, ValueError):
        wait = 2.0 * (attempt + 1)
    return max(0.0, min(wait, RETRY_AFTER_CAP))


def _is_tls(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLError):
        return True
    text = str(reason).lower()
    return any(t in text for t in ("hostname mismatch", "certificate", "ssl", "tls",
                                   "unexpected eof", "handshake"))


def _www_variant(url: str) -> Optional[str]:
    p = urllib.parse.urlsplit(url)
    host = p.hostname or ""
    if not host or host.replace(".", "").isdigit():
        return None
    new = host[4:] if host.startswith("www.") else "www." + host
    netloc = new + (":%d" % p.port if p.port else "")
    return urllib.parse.urlunsplit(p._replace(netloc=netloc))


def _throttle_pair(url):
    try:
        from adapters.boards import _throttle, _release
        return _throttle(url), _release
    except Exception:  # noqa: BLE001
        return None, None


def _robots_ok(url: str) -> bool:
    try:
        return robots.allowed(url)[0]
    except Exception:  # noqa: BLE001
        return True


def _one(url, user_agent, opener, sleep, polite, timeout=None, pdf_max=None):
    """GET one URL following redirects and 429/503 retries. ``pdf_max`` set: a PDF
    response is read as text (``_read_any``).

    Returns (status, final_url, html, error, tls_exc)."""
    current = url
    redirects = 0
    attempt = 0
    while True:
        lock, release = _throttle_pair(current) if polite else (None, None)
        try:
            req = urllib.request.Request(current, headers=headers(user_agent))
            try:
                with opener(req, timeout or TIMEOUT) as resp:
                    if pdf_max:
                        page, error = _read_any(resp, pdf_max)
                        return resp.getcode(), current, page, error, None
                    return resp.getcode(), current, _read(resp), None, None
            except urllib.error.HTTPError as e:
                code = e.code
                if code in REDIRECT_CODES:
                    loc = e.headers.get("Location") if e.headers else None
                    if not loc:
                        return code, current, "", "http_{}".format(code), None
                    redirects += 1
                    if redirects > MAX_REDIRECTS:
                        return code, current, "", "too_many_redirects", None
                    try:
                        current = normalize_url(urllib.parse.urljoin(current, loc))
                    except InvalidSeedURL:
                        return code, current, "", "bad_redirect_location", None
                    if polite and not _robots_ok(current):
                        # robots.txt is checked for every hop, not only the first URL.
                        return None, current, "", "robots_disallowed_redirect", None
                    continue
                if code in (429, 503) and attempt < MAX_RETRIES:
                    wait = _retry_after(e.headers, attempt)
                    attempt += 1
                    sleep(wait)
                    continue
                body = ""
                try:
                    body = _read(e)
                except Exception:  # noqa: BLE001
                    pass
                return code, current, body, "http_{}".format(code), None
            except Exception as e:  # noqa: BLE001
                if _is_tls(e):
                    return None, current, "", "tls: {}".format(str(e)[:120]), e
                return None, current, "", "{}: {}".format(type(e).__name__, str(e)[:120]), None
        finally:
            if release and lock:
                release(current, lock)


def fetch_page(url: str, opener: Optional[Callable] = None,
               sleep: Callable[[float], None] = time.sleep,
               polite: Optional[bool] = None, exact: bool = False, timeout: Optional[float] = None,
               read_pdf: bool = False) -> Tuple[Optional[int], str, str, Optional[str]]:
    """GET ``url`` politely (robots, throttle). ``exact=True`` fetches only this URL with the
    bot user agent: no www variant on a TLS error and no other user agent on a 403 (for
    sources that must never be pushed). ``timeout`` overrides ``TIMEOUT`` (seconds).
    ``read_pdf=True``: a PDF response comes back as its text (``core.pdftext.to_html``,
    at most ``pdftext.MAX_BYTES``); an oversized or unreadable PDF is an error
    ``pdf_skip:<reason>`` with an empty page."""
    pdf_max = pdftext.MAX_BYTES if read_pdf else None
    opener = opener or _default_opener
    if polite is None:
        polite = opener is _default_opener
    try:
        url = normalize_url(url)
    except InvalidSeedURL as exc:
        return None, str(url), "", str(exc)
    ok, why = robots.allowed(url) if polite else (True, "ok")
    if not ok:
        return None, url, "", why

    status, final, html, err, tls = _one(url, BOT_UA, opener, sleep, polite, timeout, pdf_max)
    if tls is not None and not exact:
        alt = _www_variant(url)
        if alt:
            status, final, html, err, _ = _one(alt, BOT_UA, opener, sleep, polite, None, pdf_max)
    if status == 403 and not exact and (not polite or _robots_ok(final)):
        # Some WAFs flag a Chrome-like UA without a Chrome TLS fingerprint but accept the plain,
        # honest bot UA. One retry with it; never a disguised browser UA (that would evade a block).
        s2, f2, h2, e2, _ = _one(final, robots.UA, opener, sleep, polite, None, pdf_max)
        if s2 is not None and s2 < 400:
            return s2, f2, h2, e2
    return status, final, html, err


IMAGE_ACCEPT = "image/avif,image/webp,image/png,image/svg+xml,image/*;q=0.8"


def fetch_bytes(url: str, max_bytes: int, opener: Optional[Callable] = None,
                timeout: Optional[float] = None) -> Tuple[Optional[int], str, bytes, str, Optional[str]]:
    """GET a small binary resource (an image) politely: robots for every hop, per-host throttle, redirects followed
    (max 5), the honest bot user agent, at most ``max_bytes`` (a larger body is the error ``too_large`` with no
    bytes). Returns (status, final_url, body, content_type, error); a robots refusal is status None, error
    ``robots...``. No retries: one image read is one request (the caller's budget counts it)."""
    opener = opener or _default_opener
    polite = opener is _default_opener
    try:
        current = normalize_url(url)
    except InvalidSeedURL as exc:
        return None, str(url), b"", "", str(exc)
    for _ in range(MAX_REDIRECTS + 1):
        if polite:
            ok, why = robots.allowed(current)
            if not ok:
                return None, current, b"", "", why
        lock, release = _throttle_pair(current) if polite else (None, None)
        try:
            req = urllib.request.Request(current, headers={"User-Agent": BOT_UA, "Accept": IMAGE_ACCEPT,
                                                           "Accept-Encoding": "gzip, deflate"})
            try:
                with opener(req, timeout or TIMEOUT) as resp:
                    hdrs = getattr(resp, "headers", None) or {}
                    ctype = str(hdrs.get("Content-Type", "") if hdrs else "")
                    raw = resp.read(max_bytes + 1)
                    if len(raw) > max_bytes:
                        return resp.getcode(), current, b"", ctype, "too_large"
                    body = _decode(raw, hdrs.get("Content-Encoding", "") if hdrs else "")
                    if len(body) > max_bytes:
                        return resp.getcode(), current, b"", ctype, "too_large"
                    return resp.getcode(), current, body, ctype, None
            except urllib.error.HTTPError as e:
                loc = e.headers.get("Location") if e.headers else None
                if e.code in REDIRECT_CODES and loc:
                    try:
                        current = normalize_url(urllib.parse.urljoin(current, loc))
                    except InvalidSeedURL:
                        return e.code, current, b"", "", "bad_redirect_location"
                    continue
                ctype = str(e.headers.get("Content-Type", "") if e.headers else "")
                return e.code, current, b"", ctype, "http_{}".format(e.code)
            except Exception as e:  # noqa: BLE001
                return None, current, b"", "", "{}: {}".format(type(e).__name__, str(e)[:120])
        finally:
            if release and lock:
                release(current, lock)
    return None, current, b"", "", "too_many_redirects"


def post_json(url: str, payload: dict, opener: Optional[Callable] = None,
              polite: Optional[bool] = None, timeout: Optional[float] = None) -> Tuple[Optional[int], str, str, Optional[str]]:
    """POST ``payload`` to a public search API as a multipart form with one JSON part per key (the form the EU
    portal's search service reads: a JSON body is accepted but its query is ignored), politely (robots, per-host
    throttle), and return the answer as ``fetch_page`` does: (status, url, body, error). No redirects and no
    retries: a caller treats any error as a failed read."""
    opener = opener or _default_opener
    if polite is None:
        polite = opener is _default_opener
    ok, why = robots.allowed(url) if polite else (True, "ok")
    if not ok:
        return None, url, "", why
    boundary = "xlake" + uuid.uuid4().hex
    body = b"".join(
        ('--{}\r\nContent-Disposition: form-data; name="{}"; filename="blob"\r\n'
         'Content-Type: application/json\r\n\r\n{}\r\n'.format(boundary, key, json.dumps(value))).encode("utf-8")
        for key, value in payload.items()) + "--{}--\r\n".format(boundary).encode("ascii")
    lock, release = _throttle_pair(url) if polite else (None, None)
    try:
        hdrs = dict(headers(), **{"Content-Type": "multipart/form-data; boundary=" + boundary,
                                  "Accept": "application/json"})
        req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
        try:
            with opener(req, timeout or TIMEOUT) as resp:
                return resp.getcode(), url, _read(resp), None
        except urllib.error.HTTPError as e:
            return e.code, url, "", "http_{}".format(e.code)
        except Exception as e:  # noqa: BLE001
            return None, url, "", "{}: {}".format(type(e).__name__, str(e)[:120])
    finally:
        if release and lock:
            release(url, lock)


def fetch_html(url: str, **kw) -> Tuple[str, str]:
    status, final, html, err = fetch_page(url, **kw)
    if err or status is None or status >= 400:
        raise RuntimeError(err or "http_{}".format(status))
    return html, final
