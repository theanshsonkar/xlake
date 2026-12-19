"""Organiser names for programme rows that know their organiser only as a host (the I/O half of ``core/org_names``).

Runs in every ``shard_run finalize``. A programme row whose served organiser (``rowshape.programme_org``) is a
bare host ("krellinst.org") and whose own page stated no name at read time (``organizer_name`` from
``categories/programme_enrich``), or a hackathon row with no organiser (its official page's host), gets the name
its organiser's homepage states:

  1. ``apply`` (every run, no fetch): each such row takes ``core.org_names.stated_name`` of its host's record as
     ``organizer_name`` ({name, source, url}); a homepage-derived name whose host no longer has one is removed.
     A name read from the row's own page (source ``page_*``) is never touched here. A subdomain whose own homepage
     states no name takes the name of the domain it belongs to (``host_name``, ``core.org_names.parent_host``;
     source ``parent_home_*``), never of shared hosting.
  2. ``run``: hosts whose record is ``due`` (``core.org_names.due``) are read (a nameless subdomain's parent domain
     too, ``name_hosts``), most rows first, at most
     ``XLAKE_ORG_NAME_READS`` homepages per run (default 40) and within ``XLAKE_ORG_NAME_SECONDS`` (default 240).
     One read per host: ``PoliteReader.homepage`` (the reader ``pipeline/deep_links`` uses: robots through
     ``core.webfetch``, global and per-host delay, a host refusing twice is skipped; a bot-challenge page is a failed
     read). Aggregator, platform and
     shared-hosting hosts (``official_link.is_excluded_host``) are never read: their homepage names someone else.

The same homepage read judges the organiser's logo (``core.org_logo``), for every programme or hackathon row's
served host (``logo_host``), not only hosts without a name:

  3. ``read_logo``: after an ok homepage, at most ``org_logo.MAX_CANDIDATE_READS`` candidate images (JSON-LD logo,
     SVG icon, apple-touch-icon, sized icon >= 64, manifest icons >= 192 when the manifest is linked on the same host
     and nothing before it was found, a header logo image on the same site), then, with none crisp, the host's
     most common stored row logo is verified once, and a page with no candidate at all gets the conventional
     ``/apple-touch-icon.png`` and ``/favicon.ico``. The Google s2 icon is never fetched: google.com's robots.txt disallows
     ``/s2`` for bots, so it cannot be verified (it answers 404 plus a 16px globe when it has no icon, and is never
     sharper than the site's own icons read here). Images go through ``PoliteReader.image`` (``core.webfetch.fetch_bytes``: robots, the
     per-host delay, 256 KB cap). The first crisp one is the host's logo (``org_logo.next_logo``).
  4. ``apply`` gives each row ``host_logo`` (``org_logo.row_view``); ``rowshape.programme_logo`` serves by it.

Records live in ``data/operations/org_names/<shard>.json`` ({"version": 1, "hosts": {host: record}}), one file
per category so concurrent category runs never overwrite each other's commits; every run reads all files (the
newest record per host wins), so a host read by one category is not read again by another.
"""
from __future__ import annotations

import glob
import json
import os
import time
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import aggregators, bot_challenge, jobmeta, org_logo, org_names
from core import official_link as ol
from core.paths import OPERATIONS_DIR
from pipeline import rowshape

STATE_DIR = os.path.join(OPERATIONS_DIR, "org_names")
DEFAULT_CAP = 40
DEFAULT_SECONDS = 240.0
KEY = "organizer_name"
LOGO_KEY = "host_logo"


def read_cap() -> int:
    try:
        return max(0, int(os.environ.get("XLAKE_ORG_NAME_READS", DEFAULT_CAP)))
    except ValueError:
        return DEFAULT_CAP


def time_budget() -> float:
    try:
        return max(0.0, float(os.environ.get("XLAKE_ORG_NAME_SECONDS", DEFAULT_SECONDS)))
    except ValueError:
        return DEFAULT_SECONDS


# --------------------------------------------------------------------------- state files
def _load_file(path: str) -> Dict[str, dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    hosts = data.get("hosts") if isinstance(data, dict) else None
    return {h: r for h, r in hosts.items() if isinstance(r, dict)} if isinstance(hosts, dict) else {}


def _stamp(rec: dict) -> str:
    return max(str(rec.get("checked_at") or ""), str(rec.get("last_attempt") or ""))


def load_all(state_dir: str = STATE_DIR) -> Dict[str, dict]:
    """Every category's records, the newest per host."""
    merged: Dict[str, dict] = {}
    for path in sorted(glob.glob(os.path.join(state_dir, "*.json"))):
        for host, rec in _load_file(path).items():
            if host not in merged or _stamp(rec) > _stamp(merged[host]):
                merged[host] = rec
    return merged


def save(category: str, records: Dict[str, dict], state_dir: str = STATE_DIR) -> str:
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, "%s.json" % category)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "hosts": dict(sorted(records.items()))}, fh, indent=1, sort_keys=True,
                  ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------- rows
def needs_name(row: Any) -> str:
    """The host whose homepage names the row's organiser, else '': a programme row whose served organiser is
    a bare host (that host), or a hackathon row with no organiser at all (the host of its official page: an
    event on its own site is named by that site, e.g. almadenhacks.com -> "Almaden Hacks")."""
    if not isinstance(row, dict) or row.get("record_type") not in ("programme", "hackathon"):
        return ""
    stated = row.get(KEY)
    if isinstance(stated, dict) and str(stated.get("source") or "").startswith("page_"):
        return ""
    if row["record_type"] == "hackathon":
        if rowshape.hackathon_org({k: v for k, v in row.items() if k != KEY}):
            return ""
        host = aggregators.host_of(rowshape.page_url(row) or "")
        host = host[4:] if host.startswith("www.") else host
    else:
        without = {k: v for k, v in row.items() if k != KEY}
        host = org_names.host_of_name(rowshape.programme_org_or_host(without))
    if not host or ol.is_excluded_host(host) or aggregators.is_platform_host(host) or jobmeta.is_ats_host(host):
        return ""
    return host


def logo_host(row: Any) -> str:
    """The host a programme or hackathon row is served from (its logo's site), else ''."""
    if not isinstance(row, dict) or row.get("record_type") not in ("programme", "hackathon"):
        return ""
    host = aggregators.host_of(rowshape.page_url(row) or "")
    if not host or ol.is_excluded_host(host) or aggregators.is_platform_host(host) or jobmeta.is_ats_host(host):
        return ""
    return host


def host_name(host: str, records: Dict[str, dict]) -> Optional[dict]:
    """The ``organizer_name`` for a row served from ``host``: the name its own homepage states, else the name
    the homepage of the domain it is a subdomain of states (``core.org_names.parent_host``: "connect.wooster.edu"
    -> wooster.edu's name; source ``parent_home_*``), else None."""
    own = org_names.stated_name(records.get(host))
    if own:
        return own
    parent = org_names.parent_host(host)
    stated = org_names.stated_name(records.get(parent)) if parent else None
    if stated:
        return dict(stated, source="parent_" + stated["source"])
    return None


def name_hosts(rows: List[Dict], records: Dict[str, dict]) -> Counter:
    """Hosts whose homepage may name rows' organisers, with the rows each serves: every row's ``needs_name``
    host, plus the parent domain of each such subdomain whose own record states no name."""
    need = Counter(h for h in (needs_name(r) for r in rows) if h)
    parents: Counter = Counter()
    for host, n in need.items():
        parent = org_names.parent_host(host)
        if parent and not org_names.stated_name(records.get(host)):
            parents[parent] += n
    return need + parents


def _apply_logo(row: Dict, records: Dict[str, dict], counts: Counter) -> None:
    host = logo_host(row)
    view = org_logo.row_view((records.get(host) or {}).get("logo")) if host else None
    if view:
        counts["logo_rows"] += 1
        counts["crisp_logo_rows"] += view["state"] == "crisp"
        if row.get(LOGO_KEY) != view:
            row[LOGO_KEY] = view
            counts["logo_changed"] += 1
    elif LOGO_KEY in row:
        row.pop(LOGO_KEY)
        counts["logo_changed"] += 1


def apply(rows: List[Dict], records: Dict[str, dict]) -> Dict[str, int]:
    """Set (or clear) homepage-derived names and host logos on rows from the host records. No fetch."""
    counts = Counter()
    for row in rows:
        _apply_logo(row, records, counts)
        host = needs_name(row)
        if not host:
            continue
        counts["hostname_rows"] += 1
        stated = host_name(host, records)
        if stated:
            counts["named_rows"] += 1
            if row.get(KEY) != stated:
                row[KEY] = stated
                counts["changed"] += 1
        elif KEY in row:
            row.pop(KEY)
            counts["changed"] += 1
    return dict(counts)


def _stored_logos(rows: List[Dict]) -> Dict[str, str]:
    """host -> the stored row logo most rows on that host carry (cleaned; s2 URLs are checked as s2)."""
    seen: Dict[str, Counter] = {}
    for row in rows:
        host = logo_host(row)
        stored = rowshape.clean_logo(row.get("logo_url")) if host else None
        if stored and not org_logo.is_s2(stored):
            seen.setdefault(host, Counter())[stored] += 1
    return {h: c.most_common(1)[0][0] for h, c in seen.items()}


def read_logo(reader: Any, host: str, html: str, final: str, stored: Optional[str],
              prev: Optional[dict], day: str) -> Tuple[dict, List[str]]:
    """The host's ``logo`` record after an ok homepage read, and the image URLs read (see the module doc)."""
    base = final or "https://%s/" % host
    found: Optional[dict] = None
    rejected: Dict[str, str] = {}
    failed = False
    read: List[str] = []

    def check(source: str, url: str) -> bool:
        nonlocal found, failed
        kind, status, ctype, body, err = reader.image(url)
        read.append(url)
        if kind in ("skipped", "robots") or not org_logo.definitive(status, err):
            failed = True
            return False
        crisp, px, why = org_logo.judge(status, ctype, body) if err != "too_large" else (False, 0, "too_large")
        if crisp:
            found = {"url": url, "source": source, "px": px}
            return True
        rejected[url] = why
        return False

    cands = org_logo.candidates(html, base, host)
    if not any(src in org_logo.BEFORE_MANIFEST for src, _ in cands):
        link = org_logo.manifest_link(html, base, host)
        if link:
            kind, text, _ = reader.read_cached(link)
            if kind == "ok":
                cands = org_logo.manifest_icons(text, link) + cands
    for source, url in cands[:org_logo.MAX_CANDIDATE_READS]:
        if check(source, url):
            break
    if (not found and stored and stored not in rejected and stored not in dict(cands).values()
            and org_logo.own_site(stored, host)):
        check("row", stored)
    if not cands:
        for source, url in org_logo.conventional_icons(base, host):
            if found:
                break
            if url not in rejected:
                check(source, url)
    return org_logo.next_logo(prev, found, rejected, failed, day), read


def run(rows: List[Dict], category: str, now: Optional[datetime] = None, fetch: Optional[Callable] = None,
        cap: Optional[int] = None, seconds: Optional[float] = None, state_dir: str = STATE_DIR,
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
        allowed: Optional[Callable[[str], bool]] = None, dry_run: bool = False,
        fetch_image: Optional[Callable] = None) -> Dict[str, Any]:
    """Read due homepages (capped), judge their logos, store the records, and apply names and logos to ``rows``.
    ``fetch_image`` defaults to ``core.webfetch.fetch_bytes`` only when ``fetch`` is the default too (a test that
    injects pages and no images reads no images: every candidate is then a failed read)."""
    from pipeline import find_programmes as fp
    from pipeline.polite_reader import PoliteReader
    now = now or datetime.now(timezone.utc)
    today = now.date()
    cap = read_cap() if cap is None else cap
    seconds = time_budget() if seconds is None else seconds
    records = load_all(state_dir)
    own = _load_file(os.path.join(state_dir, "%s.json" % category))
    named_hosts = name_hosts(rows, records)
    wanted = named_hosts + Counter(h for h in (logo_host(r) for r in rows) if h)
    stored = _stored_logos(rows)
    # Hosts that still lack a name first, then by rows served.
    due = sorted((h for h in wanted if org_names.due(records.get(h), today)),
                 key=lambda h: (h not in named_hosts, -wanted[h], h))
    counts: Dict[str, Any] = {"hosts": len(wanted), "due": len(due), "read": 0, "named": 0, "no_name": 0,
                              "failed": 0, "blocked": 0, "deferred": 0, "logo_crisp": 0, "logo_none": 0,
                              "logo_failed": 0, "images": 0}
    examples: List[str] = []
    if due and cap:
        if fetch_image is None and fetch is None:
            from core import webfetch
            fetch_image = lambda u: webfetch.fetch_bytes(u, org_logo.MAX_BYTES)  # noqa: E731
        if fetch is None:
            from core import webfetch
            fetch = webfetch.fetch_page
        # A bot-challenge page is a failed read, never a homepage without a name (core.bot_challenge).
        # The request budget covers the homepage and its image reads; ``cap`` bounds the hosts read.
        reader = PoliteReader(bot_challenge.guard_status(fetch), fp.Budget(cap * 6, sleep=sleep, clock=clock),
                              allowed=allowed, fetch_image=fetch_image)
        start = clock()
        for host in due:
            if counts["read"] >= cap or reader.budget.left <= 0 or clock() - start > seconds:
                counts["deferred"] += 1
                continue
            kind, html, final = reader.homepage(host)
            if kind == "skipped":
                counts["deferred"] += 1
                continue
            counts["read"] += 1
            named = org_names.home_name(html, host) if kind == "ok" else None
            outcome = "ok" if kind == "ok" else ("robots" if kind == "robots" else "failed")
            logo = None
            if kind == "ok" and host in wanted:
                logo, read = read_logo(reader, host, html, final, stored.get(host),
                                       (records.get(host) or {}).get("logo"), today.isoformat())
                counts["images"] += len(read)
                counts["logo_" + logo["state"]] += 1
            rec = org_names.next_record(records.get(host), outcome, today, final or "https://%s/" % host, named, logo)
            records[host] = own[host] = rec
            counts[{"ok": "named" if named else "no_name", "robots": "blocked"}.get(outcome, "failed")] += 1
            if named:
                examples.append("%s -> %s (%s)" % (host, named[0], named[1]))
            if logo and logo["state"] == "crisp":
                examples.append("%s -> logo %s (%s, %s)" % (host, logo["url"], logo["source"],
                                                            "svg" if not logo["px"] else "%dpx" % logo["px"]))
        if not dry_run:
            save(category, own, state_dir)
    counts.update(apply(rows, records))
    counts["examples"] = examples
    for line in examples:
        print("org_names %s: %s" % (category, line), flush=True)
    return counts


def summary_line(category: str, c: Dict[str, Any]) -> str:
    return ("org names %s: hostname_rows=%d named_rows=%d changed=%d hosts=%d due=%d read=%d named=%d no_name=%d "
            "failed=%d blocked=%d deferred=%d | logos: rows=%d crisp_rows=%d changed=%d crisp=%d none=%d failed=%d "
            "images=%d" % (
                category, c.get("hostname_rows", 0), c.get("named_rows", 0), c.get("changed", 0), c.get("hosts", 0),
                c.get("due", 0), c.get("read", 0), c.get("named", 0), c.get("no_name", 0), c.get("failed", 0),
                c.get("blocked", 0), c.get("deferred", 0), c.get("logo_rows", 0), c.get("crisp_logo_rows", 0),
                c.get("logo_changed", 0), c.get("logo_crisp", 0), c.get("logo_none", 0), c.get("logo_failed", 0),
                c.get("images", 0)))


def main(argv: Optional[List[str]] = None) -> int:
    """Read and report on a shard file without writing anything: ``python3 -m pipeline.org_names SHARD.json CAT``."""
    import sys
    args = argv if argv is not None else sys.argv[1:]
    with open(args[0], encoding="utf-8") as fh:
        rows = json.load(fh)
    print(summary_line(args[1], run(rows, args[1], dry_run=True)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
