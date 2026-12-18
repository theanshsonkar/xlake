"""Ask the live Xlake MCP the agent eval questions and score the answers.

    python3 -m pipeline.agent_eval run --out /tmp/agent_eval.json [--only ID,ID] [--pace 37]
    python3 -m pipeline.agent_eval score /tmp/agent_eval.json

``run`` calls each question's tool once over MCP (JSON-RPC ``tools/call``), paced for the keyless
limit (100 calls an hour per IP), and stores the raw answers; it resumes a partial ``--out`` file and
waits out a 429. ``score`` prints pass rates and fault counts (``core/agent_eval``). Read-only.
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

from core import agent_eval

ENDPOINT = os.environ.get("XLAKE_MCP_URL", "https://api.xlake.site/mcp")
QUERIES = Path(__file__).resolve().parent.parent / "data" / "measure" / "agent_eval" / "queries.json"


def load_queries(path: Path = QUERIES):
    return json.loads(path.read_text())["queries"]


def _ctx():
    ca = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    return ssl.create_default_context(cafile=ca) if ca and os.path.exists(ca) else ssl.create_default_context()


def call(tool: str, args: dict, timeout: int = 60):
    """(payload or None, http status, seconds, retry_after)."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": args}}).encode()
    req = urllib.request.Request(ENDPOINT, data=body, method="POST", headers={
        "content-type": "application/json", "accept": "application/json, text/event-stream",
        "user-agent": "xlake-agent-eval/1"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
            raw = json.loads(r.read().decode())
            status = r.status
    except urllib.error.HTTPError as e:
        return None, e.code, time.time() - t0, int(e.headers.get("Retry-After") or 0)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None, 0, time.time() - t0, 0
    secs = time.time() - t0
    res = raw.get("result") or {}
    if res.get("isError") or not res.get("content"):
        return None, status, secs, 0
    try:
        return json.loads(res["content"][0]["text"]), status, secs, 0
    except (ValueError, KeyError, IndexError):
        return None, status, secs, 0


def run(out: Path, only=None, pace: float = 37.0) -> None:
    done = json.loads(out.read_text()) if out.exists() else {}
    todo = [q for q in load_queries() if (not only or q["id"] in only) and not (done.get(q["id"]) or {}).get("answer")]
    for i, q in enumerate(todo):
        for attempt in range(3):
            payload, status, secs, retry = call(q["tool"], q["args"])
            if status != 429:
                break
            wait = max(retry, 300)
            print(f"429; waiting {wait}s", flush=True)
            time.sleep(wait)
        done[q["id"]] = {"status": status, "seconds": round(secs, 2), "answer": payload,
                         "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        out.write_text(json.dumps(done, indent=1))
        n = len((payload or {}).get("results") or [])
        print(f"[{i + 1}/{len(todo)}] {q['id']} http={status} {secs:.1f}s results={n}", flush=True)
        if i + 1 < len(todo):
            time.sleep(pace)


def score(path: Path, today: str = "", verbose: bool = False) -> dict:
    today = today or date.today().isoformat()
    done = json.loads(path.read_text())
    queries = [q for q in load_queries() if q["id"] in done]
    verdicts = [agent_eval.score_answer(q, done[q["id"]].get("answer"), today) for q in queries]
    summary = agent_eval.summarise(queries, verdicts)
    secs = sorted(d["seconds"] for d in done.values() if d.get("answer"))
    if secs:
        summary["latency_s"] = {"p50": secs[len(secs) // 2], "p90": secs[int(len(secs) * 0.9)], "max": secs[-1]}
    if verbose:
        summary["verdicts"] = verdicts
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--only", default="")
    r.add_argument("--pace", type=float, default=37.0)
    s = sub.add_parser("score")
    s.add_argument("path", type=Path)
    s.add_argument("--today", default="")
    s.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        run(a.out, set(filter(None, a.only.split(","))), a.pace)
    else:
        json.dump(score(a.path, a.today, a.verbose), sys.stdout, indent=1)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
