"""Sites we do not read, whatever their robots.txt allows (pure, no I/O): the one list, with the reason.

A host is added when its own terms rule out automated reading and the owner decided to stop. One entry has two effects:
  * nothing is requested from it (``core.robots.allowed``, the gate of every page read), nor read from a public archive's
    copy (``core.archive_cycles``, ``core.cc_discovery``);
  * a programme whose official page is there is not served (``core.aggregators.withheld_reason``: ``source_terms``).
    The row stays in the lake untouched, so taking the entry out brings it back at the next run.
A host matches itself and every subdomain. A row that only takes applications there keeps its own official page.
"""
from __future__ import annotations

from typing import Any, Dict
from urllib.parse import urlsplit

SOURCE_TERMS = "source_terms"

HOSTS: Dict[str, str] = {
    "techstars.com": "terms of use bar automated gathering of content (read and decided 2026-12-25)",
}


def stopped(url: Any) -> bool:
    """``url`` is on a site we do not read."""
    if not isinstance(url, str) or not url.strip():
        return False
    text = url.strip()
    try:
        host = (urlsplit(text if "//" in text else "//" + text).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(host == name or host.endswith("." + name) for name in HOSTS)
