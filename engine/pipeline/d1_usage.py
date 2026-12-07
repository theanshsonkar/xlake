"""D1 usage: rows read and written per database, and the queries that read the most.

The free plan allows 5M rows read per day for the whole account; when it is used up every D1
read fails until 00:00 UTC (the API goes down). This report shows where the budget goes, from
Cloudflare's GraphQL analytics (which does not count against the D1 read budget). Read-only.

    python3 -m pipeline.d1_usage [--days 2] [--top 15]

Needs CLOUDFLARE_API_TOKEN (with account analytics read) and CLOUDFLARE_ACCOUNT_ID. Writes
markdown to stdout and, when set, $GITHUB_STEP_SUMMARY. Exit 1 when the analytics cannot be read.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import sync_d1  # noqa: E402

GRAPHQL = "https://api.cloudflare.com/client/v4/graphql"
FREE_ROWS_READ_PER_DAY = 5_000_000

QUERY = """
query D1Usage($account: String!, $start: Date!, $end: Date!, $top: Int!) {
  viewer {
    accounts(filter: {accountTag: $account}) {
      perDb: d1AnalyticsAdaptiveGroups(limit: 1000, filter: {date_geq: $start, date_leq: $end}) {
        sum { readQueries writeQueries rowsRead rowsWritten }
        dimensions { date databaseId }
      }
      topQueries: d1QueriesAdaptiveGroups(limit: $top, filter: {date_geq: $start, date_leq: $end},
                                          orderBy: [sum_rowsRead_DESC]) {
        count
        sum { rowsRead rowsWritten }
        dimensions { query databaseId }
      }
    }
  }
}
"""


def _post(token: str, body: dict) -> dict:
    req = urllib.request.Request(GRAPHQL, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch(token: str, account: str, start: date, end: date, top: int,
          post: Callable[[str, dict], dict] = _post) -> Dict[str, Any]:
    """-> {"perDb": [...], "topQueries": [...]}; raises RuntimeError on any GraphQL error."""
    payload = post(token, {"query": QUERY, "variables": {
        "account": account, "start": start.isoformat(), "end": end.isoformat(), "top": top}})
    if payload.get("errors"):
        raise RuntimeError("; ".join(str(e.get("message", e)) for e in payload["errors"])[:500])
    accounts = ((payload.get("data") or {}).get("viewer") or {}).get("accounts") or []
    if not accounts:
        raise RuntimeError("no account in analytics response")
    return accounts[0]


def render(data: Dict[str, Any], names: Dict[str, str]) -> str:
    """Markdown: rows read per day (vs the free limit), per database, and the top queries."""
    name = lambda i: names.get(i, i or "?")  # noqa: E731
    by_day: Dict[str, int] = {}
    by_db: Dict[tuple, Dict[str, int]] = {}
    for g in data.get("perDb") or []:
        d, s = g.get("dimensions") or {}, g.get("sum") or {}
        day = str(d.get("date"))
        by_day[day] = by_day.get(day, 0) + int(s.get("rowsRead") or 0)
        cur = by_db.setdefault((day, name(d.get("databaseId"))), {"read": 0, "written": 0, "queries": 0})
        cur["read"] += int(s.get("rowsRead") or 0)
        cur["written"] += int(s.get("rowsWritten") or 0)
        cur["queries"] += int(s.get("readQueries") or 0) + int(s.get("writeQueries") or 0)
    lines = ["## D1 usage (rows read; free limit {:,}/day)".format(FREE_ROWS_READ_PER_DAY), ""]
    for day in sorted(by_day):
        lines.append("- {}: {:,} rows read ({:.0f}% of the free limit)".format(
            day, by_day[day], 100.0 * by_day[day] / FREE_ROWS_READ_PER_DAY))
    lines += ["", "| date | database | rows read | rows written | queries |", "|---|---|--:|--:|--:|"]
    for (day, db), v in sorted(by_db.items(), key=lambda kv: (kv[0][0], -kv[1]["read"])):
        lines.append("| {} | {} | {:,} | {:,} | {:,} |".format(day, db, v["read"], v["written"], v["queries"]))
    lines += ["", "### Queries that read the most rows", "",
              "| database | runs | rows read | rows/run | query |", "|---|--:|--:|--:|---|"]
    for g in data.get("topQueries") or []:
        d, s, n = g.get("dimensions") or {}, g.get("sum") or {}, int(g.get("count") or 0)
        read = int(s.get("rowsRead") or 0)
        q = " ".join(str(d.get("query") or "").split())[:160].replace("|", "\\|")
        lines.append("| {} | {:,} | {:,} | {:,} | `{}` |".format(name(d.get("databaseId")), n, read,
                                                                  read // n if n else 0, q))
    return "\n".join(lines)


def db_names(client) -> Dict[str, str]:
    """databaseId -> name for our databases (one REST list call per name, cached by the client)."""
    out = {}
    for db in sync_d1.ex.DB_NAMES:
        title = sync_d1.db_title(db)
        try:
            out[client.db_id(title)] = title
        except Exception:  # noqa: BLE001 - names are a convenience; ids still print
            pass
    return out


def main(argv: Optional[List[str]] = None, post: Callable[[str, dict], dict] = _post, client=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m pipeline.d1_usage")
    ap.add_argument("--days", type=int, default=2, help="days back including today (UTC)")
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args(argv)
    token = sync_d1.clean_token(os.environ.get("CLOUDFLARE_API_TOKEN", ""))
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
    if not token or not account:
        print("d1 usage: FAILED (CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID not set)", file=sys.stderr)
        return 1
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=max(1, a.days) - 1)
    try:
        data = fetch(token, account, start, end, a.top, post=post)
    except (RuntimeError, urllib.error.URLError, TimeoutError, ValueError) as e:
        print("d1 usage: FAILED to read analytics: {}".format(e), file=sys.stderr)
        return 1
    client = client or sync_d1.Client(token, account)
    text = render(data, db_names(client))
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
