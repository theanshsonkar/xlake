"""Find the employer's own careers site for every blocked board (discovery only).

    python3 -m pipeline.blocked_fronts --out out/blocked-fronts.jsonl [--report r.json]
        [--lake <jobs shard json>] [--platform workday] [--limit N]

For each registry board in the blocked read-access state (``core.board_access``) that no
registered career site fronts yet, the employer's official domain is taken from

  1. the registry entry's ``company_domain`` (recorded with evidence), else
  2. the employer domain most of the board's own lake rows carry (``--lake``), else
  3. the company's own domain recorded on another registry entry of the same company
     (the same name, one domain; evidence kept), else
  4. the official website in the infobox of the employer's Wikipedia article (by the
     registry's company name and its usual article titles, "Acme Inc.", "Acme (company)";
     discovery only). Wikidata's website property is NOT read: its API lies under
     /w/, which wikidata.org's robots.txt disallows, and robots.txt is respected.
     The blocked Workday board's own page is not read either: it answers a bot challenge.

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
import re
import sys
import time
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


_SUFFIX = re.compile(r"[\s,]+(?:inc\.?|incorporated|corp\.?|corporation|co\.?|company|ltd\.?|limited|llc|"
                     r"plc|l\.?p\.?|n\.?v\.?|s\.?a\.?|ag|gmbh|holdings?|group)\.?$", re.I)
MAX_TITLES = 6
_PAREN = re.compile(r"\s*\([^)]*\)\s*$")


def name_key(company: str) -> str:
    """Lower-case letters and digits of a company name without its legal suffix and a
    leading "The" (the same company under "Acme", "Acme, Inc." and "The Acme Company")."""
    name = (company or "").strip()
    for _ in range(2):
        name = _SUFFIX.sub("", name)
    name = re.sub(r"^the\s+", "", name, flags=re.I)
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def title_variants(company: str) -> List[str]:
    """Wikipedia article titles a company is usually found under, most likely first."""
    name = re.sub(r"\s+", " ", (company or "").strip())
    if not name:
        return []
    unparen = _PAREN.sub("", name).strip() or name           # "Jones Lang LaSalle (JLL)"
    base = _SUFFIX.sub("", unparen).strip(" ,") or unparen
    out = [name]
    for t in (unparen, base, base + " (company)", base + " Inc.", base + " Corporation", base + " Group"):
        if t not in out:
            out.append(t)
    return out[:MAX_TITLES]


def registry_domains(registry: List[Dict]) -> Dict[str, Tuple[str, str]]:
    """``{name_key: (domain, evidence)}`` from registry entries that carry a company
    domain, for names with exactly one domain (a name with two is ambiguous)."""
    seen: Dict[str, Dict[str, Dict]] = collections.defaultdict(dict)
    for e in registry:
        dom = (e.get("company_domain") or "").lower()
        key = name_key(e.get("company") or "")
        if dom and key and e.get("platform") != "workday":
            seen[key].setdefault(dom, e)
    return {k: (next(iter(v)), "registry {}:{} of the same company ({})".format(
        next(iter(v.values()))["platform"], next(iter(v.values()))["token"],
        next(iter(v.values())).get("domain_evidence") or "recorded domain"))
        for k, v in seen.items() if len(v) == 1}


def wiki_domain(company: str, fetch: Callable) -> Tuple[Optional[str], str]:
    """(domain, evidence) from the infobox of the company's Wikipedia article (its usual
    titles are tried in turn; the first article with an official website wins)."""
    for title in title_variants(company):
        url = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))
        html, err = fetch(url)
        if err or not html:
            continue
        site = cs.wiki_infobox_website(html)
        host = cs.company_host(site or "")
        dom = jobmeta.registrable_domain(host) if host else None
        if dom:
            return dom, "wikipedia infobox {} -> {}".format(url, site)
    return None, ""


def find_domains(todo: List[Dict], from_rows: Dict[Tuple[str, str], str],
                 by_name: Dict[str, Tuple[str, str]], fetch: Callable
                 ) -> Dict[Tuple[str, str], Tuple[str, str]]:
    """Employer domain per board, from the first source that has one (module doc order)."""
    domains: Dict[Tuple[str, str], Tuple[str, str]] = {}
    asked: Dict[str, Tuple[Optional[str], str]] = {}     # Wikipedia answers by name key
    for e in todo:
        board = (e["platform"], e["token"])
        key = name_key(e.get("company") or "")
        if e.get("company_domain"):
            domains[board] = (e["company_domain"].lower(), "registry " + (e.get("domain_evidence") or ""))
        elif board in from_rows:
            domains[board] = (from_rows[board], "rows company_domain")
        elif key in by_name:
            domains[board] = by_name[key]
        else:
            if key not in asked:        # one article read per company (two boards, one name)
                asked[key] = wiki_domain(e.get("company") or "", fetch)
            dom, ev = asked[key]
            if dom:
                domains[board] = (dom, ev)
    return domains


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
        resolve_fn: Callable, blocked_platform: str = "workday", workers: int = 8,
        max_seconds: float = 0, clock: Callable = time.monotonic) -> List[Dict]:
    """One result per entry: {board, company, domain, domain_evidence, outcome, ...}.
    ``max_seconds`` (0 = no limit): no employer is started after this many seconds; the
    rest are reported as "unknown, out of time" and come round again in a later window."""
    started = clock()

    def one(e):
        board = (e["platform"], e["token"])
        dom, dom_ev = domains.get(board, (None, ""))
        out = {"board": "{}:{}".format(*board), "company": e.get("company"), "domain": dom,
               "domain_evidence": dom_ev}
        if not dom:
            return dict(out, outcome=UNKNOWN, why="no_official_domain")
        if max_seconds and clock() - started > max_seconds:
            return dict(out, outcome=UNKNOWN, why="out_of_time")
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
    ap.add_argument("--limit", type=int, default=0, help="employers checked this run (0 = all)")
    ap.add_argument("--offset", type=int, default=0,
                    help="start of the window in the list of employers (rotates; wraps around)")
    ap.add_argument("--domains-only", action="store_true",
                    help="only find employer domains (no careers page is read); report only")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-seconds", type=float, default=0,
                    help="start no new employer after this many seconds (0 = no limit)")
    args = ap.parse_args(argv)

    from pipeline import resolve
    from pipeline.discover_companies import fetch_html
    registry = json.load(open(REGISTRY_PATH, encoding="utf-8"))
    access = board_access.by_board(board_access.load())
    todo, done = blocked_entries(registry, access, args.platform)
    if args.limit and todo:
        start = args.offset % len(todo)
        todo = (todo[start:] + todo[:start])[:args.limit]
    from_rows: Dict[Tuple[str, str], str] = {}
    if args.lake:
        from core import shards
        for path in args.lake:
            from_rows.update(row_domains(shards.read_rows(path)))
    domains = find_domains(todo, from_rows, registry_domains(registry), fetch_html)
    if args.domains_only:
        rep = {"checked": len(todo), "with_domain": len(domains),
               "domain_sources": dict(collections.Counter(ev.split(" ", 1)[0] for _d, ev in domains.values())),
               "without": [e.get("company") for e in todo if (e["platform"], e["token"]) not in domains]}
        print(json.dumps(rep, indent=1))
        return 0
    results = run(todo, domains, resolve.resolve, args.platform, args.workers, args.max_seconds)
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
