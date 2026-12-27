"""An employer's own job list: one JSON or XML file on the employer's own site.

A board token names an entry of ``config/employer_feeds.json``, which states where the file
is and which of its fields hold each posting fact. One reader serves every entry, so a new
employer is a field map, not code.

The map: ``url``; ``format`` ("json" | "xml"); ``max_bytes`` (a larger file is an error,
never a partial read); ``records`` (the JSON key of the row list, or the XML tag of one
row); ``total`` (JSON key of the file's own row count, checked against the rows);
``only`` (rows are published postings only where ``field`` equals ``value``); ``fields``
(``title``, ``link``, and optionally ``id``, ``location``, ``posted``, ``description``,
``employment_type``, ``team``, ``workplace``); ``locations`` (XML: one element per place,
``parts`` joined into its text); ``hybrid`` (field and value that say hybrid);
``drop_link_query`` (the link's query is tracking only). Without an ``id`` field the id is
the last path segment of the link. ``posted`` is mapped only for a field that states the
publishing date (ISO text or epoch milliseconds), never an edit date.

Completeness: a cut-off file does not parse; a row count that differs from ``total``, a
repeated posting or a row without id, title or link makes the read truncated; an empty
list is ``no_jobs_input``. None of these closes a job.
"""
from __future__ import annotations

import io
import json
import os
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Dict, Iterator, List, Optional

from adapters import boards
from core import jobmeta
from core.paths import ENGINE_ROOT

PLATFORM = "employerfeed"
CONFIG_FILE = os.path.join(ENGINE_ROOT, "config", "employer_feeds.json")


def load(path: str = CONFIG_FILE) -> Dict[str, Dict]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _text(value) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _posted(value) -> str:
    """ISO text of a publishing date given as ISO text or epoch milliseconds, else ""."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        try:
            value = datetime.fromtimestamp(value / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OverflowError, OSError):
            return ""
    return (jobmeta.to_iso(value) or "") if isinstance(value, str) else ""


def _xml_rows(text: str, feed: Dict) -> Iterator[Dict]:
    """The file's rows as dicts, one element at a time (each is freed once read). Raises on a
    cut-off or malformed file; a document type declaration is refused (no entity expansion)."""
    if "<!DOCTYPE" in text[:4096].upper():
        raise ValueError("doctype")
    fields = {v for v in feed["fields"].values()}
    if feed.get("hybrid"):
        fields.add(feed["hybrid"]["field"])
    if feed.get("only"):
        fields.add(feed["only"]["field"])
    places = feed.get("locations")
    for _event, element in ET.iterparse(io.BytesIO(text.encode("utf-8")), events=("end",)):
        if element.tag != feed["records"]:
            continue
        row = {name: element.findtext(name) for name in fields}
        if places:
            row["_places"] = [boards._place(*(place.findtext(p) for p in places["parts"]))
                              for place in element.findall(places["each"])]
        element.clear()
        yield row


def _rows(r, text: str, feed: Dict) -> Optional[List[Dict]]:
    """The file's rows, or None with ``r.error`` set."""
    try:
        if feed["format"] == "xml":
            return list(_xml_rows(text, feed))
        data = json.loads(text)
    except (ValueError, ET.ParseError):
        r.error = "non_{}_response".format(feed["format"])
        return None
    rows = data.get(feed["records"]) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        r.error = "unexpected_shape"
        return None
    if feed.get("total"):
        total = data.get(feed["total"])
        r.extra["site_total"] = total
        if total != len(rows):
            r.truncated = True
    return rows


def _posting(token: str, row: Dict, feed: Dict) -> Optional[boards.Posting]:
    """One row as a posting; None without id, title or https link."""
    fields = feed["fields"]
    get = lambda name: row.get(fields[name]) if name in fields else None
    title, link = _text(get("title")), boards._https(get("link"))
    if link and feed.get("drop_link_query"):
        link = urllib.parse.urlunsplit(urllib.parse.urlsplit(link)._replace(query="", fragment=""))
    job_id = (str(get("id") or "").strip() if "id" in fields
              else urllib.parse.urlsplit(link).path.rstrip("/").rsplit("/", 1)[-1])
    if not (job_id and title and link):
        return None
    places = row.get("_places") if feed.get("locations") else [_text(get("location"))]
    places = [p for p in dict.fromkeys(places or []) if p]
    location = "; ".join(places)
    workplace = jobmeta.norm_workplace(get("workplace"))
    hybrid = feed.get("hybrid")
    if hybrid and row.get(hybrid["field"]) == hybrid["value"]:
        workplace = "hybrid"
    if workplace == "remote" and "remote" not in location.lower():
        location = "Remote" + (", " + location if location else "")
    team = _text(get("team"))
    if team.isupper() and "_" in team:
        team = team.replace("_", " ").title()
    posted = _posted(get("posted"))
    text = boards.strip_html(get("description"))
    meta = boards._meta(posted_at=posted or None, workplace=workplace, team=team or None,
                        employment_type=jobmeta.norm_employment_type(get("employment_type")))
    return boards.Posting(PLATFORM, token, job_id, title, location, link, posted,
                          description=boards._lake_text(text), locations=places or None,
                          meta=boards._finish_meta(meta, title, text, location))


def list_employer_feed(token: str, feeds: Optional[Dict[str, Dict]] = None) -> boards.BoardResult:
    r = boards.BoardResult(PLATFORM, token)
    feed = (load() if feeds is None else feeds).get(token)
    if not feed:
        r.error = "invalid_token"
        return r
    r.status, text, r.error = boards._request(feed["url"], want_json=False, max_bytes=feed["max_bytes"])
    if r.error:
        return r
    rows = _rows(r, text or "", feed)
    if rows is None:
        return r
    only = feed.get("only")
    listed, seen = 0, set()
    for row in rows:
        if isinstance(row, dict) and only and row.get(only["field"]) != only["value"]:
            continue  # not published
        listed += 1
        p = _posting(token, row, feed) if isinstance(row, dict) else None
        if p and p.job_id not in seen:
            seen.add(p.job_id)
            r.postings.append(p)
    return boards._feed_done(r, listed)
