"""Company discovery sources: enumerable public lists of companies. Pure parsers.

Discovery here means "which companies exist", never "where do they hire". Each
source yields (name, website) facts from a public, robots-allowed page; the
company's own careers page then decides its board (pipeline.resolve), and the
board is admitted only through pipeline.admit_boards. No company names are typed.

Sources (all HTML pages that robots.txt allows):
  - YC directory location pages (/companies/location/<slug>): an Inertia
    `data-page` JSON blob holding the page's companies, `totalPages`, and the
    resolved `locationName`. An unknown slug silently falls back to ALL YC
    companies with `locationName` null, so a page without a locationName is a
    failed read, not a list.
  - Wikipedia category pages (articles + subcategories + "next page" link).
  - Wikipedia tables with a country column (e.g. the unicorn list): rows whose
    text names the country.
  - A Wikipedia article's infobox "Website" (the company's official site).
"""

from __future__ import annotations

import html as _html
import json
import re
import urllib.parse
from typing import Dict, List, Optional, Tuple

WIKI_BASE = "https://en.wikipedia.org"

# Hosts that are never a company's own site (profiles, link shorteners, stores).
NOT_COMPANY_HOSTS = (
    "linkedin.com", "facebook.com", "twitter.com", "x.com", "instagram.com",
    "youtube.com", "crunchbase.com", "wikipedia.org", "wikidata.org",
    "play.google.com", "apps.apple.com", "medium.com", "github.com",
    "angel.co", "wellfound.com", "ycombinator.com", "bit.ly", "linktr.ee",
    "archive.org", "web.archive.org", "naukri.com",
)


# --------------------------------------------------------------------------- #
# YC directory
# --------------------------------------------------------------------------- #
def _data_page(page_html: str) -> Optional[dict]:
    m = re.search(r'data-page="([^"]*)"', page_html or "")
    if not m:
        return None
    try:
        return json.loads(_html.unescape(m.group(1)))
    except ValueError:
        return None


def yc_location_page(page_html: str) -> Tuple[Optional[str], List[Dict[str, str]], int]:
    """(error, companies, total_pages) for one YC /companies/location/<slug> page.

    error is set when the page is not a location listing (no data-page blob, or
    no locationName: YC answers an unknown slug with every company it has)."""
    data = _data_page(page_html)
    props = (data or {}).get("props") or {}
    if not props or "companies" not in props:
        return "no_listing", [], 0
    if not props.get("locationName"):
        return "unknown_location", [], 0
    out = []
    for c in props.get("companies") or []:
        if not isinstance(c, dict):
            continue
        website = (c.get("website") or "").strip()
        name = (c.get("name") or "").strip()
        if not (name and website):
            continue
        out.append({
            "name": name,
            "website": website,
            "location": (c.get("location") or "").strip(),
            "status": (c.get("ycdc_status") or c.get("status") or "").strip(),
            "ref": "yc:" + str(c.get("slug") or ""),
        })
    try:
        total = int(props.get("totalPages") or 1)
    except (TypeError, ValueError):
        total = 1
    return None, out, total


# --------------------------------------------------------------------------- #
# Wikipedia
# --------------------------------------------------------------------------- #
def _wiki_title(href: str) -> Optional[str]:
    """'/wiki/Foo_Bar' or 'https://en.wikipedia.org/wiki/Foo_Bar' -> 'Foo_Bar'."""
    path = urllib.parse.urlsplit(href).path if "://" in href else href
    if not path.startswith("/wiki/"):
        return None
    title = urllib.parse.unquote(path[len("/wiki/"):]).split("#")[0]
    return title or None


def wiki_category(page_html: str) -> Dict[str, object]:
    """Articles, subcategories and the next-page URL of one category page."""
    text = page_html or ""
    articles: List[str] = []
    subcats: List[str] = []
    pages = re.search(r'id="mw-pages".*?(?=<div[^>]+id="catlinks"|$)', text, re.S)
    if pages:
        body = pages.group(0)
        for href in re.findall(r'<li[^>]*>\s*<a href="([^"]+)"', body):
            t = _wiki_title(_html.unescape(href))
            if t and not t.startswith(("Category:", "List_of", "Lists_of")) and ":" not in t:
                if t not in articles:
                    articles.append(t)
    subs = re.search(r'id="mw-subcategories".*?(?=id="mw-pages"|<div[^>]+id="catlinks"|$)', text, re.S)
    if subs:
        for href in re.findall(r'href="(/wiki/Category:[^"]+)"', subs.group(0)):
            t = _wiki_title(_html.unescape(href))
            if t and t not in subcats:
                subcats.append(t)
    nxt = None
    if pages:
        m = re.search(r'<a href="([^"]*pagefrom=[^"]*)"[^>]*>next page', pages.group(0))
        if m:
            nxt = urllib.parse.urljoin(WIKI_BASE, _html.unescape(m.group(1)))
    return {"articles": articles, "subcategories": subcats, "next": nxt}


def wiki_table_articles(page_html: str, country: str) -> List[str]:
    """First-column article of every wikitable row whose text names `country`."""
    out: List[str] = []
    for table in re.findall(r'<table class="[^"]*wikitable.*?</table>', page_html or "", re.S):
        for row in re.findall(r"<tr\b.*?</tr>", table, re.S):
            cells = re.findall(r"<td\b.*?</td>", row, re.S)
            if not cells:
                continue
            plain = re.sub(r"<[^>]+>", " ", " ".join(cells[1:]))
            if not re.search(r"\b{}\b".format(re.escape(country)), plain):
                continue
            m = re.search(r'<a\b([^>]*)>', cells[0])
            attrs = m.group(1) if m else ""
            href = re.search(r'href="([^"]+)"', attrs)
            # A red link (class="new", redlink=1) has no article to read.
            if not href or re.search(r'class="[^"]*\bnew\b', attrs) or "redlink=1" in href.group(1):
                continue
            t = _wiki_title(_html.unescape(href.group(1)))
            if t and ":" not in t and t not in out:
                out.append(t)
    return out


def wiki_infobox_website(page_html: str) -> Optional[str]:
    """The official website from an article's infobox, else None."""
    box = re.search(r'<table class="[^"]*infobox.*?</table>', page_html or "", re.S)
    if not box:
        return None
    m = re.search(r"<th[^>]*>\s*(?:Website|URL)\s*</th>\s*<td[^>]*>(.*?)</td>", box.group(0), re.S | re.I)
    if not m:
        return None
    link = re.search(r'href="(https?://[^"]+)"', m.group(1))
    return _html.unescape(link.group(1)) if link else None


def wiki_display_name(page_html: str, title: str) -> str:
    m = re.search(r"<h1[^>]*>(.*?)</h1>", page_html or "", re.S)
    name = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""
    return _html.unescape(name) or title.replace("_", " ")


# --------------------------------------------------------------------------- #
# Shared
# --------------------------------------------------------------------------- #
def company_host(website: str) -> Optional[str]:
    """Lower-case host of a company website, without www.; None if it is not a
    company's own site (social profile, directory, store, aggregator)."""
    value = (website or "").strip()
    if not value:
        return None
    try:
        host = urllib.parse.urlsplit(value if "://" in value else "//" + value).hostname
    except ValueError:
        return None
    if not host or "." not in host:
        return None
    host = host.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if any(host == h or host.endswith("." + h) for h in NOT_COMPANY_HOSTS):
        return None
    return host
