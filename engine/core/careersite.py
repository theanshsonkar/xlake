"""Facts of an employer careers site read as sitemap + job pages (pure, no I/O).

Many employer careers sites publish every open job in their sitemap, and each job page
states the job in a schema.org ``JobPosting`` block, in the site software's own meta
tags, or both, with the employer's apply link. Nothing here is specific to one site.

The requisition is the employer's own number. A Workday apply link ends in
``<title>_<requisition>`` (with a ``-<n>`` posting suffix on repeats), the same number
the Workday board shows, so it wins over what the page states elsewhere.
"""
from __future__ import annotations

import html as _html
import re
import urllib.parse
from typing import Dict, List, Optional, Tuple

from core import jobmeta

DESC_MAX = 2000
JOB_PATH_RE = re.compile(r"/jobs?/", re.I)
_LOC_RE = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", re.I | re.S)
_URL_BLOCK_RE = re.compile(r"<url\b[^>]*>(.*?)</url>", re.I | re.S)
_LASTMOD_RE = re.compile(r"<lastmod>\s*([^<\s]+)", re.I)
_META_RE = re.compile(r"<meta\s+name=\"([\w-]+)\"\s+content=\"([^\"]*)\"", re.I)
_WORKDAY_RE = re.compile(
    r"https://[a-z0-9-]+\.wd\d+\.myworkday(?:jobs|site)\.com/[^\s\"'<>\\?#]*?/job/[^\s\"'<>\\?#]+", re.I)
_TOTAL_RE = re.compile(r"data-total-job-results=\"(\d+)\"")
_LOCATION_RE = re.compile(r"class=\"[^\"]*job-detail-location[^\"]*\"[^>]*>(.*?)</(?:dd|span|div)>", re.I | re.S)
_DESC_RE = re.compile(r"class=\"ats-description\"[^>]*>(.*?)(?:</section>|<section\b)", re.I | re.S)
_REQ_RE = re.compile(r"^(?=(?:\D*\d){3})[A-Za-z0-9][A-Za-z0-9_-]{2,29}$")


def sitemap_children(xml: str) -> List[str]:
    """Child sitemaps of a sitemap index (empty for a plain sitemap)."""
    if "<sitemapindex" not in (xml or "").lower():
        return []
    return [_html.unescape(u) for u in _LOC_RE.findall(xml)]


def job_entries(xml: str) -> List[Tuple[str, str]]:
    """(url, lastmod or '') of every job page a sitemap lists, in order."""
    out = []
    for block in _URL_BLOCK_RE.findall(xml or ""):
        loc = _LOC_RE.search(block)
        if not loc:
            continue
        url = _html.unescape(loc.group(1))
        if not JOB_PATH_RE.search(urllib.parse.urlsplit(url).path):
            continue
        mod = _LASTMOD_RE.search(block)
        out.append((url, mod.group(1) if mod else ""))
    return out


def site_total(search_page: str) -> Optional[int]:
    """The number of open jobs the site's own search page states, else None."""
    m = _TOTAL_RE.search(search_page or "")
    return int(m.group(1)) if m else None


def requisition_from_apply(url: str) -> str:
    """The requisition a Workday apply link ends in, else ''."""
    if not url or not _WORKDAY_RE.match(url):
        return ""
    path = re.sub(r"/apply(?:/.*)?$", "", urllib.parse.urlsplit(url).path.rstrip("/"))
    tail = path.rsplit("/", 1)[-1]
    if "_" not in tail:
        return ""
    req = tail.rsplit("_", 1)[1]
    base = re.sub(r"-\d{1,2}$", "", req)  # "-1": a repeat posting of the same requisition
    if base != req and _REQ_RE.match(base):
        req = base
    return req if _REQ_RE.match(req) else ""


def _places(jp: dict) -> List[str]:
    places = jp.get("jobLocation")
    out: List[str] = []
    for pl in places if isinstance(places, list) else [places]:
        addr = pl.get("address") if isinstance(pl, dict) else None
        if not isinstance(addr, dict):
            continue
        country = addr.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        parts = [jobmeta.clean_text(str(x)) for x in
                 (addr.get("addressLocality"), addr.get("addressRegion"), country) if x]
        text = ", ".join(dict.fromkeys(p for p in parts if p))
        if text and text not in out:
            out.append(text)
    return out


def parse_job_page(page: str) -> Optional[Dict]:
    """The facts of one job page: {title, location, requisition, apply, posted_at,
    deadline, employment_type, workplace, salary_*, description}; None when the page
    states no job (no JobPosting block and no job meta tags)."""
    metas = {k.lower(): _html.unescape(v).strip() for k, v in _META_RE.findall(page or "")}
    jobs = jobmeta.jsonld_jobs(page)
    jp = jobs[0] if jobs else {}
    title = jobmeta.clean_text(jp.get("title") or metas.get("job-tbcn-job-title"))
    if not title:
        return None
    apply = metas.get("search-job-apply-url") or ""
    if not _WORKDAY_RE.match(apply):
        found = _WORKDAY_RE.search((page or "").replace("\\/", "/"))
        apply = found.group(0) if found else ""
    ident = jp.get("identifier")
    stated = str((ident.get("value") if isinstance(ident, dict) else ident) or "").strip()
    req = requisition_from_apply(apply)
    if not req:
        req = next((v for v in (metas.get("job-ats-req-id"), stated) if v and _REQ_RE.match(v)), "")
    location = "; ".join(_places(jp)[:3])
    if not location:
        m = _LOCATION_RE.search(page or "")
        location = jobmeta.clean_text(m.group(1)) if m else ""
    if not location:  # "City~Region~Country"
        location = ", ".join(x for x in metas.get("gtm_tbcn_location", "").split("~") if x)
    facts = {k: v for k, v in jobmeta.jsonld_meta(jp).items()
             if k not in ("company_display_name", "company_domain")}
    block = _DESC_RE.search(page or "")
    description = jobmeta.clean_text(
        jp.get("description") or (block.group(1) if block else ""), DESC_MAX)
    if description:
        facts["description"] = description
        for k, v in jobmeta.parse_salary_text(description).items():
            facts.setdefault(k, v)
    facts.update(title=title, location=location, requisition=req, apply=apply)
    return {k: v for k, v in facts.items() if v not in (None, "")}
