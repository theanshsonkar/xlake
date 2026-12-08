"""Per-cycle date history for recurring programmes (pure, no I/O).

``record`` keeps ``row["cycles"]``: up to 10 ``{opens, deadline, first_seen}``
entries sorted by deadline and deduped by deadline. ``predict_next`` guesses the
next cycle one year after the latest past one (only when spacing is ~annual).

``settle_predictions`` (run at finalize, by the run clock, no fetches) serves a
CLOSED recurring programme as a predicted next cycle (lifecycle CYCLE_PREDICTED:
closed -> upcoming, lifecycle_basis predicted) when there is official evidence:

  cycle_history       at least two past cycles about a year apart, read from the
                      official page, with a quote (``basis: annual``)
  official_statement  an explicit recurring opening or deadline statement quoted
                      from the official page (``opens_pattern`` / ``deadline_pattern``,
                      ``basis: pattern``)

A past cycle may come from an archived copy of the row's own official page
(``ARCHIVED_SOURCE``, added by ``pipeline/archive_cycles``): it counts as a past
cycle like any other, and the prediction records how many did
(``cycles_archived``) so the served text can say so. An archived page never sets
current status or deadline.

The prediction is stored as ``row["cycle_prediction"]`` = {status, basis,
expected_opens, expected_opens_precision, expected_deadline, cycles_seen,
evidence {quote, url}, based_on, predicted_on, expires_after}. It is served only
while its expected opening (expected_opens, else expected_deadline - 30 days) is
after the run date and at most PREDICT_HORIZON_DAYS ahead. It expires
(PREDICTION_EXPIRED -> closed) PREDICTION_GRACE_DAYS after that opening, or when
the expected deadline passes, without a page showing it live; an expired or
withdrawn prediction is not made again until a newer past cycle is seen. A read
of the official page overrides it (SEEN_OPEN / SEEN_CLOSED in the collectors); a
page still closed after the expected opening expires it.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Dict, List, Optional

from core import aggregators, lifecycle

MAX_CYCLES = 10
MIN_CYCLE_DAYS = 330  # consecutive yearly deadlines are 330-400 days apart
PREDICT_HORIZON_DAYS = 395  # ~13 months: a next cycle further away is not served
PREDICTION_GRACE_DAYS = 30  # served this long after the expected opening, unseen
# Closed reasons after which a next cycle may be predicted: the cycle ended by its
# deadline or a read said closed. Never after removal, a duplicate or an expired guess.
PREDICTABLE_REASONS = (None, "unknown", "deadline_passed", "closed_deadline_passed")
BASIS_NAMES = {"annual": "cycle_history", "pattern": "official_statement"}
PROGRAMME_TYPES = ("programme", "hackathon")
ARCHIVED_SOURCE = "archived_official_page"  # a past cycle read from an archived copy of the official page
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]


def _iso(v) -> Optional[str]:
    if isinstance(v, str) and _ISO.match(v.strip()[:10]) and len(v.strip()) >= 10:
        s = v.strip()[:10]
        try:
            date.fromisoformat(s)
        except ValueError:
            return None
        return s
    return None


def _first_iso(row: dict, *keys) -> Optional[str]:
    for k in keys:
        d = _iso(row.get(k))
        if d:
            return d
    return None


def is_programme_like(row: dict) -> bool:
    return row.get("record_type") in PROGRAMME_TYPES


def merge_cycle(cycles: List[dict], deadline: str, opens: Optional[str], today: str,
                opens_quote: Optional[str] = None, opens_url: Optional[str] = None) -> None:
    extra = {}
    if opens and opens_quote:
        extra = {"opens_quote": opens_quote[:200], "opens_url": opens_url}
    for c in cycles:
        if c.get("deadline") == deadline:
            if not c.get("opens") and opens:
                c["opens"] = opens
                c.update(extra)
            elif opens and c.get("opens") == opens and not c.get("opens_quote"):
                c.update(extra)
            if today < (c.get("first_seen") or today):
                c["first_seen"] = today
            return
    cycles.append({"opens": opens, "deadline": deadline, "first_seen": today, **extra})


def record(row: dict, today, extra_deadlines=()) -> bool:
    """Update ``row['cycles']`` from the row's dates. Returns True if changed.
    ``extra_deadlines``: additional past-cycle ISO deadlines (used by backfill)."""
    if not is_programme_like(row):
        return False
    t = today.isoformat() if isinstance(today, date) else str(today)[:10]
    old = row.get("cycles")
    cycles = [dict(c) for c in old if isinstance(c, dict) and _iso(c.get("deadline"))] \
        if isinstance(old, list) else []
    opens = _first_iso(row, "opening_date", "opens", "registration_start")
    dl = _first_iso(row, "deadline", "registration_deadline")
    if dl:
        ev = (row.get("official_evidence") or {}).get("opening_date") or {}
        merge_cycle(cycles, dl, opens, t, ev.get("quote"), ev.get("url"))
    for key in ("last_deadline",):
        ld = _iso(row.get(key))
        if ld:
            merge_cycle(cycles, ld, None, t)
    for ld in extra_deadlines:
        if _iso(ld):
            merge_cycle(cycles, ld, None, t)
    cycles.sort(key=lambda c: c["deadline"])
    cycles = cycles[-MAX_CYCLES:]
    if cycles == old or (not cycles and old is None):
        return False
    row["cycles"] = cycles
    return True


def _shift(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # Feb 29
        return d.replace(year=d.year + years, day=28)


def _today(today) -> date:
    return today if isinstance(today, date) else date.fromisoformat(str(today)[:10])


def _pattern_opens(pattern, td: date):
    """Next occurrence after ``td`` of an explicit recurring opening statement
    (``opens_pattern``); never derived from past opening dates."""
    if not isinstance(pattern, dict) or not isinstance(pattern.get("month"), int) \
            or not 1 <= pattern["month"] <= 12:
        return None, None
    day = pattern.get("day") if isinstance(pattern.get("day"), int) else None
    for year in (td.year, td.year + 1):
        try:
            d = date(year, pattern["month"], day or 1)
        except ValueError:
            d = date(year, pattern["month"], 28)
        if d > td:
            return d.isoformat(), None if day else "month"
    return None, None


def _pattern_deadline(pattern, td: date) -> Optional[str]:
    """Next occurrence after ``td`` of an explicit recurring deadline statement
    (``deadline_pattern``); a month-only statement means the end of that month."""
    if not isinstance(pattern, dict) or not isinstance(pattern.get("month"), int) \
            or not 1 <= pattern["month"] <= 12:
        return None
    day = pattern.get("day") if isinstance(pattern.get("day"), int) else None
    for year in (td.year, td.year + 1):
        if day:
            try:
                d = date(year, pattern["month"], day)
            except ValueError:
                d = date(year, pattern["month"], 28)
        else:
            nxt = date(year + (pattern["month"] == 12), pattern["month"] % 12 + 1, 1)
            d = nxt - timedelta(days=1)
        if d > td:
            return d.isoformat()
    return None


def predict_next(row: dict, today) -> Optional[dict]:
    pred = _predict_cycles(row, today)
    if pred or row.get("record_type") != "programme":
        return pred
    # An explicit official recurring statement works without cycle history:
    # an opening statement first, else a deadline statement.
    td = _today(today)
    cur = _first_iso(row, "deadline", "registration_deadline")
    eo, prec = _pattern_opens(row.get("opens_pattern"), td)
    # One cycle a year: the next deadline is at least MIN_CYCLE_DAYS after the last one
    # seen ("closes in December" read on 8 December, after the 29 November deadline, is
    # next December, not this one).
    past = past_deadlines(row, td)
    after = max(td, date.fromisoformat(past[-1]) + timedelta(days=MIN_CYCLE_DAYS - 1)) if past else td
    ed = None if eo else _pattern_deadline(row.get("deadline_pattern"), after)
    if not (eo or ed) or (cur and date.fromisoformat(cur) >= td):
        return None
    return {"expected_opens": eo, "expected_opens_precision": prec, "expected_deadline": ed,
            "basis": "pattern", "cycles_seen": 0}


def _predict_cycles(row: dict, today) -> Optional[dict]:
    td = _today(today)
    cycles = row.get("cycles")
    if not isinstance(cycles, list):
        return None
    past = sorted((c for c in cycles if isinstance(c, dict) and _iso(c.get("deadline"))
                   and date.fromisoformat(c["deadline"]) < td), key=lambda c: c["deadline"])
    if not past:
        return None
    cur = _first_iso(row, "deadline", "registration_deadline")
    if cur and date.fromisoformat(cur) >= td:
        return None
    # Facts, not guesses: predict only for a programme the crawler already judged
    # recurring (upcoming), or one we have seen close at least twice a year apart.
    # Hackathons are often one-off events, so they keep history but get no guess.
    if row.get("record_type") != "programme":
        return None
    dls = [date.fromisoformat(c["deadline"]) for c in past]
    for a, b in zip(dls, dls[1:]):
        if not 330 <= (b - a).days <= 400:
            return None
    # A predicted upcoming row is not a crawler verdict: it never vouches for itself.
    if len(past) < 2 and (lifecycle.state(row) != lifecycle.UPCOMING or lifecycle.is_predicted(row)):
        return None
    last = past[-1]
    base = dls[-1]
    n = 1
    while _shift(base, n) < td:
        n += 1
    expected_opens, precision = _pattern_opens(row.get("opens_pattern"), td)
    expected_deadline = _shift(base, n)
    if not expected_opens and _iso(last.get("opens")) and last.get("opens_quote"):
        # The last cycle's quote-dated opening, moved by the same number of years.
        eo = _shift(date.fromisoformat(last["opens"]), n)
        if eo < expected_deadline:
            expected_opens, precision = eo.isoformat(), "month"
    return {
        "expected_opens": expected_opens,
        "expected_opens_precision": precision,
        "expected_deadline": expected_deadline.isoformat(),
        "basis": "annual",
        "cycles_seen": len(past),
    }


def next_cycle_text(pred: Optional[dict]) -> Optional[str]:
    if not pred:
        return None
    n = pred.get("cycles_seen") or 0
    if not n and pred.get("expected_opens"):
        return "Opens around %s each year (official page)" % _MONTHS[date.fromisoformat(pred["expected_opens"]).month - 1]
    if not n and pred.get("expected_deadline"):
        return "Closes around %s each year (official page)" % _MONTHS[date.fromisoformat(pred["expected_deadline"]).month - 1]
    lead = "Usually" if n >= 2 else "Last cycle suggests it"
    if pred.get("expected_opens"):
        d = date.fromisoformat(pred["expected_opens"])
        return "%s opens around %s (based on %d past cycle%s)" % (
            lead, _MONTHS[d.month - 1], n, "" if n == 1 else "s")
    if pred.get("expected_deadline"):
        d = date.fromisoformat(pred["expected_deadline"])
        return "%s closes around %d %s (based on %d past cycle%s)" % (
            lead, d.day, _MONTHS[d.month - 1], n, "" if n == 1 else "s")
    return None


def apply_prediction(row: dict, today) -> bool:
    """Set/remove expected_* and fill an empty next_cycle_hint. True if a prediction exists.
    A predicted row carries its stored prediction (never a recomputed one)."""
    if lifecycle.is_predicted(row):
        pred = row["cycle_prediction"]
    else:
        pred = predict_next(row, today) if lifecycle.state(row) in (lifecycle.UPCOMING, lifecycle.CLOSED) else None
    if pred:
        row["expected_opens"] = pred["expected_opens"]
        row.pop("expected_opens_precision", None)
        if pred.get("expected_opens_precision"):
            row["expected_opens_precision"] = pred["expected_opens_precision"]
        row["expected_deadline"] = pred["expected_deadline"]
        if not row.get("next_cycle_hint"):
            row["next_cycle_hint"] = next_cycle_text(pred)
        return True
    row.pop("expected_opens", None)
    row.pop("expected_opens_precision", None)
    row.pop("expected_deadline", None)
    return False


def _expected_date(row: dict) -> Optional[date]:
    opens = _iso(row.get("expected_opens"))
    if opens:
        return date.fromisoformat(opens)
    dl = _iso(row.get("expected_deadline"))
    return date.fromisoformat(dl) - timedelta(days=30) if dl else None


def overdue(row: dict, today, grace_days: int = 30) -> bool:
    """A recurring programme predicted to reopen, but not seen open grace_days after."""
    if row.get("record_type") != "programme" or lifecycle.state(row) not in (lifecycle.UPCOMING, lifecycle.CLOSED):
        return False
    exp = _expected_date(row)
    if exp is None:
        return False
    td = _today(today)
    if (td - exp).days <= grace_days:
        return False
    cur = _first_iso(row, "deadline", "registration_deadline")
    return not (cur and date.fromisoformat(cur) >= td)


def overdue_list(rows: List[dict], today) -> list:
    out = [(r.get("programme_name") or r.get("title"), r.get("official_url"),
            _expected_date(r).isoformat()) for r in rows if overdue(r, today)]
    return sorted(out, key=lambda t: t[2])


def finalize(rows: List[dict], today, now: Optional[str] = None) -> Dict[str, int]:
    have = changed = predicted = 0
    for r in rows:
        if record(r, today):
            changed += 1
    nc = settle_predictions(rows, today, now)
    for r in rows:
        if apply_prediction(r, today):
            predicted += 1
        if r.get("cycles"):
            have += 1
    od = 0
    lines: List[str] = []
    try:
        for r in rows:
            if overdue(r, today):
                r["overdue"] = True
            else:
                r.pop("overdue", None)
        lst = overdue_list(rows, today)
        od = len(lst)
        lines = ["overdue: %s (expected %s) %s" % (n, d, u) for n, u, d in lst[:10]]
    except Exception as e:  # never fail finalize on an alert
        lines = ["WARNING: overdue check failed: %s" % e]
    return {"rows_with_history": have, "changed": changed, "predicted": predicted,
            "overdue": od, "overdue_lines": lines, "next_cycle": nc}


# --- Served next-cycle predictions (closed -> upcoming) -----------------------

def _anchor(pred: dict) -> Optional[date]:
    """The expected opening: expected_opens, else expected_deadline - 30 days."""
    return lifecycle.prediction_anchor(pred)


def _expires_after(pred: dict) -> Optional[date]:
    a = _anchor(pred)
    if a is None:
        return None
    end = a + timedelta(days=PREDICTION_GRACE_DAYS)
    dl = _iso(pred.get("expected_deadline"))
    return min(end, date.fromisoformat(dl)) if dl else end


def _last_past_deadline(row: dict, td: date) -> Optional[str]:
    past = [c["deadline"] for c in (row.get("cycles") or [])
            if isinstance(c, dict) and _iso(c.get("deadline")) and c["deadline"] < td.isoformat()]
    return max(past) if past else None


def _official(url) -> bool:
    return isinstance(url, str) and url.startswith("http") and not aggregators.is_aggregator_url(url)


def eligible(row: dict) -> bool:
    """A row whose next cycle may be predicted at all: a programme on an official
    page, not withheld, a duplicate or stated discontinued."""
    return (row.get("record_type") == "programme" and _official(row.get("official_url"))
            and not lifecycle.withheld(row) and row.get("is_duplicate") is not True
            and not row.get("discontinued"))


def _evidence(row: dict, pred: dict) -> Optional[dict]:
    """{quote, url} from the official page behind the prediction, or None."""
    if pred.get("basis") == "pattern":
        key = "opens_pattern" if pred.get("expected_opens") else "deadline_pattern"
        pat = row.get(key) if isinstance(row.get(key), dict) else {}
        q, u = pat.get("quote"), pat.get("url")
        return {"quote": str(q)[:300], "url": u} if q and _official(u) else None
    td_cycles = [c for c in (row.get("cycles") or []) if isinstance(c, dict)]
    for c in reversed(td_cycles):
        if c.get("opens_quote") and _official(c.get("opens_url")):
            return {"quote": str(c["opens_quote"])[:300], "url": c["opens_url"]}
    ev = row.get("official_evidence") if isinstance(row.get("official_evidence"), dict) else {}
    for key in ("last_deadline", "deadline", "programme_status"):
        item = ev.get(key)
        if isinstance(item, dict) and item.get("quote") and _official(item.get("url") or row.get("official_url")):
            return {"quote": str(item["quote"])[:300], "url": item.get("url") or row.get("official_url")}
    return None


def past_deadlines(row: dict, today) -> List[str]:
    """Sorted distinct past ISO deadlines the row records: its cycles plus its own
    deadline / last_deadline (what ``record`` would keep)."""
    td = _today(today).isoformat()
    out = {c["deadline"] for c in (row.get("cycles") or []) if isinstance(c, dict) and _iso(c.get("deadline"))}
    out.update(d for d in (_iso(row.get(k)) for k in ("deadline", "registration_deadline", "last_deadline")) if d)
    return sorted(d for d in out if d < td)


def is_archived(cycle) -> bool:
    return isinstance(cycle, dict) and (cycle.get("evidence") or {}).get("source") == ARCHIVED_SOURCE


def add_archived_cycle(row: dict, deadline: str, evidence: dict, today) -> bool:
    """Add a past cycle read from an archived copy of the official page (history only:
    never the row's deadline or status). ``evidence`` = {quote, url (capture),
    original_url, captured_at}. False when the row already has that deadline."""
    if not _iso(deadline) or not is_programme_like(row):
        return False
    t = _today(today).isoformat()
    cycles = [c for c in row.get("cycles") or [] if isinstance(c, dict)]
    for k in ("deadline", "registration_deadline", "last_deadline"):  # as record() would keep them
        d = _iso(row.get(k))
        if d and not any(c.get("deadline") == d for c in cycles):
            cycles.append({"opens": None, "deadline": d, "first_seen": t})
    if any(c.get("deadline") == deadline for c in cycles):
        return False
    ev = {"quote": str(evidence.get("quote") or "")[:300], "url": evidence.get("url"),
          "original_url": evidence.get("original_url"), "captured_at": evidence.get("captured_at"),
          "source": ARCHIVED_SOURCE}
    cycles.append({"opens": None, "deadline": deadline, "first_seen": t, "evidence": ev})
    cycles.sort(key=lambda c: c["deadline"])
    row["cycles"] = cycles[-MAX_CYCLES:]
    return True


def _history_gate(row: dict, td: date) -> Optional[str]:
    """Why the cycle history alone does not support a prediction (None: it does)."""
    past = sorted(c["deadline"] for c in (row.get("cycles") or [])
                  if isinstance(c, dict) and _iso(c.get("deadline")) and c["deadline"] < td.isoformat())
    if not past:
        return "no_history"
    if len(past) < 2:
        return "one_cycle"
    dls = [date.fromisoformat(d) for d in past]
    if any(not 330 <= (b - a).days <= 400 for a, b in zip(dls, dls[1:])):
        return "history_spacing"
    return None


def judge(row: dict, today) -> tuple:
    """(prediction, None) for a CLOSED row that may be served as a predicted next
    cycle, else (None, the first gate that fails). Gates in order: aggregator,
    withheld, duplicate, discontinued, deadline_ahead, no_history / one_cycle /
    history_spacing (when there is no official statement either), no_quote,
    opening_past, beyond_horizon."""
    td = _today(today)
    if row.get("record_type") != "programme":
        return None, "not_programme"
    if not _official(row.get("official_url")):
        return None, "aggregator"
    if lifecycle.withheld(row):
        return None, "withheld"
    if row.get("is_duplicate") is True:
        return None, "duplicate"
    if row.get("discontinued"):
        return None, "discontinued"
    cur = _first_iso(row, "deadline", "registration_deadline")
    if cur and cur >= td.isoformat():
        return None, "deadline_ahead"
    pred = predict_next(row, td)
    if not pred:
        return None, _history_gate(row, td) or "no_prediction"
    evidence = _evidence(row, pred)
    if not evidence:
        return None, "no_quote"
    anchor = _anchor(pred)
    if anchor is None or anchor <= td:
        return None, "opening_past"
    if anchor > td + timedelta(days=PREDICT_HORIZON_DAYS):
        return None, "beyond_horizon"
    out = {"status": lifecycle.PREDICTED, "basis": BASIS_NAMES[pred["basis"]],
           "expected_opens": pred.get("expected_opens"), "expected_deadline": pred.get("expected_deadline"),
           "cycles_seen": pred.get("cycles_seen") or 0, "evidence": evidence,
           "based_on": _last_past_deadline(row, td), "predicted_on": td.isoformat()}
    archived = [c["evidence"] for c in (row.get("cycles") or [])
                if is_archived(c) and _iso(c.get("deadline")) and c["deadline"] < td.isoformat()] \
        if pred.get("basis") == "annual" else []
    if archived:
        out["cycles_archived"] = len(archived)
        out["archive_evidence"] = [{k: e.get(k) for k in ("quote", "url", "original_url", "captured_at")}
                                   for e in archived]
    if pred.get("expected_opens_precision"):
        out["expected_opens_precision"] = pred["expected_opens_precision"]
    out["expires_after"] = _expires_after(out).isoformat()
    return out, None


def build_prediction(row: dict, today) -> Optional[dict]:
    """The prediction a CLOSED row may be served with, or None (see ``judge``)."""
    return judge(row, today)[0]


def _move_past_deadline(row: dict, td: date) -> None:
    """The closed cycle's deadline is history: it becomes last_deadline."""
    for key in ("deadline", "registration_deadline"):
        d = _iso(row.get(key))
        if d and d < td.isoformat():
            if not _iso(row.get("last_deadline")) or row["last_deadline"][:10] < d:
                row["last_deadline"] = d
            row[key] = None


def predicted_history(row: dict, today) -> bool:
    """A predicted (upcoming) row never carries a past deadline: a passed ``deadline`` /
    ``registration_deadline`` on it is the closed cycle's, so it moves to
    ``last_deadline``. Every path that writes dates onto a predicted row (a hand record,
    a read, this module) ends with this rule, so the served row does not depend on
    which ran last. Returns True when a date moved."""
    if not lifecycle.is_predicted(row):
        return False
    td = _today(today)
    before = (row.get("deadline"), row.get("registration_deadline"))
    _move_past_deadline(row, td)
    return before != (row.get("deadline"), row.get("registration_deadline"))


def _end(row: dict, status: str, now: str, reason: str) -> None:
    """Mark the stored prediction ended; a predicted row is closed (a closed one stays)."""
    pred = row.get("cycle_prediction")
    if isinstance(pred, dict):
        pred["status"] = status
    lifecycle.transition(row, lifecycle.PREDICTION_EXPIRED, now, reason=reason)


def settle_prediction(row: dict, today, now: Optional[str] = None) -> tuple:
    """Settle one row's served prediction. Returns (outcome, why): outcome is
    "predicted" (closed -> upcoming now), "kept" (still predicted), "expired" /
    "withdrawn" (ended) or None; ``why`` is, for a closed row left closed, the
    first gate that failed (``judge`` gates, ``reason_not_predictable:<reason>``,
    ``expired_before``), else None."""
    td = _today(today)
    now = now or td.isoformat()
    pred = row.get("cycle_prediction") if isinstance(row.get("cycle_prediction"), dict) else None
    if lifecycle.is_predicted(row):
        exp = _iso((pred or {}).get("expires_after"))
        if not exp or td > date.fromisoformat(exp):
            _end(row, "expired", now, "prediction_expired")
            return "expired", None
        if not eligible(row):
            _end(row, "withdrawn", now, "prediction_withdrawn")
            return "withdrawn", None
        predicted_history(row, td)
        return "kept", None
    if not lifecycle.has_verdict(row) or lifecycle.state(row) != lifecycle.CLOSED:
        if pred and pred.get("status") == lifecycle.PREDICTED:
            row.pop("cycle_prediction")  # a read showed it live (or unverified): moot
        return None, None
    if pred and pred.get("status") == lifecycle.PREDICTED:
        # A read closed the predicted row (SEEN_CLOSED, WITHDRAWN, HIDDEN ...). Still
        # closed on or after the expected opening: the prediction was wrong.
        anchor = _anchor(pred)
        if anchor is not None and anchor <= td:
            _end(row, "expired", now, "prediction_expired")
            return "expired", None
        row.pop("cycle_prediction")  # closed before the expected opening: re-judged below
        pred = None
    if pred:  # expired or withdrawn: not again until a newer past cycle is seen
        last = _last_past_deadline(row, td)
        if not (last and (not pred.get("based_on") or last > pred["based_on"])):
            return None, "expired_before"
    if lifecycle.reason(row) not in PREDICTABLE_REASONS:
        return None, "reason_not_predictable:%s" % lifecycle.reason(row)
    new, why = judge(row, td)
    if not new:
        return None, why
    row["cycle_prediction"] = new
    _move_past_deadline(row, td)
    lifecycle.transition(row, lifecycle.CYCLE_PREDICTED, now)
    return "predicted", None


def settle_predictions(rows: List[dict], today, now: Optional[str] = None) -> Dict:
    """``settle_prediction`` for every programme row; counts per outcome plus
    ``upcoming`` (rows in the predicted upcoming state after this run) and
    ``why_not`` (closed rows left closed, per first failing gate)."""
    out = {"predicted": 0, "kept": 0, "expired": 0, "withdrawn": 0, "upcoming": 0}
    why_not: Dict[str, int] = {}
    for r in rows:
        if r.get("record_type") != "programme":
            continue
        res, why = settle_prediction(r, today, now)
        if res:
            out[res] += 1
        if why:
            why_not[why] = why_not.get(why, 0) + 1
        if lifecycle.is_predicted(r):
            out["upcoming"] += 1
    out["why_not"] = why_not
    return out


def why_not_text(why_not: Dict[str, int], top: int = 6) -> str:
    """``gate=n`` for the most common gates, most first."""
    items = sorted(why_not.items(), key=lambda kv: (-kv[1], kv[0]))
    return " ".join("%s=%d" % kv for kv in items[:top]) or "none"


def prediction_text(row: dict) -> Optional[str]:
    """Served next_cycle text of a predicted row, labelled as a prediction."""
    pred = row.get("cycle_prediction") if lifecycle.is_predicted(row) else None
    if not pred:
        return None
    when = pred.get("expected_opens")
    if when:
        d = date.fromisoformat(when)
        what = "opens around %s %d" % (_MONTHS[d.month - 1], d.year)
    else:
        d = date.fromisoformat(pred["expected_deadline"])
        what = "closes around %s %d" % (_MONTHS[d.month - 1], d.year)
    n = pred.get("cycles_seen") or 0
    k = pred.get("cycles_archived") or 0
    if pred.get("basis") == "official_statement":
        why = "official page states the yearly cycle"
    elif k:
        why = "based on %d past cycles (%s from an archived copy of the official page)" % (
            n, "one" if k == 1 else "%d" % k)
    else:
        why = "based on %d past cycles" % n
    return "Predicted: next cycle %s (%s)" % (what, why)
