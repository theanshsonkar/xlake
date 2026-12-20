"""An organiser's crisp logo, read from its own site (pure, no I/O).

The site (xlake-frontend ``worker/lib/logo.ts``) draws a logo only when it is crisp: an SVG, or a raster at
least ``MIN_PX`` on its longer side, served as an allowed image type within ``MAX_BYTES``; otherwise it shows the
organiser's name in text. Many stored logos fail that test: a 16-32px site favicon picked from a programme page, or
a Google s2 favicon URL that answers 404 with a 16px globe when Google has no icon. ``pipeline/org_names`` reads
each organiser host's homepage once (with its name); this module says which images on it are logo candidates,
judges the fetched image bytes the way the site does, and keeps the result on the host's record.

Candidates on a homepage, in order (``candidates``; ``SOURCES``):
  ld_logo        JSON-LD ``logo`` (string or ImageObject) of an Organization / publisher node that is this site's
                 own (the logo, the node's url or @id is on the host's registrable domain, or its name names the
                 host): a sponsor's node never gives its logo
  svg_icon       ``<link rel=icon type=image/svg+xml>`` or any ``.svg`` icon
  apple_touch    ``apple-touch-icon`` (largest declared first)
  sized_icon     ``<link rel=icon sizes=NxN>`` with N >= ``MIN_PX``
  manifest       web app manifest icons >= ``MANIFEST_MIN_PX`` (``manifest_link``, ``manifest_icons``; the caller reads
                 the manifest only when it is linked, on the same host, and nothing above was found)
  header_img     an ``<img>`` in the page header whose src, alt, class or id says "logo", on the same registrable
                 domain only; one whose file name or alt names the host's label first (a parent body's or
                 government's mark often comes first in a header). An image whose alt names someone else (a
                 strip of sponsor logos, alt "Acme") is refused unless its class or id marks it as the logo
  plain_icon     ``<link rel=icon>`` with no declared size (``favicon-128.png``, a multi-size ``favicon.ico``): only
                 the bytes tell its size
Never a share banner (``core.logos``), a drawn logo for dark backgrounds ("logo-white.svg"), an aggregator, application platform or social host, and never an image on
another organisation's site: a candidate must be on the host's registrable domain or on a static/CDN host
(``own_site``: cdn./static./assets. hosts, Webflow, Wix, WordPress, HubSpot, S3, CloudFront ...); a parent body's,
partner's or sponsor's domain is refused even when the site declares the icon in its head. A header image must be on
the same registrable domain.

``judge`` mirrors the site's ``allowedImageType`` / ``imageSize`` / ``isCrisp``.

The per-host logo record (``next_logo``), kept under ``logo`` in the ``core.org_names`` host record:
  crisp    a candidate is crisp: ``url``, ``source``, ``px`` (0 = SVG), ``checked_at``
  none     every candidate checked answered definitively and none is crisp (or the page has none)
  failed   no crisp candidate and at least one image read failed (network, 403/429/5xx, robots, budget)
``rejected`` lists checked URLs that are not crisp (404, wrong type, too small, too large), so a stored row logo
known to be bad is not served. Transitions: found -> crisp; all definitive -> none (the site no longer has one);
a failed image read keeps an earlier crisp logo (with ``last_attempt``), else -> failed. A failed or blocked
homepage read never touches the logo (``core.org_names.next_record``).

With no candidate on the page, the conventional ``/apple-touch-icon.png`` and ``/favicon.ico`` are tried
(``conventional_icons``).
The Google s2 favicon service is never fetched: google.com's robots.txt disallows ``/s2`` for bots, so the engine
cannot verify it, and it only mirrors the site's own icons, which are read here directly.

A stored row logo (picked from a programme page) on another organisation's site is never served: measured on the
live site, such logos were sponsors' marks, other states' agencies' logos, or worse.

``serve`` is the one serving rule (``pipeline.rowshape.programme_logo``): the row's stored logo when it is the
host's crisp logo, then the host's crisp logo, then a stored logo not known to be bad (never the unverifiable s2
URL once the host was checked and has no crisp logo), else no logo, so the site shows the name instead of fetching a blank.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from core import aggregators, logos
from core import official_link as ol

MIN_PX = 64            # the site: LOGO_MIN_PX (drawn at 32 CSS px, sharp on a 2x screen)
MANIFEST_MIN_PX = 192
MAX_BYTES = 256 * 1024  # the site: LOGO_MAX_BYTES
MAX_CANDIDATE_READS = 2  # homepage candidates fetched per host read
MAX_REJECTED = 6
SOURCES = ("ld_logo", "svg_icon", "apple_touch", "sized_icon", "manifest", "header_img", "plain_icon")
BEFORE_MANIFEST = SOURCES[:SOURCES.index("manifest")]  # with none of these on the page, the manifest is read
LOGO_STATES = ("crisp", "none", "failed")
S2_PREFIX = "https://www.google.com/s2/favicons"

# The site's ALLOWED_TYPES (worker/lib/logo.ts).
ALLOWED_TYPES = {
    "image/png": "image/png", "image/jpeg": "image/jpeg", "image/jpg": "image/jpeg", "image/gif": "image/gif",
    "image/webp": "image/webp", "image/avif": "image/avif", "image/svg+xml": "image/svg+xml",
    "image/x-icon": "image/x-icon", "image/vnd.microsoft.icon": "image/x-icon",
}
_SOCIAL_HOSTS = ("facebook.com", "fbcdn.net", "twitter.com", "twimg.com", "x.com", "linkedin.com", "licdn.com",
                 "instagram.com", "cdninstagram.com", "youtube.com", "ytimg.com", "tiktok.com", "pinterest.com")

_LINK = re.compile(r"<link\b[^>]*>", re.I)
_IMG = re.compile(r"<img\b[^>]*>", re.I)
_HEADER = re.compile(r"<header\b.*?</header\s*>", re.I | re.S)
_BODY = re.compile(r"<body\b", re.I)
_SIZES = re.compile(r"(\d+)\s*x\s*(\d+)", re.I)
_LOGOISH = re.compile(r"logo", re.I)
HEADER_FALLBACK_CHARS = 20000  # with no <header> element: the start of the body


def is_s2(url: Any) -> bool:
    return isinstance(url, str) and url.startswith(S2_PREFIX)


def _host(url: str) -> str:
    return aggregators.host_of(url)


def _same_site(url: str, host: str) -> bool:
    reg = ol.registrable(host)
    return bool(reg) and ol.registrable(_host(url)) == reg


# Static-file and CDN hosts a site's own icons may live on (a cross-site candidate must be on one of these; any other
# registrable domain may be another organisation's: a parent body, a partner, a sponsor).
_CDN_LABEL = re.compile(r"(?:^|[.-])(?:cdn[a-z0-9]*|static|assets?|media|img|images?|files|uploads?|"
                        r"[a-z0-9]*usercontent|[a-z0-9]*static)(?=[.-]|\d|$)", re.I)
_CDN_DOMAINS = ("gstatic.com", "wpengine.com", "pcdn.co", "finalsite.net", "technolutions.net", "jsdelivr.net",
                "website-files.com", "wixstatic.com", "wpmucdn.com", "wp.com", "cloudfront.net", "amazonaws.com",
                "googleusercontent.com", "ctfassets.net", "imgix.net", "cloudinary.com", "squarespace-cdn.com",
                "shopify.com", "sanity.io", "akamaized.net", "azureedge.net", "fastly.net", "b-cdn.net")
_CDN_DOMAIN = re.compile(r"(?:^|\.)hubspotusercontent[a-z0-9-]*\.net$|(?:^|\.)hubspot\.net$", re.I)


def is_static_host(host: str) -> bool:
    host = aggregators.host_of(host)
    return bool(host) and (bool(_CDN_LABEL.search(host)) or bool(_CDN_DOMAIN.search(host))
                           or any(host == d or host.endswith("." + d) for d in _CDN_DOMAINS))


def own_site(url: str, host: str) -> bool:
    """The image is on the host's registrable domain, or on a static/CDN host (never another organisation's site)."""
    return _same_site(url, host) or is_static_host(_host(url))


# A logo drawn for dark backgrounds ("logo-white.svg", "logo_inverse.png") vanishes on the site's light cards.
_FOR_DARK = re.compile(r"(?:^|[/_\-.])(?:white|inverse|inverted|reverse|reversed|negative|knockout)(?=$|[/_\-.])", re.I)


def usable(url: Any) -> bool:
    """An http(s) image URL that may be a logo at all: not a share banner, an aggregator, platform or social host."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    host = _host(url)
    if not host or aggregators.is_aggregator_url(url) or aggregators.is_platform_url(url):
        return False
    if any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
        return False
    return not logos.is_share_banner(url)


def for_dark_background(url: str) -> bool:
    """A drawn logo made for dark backgrounds ("logo-white.svg"): invisible on the site's light cards. App icons
    (apple-touch, manifest, favicons) are opaque squares, so "white" there names their background, not the mark."""
    return bool(_FOR_DARK.search(urlsplit(url).path))


def _abs(value: Any, base: str) -> Optional[str]:
    if not isinstance(value, str) or not value.strip() or value.strip().startswith("data:"):
        return None
    try:
        resolved = urljoin(base or "", value.strip().replace("&amp;", "&"))
        parts = urlsplit(resolved)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    netloc = parts.netloc
    if (parts.scheme, parts.port) in (("https", 443), ("http", 80)):
        netloc = netloc.rsplit(":", 1)[0]  # the default port written out is the same URL
    return parts._replace(netloc=netloc, fragment="").geturl()


CONVENTIONAL_PATHS = ("/apple-touch-icon.png", "/favicon.ico")


def conventional_icons(base_url: str, host: str) -> List[Tuple[str, str]]:
    """The conventional unlinked icons of the homepage's origin: ``/apple-touch-icon.png`` (iOS asks for it; often
    180px), then ``/favicon.ico`` (browsers ask for it; sometimes a multi-size icon up to 256px)."""
    base = base_url or "https://%s/" % host
    return [(src, u) for src, u in (("apple_touch_default", _abs(CONVENTIONAL_PATHS[0], base)),
                                    ("favicon_default", _abs(CONVENTIONAL_PATHS[1], base))) if u]


def _attrs(tag: str) -> Dict[str, str]:
    return {k.lower(): v for k, v in ol._ATTR.findall(tag)}


def _declared_px(sizes: str) -> int:
    return max((max(int(w), int(h)) for w, h in _SIZES.findall(sizes or "")), default=0)


def _is_svg_url(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".svg")


# --------------------------------------------------------------------------- candidates on a page
def _ld_logos(page: str, host: str, base: str) -> List[str]:
    from core import org_names  # the JSON-LD walk and the names-this-host rule live there
    out: List[str] = []
    for node in org_names._ld_nodes(page):
        types = org_names._types(node)
        is_org = any(t.endswith(org_names._ORG_TYPES) for t in types)
        for owner in ([node] if is_org else []) + ([node["publisher"]] if isinstance(node.get("publisher"), dict) else []):
            raw = owner.get("logo")
            if isinstance(raw, list):
                raw = next((r for r in raw if r), None)
            if isinstance(raw, dict):
                raw = raw.get("url") or raw.get("contentUrl") or raw.get("@id")
            url = _abs(raw, base)
            if not url:
                continue
            own = (_same_site(url, host)
                   or any(isinstance(owner.get(k), str) and _same_site(_abs(owner[k], base) or "", host)
                          for k in ("url", "@id"))
                   or org_names.names_host(org_names._name(owner), host))
            if own:
                out.append(url)
    return out


def _icon_links(page: str, base: str) -> List[Tuple[str, int, str, str]]:
    """(rel, declared px, type, url) of every icon link."""
    out = []
    for tag in _LINK.findall(page):
        a = _attrs(tag)
        rel = (a.get("rel") or "").lower()
        if "icon" not in rel or "mask-icon" in rel:
            continue
        url = _abs(a.get("href"), base)
        if url:
            out.append((rel, _declared_px(a.get("sizes", "")), (a.get("type") or "").lower(), url))
    return out


_FILE_WORDS = frozenset({"logo", "logos", "png", "svg", "jpg", "jpeg", "webp", "gif", "image", "images", "header",
                         "site", "main", "small", "large", "color", "colour", "full"})


def _names_label(text: str, label: str) -> bool:
    """The file name or alt text names the host: the label run together, or a 4+ letter word of it inside the label."""
    if not label:
        return False
    if label in re.sub(r"[^a-z0-9]", "", text.lower()):
        return True
    return any(len(w) >= 4 and w not in _FILE_WORDS and w in label for w in re.findall(r"[a-z0-9]+", text.lower()))


def _header_imgs(page: str, host: str, base: str) -> List[str]:
    blocks = _HEADER.findall(page)
    if not blocks:
        m = _BODY.search(page)
        blocks = [page[m.start():m.start() + HEADER_FALLBACK_CHARS]] if m else []
    from core import org_names
    label = re.sub(r"[^a-z0-9]", "", org_names.host_label(host))
    out = []
    for block in blocks:
        for tag in _IMG.findall(block):
            a = _attrs(tag)
            src = a.get("src") or a.get("data-src") or ""
            url = _abs(src, base)
            if not url or not _same_site(url, host):
                continue
            alt = (a.get("alt") or "").strip()
            names = _names_label(urlsplit(url).path.rsplit("/", 1)[-1] + " " + alt, label)
            marked = any(_LOGOISH.search(a.get(k) or "") for k in ("class", "id"))
            logoish = any(_LOGOISH.search(a.get(k) or "") for k in ("src", "alt", "data-src"))
            # alt naming someone else ("Amentum") marks a sponsor or partner logo, unless the image is the marked logo
            if marked or names or (logoish and (not alt or _LOGOISH.fullmatch(re.sub(r"\W", "", alt)))):
                out.append((0 if names else 1, len(out), url))
    # A header logo that names the host ("cdri-logo.png" on cdri.res.in) before a parent body's mark ("csir-logo.png").
    return [u for _, _, u in sorted(out)]


def candidates(page: Any, base_url: str, host: str) -> List[Tuple[str, str]]:
    """(source, url) logo candidates on a homepage, in ``SOURCES`` order (manifest icons excluded: the caller reads
    the manifest only when nothing before it was found), each URL once."""
    if not isinstance(page, str) or "<" not in page:
        return []
    base = base_url or "https://%s/" % host
    found: List[Tuple[str, str]] = [("ld_logo", u) for u in _ld_logos(page, host, base)]
    icons = _icon_links(page, base)
    found += [("svg_icon", u) for rel, px, typ, u in icons if typ == "image/svg+xml" or _is_svg_url(u)]
    apple = sorted(((px or 180, u) for rel, px, typ, u in icons if "apple-touch-icon" in rel), key=lambda x: -x[0])
    found += [("apple_touch", u) for _, u in apple]
    sized = sorted(((px, u) for rel, px, typ, u in icons if "apple" not in rel and px >= MIN_PX), key=lambda x: -x[0])
    found += [("sized_icon", u) for _, u in sized]
    found += [("header_img", u) for u in _header_imgs(page, host, base)]
    found += [("plain_icon", u) for rel, px, typ, u in icons if "apple" not in rel and not px]
    # A homepage that redirected to another host (careers.jpmorgan.com -> jpmorganchase.com) is that site's own page.
    return _dedupe(found, host, _host(base))


DRAWN_SOURCES = ("ld_logo", "svg_icon", "header_img")


def _dedupe(found: Iterable[Tuple[str, str]], host: str = "", final_host: str = "") -> List[Tuple[str, str]]:
    seen, out = set(), []
    for source, url in found:
        if source in DRAWN_SOURCES and for_dark_background(url):
            continue
        if url not in seen and usable(url) and (not host or own_site(url, host) or own_site(url, final_host)):
            seen.add(url)
            out.append((source, url))
    return out


def manifest_link(page: Any, base_url: str, host: str) -> Optional[str]:
    """The page's web app manifest URL when it is linked and on the same host, else None."""
    if not isinstance(page, str):
        return None
    for tag in _LINK.findall(page):
        a = _attrs(tag)
        if "manifest" in (a.get("rel") or "").lower().split():
            url = _abs(a.get("href"), base_url or "https://%s/" % host)
            if url and _host(url) == aggregators.host_of(host):
                return url
    return None


def manifest_icons(text: Any, manifest_url: str) -> List[Tuple[str, str]]:
    """(``manifest``, url) of a manifest's icons of at least ``MANIFEST_MIN_PX`` (or SVG), largest first."""
    try:
        data = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return []
    icons = data.get("icons") if isinstance(data, dict) else None
    out = []
    for icon in icons if isinstance(icons, list) else []:
        purpose = str(icon.get("purpose") or "any").split() if isinstance(icon, dict) else []
        if not isinstance(icon, dict) or ("maskable" in purpose and "any" not in purpose):
            continue  # a maskable-only icon is padded for masking, not the logo as drawn
        url = _abs(icon.get("src"), manifest_url)
        if not url:
            continue
        svg = "svg" in str(icon.get("type") or "") or _is_svg_url(url)
        px = _declared_px(str(icon.get("sizes") or ""))
        if svg or px >= MANIFEST_MIN_PX:
            out.append((10 ** 6 if svg else px, url))
    return _dedupe((("manifest", u) for _, u in sorted(out, key=lambda x: -x[0])), aggregators.host_of(manifest_url))


# --------------------------------------------------------------------------- judging an image
def _u16be(b: bytes, i: int) -> int:
    return (b[i] << 8) | b[i + 1]


def _u16le(b: bytes, i: int) -> int:
    return b[i] | (b[i + 1] << 8)


def _u24le(b: bytes, i: int) -> int:
    return b[i] | (b[i + 1] << 8) | (b[i + 2] << 16)


def _u32be(b: bytes, i: int) -> int:
    return int.from_bytes(b[i:i + 4], "big")


def image_size(b: Any) -> Optional[Tuple[int, int]]:
    """(width, height) of a PNG, GIF, JPEG, WebP, ICO (its largest image) or AVIF from its bytes; None when unreadable.
    The same reading as the site's ``imageSize``."""
    if not isinstance(b, (bytes, bytearray)):
        return None
    b = bytes(b)

    def size(w: int, h: int) -> Optional[Tuple[int, int]]:
        return (w, h) if w > 0 and h > 0 else None

    n = len(b)
    if n >= 24 and b[0] == 0x89 and b[1:4] == b"PNG":
        return size(_u32be(b, 16), _u32be(b, 20))
    if n >= 10 and b[:3] == b"GIF":
        return size(_u16le(b, 6), _u16le(b, 8))
    if n >= 30 and b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        kind = b[12:16]
        if kind == b"VP8 ":
            return size(_u16le(b, 26) & 0x3FFF, _u16le(b, 28) & 0x3FFF)
        if kind == b"VP8L":
            return size(1 + (b[21] | ((b[22] & 0x3F) << 8)),
                        1 + ((b[22] >> 6) | (b[23] << 2) | ((b[24] & 0x0F) << 10)))
        if kind == b"VP8X":
            return size(1 + _u24le(b, 24), 1 + _u24le(b, 27))
        return None
    if n >= 6 and b[0] == 0 and b[1] == 0 and b[2] in (1, 2) and b[3] == 0:
        count = _u16le(b, 4)
        best = 0
        i = 0
        while i < count and 6 + i * 16 + 1 < n:
            best = max(best, b[6 + i * 16] or 256, b[7 + i * 16] or 256)
            i += 1
        return size(best, best)
    if n >= 4 and b[0] == 0xFF and b[1] == 0xD8:
        i = 2
        while i + 9 < n:
            if b[i] != 0xFF:
                i += 1
                continue
            marker = b[i + 1]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return size(_u16be(b, i + 7), _u16be(b, i + 5))
            if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            i += 2 + _u16be(b, i + 2)
        return None
    if n >= 12 and b[4:8] == b"ftyp":
        at = b.find(b"ispe", 8)
        if at >= 0 and at + 16 <= n:
            return size(_u32be(b, at + 8), _u32be(b, at + 12))
    return None


def allowed_type(content_type: Any) -> Optional[str]:
    base = str(content_type or "").split(";")[0].strip().lower()
    return ALLOWED_TYPES.get(base)


def judge(status: Optional[int], content_type: Any, body: Any) -> Tuple[bool, int, str]:
    """(crisp, px, reason) for one fetched image, as the site would judge it. ``px`` is the longer side (0 for SVG).
    ``reason`` is ``ok`` or why not: ``http_<code>``, ``type``, ``too_large``, ``unreadable``, ``small_<px>``."""
    if status is None or status >= 400:
        return False, 0, "http_%s" % status
    kind = allowed_type(content_type)
    if not kind:
        return False, 0, "type"
    if not isinstance(body, (bytes, bytearray)) or not body:
        return False, 0, "unreadable"
    if len(body) > MAX_BYTES:
        return False, 0, "too_large"
    if kind == "image/svg+xml":
        return True, 0, "ok"
    dims = image_size(body)
    if not dims:
        return False, 0, "unreadable"
    px = max(dims)
    return (True, px, "ok") if px >= MIN_PX else (False, px, "small_%d" % px)


def definitive(status: Optional[int], error: Any) -> bool:
    """A read whose answer says something about the image (it is there or it is not), as opposed to a failed read:
    network errors, robots, 403/429 and 5xx answers are failures and never mark a logo bad."""
    if status is None:
        return False
    if status < 400 and error and error != "too_large":
        return False  # answered, but the body could not be read
    return not (status in (401, 403, 429) or status >= 500)


# --------------------------------------------------------------------------- the per-host logo record
def next_logo(prev: Optional[dict], found: Optional[dict], rejected: Dict[str, str], failed: bool,
              day: str) -> dict:
    """The host's logo record after one logo read. ``found``: {url, source, px} of the first crisp candidate;
    ``rejected``: url -> reason for candidates read and judged not crisp; ``failed``: an image read failed."""
    rej = dict(list(rejected.items())[:MAX_REJECTED])
    if found:
        rec = {"state": "crisp", "url": found["url"], "source": found["source"], "px": int(found.get("px") or 0),
               "checked_at": day}
    elif failed and isinstance(prev, dict) and prev.get("state") == "crisp" and prev.get("url") not in rej:
        rec = dict(prev, last_attempt=day)
    else:
        rec = {"state": "failed" if failed else "none", "checked_at": day}
    if rej:
        rec["rejected"] = rej
    else:
        rec.pop("rejected", None)
    return rec


def row_view(logo: Any) -> Optional[dict]:
    """What a row carries of its host's logo record (``host_logo``), or None for a host never checked."""
    if not isinstance(logo, dict) or logo.get("state") not in LOGO_STATES:
        return None
    view = {"state": logo["state"], "checked_at": logo.get("checked_at") or ""}
    if logo["state"] == "crisp" and logo.get("url"):
        view.update(url=logo["url"], source=logo.get("source") or "", px=int(logo.get("px") or 0))
    if logo.get("rejected"):
        view["rejected"] = sorted(logo["rejected"])
    return view


def serve(stored: Optional[str], host_logo: Any, fallback: Optional[str], page_host: str = "") -> Optional[str]:
    """The logo to serve. ``stored``: the row's stored logo (already cleaned); ``host_logo``: the row's ``row_view``;
    ``fallback``: the host's s2 favicon URL; ``page_host``: the host of the row's served page. A stored logo on another
    organisation's site (``own_site`` false for the page host) is never served. A host never checked keeps the
    earlier rule (stored, else s2)."""
    if stored and page_host and not is_s2(stored) and not own_site(stored, page_host):
        stored = None
    view = host_logo if isinstance(host_logo, dict) and host_logo.get("state") in LOGO_STATES else None
    if view is None:
        return stored or fallback
    good = view.get("url") if view["state"] == "crisp" and usable(view.get("url")) else None
    bad = set(view.get("rejected") or ())
    if stored and stored == good:
        return stored
    if good:
        return good
    if stored and stored not in bad and not is_s2(stored):
        return stored
    if view["state"] == "failed":
        return next((u for u in (stored, fallback) if u and u not in bad), None)
    return None


def verified(served: Any, host_logo: Any) -> bool:
    """The served logo is the organiser host's own crisp logo, read from its site (``host_logo`` crisp, the same
    URL, ``usable``): not a stored or s2 logo the engine never checked. The featured list ranks such rows first."""
    view = host_logo if isinstance(host_logo, dict) else {}
    return (view.get("state") == "crisp" and isinstance(served, str) and served == view.get("url")
            and not is_s2(served) and usable(served))
