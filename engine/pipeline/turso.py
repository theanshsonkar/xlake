"""Turso (libSQL) HTTP client with the interface of ``sync_d1.Client``.

    query(db, sql, params) -> (rows as dicts, rows_written)    rows_read: running total

One ``query`` is one Hrana v2 pipeline call (``POST <db url>/v2/pipeline``). The engine
sends one statement with bound params (reads, ledger UPSERTs) or a chunk of literal
statements joined by newlines (sync writes, schema). A chunk is split into statements
(``split_sql``: quotes and comments respected) and run as one batch inside a transaction
(BEGIN, each step only if the previous one succeeded, COMMIT, ROLLBACK on failure), so a
chunk is all-or-nothing as it is on D1. ``rows_written`` is what Turso reports per
statement, summed; Turso counts rows written like D1 (core.d1_write_cost).

Errors raise ``TursoError`` (a ``core.store_errors.D1Error``, as ``sync_d1.D1Error`` is, so every existing handler applies and
SQLite messages such as "no such table" / "duplicate column" match the same way).
Retries match D1: up to 3 attempts on HTTP 5xx and network errors (2s, 4s), none on 4xx
or SQL errors.

Pacing: one Turso group serves the public API too, so the client leaves at least
``TURSO_PACE_MS`` (default ``DEFAULT_PACE_MS``; 0 = off) between the end of one request and
the start of the next. A sync's reads and write chunks then come as short bursts with gaps,
and API queries on the same group are not queued behind a long run of engine requests.
Standard library only; ``urlopen``, ``sleep`` and ``clock`` are injectable for tests.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.store_errors import D1Error  # noqa: E402

URL_ENV = "TURSO_URL_TEMPLATE"
# Org theanshsonkar, group xlake, region aws-ap-south-1; databases keep their D1 names.
DEFAULT_URL = "https://{db}-theanshsonkar.aws-ap-south-1.turso.io"
MAX_BODY = 1_000_000  # bytes per HTTP body; engine chunks are ~90 KB (export_d1.MAX_STMT_BYTES)
ATTEMPTS = 3
TIMEOUT = 60
PACE_ENV = "TURSO_PACE_MS"
# A cold 500-row planning page (sync_d1.PAGE) takes roughly half a second on the free
# group, so a 500 ms gap keeps an engine run at about half of the group's time or less.
DEFAULT_PACE_MS = 500


class TursoError(D1Error):
    pass


def pace_from_env(env=None) -> int:
    """``TURSO_PACE_MS`` in milliseconds when it is a non-negative integer, else the default."""
    raw = ((os.environ if env is None else env).get(PACE_ENV) or "").strip()
    try:
        ms = int(raw)
    except ValueError:
        return DEFAULT_PACE_MS
    return ms if ms >= 0 else DEFAULT_PACE_MS


def clean_token(raw: str) -> str:
    """The token in a pasted secret: a Turso token is a JWT (dots included, unlike the
    Cloudflare tokens ``sync_d1.clean_token`` reads). Prefers the value after "Bearer",
    else the first long JWT-like word. Never print it."""
    text = raw or ""
    m = re.search(r"Bearer\s+([A-Za-z0-9_.-]{30,})", text)
    if m:
        return m.group(1)
    for word in re.findall(r"[A-Za-z0-9_.-]{30,}", text):
        return word
    return ""


def split_sql(sql: str) -> List[str]:
    """Statements of an engine-built SQL string, split on ``;`` outside quotes
    ('..' with '' escapes, "..", `..`, [..]) and comments (-- and /* */). Empty
    statements are dropped; each kept statement has no trailing ``;``."""
    out: List[str] = []
    cur: List[str] = []
    i, n = 0, len(sql)
    closing = {"'": "'", '"': '"', "`": "`", "[": "]"}
    while i < n:
        c = sql[i]
        if c in closing:
            end = closing[c]
            j = i + 1
            while j < n:
                if sql[j] == end:
                    if end != "]" and j + 1 < n and sql[j + 1] == end:  # doubled quote
                        j += 2
                        continue
                    break
                j += 1
            cur.append(sql[i:j + 1])
            i = j + 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            cur.append(sql[i:j])
            i = j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            cur.append(sql[i:j])
            i = j
        elif c == ";":
            out.append("".join(cur))
            cur = []
            i += 1
        else:
            cur.append(c)
            i += 1
    out.append("".join(cur))
    return [s.strip() for s in out if _has_code(s)]


def _has_code(stmt: str) -> bool:
    """False for a piece holding only whitespace and comments."""
    s = stmt.strip()
    while s:
        if s.startswith("--"):
            nl = s.find("\n")
            s = "" if nl < 0 else s[nl + 1:].strip()
        elif s.startswith("/*"):
            e = s.find("*/")
            s = "" if e < 0 else s[e + 2:].strip()
        else:
            return True
    return False


def to_arg(v: Any) -> Dict[str, Any]:
    """A Python param as a Hrana typed value."""
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": "1" if v else "0"}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    if isinstance(v, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(v)).decode("ascii")}
    return {"type": "text", "value": str(v)}


def from_value(v: Dict[str, Any]) -> Any:
    """A Hrana typed value as Python (integers come as strings)."""
    t = v.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(v["value"])
    if t == "float":
        return float(v["value"])
    if t == "blob":
        return base64.b64decode(v.get("base64") or "")
    return v.get("value")


def _rows(result: Dict[str, Any]) -> List[dict]:
    names = [c.get("name") for c in result.get("cols") or []]
    return [dict(zip(names, (from_value(x) for x in row))) for row in result.get("rows") or []]


def requests_for(sql: str, params: Optional[list]) -> List[dict]:
    """The pipeline requests for one ``query``: one execute, or one transactional batch."""
    stmts = split_sql(sql)
    if not stmts:
        raise TursoError("empty SQL")
    if len(stmts) == 1:
        stmt: Dict[str, Any] = {"sql": stmts[0]}
        if params:
            stmt["args"] = [to_arg(p) for p in params]
        return [{"type": "execute", "stmt": stmt}, {"type": "close"}]
    if params:
        raise TursoError("bound params with %d statements: one statement per parameterised query" % len(stmts))
    steps: List[dict] = [{"stmt": {"sql": "BEGIN"}}]
    for s in stmts:
        steps.append({"stmt": {"sql": s}, "condition": {"type": "ok", "step": len(steps) - 1}})
    commit = len(steps)
    steps.append({"stmt": {"sql": "COMMIT"}, "condition": {"type": "ok", "step": commit - 1}})
    steps.append({"stmt": {"sql": "ROLLBACK"},
                  "condition": {"type": "not", "cond": {"type": "ok", "step": commit}}})
    return [{"type": "batch", "batch": {"steps": steps}}, {"type": "close"}]


def _message(err: Any) -> str:
    return str((err or {}).get("message") or err or "unknown error")


def parse_response(payload: Dict[str, Any]) -> Tuple[List[dict], int, int]:
    """-> (rows, rows_written, rows_read) of one pipeline response; TursoError on any
    failed request or batch step."""
    rows: List[dict] = []
    written = read = 0
    for res in payload.get("results") or []:
        if res.get("type") == "error":
            raise TursoError(_message(res.get("error")))
        resp = res.get("response") or {}
        if resp.get("type") == "execute":
            results = [resp.get("result") or {}]
        elif resp.get("type") == "batch":
            b = resp.get("result") or {}
            errs = [e for e in b.get("step_errors") or [] if e]
            if errs:
                raise TursoError(_message(errs[0]))
            results = [r for r in b.get("step_results") or [] if r]
        else:
            continue  # close
        for r in results:
            rows.extend(_rows(r))
            written += int(r.get("rows_written") or 0)
            read += int(r.get("rows_read") or 0)
    return rows, written, read


class TursoClient:
    """Turso HTTP client. query() -> (rows, rows_written); see the module doc."""

    def __init__(self, token: str, url_template: Optional[str] = None,
                 urlopen: Callable = urllib.request.urlopen, sleep: Callable[[float], None] = time.sleep,
                 pace_ms: Optional[int] = None, clock: Callable[[], float] = time.monotonic):
        if not token:
            raise TursoError("no Turso token")
        self.token = token
        self.url_template = url_template or os.environ.get(URL_ENV) or DEFAULT_URL
        self._urlopen, self._sleep, self._clock = urlopen, sleep, clock
        self.pace_ms = pace_from_env() if pace_ms is None else max(0, int(pace_ms))
        self._last_end: Optional[float] = None  # clock() when the previous request ended
        self.rows_read = 0
        self.paced_s = 0.0  # total time waited for the pace (not retry backoff)

    def _wait_for_pace(self) -> None:
        if self._last_end is None or not self.pace_ms:
            return
        wait = self.pace_ms / 1000.0 - (self._clock() - self._last_end)
        if wait > 0:
            self._sleep(wait)
            self.paced_s += wait

    def url(self, db: str) -> str:
        return self.url_template.format(db=db).rstrip("/") + "/v2/pipeline"

    def _post(self, url: str, body: dict) -> dict:
        data = json.dumps(body).encode("utf-8")
        if len(data) > MAX_BODY:
            raise TursoError("request body %d bytes > %d: send smaller chunks" % (len(data), MAX_BODY))
        last = ""
        for attempt in range(ATTEMPTS):
            req = urllib.request.Request(url, data=data, method="POST", headers={
                "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            try:
                with self._urlopen(req, timeout=TIMEOUT) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                last = "HTTP %d %s" % (e.code, e.read().decode("utf-8", "replace")[:500])
                if e.code >= 500 and attempt < ATTEMPTS - 1:
                    self._sleep(2 * (attempt + 1))
                    continue
                raise TursoError(last)
            except (urllib.error.URLError, TimeoutError) as e:
                last = "network error: %s" % e
                if attempt < ATTEMPTS - 1:
                    self._sleep(2 * (attempt + 1))
                    continue
                raise TursoError(last)
        raise TursoError(last)

    def query(self, db: str, sql: str, params: Optional[list] = None) -> Tuple[List[dict], int]:
        body = {"requests": requests_for(sql, params)}
        self._wait_for_pace()
        try:
            payload = self._post(self.url(db), body)
        finally:
            self._last_end = self._clock()
        rows, written, read = parse_response(payload)
        self.rows_read += read
        return rows, written
