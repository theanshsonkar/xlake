"""Daily history facts (pure, no I/O): what a board listed, and which facts of a row changed.

Stored privately by ``pipeline.history``; never published. No descriptions, no personal data.

Board record (one per board per run):
  {v, day, at, rev, board, state, company, domain, listed, scopes, roles, why}
  ``state`` is the read state: ``complete``, ``empty`` (a complete read that listed nothing),
  ``partial``, ``failed``, ``deferred`` (selected, not started this run) or ``not_due``.
  ``listed`` and ``roles`` exist only for complete, empty and partial reads, so an unread
  board is never a zero. ``partial`` counts are a lower bound. ``scopes``: for a
  country-filtered read, the countries read completely (only those compare over time).
  ``roles``: [company (aggregator boards only), family, level, country, city, tech, intern, n].

Change record (one per changed field):
  {v, day, at, kind, id, board, field, old, new, old_quote, new_quote, reparse}
  ``reparse``: the official quote is unchanged, so our reading changed, not the source.
"""
from __future__ import annotations

import collections
import re
from typing import Any, Dict, Iterable, List, Optional

from core import jobmeta, lifecycle, retire, roles
from core.read_scope import WHOLE

VERSION = 1
COMPLETE, EMPTY, PARTIAL, FAILED, DEFERRED, NOT_DUE = (
    "complete", "empty", "partial", "failed", "deferred", "not_due")
STATE_RANK = {NOT_DUE: 0, DEFERRED: 1, FAILED: 2, PARTIAL: 3, EMPTY: 4, COMPLETE: 4}
COUNTED = (COMPLETE, EMPTY, PARTIAL)
# Boards that list many companies' postings: the company is the posting's, not the board's.
AGGREGATORS = ("unstop", "zshah101-list")
MAX_TEXT = 300

_EMPTY = (None, "", [], {}, "not_stated", "needs_confirmation")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<![\w$€£₹])\+\d[\d\s().-]{7,}\d|\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b|(?<![\w$€£₹.,:])[6-9]\d{9}\b")


def scrub(value: Any) -> Any:
    """``value`` without email addresses or phone numbers, each string cut to MAX_TEXT."""
    if isinstance(value, str):
        return _PHONE.sub("[removed]", _EMAIL.sub("[removed]", " ".join(value.split())))[:MAX_TEXT]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def read_state(why: Any, result: Any = None, covered: Iterable[str] = ()) -> str:
    """The state of one board read, from the sweep's own outcome of it."""
    if why is not None:  # not read: a refusal is a failure, a spent budget is not
        return FAILED if retire.blocked_label(why) else DEFERRED
    listed, covered = result.count, frozenset(covered)
    whole = WHOLE in covered or bool(result.scopes) and covered == frozenset(result.scopes)
    if whole and not result.error:
        return COMPLETE if listed else EMPTY
    return PARTIAL if listed or covered else FAILED


class Tally:
    """Counts of one sweep run. Its methods never raise: a fault is counted in ``errors``."""

    def __init__(self):
        self.boards: Dict[str, Dict] = {}
        self.counts: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        self.errors: List[str] = []
        self._seen: set = set()
        self._cache: Dict[tuple, Any] = {}

    def _fail(self, where: str, exc: Exception) -> None:
        self.errors.append("{}: {}".format(where, type(exc).__name__))

    def board(self, entry: Dict, why: Any = None, result: Any = None,
              covered: Iterable[str] = (), state: str = None) -> None:
        try:
            key = "{}|{}".format(entry.get("platform"), entry.get("token"))
            state = state or read_state(why, result, covered)
            aggregator = entry.get("platform") in AGGREGATORS
            extra = getattr(result, "extra", None) or {}
            record: Dict[str, Any] = {"board": key, "state": state}
            if not aggregator:
                company = jobmeta.real_company(extra.get("company_display_name") or entry.get("company"))
                if not company and result is not None:
                    company = next((jobmeta.real_company(p.company) for p in result.postings if p.company), None)
                record["company"] = company
                record["domain"] = entry.get("company_domain") or extra.get("company_domain")
            if result is not None and result.scopes is not None:
                record["scopes"] = sorted(s for s in covered if s != WHOLE)
            why = why or getattr(result, "error", None)
            if why:
                record["why"] = str(why)[:80]
            self.boards[key] = record
        except Exception as exc:  # noqa: BLE001 - history never stops a sweep
            self._fail("board", exc)

    def _memo(self, key: tuple, compute):
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]

    def posting(self, entry: Dict, p: Any, verdict: Any, resolution: Any) -> None:
        """Count one posting the board listed, before any filter."""
        try:
            key = "{}|{}".format(entry.get("platform"), entry.get("token"))
            ident = (key, p.job_id or p.url or p.title)
            if ident in self._seen:
                return
            self._seen.add(ident)
            meta = p.meta or {}
            team = meta.get("team")
            family = self._memo(("f", p.title, team), lambda: roles.family_of(p.title, team))
            internship = bool(verdict.is_internship) or meta.get("employment_type") == "internship"
            level_args = (p.title, internship, meta.get("employment_type"), resolution.experience_min,
                          resolution.stage_resolved, meta.get("level"))
            level = self._memo(("l",) + level_args, lambda: roles.level_of(
                p.title, internship=internship, employment_type=level_args[2], experience_min=level_args[3],
                stage=level_args[4], board_level=level_args[5]))
            domain = meta.get("company_domain")

            def place():
                country = roles.job_country({"location": p.location, "url": "", "platform": p.platform,
                                             "company_domain": domain, "location_bucket": verdict.bucket})
                return country, roles.city_of(p.location, country)

            country, city = self._memo(("p", p.location, verdict.bucket, p.platform, domain), place)
            company = None
            if entry.get("platform") in AGGREGATORS:
                company = jobmeta.real_company(p.company)
            self.counts[key][(company, family, level, country, city, verdict.technical, internship)] += 1
        except Exception as exc:  # noqa: BLE001
            self._fail("posting", exc)

    def records(self, day: str, at: str, rev: str = "") -> List[Dict]:
        out = []
        for key in sorted(self.boards):
            record = {"v": VERSION, "day": day, "at": at, "rev": rev, **self.boards[key]}
            if record["state"] in COUNTED:
                counts = self.counts.get(key) or {}
                record["listed"] = sum(counts.values())
                record["roles"] = [list(k) + [n] for k, n in sorted(counts.items(), key=lambda kv: str(kv[0]))]
            if record.get("company"):
                record["company"] = scrub(record["company"])
            record["roles"] = [[scrub(x) for x in row] for row in record["roles"]] if "roles" in record else None
            if record["roles"] is None:
                del record["roles"]
            out.append(record)
        return out


def collapse_day(records: Iterable[Dict]) -> Dict[tuple, Dict]:
    """{(day, board): record}: of several runs on one day, the most complete read (the later
    one among equals), so a run that skipped or failed a board never hides an earlier read."""
    best: Dict[tuple, Dict] = {}
    for r in records:
        key = (r["day"], r["board"])
        old = best.get(key)
        if old is None or (STATE_RANK[r["state"]], r["at"]) >= (STATE_RANK[old["state"]], old["at"]):
            best[key] = r
    return best


# --------------------------------------------------------------------------- #
# Changed facts
# --------------------------------------------------------------------------- #
def _value(v: Any) -> Any:
    if isinstance(v, str):
        v = " ".join(v.split())
    return None if v in _EMPTY else v


def _group(row: Dict, keys) -> Optional[Dict]:
    out = {k: _value(row.get(k)) for k in keys}
    return {k: v for k, v in out.items() if v is not None} or None


def _pay(row: Dict) -> Optional[Dict]:
    # The free text is compared only when no number was read: reformatting is not a pay change.
    numbers = _group(row, ("salary_min", "salary_max", "salary_currency", "salary_interval"))
    if numbers and ("salary_min" in numbers or "salary_max" in numbers):
        return numbers
    return _group(row, ("salary_text",))


_JOB_FIELDS = {
    "title": lambda r: _value(r.get("title")),
    "place": lambda r: _group(r, ("location", "workplace")),
    "level": lambda r: _value(r.get("level")),
    "pay": _pay,
}
# field -> (value, evidence keys)
_PROGRAMME_FIELDS = {
    "deadline": (lambda r: _value(r.get("deadline")) or _value(r.get("registration_deadline")),
                 ("deadline", "registration_deadline")),
    "opens": (lambda r: _value(r.get("opening_date")), ("opening_date",)),
    "amount": (lambda r: _group(r, ("funding", "funding_amount", "funding_amount_usd", "funding_currency",
                                    "prize", "prize_pool_usd")), ("funding", "prize")),
    "status": (lifecycle.state, ("programme_status", "deadline")),
    "eligibility": (lambda r: _value(r.get("eligibility")), ("eligibility",)),
}


def _quote(row: Dict, keys) -> Optional[str]:
    evidence = row.get("official_evidence")
    if not isinstance(evidence, dict):
        return None
    for k in keys:
        item = evidence.get(k)
        if isinstance(item, dict) and item.get("quote"):
            return " ".join(str(item["quote"]).split())
    return None


def _lost_part(old: Any, new: Any) -> bool:
    """True when ``new`` differs from ``old`` in something ``old`` stated (a first fill alone
    overwrites nothing)."""
    if isinstance(old, dict):
        new = new or {}
        return any(new.get(k) != v for k, v in old.items())
    return old is not None and old != new


def _job_changes(old: Dict, new: Dict) -> List[Dict]:
    # The first read of a posting's own page replaces what the list said: our reading, not an edit.
    if any(new.get(k) and not old.get(k) for k in ("page_read", "detail_read", "place_read")):
        return []
    out = []
    for field, get in _JOB_FIELDS.items():
        a, b = get(old), get(new)
        if a != b and b is not None and _lost_part(a, b):
            out.append({"field": field, "old": a, "new": b})
    return out


def _programme_changes(old: Dict, new: Dict) -> List[Dict]:
    reread = str(new.get("last_checked_at") or "") > str(old.get("last_checked_at") or "")
    unsure = lifecycle.state(new) == lifecycle.RECHECK_DUE
    out = []
    for field, (get, keys) in _PROGRAMME_FIELDS.items():
        a, b = get(old), get(new)
        if a == b:
            continue
        if field == "status":
            # recheck_due says how our reads went, not what the programme did.
            if lifecycle.RECHECK_DUE in (a, b):
                continue
        elif b is None and (unsure or not reread):
            continue  # a value that vanished without a fresh read closes nothing
        qa, qb = _quote(old, keys), _quote(new, keys)
        out.append({"field": field, "old": a, "new": b, "old_quote": qa, "new_quote": qb,
                    **({"reparse": True} if qa and qa == qb and field != "status" else {})})
    return out


def _row_key(row: Dict) -> Optional[tuple]:
    kind = row.get("record_type")
    if not kind:
        ident = row.get("job_id") or row.get("url")
        return ("job", row.get("platform"), row.get("token"), ident) if ident else None
    if kind in ("programme", "hackathon"):
        ident = row.get(kind + "_id")
        return (kind, ident) if ident else None
    return None


def changes(old_rows: Iterable[Dict], new_rows: Iterable[Dict], day: str, at: str, id_of) -> List[Dict]:
    """Change records between a shard as restored and as this run leaves it. A job posting
    only while it was live (not closed); a programme or hackathon also when it was closed, so
    a reopening is kept. ``id_of(row)`` gives the served id."""
    before: Dict[tuple, Dict] = {}
    for row in old_rows:
        key = _row_key(row)
        if key and not (key[0] == "job" and lifecycle.is_closed(row)):
            before.setdefault(key, row)
    out, done = [], set()
    for row in new_rows:
        key = _row_key(row)
        old = before.get(key) if key else None
        if old is None or key in done:
            continue
        done.add(key)
        job = key[0] == "job"
        for change in (_job_changes if job else _programme_changes)(old, row):
            out.append({"v": VERSION, "day": day, "at": at, "kind": key[0], "id": id_of(row),
                        **({"board": "{}|{}".format(key[1], key[2])} if job else {}),
                        **{k: scrub(v) for k, v in change.items()}})
    return out
