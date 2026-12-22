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
                      ``basis: pattern``), or a stated one-time next opening ("will open
                      in June 2027": ``opens_pattern`` with a ``year``; the prediction
                      carries ``opens_stated_year`` and is never rolled to another year)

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
from core.opportunity_text import (curated_opening, detect_deadline_pattern, detect_opens_pattern, detect_recurrence,
                                   detect_stated_opening, stops_recurring)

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


MAX_WINDOW_DAYS = 300  # an opening is at most this long before the deadline it pairs with


def last_opening(row: dict):
    """(opening, quote, url) of the closed cycle whose deadline is ``last_deadline``: the
    applicant opening the official page states for that deadline (``last_opening_date``
    with its quote ``official_evidence.last_opening_date``), else (None, None, None)."""
    lo, ld = _iso(row.get("last_opening_date")), _iso(row.get("last_deadline"))
    ev = (row.get("official_evidence") or {}).get("last_opening_date")
    ev = ev if isinstance(ev, dict) else {}
    if not (lo and ld and ev.get("quote") and _official(ev.get("url"))):
        return None, None, None
    if not 0 < (date.fromisoformat(ld) - date.fromisoformat(lo)).days <= MAX_WINDOW_DAYS:
        return None, None, None
    return lo, ev["quote"], ev["url"]


def is_programme_like(row: dict) -> bool:
    return row.get("record_type") in PROGRAMME_TYPES


def merge_cycle(cycles: List[dict], deadline: str, opens: Optional[str], today: str,
                opens_quote: Optional[str] = None, opens_url: Optional[str] = None) -> None:
    if opens and str(opens)[:10] == str(deadline)[:10]:
        opens = None  # one parsed date written to both fields is no opening of that cycle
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
    ld = _iso(row.get("last_deadline"))
    if ld:
        lo, lq, lu = last_opening(row)
        merge_cycle(cycles, ld, lo, t, lq, lu)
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


def stated_year(pattern) -> Optional[int]:
    """The year a year-bound opening statement names ("will open in June 2027"), else None
    (a recurring statement, or none)."""
    return pattern["year"] if lifecycle.stated_opening(pattern) else None


def _pattern_opens(pattern, td: date):
    """Next occurrence after ``td`` of an official opening statement (``opens_pattern``);
    never derived from past opening dates. A year-bound statement ("will open in June
    2027") gives that one opening while it is still ahead and is never rolled to another
    year; a recurring one gives its next occurrence."""
    if not isinstance(pattern, dict) or not isinstance(pattern.get("month"), int) \
            or not 1 <= pattern["month"] <= 12:
        return None, None
    day = pattern.get("day") if isinstance(pattern.get("day"), int) else None
    if pattern.get("year") is not None:
        once = lifecycle.stated_opening(pattern)
        if once and once > td:
            return once.isoformat(), None if day else "month"
        return None, None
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
    ed = _pattern_deadline(row.get("deadline_pattern"), after)
    if eo and ed and not 0 < (date.fromisoformat(ed) - date.fromisoformat(eo)).days <= MAX_WINDOW_DAYS:
        ed = None  # both statements, but not one window: the opening statement leads
    if not (eo or ed) or (cur and date.fromisoformat(cur) >= td):
        return None
    pat = row.get("opens_pattern") if eo else None
    ev = {"quote": str(pat.get("quote") or "")[:300], "url": pat.get("url")} if pat else None
    out = {"expected_opens": eo, "expected_opens_precision": prec, "expected_deadline": ed,
           "opens_evidence": ev, "basis": "pattern", "cycles_seen": 0}
    if stated_year(pat):
        out["opens_stated_year"] = pat["year"]
    return out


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
    if len(past) < 2 and (lifecycle.state(row) != lifecycle.UPCOMING or lifecycle.is_predicted(row)) \
            and (row.get("deadline_pattern") or not stated_recurrence(row, td)):
        return None  # a stated yearly deadline leads over one past cycle
    base = dls[-1]
    n = 1
    while _shift(base, n) < td:
        n += 1
    expected_deadline = _shift(base, n)
    opening = expected_opening(row, expected_deadline, td)
    out = {
        "expected_opens": opening["date"] if opening else None,
        "expected_opens_precision": opening["precision"] if opening else None,
        "opens_evidence": opening["evidence"] if opening else None,
        "expected_deadline": expected_deadline.isoformat(),
        "basis": "annual",
        "cycles_seen": len(past),
    }
    if opening and opening.get("stated_year"):
        out["opens_stated_year"] = opening["stated_year"]
    return out


# "annually / each year / every year / once a year" next to an application word on the
# official page: recurring evidence (DECISIONS: next-cycle predictions).
_RECUR = re.compile(r"\b(?:once\s+a\s+year|every\s+year|each\s+year|annually|yearly)\b", re.I)
_APPLY = re.compile(r"\b(?:applic\w*|apply|nominat\w*|submi\w*|deadline|call\s+for)", re.I)
RECURRING_EVIDENCE = ("cycle_history", "official_statement", "recurring_statement", "recurring_quote")
CURATED_HOLDS_DAYS = 400  # a hand-checked statement needs a fresh check after a year
READ_HOLDS_DAYS = 730  # a sentence on a page two cycles silent is stale text


def stated_recurrence(row: dict, today) -> Optional[dict]:
    """{quote, url} of an official statement that the programme takes applications again
    (every year, or at a stated next opening), else None. ``row["recurrence"]`` is read from
    the programme's page, or curated on its seed with ``checked_on`` (another official page);
    else a quote the row already keeps that says so (``detect_recurrence``). A programme
    stated as ended never has one; an unchecked statement lapses with a silent page."""
    td = _today(today)
    if row.get("discontinued") or any(stops_recurring(q) for q, _ in _official_quotes(row)):
        return None
    stored = row.get("recurrence")
    stored = stored if isinstance(stored, dict) and stored.get("quote") and _official(stored.get("url")) else None
    if stored and stops_recurring(stored["quote"]):
        return None
    checked = _iso(stored.get("checked_on")) if stored else None
    if checked:
        if (td - date.fromisoformat(checked)).days > CURATED_HOLDS_DAYS:
            return None
        return {"quote": str(stored["quote"])[:300], "url": stored["url"]}
    past = past_deadlines(row, td)
    if past and (td - date.fromisoformat(past[-1])).days > READ_HOLDS_DAYS:
        return None
    if stored:
        return {"quote": str(stored["quote"])[:300], "url": stored["url"]}
    for quote, url in _official_quotes(row):
        if detect_recurrence(quote):
            return {"quote": quote[:300], "url": url}
    return None


def attach_recurrence(row: dict, statement: Optional[dict]) -> None:
    """Put a seed's curated statement ({quote, url, checked_on}) on its row, and read the
    month it states, if any, as the row's opening or deadline pattern."""
    if not (isinstance(statement, dict) and statement.get("quote") and _official(statement.get("url"))):
        return
    quote, url = statement["quote"], statement["url"]
    row["recurrence"] = dict(statement)
    opens = curated_opening(quote, url) or detect_opens_pattern(quote, url)
    for key, pattern in (("opens_pattern", opens), ("deadline_pattern", detect_deadline_pattern(quote, url))):
        if pattern:
            row[key] = pattern


def recurring_evidence(row: dict, today) -> Optional[str]:
    """Why the programme is known to recur every year, else None (a single past cycle is
    not evidence): ``cycle_history`` (at least two past deadlines, each 330-400 days
    apart), ``official_statement`` (a quoted recurring opening or deadline statement,
    ``opens_pattern`` / ``deadline_pattern``) or ``recurring_quote`` (an official quote
    the row keeps says annually / each year / every year / once a year about applying)."""
    td = _today(today)
    past = [date.fromisoformat(d) for d in past_deadlines(row, td)]
    if len(past) >= 2 and all(MIN_CYCLE_DAYS <= (b - a).days <= 400 for a, b in zip(past, past[1:])):
        return "cycle_history"
    for key in ("opens_pattern", "deadline_pattern"):
        pat = row.get(key)
        # A year-bound opening ("will open in June 2027") is one cycle's fact, not a yearly one.
        if isinstance(pat, dict) and pat.get("quote") and _official(pat.get("url")) and pat.get("year") is None:
            return "official_statement"
    if row.get("recurrence") and stated_recurrence(row, td):
        return "recurring_statement"
    for quote, url in _official_quotes(row):
        if _RECUR.search(quote) and _APPLY.search(quote):
            return "recurring_quote"
    return None


def _official_quotes(row: dict):
    """(quote, url) pairs from the official page the row keeps (never an aggregator)."""
    ev = row.get("official_evidence") if isinstance(row.get("official_evidence"), dict) else {}
    for item in ev.values():
        if isinstance(item, dict) and isinstance(item.get("quote"), str) \
                and _official(item.get("url") or row.get("official_url")):
            yield item["quote"], item.get("url") or row.get("official_url")
    for c in row.get("cycles") or []:
        if isinstance(c, dict) and isinstance(c.get("opens_quote"), str) and _official(c.get("opens_url")):
            yield c["opens_quote"], c["opens_url"]


def expected_opening(row: dict, expected_deadline: date, today) -> Optional[dict]:
    """The next cycle's expected opening {date, precision, evidence {quote, url}} for a cycle
    expected to close on ``expected_deadline``, or None. Never inferred from dates alone:
      1. an explicit official opening statement (``opens_pattern``), the day when the
         statement gives one, else the month: a recurring one, or one bound to a year
         ("will open in June 2027": ``stated_year`` set, only while that opening is ahead);
      2. the opening an official quote states for the latest past cycle that has one, at the
         same distance before its deadline, month only, and only with recurring evidence
         (``recurring_evidence``). A newer cycle whose opening is known but unquoted wins
         over an older quoted one (nothing is projected).
    The date may already be past (``judge`` then refuses the prediction: opening_past)."""
    td = _today(today)
    eo, prec = _pattern_opens(row.get("opens_pattern"), td)
    if eo:
        pat = row["opens_pattern"]
        if pat.get("quote") and _official(pat.get("url")):
            return {"date": eo, "precision": prec, "evidence": {"quote": str(pat["quote"])[:300], "url": pat["url"]},
                    "stated_year": stated_year(pat)}
    if not recurring_evidence(row, td):
        return None
    opened = [c for c in row.get("cycles") or [] if isinstance(c, dict) and _iso(c.get("opens"))
              and _iso(c.get("deadline")) and c["deadline"] < td.isoformat()]
    if not opened:
        return None
    c = max(opened, key=lambda x: x["deadline"])
    if not (c.get("opens_quote") and _official(c.get("opens_url"))):
        return None
    lead = (date.fromisoformat(c["deadline"]) - date.fromisoformat(c["opens"])).days
    if not 0 < lead <= MAX_WINDOW_DAYS:
        return None
    d = expected_deadline - timedelta(days=lead)
    return {"date": d.isoformat(), "precision": "month",
            "evidence": {"quote": str(c["opens_quote"])[:300], "url": c["opens_url"]}}


def next_cycle_text(pred: Optional[dict]) -> Optional[str]:
    if not pred:
        return None
    n = pred.get("cycles_seen") or 0
    if undated(pred):
        # No date to give: the page's own sentence says the most ("will reopen in late 2027").
        quote = str((pred.get("evidence") or {}).get("quote") or "").strip()
        return 'Runs again. Official page: "%s"' % quote if 0 < len(quote) <= 160 else "Runs again (official page)"
    if pred.get("opens_stated_year") and pred.get("expected_opens"):
        # One stated opening, not a yearly cycle.
        d = date.fromisoformat(pred["expected_opens"])
        return "Opens %s %d (official page)" % (_MONTHS[d.month - 1], d.year)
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


def undated(pred: Optional[dict]) -> bool:
    """A stored prediction resting on a recurrence statement alone: no expected date."""
    return bool(pred) and pred.get("basis") == BASIS_NAMES["pattern"] \
        and not pred.get("expected_opens") and not pred.get("expected_deadline")


def apply_prediction(row: dict, today) -> bool:
    """Set/remove expected_* and fill an empty next_cycle_hint. True if a prediction exists.
    A predicted row carries its stored prediction (never a recomputed one)."""
    if lifecycle.is_predicted(row):
        pred = row["cycle_prediction"]
    else:
        pred = predict_next(row, today) if lifecycle.state(row) in (lifecycle.UPCOMING, lifecycle.CLOSED) else None
    row.pop("expected_opens_precision", None)
    row.pop("expected_opens_evidence", None)
    if pred:
        row["expected_opens"] = pred["expected_opens"]
        if pred.get("expected_opens_precision"):
            row["expected_opens_precision"] = pred["expected_opens_precision"]
        if pred.get("expected_opens"):
            # The official quote behind the expected opening (lake only; never served alone).
            row["expected_opens_evidence"] = pred.get("opens_evidence") or pred.get("evidence")
        row["expected_deadline"] = pred["expected_deadline"]
        if not row.get("next_cycle_hint"):
            row["next_cycle_hint"] = next_cycle_text(pred)
        return True
    row.pop("expected_opens", None)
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


def add_archived_cycle(row: dict, deadline: str, evidence: dict, today, opens: Optional[str] = None) -> bool:
    """Add a past cycle read from an archived copy of the official page (history only:
    never the row's deadline or status). ``evidence`` = {quote, url (capture),
    original_url, captured_at}; ``opens``: the applicant opening the same archived quote
    pairs with that deadline (kept with the quote and capture URL). False when the row
    already has that deadline."""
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
    entry = {"opens": None, "deadline": deadline, "first_seen": t, "evidence": ev}
    if _iso(opens) and opens < deadline and ev["quote"] and ev["url"]:
        entry.update(opens=opens, opens_quote=ev["quote"][:200], opens_url=ev["url"])
    cycles.append(entry)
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
    statement = stated_recurrence(row, td)
    pred = predict_next(row, td)
    why, evidence = None, None
    if not pred:
        why = _history_gate(row, td) or "no_prediction"
    else:
        single = pred["basis"] == "annual" and pred["cycles_seen"] < 2
        evidence = statement if statement and single else _evidence(row, pred)
        anchor = _anchor(pred)
        if not evidence:
            why = "no_quote"
        elif anchor is None or anchor <= td:
            why = "opening_past"
        elif anchor > td + timedelta(days=PREDICT_HORIZON_DAYS):
            why = "beyond_horizon"
    if why:
        if not statement:
            return None, why
        # It runs again, but no date is supported: upcoming with none.
        return {"status": lifecycle.PREDICTED, "basis": BASIS_NAMES["pattern"], "expected_opens": None,
                "expected_deadline": None, "cycles_seen": 0, "evidence": statement,
                "based_on": _last_past_deadline(row, td), "predicted_on": td.isoformat()}, None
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
    if pred.get("expected_opens") and pred.get("opens_evidence"):
        out["opens_evidence"] = pred["opens_evidence"]
    if pred.get("expected_opens") and pred.get("opens_stated_year"):
        out["opens_stated_year"] = pred["opens_stated_year"]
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


def next_cycle_history(row: dict, today) -> bool:
    """An upcoming row (a next cycle ahead) never carries a past deadline: a passed
    ``deadline`` / ``registration_deadline`` is the closed cycle's and moves to
    ``last_deadline``. For a hand record whose official status quote says the programme
    is not open yet but will run again. Returns True when a date moved."""
    td = _today(today)
    before = (row.get("deadline"), row.get("registration_deadline"))
    _move_past_deadline(row, td)
    return before != (row.get("deadline"), row.get("registration_deadline"))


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


def _curated_statement(row: dict, td: date) -> Optional[dict]:
    """The row's hand-checked recurrence statement, while it still holds."""
    stored = row.get("recurrence")
    return stated_recurrence(row, td) if isinstance(stored, dict) and stored.get("checked_on") else None


def statement_holds(pred: Optional[dict], curated: Optional[dict] = None) -> bool:
    """A prediction on an official statement still rests on one under the current rules: its
    quote gives the same month as a recurring opening statement (when it predicts an opening),
    the same month and year as a stated one-time opening (``opens_stated_year``), or the same
    month as a deadline statement (otherwise). Other bases always hold here. A stored
    prediction whose quote no longer passes (a programme start once read as an opening) is
    withdrawn. ``curated``: the row's hand-checked statement while it holds
    (``stated_recurrence``); its own sentence is read as it was when predicted
    (``curated_opening``), so the prediction it gave is not withdrawn on the next run."""
    if not isinstance(pred, dict) or pred.get("basis") != BASIS_NAMES["pattern"] or undated(pred):
        return True  # an undated one is re-checked against the row (settle_prediction)
    ev = pred.get("opens_evidence") or pred.get("evidence") or {}
    quote = str(ev.get("quote") or "")
    when = _iso(pred.get("expected_opens")) or _iso(pred.get("expected_deadline"))
    if not quote or not when:
        return False
    when = date.fromisoformat(when)
    if curated and curated.get("quote") == quote and _iso(pred.get("expected_opens")):
        found = curated_opening(quote, ev.get("url"))
        if found and found["month"] == when.month and found.get("year") in (None, when.year):
            return True
    if _iso(pred.get("expected_opens")) and pred.get("opens_stated_year"):
        found = detect_stated_opening(quote, ev.get("url"))
        return bool(found) and (found["year"], found["month"]) == (when.year, when.month)
    found = (detect_opens_pattern if _iso(pred.get("expected_opens")) else detect_deadline_pattern)(quote, ev.get("url"))
    return bool(found) and found["month"] == when.month


def refine_opening(row: dict, today) -> bool:
    """A kept prediction that states only the expected deadline gains the expected opening
    once official evidence for it is seen (``expected_opening``: a recurring opening
    statement, or a quoted past-cycle opening with recurring evidence), when that opening is
    still ahead. The expected deadline, basis and quote stay; the prediction now expires
    ``PREDICTION_GRACE_DAYS`` after the opening (``_expires_after``). Returns True when added."""
    pred = row.get("cycle_prediction") if lifecycle.is_predicted(row) else None
    if not isinstance(pred, dict) or pred.get("expected_opens") or not _iso(pred.get("expected_deadline")):
        return False
    td = _today(today)
    ed = date.fromisoformat(pred["expected_deadline"])
    opening = expected_opening(row, ed, td)
    if not opening or not td < date.fromisoformat(opening["date"]) < ed:
        return False
    pred["expected_opens"] = opening["date"]
    pred.pop("expected_opens_precision", None)
    if opening["precision"]:
        pred["expected_opens_precision"] = opening["precision"]
    pred["opens_evidence"] = opening["evidence"]
    pred.pop("opens_stated_year", None)
    if opening.get("stated_year"):
        pred["opens_stated_year"] = opening["stated_year"]
    pred["opens_refined_on"] = td.isoformat()
    pred["expires_after"] = _expires_after(pred).isoformat()
    return True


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
        if undated(pred):
            if not stated_recurrence(row, td):
                _end(row, "withdrawn", now, "prediction_withdrawn")
                return "withdrawn", None
        elif not exp or td > date.fromisoformat(exp):
            _end(row, "expired", now, "prediction_expired")
            return "expired", None
        if not eligible(row) or not statement_holds(pred, _curated_statement(row, td)):
            _end(row, "withdrawn", now, "prediction_withdrawn")
            return "withdrawn", None
        predicted_history(row, td)
        refine_opening(row, td)
        return "kept", None
    if not lifecycle.has_verdict(row) or lifecycle.state(row) != lifecycle.CLOSED:
        if pred and pred.get("status") == lifecycle.PREDICTED:
            row.pop("cycle_prediction")  # a read showed it live (or listed / recheck_due): moot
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
    if undated(pred):
        return next_cycle_text(pred)
    when = pred.get("expected_opens")
    if when:
        d = date.fromisoformat(when)
        what = ("opens %s %d" if pred.get("opens_stated_year") else "opens around %s %d") % (_MONTHS[d.month - 1], d.year)
    else:
        d = date.fromisoformat(pred["expected_deadline"])
        what = "closes around %s %d" % (_MONTHS[d.month - 1], d.year)
    n = pred.get("cycles_seen") or 0
    k = pred.get("cycles_archived") or 0
    if pred.get("opens_stated_year") and when:
        why = "official page states the next opening"
    elif pred.get("basis") == "official_statement":
        why = "official page states the yearly cycle"
    elif k:
        why = "based on %d past cycles (%s from an archived copy of the official page)" % (
            n, "one" if k == 1 else "%d" % k)
    else:
        why = "based on %d past cycles" % n
    return "Predicted: next cycle %s (%s)" % (what, why)
