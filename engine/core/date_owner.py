"""Whose date a quote states (pure): a proven day can still belong to another track or a staff vacancy.

``foreign`` says why the quote's date is not this programme's own, else None:

  other_track    the title names a country track, the quote is from another page and never names that country
  job_listing    the quote is from a list of job openings that is not the programme's own page
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlsplit

from core import roles

OTHER_TRACK, JOB_LISTING = "other_track", "job_listing"

_TITLE_TRACK = re.compile(r"\(([^()]+)\)\s*$")
_JOB_LIST_PATH = re.compile(r"/(?:careers|jobs|vacancies|job-openings)$", re.I)


def _page(url: Optional[str]) -> tuple:
    parts = urlsplit(url or "")
    return parts.netloc.lower().removeprefix("www."), parts.path.rstrip("/")


def foreign(title: Optional[str], page: Optional[str], quote: str, url: Optional[str]) -> Optional[str]:
    """``title``/``page``: the programme's name and own page; ``quote``/``url``: the evidence and where it was read."""
    title = title or ""
    if url and page and _page(url) != _page(page):
        track = _TITLE_TRACK.search(title)
        if track and roles.country_of(track.group(1)) and track.group(1).lower() not in (quote + " " + url).lower():
            return OTHER_TRACK
        if _JOB_LIST_PATH.search(_page(url)[1]):
            return JOB_LISTING
    return None
