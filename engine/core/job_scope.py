"""Which jobs above entry level are served: one rollout setting, ``config/job_levels.json``.

    {"levels": [], "new_rows_per_day": 0}                                  off (the default)
    {"levels": ["mid", "senior", "lead_staff"], "new_rows_per_day": 2000}

``levels``: the levels (``core.roles.LEVELS``, mid and above) a job that is otherwise withheld
as senior may be served with. Empty: none is, and the sweep keeps no senior title. Intern and
entry jobs, internships and programmes never depend on this setting.
``families`` (optional): the tech families (``core.roles.TECH_FAMILIES``) such a job may be in; left
out, all of them. It narrows the jobs above only: early-career jobs keep every tech family.
``new_rows_per_day``: most such jobs newly added to the serving DB per UTC day, over all sweep
legs (``pipeline.sync_d1``). It only delays inserts: it never removes, retires or closes a row.

A job served this way must name a tech family in its own title ("Senior Engineer", "other" and
non-tech families are not served) and have a level read from its title or its stated
experience. Level itself is decided in one place, ``core.roles.level_of``.

Pure apart from reading the config once.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
from typing import FrozenSet, Iterator, NamedTuple, Optional

from core import roles

CONFIG_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config",
                           "job_levels.json")
ALLOWED = ("mid",) + roles.SENIOR_LEVELS
# Words that make a title another line of work even when it also names a tech family.
_OTHER_WORK = re.compile(r"\b(?:pre[\s-]?sales|operator|construction|business\s+development)\b", re.I)


class Rollout(NamedTuple):
    levels: FrozenSet[str] = frozenset()
    new_rows_per_day: int = 0
    families: FrozenSet[str] = roles.TECH_FAMILIES


OFF = Rollout()
_current: Optional[Rollout] = None


class ConfigError(ValueError):
    pass


def parse(data: dict) -> Rollout:
    levels = data.get("levels", [])
    per_day = data.get("new_rows_per_day", 0)
    if not isinstance(levels, list) or set(levels) - set(ALLOWED):
        raise ConfigError("job_levels: levels must be a list out of %s, got %r" % (", ".join(ALLOWED), levels))
    families = data.get("families", sorted(roles.TECH_FAMILIES))
    if not isinstance(families, list) or not families or set(families) - roles.TECH_FAMILIES:
        raise ConfigError("job_levels: families must be a list of tech families, got %r" % (families,))
    if not isinstance(per_day, int) or isinstance(per_day, bool) or per_day < 0:
        raise ConfigError("job_levels: new_rows_per_day must be a whole number >= 0, got %r" % per_day)
    return Rollout(frozenset(levels), per_day, frozenset(families))


def load(path: str = CONFIG_FILE) -> Rollout:
    """The committed setting; a missing file is off, a bad one is an error."""
    try:
        with open(path, encoding="utf-8") as fh:
            return parse(json.load(fh))
    except FileNotFoundError:
        return OFF


def current() -> Rollout:
    global _current
    if _current is None:
        _current = load()
    return _current


@contextlib.contextmanager
def using(rollout: Rollout) -> Iterator[Rollout]:
    """Run a block under ``rollout`` (tests, measurements)."""
    global _current
    before, _current = _current, rollout
    try:
        yield rollout
    finally:
        _current = before


def _served(title: str, level: Optional[str]) -> bool:
    return (level in current().levels and roles.named_family(title) in current().families
            and not _OTHER_WORK.search(title))


def admits_title(title: str, employment_type: Optional[str] = None) -> bool:
    """Should the sweep keep this senior title? Decided on the title alone."""
    if not current().levels:
        return False
    return _served(title, roles.level_of(title, employment_type=employment_type))


def admits(row: dict) -> bool:
    """Is this rollout job (``publish_supabase.rollout_job``) served? The bare sweep verdict
    "senior" is not a level: it takes title words, a grade or stated years."""
    if not current().levels:
        return False
    title = row.get("title") or ""
    stated, years = roles.required_years(row.get("description"))
    return _served(title, roles.level_of(
        title, employment_type=row.get("employment_type"),
        experience_min=years if stated and years is not None else row.get("experience_min"),
        board_level=row.get("level")))
