"""A category's reference summary: the small row the site reads instead of the whole index (pure, no I/O).

The reference index (``ref_index``: parts + manifest, ``pipeline.ref_index``) holds one entry per
programme (~550 bytes each). Pages that need numbers or a handful of entries (homepage counts,
sitemaps, the homepage's closing-soon and recently-confirmed links, the deadlines grid) must not
parse a whole index per request (thousands of entries per category, nine categories). This module
builds one summary per category from the same entries, stored next to the manifest under
``<cat>/summary`` (``ref_index.plan(derive=...)``) and read by the API (xlake-frontend
``mcp/src/refSummary.ts``, which mirrors ``build`` as its fallback while a summary is missing).

The summary holds facts, not pages: the reader applies its own day and display rules to them.

- ``counts``: linkable entries (indexable, titled, slugged) and how many are open, upcoming, closed.
- ``deadline_days``: {day: n} of linkable open entries with a confirmed (not predicted) deadline
  from ``as_of`` to ``as_of + DEADLINE_DAYS`` (the reader sums its own window, e.g. this month).
- ``lastmod``: the newest lastmod day of the linkable entries.
- ``hubs``: [{kind, key, n, lastmod}] for every non-empty grouping a hub page can be built from:
  ``open``; ``opening-soon`` (upcoming, opening within OPENING_SOON_DAYS); ``closing`` per month
  ``YYYY-MM`` for CLOSING_MONTHS months from ``as_of`` (open, confirmed deadline on or after
  ``as_of``); ``in`` per country code (open or upcoming). No size threshold and no names: the
  reader names countries, merges codes that name the same country and applies its own minimum.
- ``soon``: index entries closing soonest (linkable, open, confirmed deadline on or after
  ``as_of``): the first HIGHLIGHT_SOON, and the first HIGHLIGHT_SOON with an organiser.
- ``recent`` / ``recent_lastmod``: the HIGHLIGHT_RECENT linkable open, upcoming or listed entries
  most recently confirmed (``last_confirmed``, else ``last_checked``) / updated (``lastmod``);
  ``confirmed_fresh``: how many such entries carry a confirmation day at all.

The lists are candidates, not answers: the reader drops what its own day rules out and sorts with
its own collation, so they hold more than it shows. Ties inside a list are cut by
(``title_key``, slug), a simple stand-in for the reader's collation; the margin keeps the reader's
own first few inside the list.

``generation`` is the manifest generation the summary was built from; a reader accepts a summary
only when it names the generation it serves, so the two never disagree.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

SUMMARY_VERSION = 1
OPENING_SOON_DAYS = 90
# The site shows 6 closing months from its own day; one more so a month turning over before the
# next sync still finds every month it shows.
CLOSING_MONTHS = 7
DEADLINE_DAYS = 92
HIGHLIGHT_SOON = 20
HIGHLIGHT_RECENT = 12
# The API's "recently confirmed" window for programmes (xlake-frontend mcp/src/status.ts).
CONFIRM_WINDOW_DAYS = 14

ROW_STATUSES = ("open", "upcoming", "listed", "recheck_due", "closed")
_ISO_DAY = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})")
_ISO_PREFIX = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")
_COUNTRY = re.compile(r"[A-Za-z]{2}")


def iso_day(v: Any) -> Optional[str]:
    m = _ISO_DAY.match(v) if isinstance(v, str) else None
    return "%s-%s-%s" % m.groups() if m else None


def _js_truthy(v: Any) -> bool:
    """JavaScript truthiness (the readers test ``e.predicted`` so): [] and {} are true."""
    if v is None or v is False or v == "":
        return False
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v == v and v != 0
    return True


def _text(v: Any) -> Optional[str]:
    return v.strip() if isinstance(v, str) and v.strip() else None


def linkable(e: dict) -> bool:
    """Indexable, titled and slugged (the site's ``linkable``)."""
    t, s = e.get("title"), e.get("slug")
    return e.get("indexable") is True and isinstance(t, str) and t.strip() != "" and isinstance(s, str) and s != ""


def served_status(e: dict, today: str) -> str:
    """The status the API serves for a stored entry on ``today`` (mcp/src/status.ts ``servedStatus``)."""
    s = _text(e.get("state"))
    if s in ("open", "upcoming", "closed"):
        return s
    if s == "listed":
        lc = _text(e.get("last_confirmed"))
        cutoff = (date.fromisoformat(today) - timedelta(days=CONFIRM_WINDOW_DAYS)).isoformat()
        return "listed" if lc and _ISO_PREFIX.match(lc) and lc >= cutoff else "recheck_due"
    return "recheck_due"


def title_key(e: dict) -> str:
    """Tie order inside a candidate list: the title without accents, lower case."""
    t = e.get("title") if isinstance(e.get("title"), str) else ""
    t = unicodedata.normalize("NFKD", t)
    return "".join(c for c in t if not unicodedata.category(c).startswith("M")).lower()


def country_code(v: Any) -> Optional[str]:
    return v.strip().upper() if isinstance(v, str) and _COUNTRY.fullmatch(v.strip()) else None


def confirmed_day(e: dict) -> Optional[str]:
    return iso_day(e.get("last_confirmed")) or iso_day(e.get("last_checked"))


def _add_days(day: str, n: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def closing_months(today: str, n: int = CLOSING_MONTHS) -> List[str]:
    y, m = int(today[:4]), int(today[5:7])
    return ["%04d-%02d" % (y + (m - 1 + i) // 12, (m - 1 + i) % 12 + 1) for i in range(n)]


def _max_day(days: Iterable[Optional[str]]) -> Optional[str]:
    days = [d for d in days if d]
    return max(days) if days else None


def _first(es: Sequence[dict], key, k: int) -> List[dict]:
    return sorted(es, key=key)[:k]


def _latest(es: Sequence[dict], day, k: int) -> List[dict]:
    """The ``k`` entries with the latest ``day``; ties by (title_key, slug)."""
    by_title = sorted(es, key=lambda e: (title_key(e), e["slug"]))
    return sorted(by_title, key=day, reverse=True)[:k]  # stable: ties keep the title order


def build(entries: Sequence[dict], today: str, generation: Optional[str] = None) -> Dict[str, Any]:
    """The summary of a category's index ``entries`` (stored entries, any order) on ``today`` (YYYY-MM-DD)."""
    pages = [e for e in entries if isinstance(e, dict) and linkable(e)]
    status = {e["slug"]: served_status(e, today) for e in pages}
    st = lambda e: status[e["slug"]]  # noqa: E731
    lastmod = lambda e: iso_day(e.get("lastmod"))  # noqa: E731

    counts = {"programmes": len(pages)}
    for s in ("open", "upcoming", "closed"):
        counts[s] = sum(1 for e in pages if st(e) == s)

    last_day = _add_days(today, DEADLINE_DAYS)
    deadline_days: Dict[str, int] = {}
    closing: List[tuple] = []  # (day, entry): open, confirmed deadline on or after today
    for e in pages:
        d = iso_day(e.get("deadline"))
        if st(e) == "open" and not _js_truthy(e.get("predicted")) and d and d >= today:
            closing.append((d, e))
            if d <= last_day:
                deadline_days[d] = deadline_days.get(d, 0) + 1

    hubs: List[dict] = []

    def hub(kind: str, key: Optional[str], members: List[dict]) -> None:
        if members:
            hubs.append({"kind": kind, "key": key, "n": len(members), "lastmod": _max_day(lastmod(e) for e in members)})

    hub("open", None, [e for e in pages if st(e) == "open"])
    horizon = _add_days(today, OPENING_SOON_DAYS)
    opens = lambda e: iso_day(e.get("opens"))  # noqa: E731
    hub("opening-soon", None, [e for e in pages if st(e) == "upcoming" and opens(e) and today <= opens(e) <= horizon])
    for month in closing_months(today):
        hub("closing", month, [e for d, e in closing if d.startswith(month)])
    by_country: Dict[str, List[dict]] = {}
    for e in pages:
        code = country_code(e.get("country"))
        if code and st(e) in ("open", "upcoming"):
            by_country.setdefault(code, []).append(e)
    for code in sorted(by_country):
        hub("in", code, by_country[code])

    soon_key = lambda de: (de[0], title_key(de[1]), de[1]["slug"])  # noqa: E731
    soon = {e["slug"]: e for _, e in _first(closing, soon_key, HIGHLIGHT_SOON)}
    for _, e in _first([de for de in closing if _text(de[1].get("org"))], soon_key, HIGHLIGHT_SOON):
        soon.setdefault(e["slug"], e)

    fresh = [e for e in pages if st(e) in ("open", "upcoming", "listed")]
    confirmed = [e for e in fresh if confirmed_day(e)]
    updated = [e for e in fresh if lastmod(e)]

    return {
        "v": SUMMARY_VERSION, "as_of": today, "generation": generation, "total": len(entries),
        "counts": counts,
        "deadline_days": dict(sorted(deadline_days.items())),
        "lastmod": _max_day(lastmod(e) for e in pages),
        "hubs": hubs,
        "soon": sorted(soon.values(), key=lambda e: (iso_day(e.get("deadline")), title_key(e), e["slug"])),
        "recent": _latest(confirmed, confirmed_day, HIGHLIGHT_RECENT),
        "recent_lastmod": _latest(updated, lastmod, HIGHLIGHT_RECENT),
        "confirmed_fresh": len(confirmed),
    }
