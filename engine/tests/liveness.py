"""Test helpers: read a row's liveness the way the engine does (core.lifecycle).

``live(row)``: open or upcoming on a recorded verdict (what ``is_live=True`` meant).
``pending(row)``: unverified, shown as "check the source" (``needs_confirmation``).
``lake(**flags)``: a row given in the legacy flag shape, read as a lake row is
(through ``lifecycle.migrate``), for tests that build rows by hand.
"""
from core import lifecycle


def live(row) -> bool:
    return lifecycle.has_verdict(row) and lifecycle.is_live_state(row)


def pending(row) -> bool:
    return lifecycle.pending_confirmation(row)


def lake(row):
    """``row`` (legacy flags allowed) as it enters the engine."""
    return lifecycle.migrate(row)
