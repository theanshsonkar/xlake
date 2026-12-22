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
  * only live, listed or recheck_due rows (a closed or predicted row is left alone);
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
of that window), its status is no longer backed: it needs confirmation (recheck_due,
``lifecycle_reason`` deadline_unbacked). An unlabelled date or a quote that does not
state the day is never cleared. A parsed deadline with no evidence quote at all
(deadline, status or window) is cleared the same way (why ``no_evidence``): every
served fact needs one.

A deadline read from a page about another programme of the same site (``core.evidence_page``: ERC's "Proof of
Concept" page for the "ERC Plus Grant") is cleared the same way (``other_programme``).

A stored date read from an ambiguous slash date in the wrong order ("Applications close: 05/04/2027" on
an .ac.uk page stored as 4 May) is corrected (``reordered``) when the row's page order
(``opportunity_text.numeric_date_order`` of its evidence URL and quote: the quote's own unambiguous
slash dates, else the host's national convention) reads the same date text as another day: the
digits are the page's, only their order was wrong, so this correction may move the date later. A
page whose order is unknown (a .com or .org quote with no unambiguous date) is left as it is.

The cycle entry the rolled deadline added to ``cycles`` is removed (it was never a
real cycle). The row keeps what it was in ``date_rejudged`` {at, read_on, was}.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Tuple

from core import aggregators, evidence_page, lifecycle
from core.opportunity_text import (classify_status, MONTH_FIRST, ORDER_UNKNOWN, detect_applicant_windows, detect_stated_opening,
                                   numeric_date_order, unbacked_deadline)

INFERRED_BASIS = "applicant_deadline_inferred_year"
PARSED_MECHANISM = "official_html"
EXAMPLES = 10
OUTCOMES = ("changed", "reordered", "unchanged", "unparsed", "page_year", "later", "not_deadline", "other_programme")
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


def date_order(row: Dict, quote: str) -> str:
    """How the row's deadline quote writes ambiguous slash dates (``numeric_date_order`` of the quote's
    evidence URL, else the row's official page)."""
    item = (row.get("official_evidence") or {}).get("deadline")
    url = (item.get("url") if isinstance(item, dict) else None) or row.get("official_url") or row.get("url")
    return numeric_date_order(url, quote)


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
            page_year: Optional[int] = None, order: str = MONTH_FIRST, full: bool = False):
    """(start, end) of the one window ``quote`` gives (read on ``read``) whose month/day
    are the stored deadline's (and opening's, for a window with an opening), else None
    (``full``: that window itself)."""
    has_opening = opening is not None and opening != deadline
    found = {}
    for w in detect_applicant_windows(quote, read, page_year, order):
        if w.get("opening_only"):
            continue
        start, end = w["start"], w["end"]
        if (end.month, end.day) != (deadline.month, deadline.day) or (start != end) != has_opening:
            continue
        if has_opening and (start.month, start.day) != (opening.month, opening.day):
            continue
        found[(start, end)] = w
    if len(found) != 1:
        return None
    key, w = found.popitem()
    return w if full else key


def _reordered(quote: str, read: date, deadline: date, opening: Optional[date],
               order: str) -> Optional[Tuple[date, date]]:
    """The window the quote gives in the page's day-first ``order`` for the same date text that, read
    month first, gives the stored dates; None when the order is not day-first or the dates agree."""
    if order == MONTH_FIRST or order == ORDER_UNKNOWN:
        return None
    old = _window(quote, read, deadline, opening, order=MONTH_FIRST, full=True)
    if not old:
        return None
    for w in detect_applicant_windows(quote, read, None, order):
        if w.get("opening_only") or (w.get("date_quote"), w.get("quote")) != (old.get("date_quote"), old.get("quote")):
            continue
        new = (w["start"], w["end"])
        return new if new != (old["start"], old["end"]) else None
    return None


def judge(row: Dict) -> Tuple[str, Optional[Tuple[date, date]]]:
    """(outcome, new (start, end) or None) for an in-scope row (see ``OUTCOMES``)."""
    deadline, opening = _iso(row.get("deadline")), _iso(row.get("opening_date"))
    quote, read = _quote(row), read_date(row)
    if not quote:
        return "not_deadline", None  # no quote at all backs the stored date
    if evidence_page.foreign(row, "deadline"):
        return "other_programme", None
    stored = (opening if opening and opening != deadline else deadline, deadline)
    order = date_order(row, quote)
    current = _window(quote, read, deadline, opening, order=order)
    if current is None:
        swapped = _reordered(quote, read, deadline, opening, order)
        if swapped:
            return "reordered", swapped
        found = [w for w in detect_applicant_windows(quote, read, None, order) if not w.get("opening_only")]
        if any((w["end"].month, w["end"].day) == (deadline.month, deadline.day) for w in found) \
                or not unbacked_deadline(quote, deadline, read, order):
            return "unparsed", None
        cued = {(w["start"], w["end"]) for w in found if w.get("deadline_cue")}
        if len(cued) == 1 and next(iter(cued))[1] < deadline:
            # "January 15, 2027: Application deadline: February 19, 2027: Acceptance
            # decision.": the date the quote's deadline cue labels, earlier than the stored one.
            return "changed", next(iter(cued))
        return "not_deadline", None
    if current == stored:
        return "unchanged", None
    if row.get("deadline_basis") != INFERRED_BASIS and _window(quote, read, deadline, opening, deadline.year,
                                                               order) == stored:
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
    quote = _quote(row)
    why = "other_programme" if evidence_page.foreign(row, "deadline") else unbacked_deadline(quote, _iso(row["deadline"]), read, date_order(row, quote)) if quote else "no_evidence"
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
        if outcome in ("not_deadline", "other_programme"):
            was = _clear(row, read_date(row), now)
            if len(out["examples"]) < EXAMPLES:
                out["examples"].append("  {} | {} -> no deadline ({}) | read {} | {}".format(
                    str(row.get("programme_name") or row.get("title") or "")[:60], was["deadline"],
                    row["date_rejudged"]["why"], row["date_rejudged"]["read_on"], _quote(row)[:120]))
            continue
        if outcome not in ("changed", "reordered"):
            continue
        was = _apply(row, new, read_date(row), now)
        if new[1] < today:
            out["closed"] += 1
        if len(out["examples"]) < EXAMPLES:
            out["examples"].append("  {} | {} -> {}{} | read {} | {}".format(
                str(row.get("programme_name") or row.get("title") or "")[:60], was["deadline"], row["deadline"],
                " (passed)" if new[1] < today else "", row["date_rejudged"]["read_on"], _quote(row)[:120]))
    return out


# --- Closed cycles: the stored last_deadline ------------------------------------------
#
# A closed cycle's deadline (``last_deadline``, on a closed row or an upcoming next-cycle
# row) was parsed once and is kept; ``cycles`` and the next-cycle prediction are built on
# it. Older rules sometimes stored the cycle's OPENING ("Applications open. March 5, 2026.
# Applications close. April 30, 2026." stored as 2026-03-05). ``rejudge_last_deadlines``
# re-reads the row's own ``official_evidence.last_deadline`` quote as of the read date:
#   unchanged      the quote still backs the stored date (no explicit rule rejects it);
#   opening_added  it backs it, and states the applicant opening of that same window: the
#                  opening is kept as the cycle's (``last_opening_date`` + its quote);
#   changed        every mention of the stored day is labelled an opening or event, and the
#                  quote's deadline cue labels exactly one later date, before the read: that
#                  date is the cycle's deadline and the stored date, when it opens that same
#                  window, its opening;
#   not_deadline   no deadline backs it: the date is dropped (with its ``cycles`` entry); an
#                  upcoming next-cycle row rested on it, so it needs confirmation (recheck_due,
#                  ``deadline_unbacked``); a closed row stays closed;
#   unparsed       anything else (left as it is).
LAST_OUTCOMES = ("unchanged", "opening_added", "changed", "not_deadline", "unparsed")
_LAST_SKIPS = ("not_parsed", "verified", "listing", "state", "no_last_deadline", "no_quote", "no_read_date")
MAX_WINDOW_DAYS = 300


def _last_quote(row: Dict) -> Tuple[str, Optional[str]]:
    item = (row.get("official_evidence") or {}).get("last_deadline")
    if not isinstance(item, dict):
        return "", None
    return str(item.get("quote") or "").strip(), item.get("url")


def last_skip_reason(row: Dict) -> Optional[str]:
    """Why ``row``'s ``last_deadline`` is out of scope (None: it is re-judged)."""
    if row.get("record_type") != "programme" or row.get("source_mechanism") != PARSED_MECHANISM:
        return "not_parsed"
    if row.get("verification_basis"):
        return "verified"
    if row.get("listing_id"):
        return "listing"
    if lifecycle.is_predicted(row) or lifecycle.state(row) not in (lifecycle.UPCOMING, lifecycle.CLOSED) \
            or _iso(row.get("deadline")):
        return "state"
    if not _iso(row.get("last_deadline")):
        return "no_last_deadline"
    if not _last_quote(row)[0]:
        return "no_quote"
    if read_date(row) is None:
        return "no_read_date"
    return None


def _opening_window(w: Dict) -> bool:
    """A window from a stated applicant opening to its deadline."""
    return (w["start"] < w["end"] and not w.get("opening_only")
            and bool(w.get("opening_paired") or w.get("basis") == "application_window")
            and (w["end"] - w["start"]).days <= MAX_WINDOW_DAYS)


def judge_last(row: Dict) -> Tuple[str, Optional[Tuple[date, date]]]:
    """(outcome, (opening or None, deadline) or None) for an in-scope row (``LAST_OUTCOMES``)."""
    stored, read = _iso(row["last_deadline"]), read_date(row)
    quote = _last_quote(row)[0]
    windows = detect_applicant_windows(quote, read)
    if not unbacked_deadline(quote, stored, read):
        if _iso(row.get("last_opening_date")):
            return "unchanged", None
        same = {(w["start"], w["end"]) for w in windows if _opening_window(w)
                and (w["end"].month, w["end"].day) == (stored.month, stored.day)}
        if len(same) == 1:
            start = next(iter(same))[0]
            return "opening_added", (stored - (next(iter(same))[1] - start), stored)
        return "unchanged", None
    # The deadline-cued windows, plus a window the stored day opens ("September 2, 2026: Call
    # for applications opens. November 4, 2026: Application deadline").
    same_md = lambda d: (d.month, d.day) == (stored.month, stored.day)  # noqa: E731
    cued = {(w["start"], w["end"]) for w in windows if not w.get("opening_only")
            and (w.get("deadline_cue") or (_opening_window(w) and same_md(w["start"])))}
    if len({end for _, end in cued}) == 1:
        start, end = min(cued)
        if stored < end < read:
            opening = stored if same_md(start) and _opening_window(
                {"start": stored, "end": end, "opening_paired": True}) else None
            return "changed", (opening, end)
        if end >= read and lifecycle.state(row) == lifecycle.CLOSED:
            return "unparsed", None
    if any(w["start"] < w["end"] and (w["end"].month, w["end"].day) == (stored.month, stored.day) for w in windows):
        return "unparsed", None  # the day still ends a window
    return "not_deadline", None


def _drop_cycle(row: Dict, day: str) -> None:
    if isinstance(row.get("cycles"), list):
        row["cycles"] = [c for c in row["cycles"] if not (isinstance(c, dict) and c.get("deadline") == day)]


def _stale_hint(row: Dict, day: str) -> None:
    """A "Last deadline <day>; next cycle expected around ..." hint built on the dropped date."""
    if str(row.get("next_cycle_hint") or "").startswith("Last deadline %s" % day):
        row["next_cycle_hint"] = None


def _apply_last(row: Dict, outcome: str, new: Optional[Tuple[Optional[date], date]], read: date, now: str) -> Dict:
    was = {k: row.get(k) for k in ("last_deadline", "last_opening_date", "next_cycle_hint")}
    old = str(row["last_deadline"])[:10]
    quote, url = _last_quote(row)
    evidence = row.setdefault("official_evidence", {})
    if outcome == "opening_added":
        row["last_opening_date"] = new[0].isoformat()
        evidence["last_opening_date"] = {"quote": quote, "url": url}
        return was
    _drop_cycle(row, old)
    _stale_hint(row, old)
    row["last_opening_date"] = None
    evidence.pop("last_opening_date", None)
    if outcome == "changed":
        opening, end = new
        row["last_deadline"] = end.isoformat()
        if opening:
            row["last_opening_date"] = opening.isoformat()
            evidence["last_opening_date"] = {"quote": quote, "url": url}
        row["date_rejudged"] = {"at": now, "read_on": read.isoformat(), "was": was}
        return was
    row["last_deadline"] = None
    row["date_rejudged"] = {"at": now, "read_on": read.isoformat(), "was": was,
                            "why": unbacked_deadline(quote, _iso(old), read) or "no_deadline"}
    if lifecycle.state(row) == lifecycle.UPCOMING:
        lifecycle.transition(row, lifecycle.NEEDS_CONFIRMATION, now, reason=UNBACKED_REASON)
    return was


def rejudge_last_deadlines(rows: Iterable[Dict], today: date, now: str) -> Dict:
    """Re-judge every in-scope row's ``last_deadline`` (see above). Returns counts: ``checked``,
    one per ``LAST_OUTCOMES``, ``recheck_due`` (upcoming rows that now need confirmation),
    ``skipped`` {reason: n} and ``examples`` (at most ``EXAMPLES`` lines)."""
    out: Dict = {"checked": 0, "recheck_due": 0, **{k: 0 for k in LAST_OUTCOMES}, "skipped": {}, "examples": []}
    for row in rows:
        why = last_skip_reason(row)
        if why:
            out["skipped"][why] = out["skipped"].get(why, 0) + 1
            continue
        out["checked"] += 1
        outcome, new = judge_last(row)
        out[outcome] += 1
        if outcome in ("unchanged", "unparsed"):
            continue
        upcoming = lifecycle.state(row) == lifecycle.UPCOMING
        was = _apply_last(row, outcome, new, read_date(row), now)
        if outcome == "not_deadline" and upcoming:
            out["recheck_due"] += 1
        if outcome != "opening_added" and len(out["examples"]) < EXAMPLES:
            out["examples"].append("  {} | last {} -> {} (opens {}) | {}".format(
                str(row.get("programme_name") or row.get("title") or "")[:60], was["last_deadline"],
                row.get("last_deadline"), row.get("last_opening_date"), _last_quote(row)[0][:120]))
    return out


def last_summary_line(category: str, stats: Dict) -> str:
    head = "rejudge_last_deadlines category={} checked={} {} recheck_due={}".format(
        category, stats["checked"], " ".join("{}={}".format(k, stats[k]) for k in LAST_OUTCOMES), stats["recheck_due"])
    skipped = " ".join("{}={}".format(k, stats["skipped"][k]) for k in _LAST_SKIPS if stats["skipped"].get(k))
    return "\n".join([head + (" skipped: " + skipped if skipped else "")] + stats["examples"])


def summary_line(category: str, stats: Dict) -> str:
    """``rejudge_dates category=… checked= changed= closed= unchanged= …`` plus examples."""
    head = ("rejudge_dates category={} checked={} changed={} reordered={} closed={} not_deadline={} unchanged={} "
            "page_year={} unparsed={} later={} other_programme={}").format(
        category, stats["checked"], stats["changed"], stats["reordered"], stats["closed"], stats["not_deadline"],
        stats["unchanged"], stats["page_year"], stats["unparsed"], stats["later"], stats["other_programme"])
    skipped = " ".join("{}={}".format(k, stats["skipped"][k]) for k in _SKIPS if stats["skipped"].get(k))
    return "\n".join([head + (" skipped: " + skipped if skipped else "")] + stats["examples"])


# --- A close stored as the opening ----------------------------------------------
# "Applications are now open and will close on 25 January 2027": a single day was read as the
# day applications open, so the row was served with no deadline (often as upcoming).
# ``rejudge_openings`` (finalize, no fetch) re-reads the row's own quote; the day its
# deadline cue labels moves to ``deadline``. Only the stored day itself ever moves.


def opening_is_close(row: Dict) -> Optional[Dict]:
    """The deadline window the row's own quote gives for its stored opening day, else None."""
    opening, read = _iso(row.get("opening_date")), read_date(row)
    if (row.get("record_type") != "programme" or row.get("source_mechanism") != PARSED_MECHANISM or row.get("verification_basis")
            or row.get("listing_id") or lifecycle.is_closed(row) or lifecycle.is_predicted(row)
            or not opening or read is None or _iso(row.get("deadline"))):
        return None
    quote = _quote(row)
    windows = detect_applicant_windows(quote, read, opening.year, date_order(row, quote)) if quote else []
    closes = [w for w in windows if w.get("deadline_cue") and w["start"] == w["end"] == opening]
    others = [w for w in windows if not w.get("deadline_cue") and w["start"] <= opening <= w["end"]]
    return closes[0] if closes and not others else None


def rejudge_openings(rows: Iterable[Dict], today: date, now: str) -> Dict:
    """Move a close stored as the opening to the deadline. Returns {"moved": n, "examples": [...]}."""
    out: Dict = {"moved": 0, "examples": []}
    for row in rows:
        window = opening_is_close(row)
        if not window:
            continue
        read = read_date(row)
        was = {k: row.get(k) for k in ("deadline", "opening_date", "programme_status")}
        row["deadline"], row["opening_date"] = window["end"].isoformat(), None
        row["deadline_basis"], row["opens_quote_dated"] = "applicant_deadline", False
        (row.get("official_evidence") or {}).pop("opening_date", None)
        if row.get("programme_status") == "opening_soon":
            status = classify_status(_quote(row), [window], read, True, row.get("application_url"))
            row["programme_status"] = status if status in ("open", "rolling") else "opening_soon"
        row["date_rejudged"] = {"at": now, "read_on": read.isoformat(), "was": was, "why": "opening_is_close"}
        out["moved"] += 1
        if len(out["examples"]) < EXAMPLES:
            out["examples"].append("  {} | opens {} -> closes {} | {}".format(
                str(row.get("programme_name") or "")[:60], was["opening_date"], row["deadline"], _quote(row)[:120]))
    return out


def openings_summary_line(category: str, stats: Dict) -> str:
    return "\n".join(["rejudge_openings category={} moved={}".format(category, stats["moved"])] + stats["examples"])


# --- Stated next openings in stored status quotes -------------------------------
# A page states its next opening as a month and year ("Applications will open in January
# 2027"). A page is not re-read every run, so a row read before ``detect_stated_opening``
# existed keeps serving as open. ``rejudge_stated_openings`` (finalize, before
# ``lifecycle.reconcile``, no fetch) re-reads the row's own official status quote
# (``official_evidence.programme_status`` / ``status``, the sentence the read or hand record
# chose) with that detector as of the run date and stores what it finds as the row's
# ``opens_pattern`` (a year-bound statement wins over a recurring one, as at read time).
# The consequences are the normal ones: ``lifecycle`` serves the row as upcoming until that
# month and ``core.cycles`` gives it expected_opens. Live and closed programme rows only (an
# pending (listed / recheck_due) row's quote is not confirmed; a predicted row keeps its stored prediction);
# never an aggregator quote. Nothing is removed: a statement whose month has passed stays as
# history and no longer counts (``lifecycle.stated_opening`` is then in the past).
STATED_QUOTE_KEYS = ("programme_status", "status")
STATED_OUTCOMES = ("set", "unchanged", "none")


def _status_quote(row: Dict) -> Tuple[str, Optional[str]]:
    evidence = row.get("official_evidence") or {}
    for key in STATED_QUOTE_KEYS:
        item = evidence.get(key)
        if isinstance(item, dict) and str(item.get("quote") or "").strip():
            url = item.get("url") or row.get("official_url")
            if isinstance(url, str) and url.startswith("http") and not aggregators.is_aggregator_url(url):
                return str(item["quote"]), url
    return "", None


def rejudge_stated_openings(rows: Iterable[Dict], today: date) -> Dict:
    """Set ``opens_pattern`` from a stated next opening in the row's own official status quote
    (see above). Returns counts per ``STATED_OUTCOMES``, ``skipped`` and ``examples``."""
    out: Dict = {**{k: 0 for k in STATED_OUTCOMES}, "skipped": 0, "examples": []}
    for row in rows:
        if (row.get("record_type") != "programme" or lifecycle.is_predicted(row)
                or lifecycle.is_pending(row)):
            out["skipped"] += 1
            continue
        quote, url = _status_quote(row)
        found = detect_stated_opening(quote, url, today) if quote else None
        if not found:
            out["none"] += 1
            continue
        if row.get("opens_pattern") == found:
            out["unchanged"] += 1
            continue
        row["opens_pattern"] = found
        out["set"] += 1
        if len(out["examples"]) < EXAMPLES:
            out["examples"].append("  {} | opens {}-{:02d} | {}".format(
                str(row.get("programme_name") or row.get("title") or "")[:60], found["year"], found["month"],
                found["quote"][:120]))
    return out


def stated_summary_line(category: str, stats: Dict) -> str:
    head = "rejudge_stated_openings category={} {} skipped={}".format(
        category, " ".join("{}={}".format(k, stats[k]) for k in STATED_OUTCOMES), stats["skipped"])
    return "\n".join([head] + stats["examples"])
