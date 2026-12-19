"""Find the employer's own careers site for every blocked board (discovery only).

    python3 -m pipeline.blocked_fronts --out out/blocked-fronts.jsonl [--report r.json]
        [--lake <jobs shard json>] [--platform workday] [--limit N]

For each registry board in the blocked read-access state (``core.board_access``) that no
registered career site fronts yet, the employer's official domain is taken from

  1. the registry entry's ``company_domain`` (recorded with evidence), else
  2. the employer domain most of the board's own lake rows carry (``--lake``), else
  3. the official website in the infobox of the employer's Wikipedia article
     (by the registry's company name; discovery only),

and the resolver (``pipeline.resolve``: the company's careers paths, robots.txt, polite
per-host delays, an honest user agent) reads its careers page. A careers site on a
platform we can read (other than the blocked platform itself) becomes a candidate row
for ``pipeline.admit_boards --extra-candidates``, which admits it only on official
evidence (the site names the blocked board, or the board's recorded employer domain is
the site's own) and only while the board is blocked. Nothing is written to the registry
here; nothing is guessed: an unreachable page is "unknown", never "no careers site".
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional, Tuple

from core import board_access, company_sources as cs, jobmeta
from core.paths import REGISTRY_PATH

SOURCE = "blocked-board-employer"

# Outcome of one employer.
CANDIDATE = "careers_site_readable_platform"   # a candidate for admission
SAME_PLATFORM = "careers_page_leads_to_blocked_platform"
CUSTOM = "careers_site_custom_or_unreadable"
BLOCKED = "careers_site_blocks_us"
UNKNOWN = "unknown"                             # no domain, unreachable, no careers page found
ALREADY_FRONTED = "already_fronted"


def blocked_entries(registry: List[Dict], access: Dict[str, str], platform: str = "workday"
                    ) -> Tuple[List[Dict], List[Dict]]:
    """(blocked boards of ``platform`` with no registered front, blocked boards already
    fronted by a registered career site)."""
    fronted = {f.lower() for e in registry for f in (e.get("fronts") or [])}
    todo, done = [], []
    for e in registry:
        if e.get("platform") != platform:
            continue
        key = board_access.board_key(e["platform"], e["token"])
        if access.get(key) != board_access.BLOCKED:
            continue
        (done if key in fronted else todo).append(e)
    return todo, done


def row_domains(rows: List[Dict]) -> Dict[Tuple[str, str], str]:
    """The employer domain most rows of each board carry."""
    counts: Dict[Tuple[str, str], collections.Counter] = collections.defaultdict(collections.Counter)
    for r in rows:
        if isinstance(r, dict) and r.get("company_domain"):
            counts[(r.get("platform"), r.get("token"))][r["company_domain"].lower()] += 1
    return {b: c.most_common(1)[0][0] for b, c in counts.items()}


def wiki_domain(company: str, fetch: Callable) -> Tuple[Optional[str], str]:
    """(domain, evidence) from the infobox of the company's Wikipedia article."""
    if not company:
        return None, ""
    url = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(company.strip().replace(" ", "_"))
    html, err = fetch(url)
    if err or not html:
        return None, ""
    site = cs.wiki_infobox_website(html)
    host = cs.company_host(site or "")
    dom = jobmeta.registrable_domain(host) if host else None
    return dom, ("wikipedia infobox {} -> {}".format(url, site) if dom else "")


def classify(res, blocked_platform: str) -> str:
    """The outcome of one resolution (pipeline.resolve.Resolution)."""
    from pipeline import resolve
    if res.platform in resolve.READABLE and res.token and res.platform != blocked_platform:
        return CANDIDATE
    if res.platform == blocked_platform:
        return SAME_PLATFORM
    if res.platform in resolve.UNREADABLE or res.platform == "bespoke" or (
            res.platform and res.platform not in resolve.READABLE):
        return CUSTOM
    if res.error == "bot_blocked":
        return BLOCKED
    return UNKNOWN


def candidate_row(entry: Dict, res, domain: str) -> Dict:
    return {"platform": res.platform, "token": res.token, "company": entry.get("company"),
            "company_domain": domain, "source": SOURCE, "careers_url": res.careers_url,
            "replaces": ["{}:{}".format(entry["platform"], entry["token"])],
            "evidence": res.evidence}


def run(entries: List[Dict], domains: Dict[Tuple[str, str], Tuple[str, str]],
        resolve_fn: Callable, blocked_platform: str = "workday", workers: int = 8
        ) -> List[Dict]:
    """One result per entry: {board, company, domain, domain_evidence, outcome, ...}."""
    def one(e):
        board = (e["platform"], e["token"])
        dom, dom_ev = domains.get(board, (None, ""))
        out = {"board": "{}:{}".format(*board), "company": e.get("company"), "domain": dom,
               "domain_evidence": dom_ev}
        if not dom:
            return dict(out, outcome=UNKNOWN, why="no_official_domain")
        res = resolve_fn(e.get("company") or dom, dom)
        out.update(platform=res.platform, token=res.token, evidence=res.evidence,
                   careers_url=res.careers_url, error=res.error,
                   vendor_hint=list(getattr(res, "vendor_hint", []) or []),
                   outcome=classify(res, blocked_platform))
        if out["outcome"] == CANDIDATE:
            out["candidate"] = candidate_row(e, res, dom)
        return out
    # Different employers are different hosts; the resolver's per-host lock and delay
    # keep every single site polite.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, entries))


def summary(results: List[Dict], already_fronted: int) -> Dict:
    by = collections.Counter(r["outcome"] for r in results)
    by[ALREADY_FRONTED] = already_fronted
    return {"checked": len(results), "outcomes": dict(by),
            "candidate_platforms": dict(collections.Counter(
                r.get("platform") for r in results if r["outcome"] == CANDIDATE)),
            "custom_platforms": dict(collections.Counter(
                (r.get("platform") if r.get("platform") != "bespoke" else None)
                or "+".join(r.get("vendor_hint") or []) or "bespoke-no-vendor-seen"
                for r in results if r["outcome"] == CUSTOM)),
            "domain_sources": dict(collections.Counter(
                (r.get("domain_evidence") or "none").split(" ", 1)[0] for r in results))}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True, help="candidate rows (jsonl) for admit_boards")
    ap.add_argument("--report", help="per-employer results (json)")
    ap.add_argument("--lake", action="append", default=[], help="jobs shard json(s) for row domains")
    ap.add_argument("--platform", default="workday")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args(argv)

    from pipeline import resolve
    from pipeline.discover_companies import fetch_html
    registry = json.load(open(REGISTRY_PATH, encoding="utf-8"))
    access = board_access.by_board(board_access.load())
    todo, done = blocked_entries(registry, access, args.platform)
    if args.limit:
        todo = todo[:args.limit]
    from_rows: Dict[Tuple[str, str], str] = {}
    if args.lake:
        from core import shards
        for path in args.lake:
            from_rows.update(row_domains(shards.read_rows(path)))
    domains: Dict[Tuple[str, str], Tuple[str, str]] = {}
    for e in todo:
        board = (e["platform"], e["token"])
        if e.get("company_domain"):
            domains[board] = (e["company_domain"].lower(), "registry " + (e.get("domain_evidence") or ""))
        elif board in from_rows:
            domains[board] = (from_rows[board], "rows company_domain")
        else:
            dom, ev = wiki_domain(e.get("company") or "", fetch_html)
            if dom:
                domains[board] = (dom, ev)
    results = run(todo, domains, resolve.resolve, args.platform, args.workers)
    with open(args.out, "w", encoding="utf-8") as fh:
        for r in results:
            if r.get("candidate"):
                fh.write(json.dumps(r["candidate"]) + "\n")
    rep = summary(results, len(done))
    print(json.dumps(rep, indent=1))
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump({"summary": rep, "results": results}, fh, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
