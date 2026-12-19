"""Which serving store each database lives on: Cloudflare D1 or Turso.

The serving databases keep their D1 names (``xlake-jobs``, ``xlake-scholarships``, ...)
on both stores. A database moves to Turso when it is named in ``XLAKE_TURSO_DBS``:

    XLAKE_TURSO_DBS=""                         every DB on D1 (the default)
    XLAKE_TURSO_DBS="xlake-scholarships,jobs"  these two on Turso, the rest on D1
    XLAKE_TURSO_DBS="all"                      every movable DB on Turso
    XLAKE_TURSO_DBS="none"                     every DB on D1 (a dispatch input can force it)

Names may be given with or without the ``xlake-`` prefix, and ``_`` or ``-`` (``open_source``
= ``xlake-open-source``). An unknown name is an error, never ignored: a typo must not leave
a DB silently on D1. ``PINNED_D1`` (xlake-community: the write ledger, the API key and
office tables) never moves; naming it is an error, ``all`` leaves it out.

Turso budgets: its free plan allows 10M rows written a month (~330k a day) against D1's
100k a day, and it bills rows written the same way (core.d1_write_cost holds for both).
A sync's per-run budget for a pool on Turso is its D1 budget times
``TURSO_BUDGET_MULTIPLIER`` (default 3: the ~94k/day of D1 budgets becomes ~282k under
the 300k Turso daily cap, core.write_ledger). Pure: no I/O; env read only when asked.
"""
from __future__ import annotations

import os
from typing import FrozenSet, Iterable, Optional

D1, TURSO = "d1", "turso"
BACKENDS = (D1, TURSO)

TURSO_DBS_ENV = "XLAKE_TURSO_DBS"
TURSO_TOKEN_ENV = "TURSO_TOKEN"
MULTIPLIER_ENV = "TURSO_BUDGET_MULTIPLIER"
DEFAULT_MULTIPLIER = 3.0
# The committed list (engine/config/turso_dbs.txt); a non-blank XLAKE_TURSO_DBS overrides it.
CONFIG_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "turso_dbs.txt")

# The serving DB titles (pipeline.export_d1.DB_NAMES as titles). Kept here so this module
# stays import-free; tests check it matches export_d1.
SERVING_DBS = ("xlake-jobs", "xlake-internships", "xlake-fellowships", "xlake-scholarships",
               "xlake-grants", "xlake-research", "xlake-hackathons", "xlake-open-source",
               "xlake-startup", "xlake-community")
PINNED_D1 = frozenset({"xlake-community"})  # write ledger, API keys, offices: D1 only


class ConfigError(ValueError):
    """XLAKE_TURSO_DBS names something that cannot move, or Turso has no token."""


def title(name: str) -> str:
    """``jobs`` / ``open_source`` / ``xlake-open-source`` -> ``xlake-open-source``."""
    n = name.strip().lower().replace("_", "-")
    return n if n.startswith("xlake-") else "xlake-" + n


def parse_turso_dbs(raw: Optional[str], known: Iterable[str] = SERVING_DBS) -> FrozenSet[str]:
    """The DB titles ``XLAKE_TURSO_DBS`` sends to Turso (see the module doc)."""
    known = tuple(known)
    words = [w.strip() for w in (raw or "").replace(" ", ",").split(",") if w.strip()]
    if not words or [w.lower() for w in words] == ["none"]:
        return frozenset()
    if [w.lower() for w in words] == ["all"]:
        return frozenset(t for t in known if t not in PINNED_D1)
    out = set()
    for w in words:
        t = title(w)
        if w.lower() in ("all", "none"):
            raise ConfigError("%s: 'all' / 'none' must stand alone, got %r" % (TURSO_DBS_ENV, raw))
        if t in PINNED_D1:
            raise ConfigError("%s: %s stays on D1 (write ledger, API keys)" % (TURSO_DBS_ENV, t))
        if t not in known:
            raise ConfigError("%s: unknown database %r (known: %s)" % (TURSO_DBS_ENV, w, ", ".join(known)))
        out.add(t)
    return frozenset(out)


def read_config(path: str = CONFIG_FILE) -> str:
    """The committed DB list as one comma string ("" when the file is missing): comments
    (#) and blank lines dropped."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = [ln.split("#", 1)[0].strip() for ln in f]
    except FileNotFoundError:
        return ""
    return ",".join(ln for ln in lines if ln)


def configured(env_value: Optional[str], path: str = CONFIG_FILE) -> str:
    """What decides the Turso DBs: a non-blank ``XLAKE_TURSO_DBS`` (repo variable or a
    workflow input, ``none`` included) wins; blank means the committed file."""
    return env_value.strip() if env_value and env_value.strip() else read_config(path)


def of(client, db: str) -> str:
    """The backend ``client`` sends ``db`` to: a routing client says; any other is D1."""
    backend = getattr(client, "backend", None)
    return backend(db) if callable(backend) else D1


def multiplier_from_env(default: float = DEFAULT_MULTIPLIER) -> float:
    """TURSO_BUDGET_MULTIPLIER when it is a positive number, else ``default``."""
    try:
        v = float((os.environ.get(MULTIPLIER_ENV) or "").strip())
    except ValueError:
        return default
    return v if v > 0 else default


def scale_budget(per_run: int, backend: str, multiplier: Optional[float] = None,
                 turso: int = 0) -> int:
    """A per-run write budget (set in D1 rows written) for a pool on ``backend``. On Turso an
    explicit ``turso`` budget (> 0, in Turso rows written) is used as given, never scaled and
    independent of the multiplier; 0 means none given: ``per_run`` x the multiplier."""
    if backend != TURSO:
        return per_run
    if turso and turso > 0 and per_run > 0:  # per_run 0 freezes the pool on either store
        return int(turso)
    m = multiplier_from_env() if multiplier is None else multiplier
    return int(per_run * m)
