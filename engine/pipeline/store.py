"""The serving-store client every sync, preview and check uses: D1 or Turso per database.

``RoutingClient`` has the ``sync_d1.Client`` interface (``query(db, sql, params) ->
(rows, rows_written)``, ``rows_read``) and sends each database to the backend
core.backends chose for it (``XLAKE_TURSO_DBS``). ``backend(db)`` says which, so budgets
and ledger keys follow the store a DB is on.

``client_from_env()`` builds it from the environment:

    CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID   the D1 client (and the write ledger)
    TURSO_TOKEN                                   the Turso group token
    TURSO_PACE_MS                                 gap between Turso requests (pipeline.turso)
    XLAKE_TURSO_DBS                               DBs on Turso (core.backends); blank = config/turso_dbs.txt

A DB named in ``XLAKE_TURSO_DBS`` without ``TURSO_TOKEN`` is a ``backends.ConfigError``:
never a silent fall back to D1. A query to a backend with no client raises ``D1Error``
(so a ledger read degrades to ``unavailable``, a sync read aborts the leg's sync).
"""
from __future__ import annotations

import os
import sys
from typing import FrozenSet, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import backends  # noqa: E402
from pipeline import sync_d1, turso  # noqa: E402


class RoutingClient:
    def __init__(self, d1=None, turso_client=None, turso_dbs: FrozenSet[str] = frozenset()):
        if turso_dbs and turso_client is None:
            raise backends.ConfigError("%s names %s but %s is not set"
                                       % (backends.TURSO_DBS_ENV, ", ".join(sorted(turso_dbs)),
                                          backends.TURSO_TOKEN_ENV))
        self.d1, self.turso, self.turso_dbs = d1, turso_client, frozenset(turso_dbs)

    def backend(self, db: str) -> str:
        return backends.TURSO if db in self.turso_dbs else backends.D1

    def _client(self, db: str):
        c = self.turso if self.backend(db) == backends.TURSO else self.d1
        if c is None:
            raise sync_d1.D1Error("no %s client for %s (token not set)" % (self.backend(db), db))
        return c

    def query(self, db: str, sql: str, params: Optional[list] = None) -> Tuple[List[dict], int]:
        return self._client(db).query(db, sql, params)

    @property
    def rows_read(self) -> int:
        return sum(getattr(c, "rows_read", 0) for c in (self.d1, self.turso) if c is not None)

    @property
    def paced_s(self) -> float:
        """Seconds the Turso client waited between requests (pipeline.turso pacing)."""
        return getattr(self.turso, "paced_s", 0.0) if self.turso is not None else 0.0

    def describe(self) -> str:
        """One log line: which DBs go to Turso (never a token)."""
        out = "store: turso=%s d1=%s" % (",".join(sorted(self.turso_dbs)) or "none",
                                         "yes" if self.d1 is not None else "no client")
        if self.turso is not None:
            out += " turso_pace_ms=%d" % self.turso.pace_ms
        return out


def client_from_env(env=None) -> Optional[RoutingClient]:
    """The routing client, or None when no backend has a token. Raises
    ``backends.ConfigError`` when XLAKE_TURSO_DBS is invalid or names DBs without TURSO_TOKEN."""
    env = os.environ if env is None else env
    if not env.get("CLOUDFLARE_API_TOKEN") and not env.get(backends.TURSO_TOKEN_ENV):
        return None  # offline (tests, local runs): no store at all, whatever the config names
    turso_dbs = backends.parse_turso_dbs(backends.configured(env.get(backends.TURSO_DBS_ENV)))
    d1_token = sync_d1.clean_token(env.get("CLOUDFLARE_API_TOKEN", ""))
    turso_token = turso.clean_token(env.get(backends.TURSO_TOKEN_ENV, "")) if turso_dbs else ""
    if turso_dbs and not turso_token:
        raise backends.ConfigError("%s names %s but %s is not set (or not usable)"
                                   % (backends.TURSO_DBS_ENV, ", ".join(sorted(turso_dbs)),
                                      backends.TURSO_TOKEN_ENV))
    d1 = sync_d1.Client(d1_token, env.get("CLOUDFLARE_ACCOUNT_ID", "")) if d1_token else None
    tc = turso.TursoClient(turso_token, pace_ms=turso.pace_from_env(env)) if turso_token else None
    if d1 is None and tc is None:
        return None
    return RoutingClient(d1, tc, turso_dbs)
