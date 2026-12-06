"""Per-cycle date history for recurring programmes (pure, no I/O).

``record`` keeps ``row["cycles"]``: up to 10 ``{opens, deadline, first_seen}``
entries sorted by deadline and deduped by deadline. ``predict_next`` guesses the
next cycle one year after the latest past one (only when spacing is ~annual).
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Dict, List, Optional

from core import lifecycle

MAX_CYCLES = 10
PROGRAMME_TYPES = ("programme", "hackathon")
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


def predict_next(row: dict, today) -> Optional[dict]:
    pred = _predict_cycles(row, today)
    if pred or row.get("record_type") != "programme":
        return pred
    # An explicit official recurring statement works without cycle history.
    td = _today(today)
    cur = _first_iso(row, "deadline", "registration_deadline")
    eo, prec = _pattern_opens(row.get("opens_pattern"), td)
    if not eo or (cur and date.fromisoformat(cur) >= td):
        return None
    return {"expected_opens": eo, "expected_opens_precision": prec, "expected_deadline": None,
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
    if len(past) < 2 and lifecycle.state(row) != lifecycle.UPCOMING:
        return None
    last = past[-1]
    base = dls[-1]
    n = 1
    while _shift(base, n) < td:
        n += 1
    expected_opens, precision = _pattern_opens(row.get("opens_pattern"), td)
    return {
        "expected_opens": expected_opens,
        "expected_opens_precision": precision,
        "expected_deadline": _shift(base, n).isoformat(),
        "basis": "annual",
        "cycles_seen": len(past),
    }


def next_cycle_text(pred: Optional[dict]) -> Optional[str]:
    if not pred:
        return None
    n = pred.get("cycles_seen") or 0
    if not n and pred.get("expected_opens"):
        return "Opens around %s each year (official page)" % _MONTHS[date.fromisoformat(pred["expected_opens"]).month - 1]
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
    """Set/remove expected_* and fill an empty next_cycle_hint. True if a prediction exists."""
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


def finalize(rows: List[dict], today) -> Dict[str, int]:
    have = changed = predicted = 0
    for r in rows:
        if record(r, today):
            changed += 1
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
            "overdue": od, "overdue_lines": lines}
