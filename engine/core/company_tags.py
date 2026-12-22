"""Company labels on job and internship rows, from official evidence only. Pure but for ``load``.

The one source is Y Combinator's own public directory (``pipeline.company_tags`` reads it into
``data/operations/company_tags.json``). ``yc``: the company is listed there as active or public.
``startup``: listed there as active. Acquired and inactive companies get no label. No guess from size.

A posting matches a company, in this order:
  1. its board was confirmed: a posting on that board names the company's own website domain
     (``pipeline.company_tags``, stored with the posting's URL);
  2. the board's metadata gives a company domain: that domain, and only it, decides;
  3. else the exact name, on platforms where the board is one company's own, for a long name that is
     also the company's website name and that the directory holds once.
Never a fuzzy match: a wrong label is worse than none.
"""

import json
import os
import re
import urllib.parse
from functools import lru_cache
from typing import Dict, Iterable, List, Optional, Tuple

from core import jobmeta
from core.company_sources import company_host

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "data", "operations", "company_tags.json")
EVIDENCE_URL = "https://www.ycombinator.com/companies/{slug}"
STATUS_TAGS = {"active": ["startup", "yc"], "public": ["yc"]}
NAME_PLATFORMS = ("ashby", "lever", "greenhouse", "workable")  # the board is one company's own
MIN_NAME_KEY = 8
# Boards that post for several companies under one name (an investor's portfolio board): never labelled.
SHARED_BOARDS = ("ashby|Pear-VC",)


def name_key(name: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def own_domain(website: str) -> Optional[str]:
    """The domain a company's website is, or None: a subdomain or a path on someone else's host
    (``x.vercel.app``, ``notion.so/x``) names no domain of its own."""
    host = company_host(website)
    if not host or jobmeta.registrable_domain(host) != host or jobmeta.is_ats_host(host):
        return None
    path = urllib.parse.urlsplit(website if "://" in website else "//" + website).path
    return None if path.strip("/") else host


def names_website(text: str, domain: str) -> bool:
    """``text`` states ``domain`` itself (a link, the bare host or an e-mail at it), not a longer one."""
    host = re.escape(domain)
    return re.search(r"(?:(?<![a-z0-9.-])(?:www\.)?|@){}(?![a-z0-9-]|\.[a-z0-9])".format(host), text, re.I) is not None


class Directory:
    """Lookup over ``companies`` (``[slug, name, domain or None, status]``) and confirmed ``boards``
    (``"platform|token": [slug, posting URL]``)."""

    def __init__(self, companies: Iterable[list], boards: Optional[Dict[str, list]] = None):
        by_domain: Dict[str, list] = {}
        by_name: Dict[str, list] = {}
        by_slug: Dict[str, list] = {}
        for entry in companies:
            slug, name, domain, _status = entry
            by_slug[slug] = entry
            if domain:
                by_domain.setdefault(domain, []).append(entry)
            by_name.setdefault(name_key(name), []).append(entry)
        # A domain or name two companies share identifies neither.
        self.by_domain = {k: v[0] for k, v in by_domain.items() if len(v) == 1}
        self.by_name = {k: v[0] for k, v in by_name.items() if len(v) == 1}
        self.by_board = {k: by_slug[v[0]] for k, v in (boards or {}).items() if v[0] in by_slug}

    def candidate(self, company: object) -> Optional[list]:
        """The one active or public company with a website that a board's company name could be:
        the directory name, or the website name."""
        key = name_key(company)
        entry = self.by_name.get(key)
        if entry is None:
            same = [e for d, e in self.by_domain.items() if d.split(".")[0] == key]
            entry = same[0] if len(same) == 1 else None
        if entry and entry[2] and str(entry[3]).lower() in STATUS_TAGS:
            return entry
        return None

    def match(self, platform: object, token: object, company: object,
              domain: object) -> Optional[Tuple[list, str]]:
        """(entry, "board" | "domain" | "name") for one board's company, or None."""
        board = "{}|{}".format(platform, token)
        if board in SHARED_BOARDS:
            return None
        entry = self.by_board.get(board)
        if entry:
            return entry, "board"
        host = str(domain or "").strip().lower()
        if host:
            entry = self.by_domain.get(jobmeta.registrable_domain(host) or "")
            return (entry, "domain") if entry else None
        key = name_key(company)
        entry = self.by_name.get(key)
        if (entry and entry[2] and platform in NAME_PLATFORMS and len(key) >= MIN_NAME_KEY
                and name_key(entry[2].split(".")[0]) == key):
            return entry, "name"
        return None

    def tags(self, platform: object, token: object, company: object, domain: object) -> List[str]:
        found = self.match(platform, token, company, domain)
        return list(STATUS_TAGS.get(str(found[0][3]).lower(), ())) if found else []


def read(path: str = PATH) -> dict:
    """The stored directory, or {} when there is none."""
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


@lru_cache(maxsize=1)
def load() -> Directory:
    doc = read()
    return Directory(doc.get("companies") or [], doc.get("boards") or {})


def row_tags(row: dict, company: object) -> List[str]:
    """The labels of one job or internship lake row whose served company name is ``company``."""
    return load().tags(row.get("platform"), row.get("token"), company, row.get("company_domain"))
