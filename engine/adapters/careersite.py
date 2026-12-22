"""Reader of an employer's own careers site: its sitemap, then its job pages.

Token: the site's host, or ``host|/sitemap/path`` when its job sitemap is not one the
site's robots.txt or ``/sitemap.xml`` names. Facts come from ``core.careersite``.

The sitemap is the listing: a job it no longer lists is no longer published. A job page
is read once and again only when its ``lastmod`` changes; what was read is kept in a
page index (``data/lake/page_index/``), so a run reads only new or changed pages, at
most ``LAKE_SITE_PAGE_BUDGET`` of them, newest first. Until every listed job has been
read, and unless the site's own job count matches the sitemap, the result is truncated
(it closes nothing). Every request goes through
``adapters.boards._request`` (robots.txt, honest user agent, 429 back-off), at least
``MIN_DELAY`` apart; a refusal or a bot challenge ends the read.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from typing import Dict, List, Optional, Tuple

from adapters import boards
from core import bot_challenge, careersite, jobmeta, robots
from core.paths import LAKE_DIR

PAGE_INDEX_DIR = os.path.join(LAKE_DIR, "page_index")
PAGE_BUDGET = int(os.environ.get("LAKE_SITE_PAGE_BUDGET", "600"))
SECONDS = float(os.environ.get("LAKE_SITE_SECONDS", "900"))
MIN_DELAY = 1.0
MAX_SITEMAPS = 40
LISTED_TOLERANCE = 0.98  # the sitemap and the site's own count may move during a read
DROP_RATIO = 0.5


def _get(url: str) -> Tuple[Optional[int], str, Optional[str]]:
    extra = MIN_DELAY - robots.crawl_delay(url)
    if extra > 0:
        time.sleep(extra)
    safe = urllib.parse.quote(url, safe=":/?&=%#+,;@!$'()*-._~|")
    status, body, err = boards._request(safe, want_json=False, retries=2)
    if not err:
        vendor = bot_challenge.detect(body)
        if vendor:
            err = "{}_{}".format(bot_challenge.REASON, vendor)
    return status, body if isinstance(body, str) else "", err


def _refusal(status: Optional[int], err: Optional[str]) -> bool:
    return status in (401, 403, 429) or (err or "").startswith(("rate_limited", bot_challenge.REASON))


def index_path(token: str) -> str:
    return os.path.join(PAGE_INDEX_DIR, re.sub(r"[^a-z0-9.-]+", "_", token.lower()) + ".json")


def _load(token: str) -> Dict:
    try:
        with open(index_path(token), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(token: str, data: Dict) -> None:
    path = index_path(token)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def _listing(r, host: str, sitemap_path: str) -> Optional[Dict[str, str]]:
    """{job url: lastmod} from the site's sitemaps on this host; None with r.error set."""
    origin = "https://" + host
    if sitemap_path:
        queue = [origin + sitemap_path]
    else:
        queue = [u for u in robots.sitemaps(origin + "/")
                 if urllib.parse.urlsplit(u).netloc.lower() == host] or [origin + "/sitemap.xml"]
    jobs: Dict[str, str] = {}
    seen, last_err = set(), None
    while queue:
        url = queue.pop(0)
        if url in seen:
            continue
        if len(seen) >= MAX_SITEMAPS:
            r.truncated = True
            break
        seen.add(url)
        status, xml, err = _get(url)
        r.status = status
        if err or "<loc" not in xml.lower():
            last_err = err or "not_xml"
            # A missing part of the listing means absence cannot be told.
            if _refusal(status, err) or jobs or queue:
                r.error = "careersite_sitemap_{}".format(last_err)
                return None
            continue
        children = [c for c in careersite.sitemap_children(xml)
                    if urllib.parse.urlsplit(c).netloc.lower() == host]
        queue.extend(children)
        for job_url, lastmod in careersite.job_entries(xml):
            if urllib.parse.urlsplit(job_url).netloc.lower() == host:
                jobs[job_url] = lastmod
    if not jobs and last_err:
        r.error = "careersite_sitemap_{}".format(last_err)
        return None
    return jobs


def _number(url: str) -> int:
    found = re.findall(r"\d+", urllib.parse.urlsplit(url).path)
    return int(found[-1]) if found else 0


def _posting(token: str, url: str, job: Dict, domain: Optional[str]):
    meta = {k: v for k, v in job.items()
            if k not in ("title", "location", "description", "apply")}
    if domain:
        meta["company_domain"] = domain
    description = job.get("description")
    title, location = job["title"], job.get("location", "")
    return boards.Posting(
        "careersite", token, job.get("requisition") or url.rstrip("/").rsplit("/", 1)[-1],
        title, location, url, job.get("posted_at") or "", description=description,
        meta=boards._finish_meta(boards._meta(**meta), title, description, location))


def list_careersite(token: str):
    r = boards.BoardResult("careersite", token)
    host, _, sitemap_path = token.partition("|")
    host = host.strip().lower()
    if "." not in host or "/" in host:
        r.error = "invalid_token"
        return r
    started = time.monotonic()
    listed = _listing(r, host, sitemap_path)
    if listed is None:
        return r
    index = _load(token)
    pages = index.get("pages") or {}
    had = index.get("listed") or 0
    if had and len(listed) < had * DROP_RATIO:
        # Zero rows, or a sharp drop, from a site that had rows is a failed read.
        r.error = "careersite_listed_{}_of_{}".format(len(listed), had)
        return r
    status, search, err = _get("https://{}/search-jobs".format(host))
    total = careersite.site_total(search) if not err else None
    if not total or len(listed) < total * LISTED_TOLERANCE:
        # The site's own count is the proof that its sitemap lists every open job. Without it, or
        # below it, a listed job is confirmed and an absent one proves nothing.
        r.truncated = True

    unread = [u for u in listed if u not in pages]
    changed = [u for u in listed if u in pages and pages[u].get("lastmod", "") != listed[u]]
    queue = sorted(unread, key=_number, reverse=True) + changed
    read = 0
    for url in queue:
        if read >= PAGE_BUDGET or time.monotonic() - started >= SECONDS:
            break
        status, page, err = _get(url)
        if status in (404, 410):
            pages[url] = {"lastmod": listed[url], "gone": True}
            read += 1
            continue
        if err:
            if _refusal(status, err):
                r.status, r.error = status, "careersite_job_page_{}".format(err)
                break
            continue  # a timeout or a 5xx: left for the next run
        read += 1
        job = careersite.parse_job_page(page)
        pages[url] = {"lastmod": listed[url], "job": job}

    pages = {u: v for u, v in pages.items() if u in listed}
    _save(token, {"listed": len(listed), "pages": pages})

    domain = jobmeta.registrable_domain(host)
    seen_reqs, unnumbered, waiting = set(), 0, 0
    apply_samples: Dict[str, str] = {}
    for url in listed:
        entry = pages.get(url)
        if entry is None:
            waiting += 1
            continue
        if entry.get("gone"):
            continue
        job = entry.get("job")
        if not job:
            unnumbered += 1
            continue
        req = job.get("requisition", "").lower()
        if not req:
            unnumbered += 1
        elif req in seen_reqs:
            continue  # the same requisition in another language or location page
        seen_reqs.add(req)
        apply = job.get("apply")
        if apply:
            apply_samples.setdefault(apply.split("/job/", 1)[0], apply)
        r.postings.append(_posting(token, url, job, domain))
    seen_reqs.discard("")
    if waiting:
        r.truncated = True
    r.extra.update(listing="sitemap", listed=len(listed), site_total=total, pages_read=read,
                   pages_waiting=waiting, without_requisition=unnumbered,
                   apply_url_sample=list(apply_samples.values())[:8])
    if unnumbered:
        # A listed job we cannot number may be any requisition: absence proves nothing.
        r.extra["no_absence_evidence"] = True
    if not r.postings and (had or total) and not r.error and not waiting:
        r.error = "careersite_zero_jobs"
    return r
