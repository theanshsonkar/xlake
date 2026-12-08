"""Which evidence owns a listing row's dates and status (pure, no I/O).

An official listing row (``categories/official_listings``: one page, many schemes) and a
hand-verification record (``data/operations/*_verifications.json``) can describe the same
scheme. They are ONE row: the listing's row. Its name, organiser and scheme link always come
from the listing; facts the listing does not state (eligibility, funding, requirements ...)
come from the record. Dates and status come from whichever evidence is newer. That choice is
one explicit field on the row, ``date_source``:

  listing      the listing's last good read is the newest evidence. The record is kept,
               superseded for dates (an expired or flagged record changes nothing here).
  hand_record  the record was verified after the listing's last good read: its dates and
               status stand until a newer good read. When the record is expired or flagged
               the row is "check the source" (needs_confirmation), as for any hand record.

A listing row without a record carries ``listing`` from its first read. A hand record not
linked to a listing row has no ``date_source``.

Events (``judge`` picks one per run; ``transition`` writes the state):

  listing_newer    a good listing read (stamped ``listing_read_at``) is newer than the
                   record's ``verified_at``. A tie goes to the listing (read daily, dated to
                   the second); a record without ``verified_at`` is older than any read.
  record_newer     the record was verified after the last good listing read.

Truth rule: only a GOOD read stamps ``listing_read_at`` (a failed, partial, blocked or
not-due read writes nothing), so a failed read can never produce ``listing_newer``.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Optional

FIELD = "date_source"
LISTING, HAND_RECORD = "listing", "hand_record"
STATES = (LISTING, HAND_RECORD)

LISTING_NEWER, RECORD_NEWER = "listing_newer", "record_newer"
EVENTS = (LISTING_NEWER, RECORD_NEWER)

# Fields only the newer evidence may set on a linked row (with their evidence keys).
DATE_FIELDS = ("programme_status", "opening_date", "deadline")
DATE_EVIDENCE_KEYS = ("status", "programme_status", "opening_date", "deadline")
# Fields that identify the listing's row: a linked record never replaces them.
IDENTITY_FIELDS = ("official_url", "organizer", "title")


def _table() -> Dict[tuple, str]:
    t = {}
    for s in (None,) + STATES:
        t[(s, LISTING_NEWER)] = LISTING
        t[(s, RECORD_NEWER)] = HAND_RECORD
    return t


TRANSITIONS: Dict[tuple, str] = _table()


def when(value) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def judge(listing_read_at, verified_at) -> str:
    """The event for this run: which evidence is newer (see module docstring)."""
    read, verified = when(listing_read_at), when(verified_at)
    if verified is None:
        return LISTING_NEWER
    if read is None or verified > read:
        return RECORD_NEWER
    return LISTING_NEWER


def state(row: Dict) -> Optional[str]:
    value = row.get(FIELD)
    return value if value in STATES else None


def transition(row: Dict, event: str) -> str:
    """Apply ``event`` to the row's ``date_source`` and return the new state."""
    if event not in EVENTS:
        raise ValueError("unknown date_source event: {!r}".format(event))
    new = TRANSITIONS[(state(row), event)]
    row[FIELD] = new
    return new


def record_owns_dates(row: Dict) -> bool:
    return state(row) == HAND_RECORD
