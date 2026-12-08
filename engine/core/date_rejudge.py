"""Re-judge stored programme dates with the current date rules (pure, no fetch).

A programme page is not re-read every run (``core.recheck``), so a deadline parsed
under an older date rule stays stored and served until its page is fetched again.
``rejudge_dates`` runs once per shard at finalize, before ``lifecycle.reconcile``: for
each row whose dates came from ``programme_core.parse_programme`` it re-reads the
row's own deadline quote (``official_evidence.deadline``) with the parser's window
detection (``opportunity_text.detect_applicant_windows``) as of the date the page was
read (``last_checked_at``), and corrects a stored deadline (and opening date) that the
current rules place EARLIER, i.e. a yearless date rolled to next year that is the
current cycle's (a date that passed at most ``RECENT_PAST_DAYS`` before the read is
the past deadline). The consequences are the normal ones: ``lifecycle.reconcile``
closes a row whose deadline passed (DEADLINE_PASSED) and ``cycles`` may predict the
next cycle.

Scope and guards (never invent):
  * only ``record_type`` programme rows from an official page parse (``source_mechanism``
    official_html), not an official listing row (labelled fields) and not a hand
    verification (its record sets the dates);
  * only live or unverified rows (a closed or predicted row is left alone);
  * the quote must give exactly one window whose month/day (and opening month/day)
    are the stored ones; else the row is left as it is (``unparsed``);
  * a year the page stated near the quote wins: a row whose year was not inferred
    (``deadline_basis`` is not ``applicant_deadline_inferred_year``) and whose stored
    dates are what the quote gives with the stored year as the page's year is left
    as it is (``page_year``);
  * dates only ever move earlier (a correction never revives or extends a row).

A stored deadline its own quote states but no longer backs under the current rules
(``opportunity_text.unbacked_deadline``: the day is labelled only as an opening or an
event, it is a mentor/organisation date, or a whole fiscal year) is cleared
(``not_deadline``): no window matches it and an explicit rule rejects it. When the quote's
deadline cue labels exactly one other, earlier date ("January 15, 2027: Application
deadline: February 19, 2027: Acceptance decision."), the row takes that date instead
(``changed``, as above). A page re-read
whose parse is uncertain keeps the prior row (``programme_core.merge_programmes``), so
without this the stale date stayed served. The row loses its deadline (and the opening
of that window), its status is no longer backed: it needs confirmation (unverified,
``lifecycle_reason`` deadline_unbacked). An unlabelled date or a quote that does not
state the day is never cleared. A parsed deadline with no evidence quote at all
(deadline, status or window) is cleared the same way (why ``no_evidence``): every
served fact needs one.

The cycle entry the rolled deadline added to ``cycles`` is removed (it was never a
real cycle). The row keeps what it was in ``date_rejudged`` {at, read_on, was}.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Tuple

from core import lifecycle
from core.opportunity_text import detect_applicant_windows, unbacked_deadline

INFERRED_BASIS = "applicant_deadline_inferred_year"
PARSED_MECHANISM = "official_html"
EXAMPLES = 10
OUTCOMES = ("changed", "unchanged", "unparsed", "page_year", "later", "not_deadline")
UNBACKED_REASON = "deadline_unbacked"
_SKIPS = ("not_parsed", "verified", "listing", "closed", "no_quote", "no_read_date")


def _iso(value) -> Optional[date]:
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def read_date(row: Dict) -> Optional[date]:
    """The (UTC) date the row's page was last read."""
    value = row.get("last_checked_at")
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return None


def _quote(row: Dict) -> str:
    item = (row.get("official_evidence") or {}).get("deadline")
    return str(item.get("quote") or "").strip() if isinstance(item, dict) else ""


def _has_evidence(row: Dict) -> bool:
    """Any quote that may back the row's dates (deadline, status or window evidence)."""
    evidence = row.get("official_evidence") or {}
    return any(isinstance(evidence.get(k), dict) and str(evidence[k].get("quote") or "").strip()
               for k in ("deadline", "programme_status", "status", "application_window"))


def skip_reason(row: Dict) -> Optional[str]:
    """Why ``row`` is out of scope (None: its dates are re-judged)."""
    if row.get("record_type") != "programme" or row.get("source_mechanism") != PARSED_MECHANISM:
        return "not_parsed"
    if row.get("verification_basis"):
        return "verified"
    if row.get("listing_id"):
        return "listing"
    if lifecycle.is_closed(row) or lifecycle.is_predicted(row) or not _iso(row.get("deadline")):
        return "closed"
    if not _quote(row) and _has_evidence(row):
        return "no_quote"
    if read_date(row) is None:
        return "no_read_date"
    return None


def _window(quote: str, read: date, deadline: date, opening: Optional[date],
            page_year: Optional[int] = None) -> Optional[Tuple[date, date]]:
    """(start, end) of the one window ``quote`` gives (read on ``read``) whose month/day
    are the stored deadline's (and opening's, for a window with an opening), else None."""
    has_opening = opening is not None and opening != deadline
    found = set()
    for w in detect_applicant_windows(quote, read, page_year):
        if w.get("opening_only"):
            continue
        start, end = w["start"], w["end"]
        if (end.month, end.day) != (deadline.month, deadline.day) or (start != end) != has_opening:
            continue
        if has_opening and (start.month, start.day) != (opening.month, opening.day):
            continue
        found.add((start, end))
    return found.pop() if len(found) == 1 else None


def judge(row: Dict) -> Tuple[str, Optional[Tuple[date, date]]]:
    """(outcome, new (start, end) or None) for an in-scope row (see ``OUTCOMES``)."""
    deadline, opening = _iso(row.get("deadline")), _iso(row.get("opening_date"))
    quote, read = _quote(row), read_date(row)
    if not quote:
        return "not_deadline", None  # no quote at all backs the stored date
    stored = (opening if opening and opening != deadline else deadline, deadline)
    current = _window(quote, read, deadline, opening)
    if current is None:
        found = [w for w in detect_applicant_windows(quote, read) if not w.get("opening_only")]
        if any((w["end"].month, w["end"].day) == (deadline.month, deadline.day) for w in found) \
                or not unbacked_deadline(quote, deadline, read):
            return "unparsed", None
        cued = {(w["start"], w["end"]) for w in found if w.get("deadline_cue")}
        if len(cued) == 1 and next(iter(cued))[1] < deadline:
            # "January 15, 2027: Application deadline: February 19, 2027: Acceptance
            # decision.": the date the quote's deadline cue labels, earlier than the stored one.
            return "changed", next(iter(cued))
        return "not_deadline", None
    if current == stored:
        return "unchanged", None
    if row.get("deadline_basis") != INFERRED_BASIS and _window(quote, read, deadline, opening, deadline.year) == stored:
        return "page_year", None
    if current[1] >= deadline:
        return "later", None
    return "changed", current


def _apply(row: Dict, new: Tuple[date, date], read: date, now: str) -> Dict:
    start, end = new
    was = {k: row.get(k) for k in ("deadline", "opening_date", "programme_status")}
    old_deadline = str(row["deadline"])[:10]
    row["deadline"] = end.isoformat()
    if start != end:
        row["opening_date"] = start.isoformat()
        if end >= read and row.get("programme_status") in ("open", "opening_soon"):
            # As the parser reads a window: open when the read falls inside it.
            row["programme_status"] = "open" if start <= read else "opening_soon"
    if isinstance(row.get("cycles"), list):
        # The rolled deadline was only ever this row's stored date, never a past cycle.
        row["cycles"] = [c for c in row["cycles"] if not (isinstance(c, dict) and c.get("deadline") == old_deadline)]
    row["date_rejudged"] = {"at": now, "read_on": read.isoformat(), "was": was}
    return was


def _clear(row: Dict, read: date, now: str) -> Dict:
    """A deadline its own quote no longer backs: cleared, the row needs confirmation."""
    was = {k: row.get(k) for k in ("deadline", "opening_date", "programme_status")}
    old_deadline = str(row["deadline"])[:10]
    why = unbacked_deadline(_quote(row), _iso(row["deadline"]), read) if _quote(row) else "no_evidence"
    row["deadline"] = None
    row["opening_date"] = None
    row["programme_status"] = None
    if isinstance(row.get("cycles"), list):
        row["cycles"] = [c for c in row["cycles"] if not (isinstance(c, dict) and c.get("deadline") == old_deadline)]
    row["date_rejudged"] = {"at": now, "read_on": read.isoformat(), "was": was, "why": why}
    lifecycle.transition(row, lifecycle.NEEDS_CONFIRMATION, now, reason=UNBACKED_REASON)
    return was


def rejudge_dates(rows: Iterable[Dict], today: date, now: str) -> Dict:
    """Re-judge every in-scope row (see the module doc). Returns counts: ``checked``,
    one per ``OUTCOMES``, ``closed`` (changed rows whose new deadline is before
    ``today``: ``lifecycle.reconcile`` closes them), ``skipped`` {reason: n} and
    ``examples`` (at most ``EXAMPLES`` lines)."""
    out: Dict = {"checked": 0, "closed": 0, **{k: 0 for k in OUTCOMES}, "skipped": {}, "examples": []}
    for row in rows:
        why = skip_reason(row)
        if why:
            out["skipped"][why] = out["skipped"].get(why, 0) + 1
            continue
        out["checked"] += 1
        outcome, new = judge(row)
        out[outcome] += 1
        if outcome == "not_deadline":
            was = _clear(row, read_date(row), now)
            if len(out["examples"]) < EXAMPLES:
                out["examples"].append("  {} | {} -> no deadline ({}) | read {} | {}".format(
                    str(row.get("programme_name") or row.get("title") or "")[:60], was["deadline"],
                    row["date_rejudged"]["why"], row["date_rejudged"]["read_on"], _quote(row)[:120]))
            continue
        if outcome != "changed":
            continue
        was = _apply(row, new, read_date(row), now)
        if new[1] < today:
            out["closed"] += 1
        if len(out["examples"]) < EXAMPLES:
            out["examples"].append("  {} | {} -> {}{} | read {} | {}".format(
                str(row.get("programme_name") or row.get("title") or "")[:60], was["deadline"], row["deadline"],
                " (passed)" if new[1] < today else "", row["date_rejudged"]["read_on"], _quote(row)[:120]))
    return out


def summary_line(category: str, stats: Dict) -> str:
    """``rejudge_dates category=… checked= changed= closed= unchanged= …`` plus examples."""
    head = "rejudge_dates category={} checked={} changed={} closed={} not_deadline={} unchanged={} page_year={} unparsed={} later={}".format(
        category, stats["checked"], stats["changed"], stats["closed"], stats["not_deadline"], stats["unchanged"],
        stats["page_year"], stats["unparsed"], stats["later"])
    skipped = " ".join("{}={}".format(k, stats["skipped"][k]) for k in _SKIPS if stats["skipped"].get(k))
    return "\n".join([head + (" skipped: " + skipped if skipped else "")] + stats["examples"])
