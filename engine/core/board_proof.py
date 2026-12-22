"""Is this board that company's own? Pure.

A wrong company is worse than none, so a board is a company's only on evidence:
  - the board's own page states the company's website (Ashby, Lever, Greenhouse), or
  - one of its postings names that website, and the page states no other one, or
  - the company's own site links to it and the board token is the company's name.
A link alone is not enough: careers pages also link to investors' and partners' boards.
"""

import re
from typing import List, Optional

from core import company_tags as tags
from core import company_sources as cs
from core import jobmeta

BOARD_PAGES = {"ashby": "https://jobs.ashbyhq.com/{}",
               "lever": "https://jobs.lever.co/{}",
               "greenhouse": "https://job-boards.greenhouse.io/{}"}
_STATED = {
    "ashby": (r'"publicWebsite":"([^"]+)"',),
    "lever": (r'class="main-footer-text">\s*<p>\s*<a href="([^"]+)"',),
    "greenhouse": (r'"logo":\{"href":"([^"]+)"', r'<a href="([^"]+)"[^>]*class="logo"'),
}
MIN_PART = 4  # shorter keys only match a token exactly


def stated_website(platform: str, page: str) -> Optional[str]:
    """The registrable domain the board's page states as its company's website, or None."""
    for pattern in _STATED.get(platform, ()):
        found = re.search(pattern, page or "")
        if not found:
            continue
        host = cs.company_host(found.group(1).replace("\\/", "/"))
        if host and not jobmeta.is_ats_host(host) and "greenhouse" not in host:
            return jobmeta.registrable_domain(host)
    return None


def _keys(slug: str, name: str, domain: str) -> List[str]:
    return [k for k in (tags.name_key(domain.split(".")[0]), tags.name_key(slug), tags.name_key(name)) if k]


def token_resembles(platform: str, token: str, slug: str, name: str, domain: str) -> bool:
    """The board key is the company's name (or starts with it, or it with the key)."""
    parts = str(token or "").split("|")
    raw = parts[1] if platform == "workday" and len(parts) > 1 else parts[0].split(".zohorecruit")[0]
    key = tags.name_key(raw)
    if not key:
        return False
    for own in _keys(slug, name, domain) + [tags.name_key(domain)]:
        if key == own:
            return True
        short, long = sorted((key, own), key=len)
        if len(short) >= MIN_PART and long.startswith(short):
            return True
    return False


def guess_tokens(slug: str, domain: str) -> List[str]:
    """Board keys worth asking a platform for: the website name and the directory slug.
    A guess proves nothing by itself (``judge`` without ``linked``)."""
    out: List[str] = []
    for value in (domain.split(".")[0], slug.replace("-", ""), slug):
        if value and value not in out:
            out.append(value)
    return out[:2]


def judge(domain: str, stated: Optional[str], posting_names: bool,
          linked: bool, resembles: bool) -> Optional[str]:
    """Why the board is the company's ("board_page", "posting", "own_link"), or None."""
    if stated == domain:
        return "board_page"
    if linked and resembles:
        return "own_link"
    if stated:
        return None  # the board says it is someone else's
    return "posting" if posting_names else None
