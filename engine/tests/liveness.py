"""Test helpers: read a row's liveness the way the engine does (core.lifecycle).

``live(row)``: open or upcoming on a recorded verdict (what ``is_live=True`` meant).
``pending(row)``: unverified, shown as "check the source" (``needs_confirmation``).
``lake(row, today)``: a row given in the legacy flag shape, read as a lake row is
(through ``lifecycle.migrate``), for tests that build rows by hand.
"""
from core import lifecycle


def live(row) -> bool:
    return lifecycle.has_verdict(row) and lifecycle.is_live_state(row)


def pending(row) -> bool:
    return lifecycle.pending_confirmation(row)


def lake(row, today=None):
    """``row`` (legacy flags allowed) as it enters the engine on ``today`` (default: the clock).
    A test with fixed dates passes its own day, or it breaks once those dates pass."""
    return lifecycle.migrate(row, today=today)
