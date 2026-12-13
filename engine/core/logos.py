"""One rule for "this image is a page share banner / social card, not a logo".

Used both when a logo is picked from a page (categories.programme_enrich) and when a stored
logo is served (pipeline.rowshape), so a banner never stands in for an organiser's logo.
Only the URL path is judged (never the host), and only whole tokens: a token is delimited by
``/ _ - .`` or the ends of the path, so "discover" or "recovery" never match "cover".
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

_BANNER_TOKENS = (
    "social", "socials", "og", "og-image", "ogimage", "open-graph", "opengraph",
    "share", "sharing", "banner", "hero", "cover", "header", "featured", "thumbnail",
    "card", "twitter",
)
_BANNER = re.compile(
    r"(?:^|[/_\-.])(?:" + "|".join(re.escape(t) for t in _BANNER_TOKENS) + r")(?=$|[/_\-.])",
    re.I)


def is_share_banner(url: Any) -> bool:
    """True when the image URL's path names a share banner / social card rather than a logo."""
    if not isinstance(url, str) or not url:
        return False
    try:
        path = urlparse(url.strip()).path
    except ValueError:
        return False
    return bool(_BANNER.search(path))
