"""Link job boards to their employer through the employer's own career site ("front").

    python3 -m pipeline.link_fronts            # report only
    python3 -m pipeline.link_fronts --write    # record fronts and employer domains in the registry

Most Workday registry entries came from internship lists and carry no company domain,
so core.dedupe cannot tell that a Workday requisition and the same requisition on the
employer's own career site are one posting. The link comes from official data only:

  * a registered front is an employer-run career site on the employer's own domain
    (Phenom career sites, Eightfold career sites with the employer's domain);
  * the front names the boards it sends applicants to: a Phenom site's apply links
    (``admit_boards.fronted_boards``), an Eightfold site's own careers page linking a
    Workday board (Micron's micron.eightfold.ai links micron.wd1.myworkdayjobs.com);
  * a registry board of the same employer tenant (``core.dedupe.EMPLOYER_TOKEN_PARTS``:
    Workday ``host|tenant``) then takes the front's company domain, with the evidence.

A domain already on an entry is never replaced (a different one is reported as a
conflict). A failed or refused read of a front links nothing. Nothing is guessed from
names. Every read goes through the polite fetchers (robots.txt, per-host delay).
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Callable, Dict, List, Optional, Tuple

from core import dedupe, jobmeta
from core.paths import REGISTRY_PATH

FRONT_PLATFORMS = ("phenom", "eightfold", "careersite")


def board_key(platform: str, token: str) -> str:
    return "{}:{}".format(platform, token)


def employer_tenant(platform: str, token: str) -> Optional[str]:
    """``platform:host|tenant`` of a board token whose leading parts name the employer's
    tenant (core.dedupe), else None."""
    parts = dedupe.EMPLOYER_TOKEN_PARTS.get(platform)
    bits = (token or "").lower().split("|")
    if not parts or len(bits) < parts:
        return None
    return "{}:{}".format(platform, "|".join(bits[:parts]))


def front_domain(entry: Dict) -> Optional[str]:
    """The employer domain of a front: the registry's, else the one its token names."""
    if entry.get("company_domain"):
        return entry["company_domain"].lower()
    token = entry.get("token") or ""
    if entry.get("platform") == "eightfold" and "|" in token:
        return jobmeta.registrable_domain(token.split("|", 1)[1]) or None
    if entry.get("platform") == "careersite":
        return own_domain("careersite", token)
    if entry.get("platform") == "phenom":
        return jobmeta.domain_from_url("https://" + token.split("|", 1)[0])
    return None


def own_domain(platform: str, token: str) -> Optional[str]:
    """The employer domain a career-site board token itself names (a Phenom or
    SuccessFactors site on the employer's host, an Eightfold token's domain), else None."""
    token = token or ""
    if platform == "eightfold" and "|" in token:
        return jobmeta.registrable_domain(token.split("|", 1)[1]) or None
    if platform == "careersite" or (platform == "eightfold" and "." in token.split("|", 1)[0]):
        return jobmeta.registrable_domain(token.split("|", 1)[0]) or None
    if platform in ("phenom", "successfactors"):
        return jobmeta.domain_from_url("https://" + token.split("|", 1)[0])
    return None


def plan_links(registry: List[Dict], fronted: Dict[str, List[str]]) -> Dict[str, List]:
    """Pure. ``fronted``: front ``platform:token`` -> boards it names (``platform:token``).
    Returns {"fronts": [(front_key, [boards])], "domains": [(board_key, domain, evidence)],
    "conflicts": [(board_key, have, front_domain)]}."""
    by_key = {board_key(e["platform"], e["token"]): e for e in registry}
    by_tenant: Dict[str, List[Dict]] = {}
    for e in registry:
        t = employer_tenant(e.get("platform"), e.get("token"))
        if t:
            by_tenant.setdefault(t, []).append(e)
    out = {"fronts": [], "domains": [], "conflicts": []}
    seen = set()
    for fkey, boards in sorted(fronted.items()):
        front = by_key.get(fkey)
        dom = front_domain(front) if front else None
        if not (front and dom and boards):
            continue
        new = [b for b in boards if b not in (front.get("fronts") or [])]
        if new:
            out["fronts"].append((fkey, new))
        for b in boards:
            platform, _, token = b.partition(":")
            for e in by_tenant.get(employer_tenant(platform, token) or "", []):
                k = board_key(e["platform"], e["token"])
                if k in seen:
                    continue
                seen.add(k)
                have = (e.get("company_domain") or "").lower()
                if not have:
                    out["domains"].append((k, dom, "employer career site {} links {}".format(fkey, b)))
                elif have != dom:
                    out["conflicts"].append((k, have, dom))
    return out


def apply_links(registry: List[Dict], plan: Dict[str, List]) -> int:
    """Write a plan into registry entries (in place); returns the number of changes."""
    by_key = {board_key(e["platform"], e["token"]): e for e in registry}
    n = 0
    for fkey, boards in plan["fronts"]:
        e = by_key[fkey]
        e["fronts"] = list(e.get("fronts") or []) + [b for b in boards if b not in (e.get("fronts") or [])]
        n += 1
    for k, dom, evidence in plan["domains"]:
        e = by_key[k]
        if not e.get("company_domain"):
            e["company_domain"] = dom
            e["domain_evidence"] = evidence
            n += 1
    return n


# --------------------------------------------------------------------------- #
# Reading the fronts (I/O)
# --------------------------------------------------------------------------- #
def eightfold_careers_url(token: str) -> str:
    tenant, _, domain = (token or "").partition("|")
    return "https://{}.eightfold.ai/careers{}".format(
        tenant, "?domain=" + domain if domain else "")


def boards_on_page(html: str) -> List[str]:
    """Workday boards a page links (``workday:host|tenant|site``)."""
    from pipeline.resolve import WORKDAY_RE
    out: List[str] = []
    for m in WORKDAY_RE.finditer((html or "").replace("\\/", "/")):
        host, site = m.group(1).lower(), m.group(3)
        tenant = host.split(".")[0]
        if tenant.startswith("wd") and tenant[2:].isdigit():
            continue  # myworkdaysite.com/<tenant>/<site>: not a board host form we key on
        if site.lower() in ("wday", "en-us"):
            continue
        key = "workday:{}|{}|{}".format(host, tenant, site)
        if key not in out:
            out.append(key)
    return out


def read_front(entry: Dict, list_board: Callable = None, get_page: Callable = None
               ) -> Tuple[Optional[List[str]], Optional[str]]:
    """(boards the front names, error). A failed read names nothing."""
    if entry["platform"] in ("phenom", "careersite"):
        from adapters.boards import list_board as _lb
        from pipeline.admit_boards import fronted_boards
        res = (list_board or _lb)(entry["platform"], entry["token"])
        if res.error and not res.postings:
            return None, res.error
        return fronted_boards(res), None
    if entry["platform"] == "eightfold":
        from pipeline.resolve import _get
        status, _final, html, err = (get_page or _get)(eightfold_careers_url(entry["token"]))
        if err or not html:
            return None, err or "http_{}".format(status)
        return boards_on_page(html), None
    return None, "not_a_front_platform"


def front_evidence(platform: str, token: str, res, get_page: Callable = None) -> List[str]:
    """Boards a verified career-site read names (``platform:token``): a Phenom site's apply
    links (from the read itself), an Eightfold site's own careers page. Others name none."""
    if platform in ("phenom", "careersite"):
        from pipeline.admit_boards import fronted_boards
        return fronted_boards(res)
    if platform == "eightfold":
        from pipeline.resolve import _get
        status, _final, html, err = (get_page or _get)(eightfold_careers_url(token))
        return boards_on_page(html) if html and not err else []
    return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write", action="store_true", help="record fronts and domains in the registry")
    args = ap.parse_args(argv)
    registry = json.load(open(REGISTRY_PATH, encoding="utf-8"))
    fronted: Dict[str, List[str]] = {}
    for e in registry:
        if e.get("platform") not in FRONT_PLATFORMS:
            continue
        boards, err = read_front(e)
        key = board_key(e["platform"], e["token"])
        print("{:<55} {}".format(key[:55], err or (", ".join(boards) or "-")))
        if boards:
            fronted[key] = boards
    plan = plan_links(registry, fronted)
    for k, dom, ev in plan["domains"]:
        print("domain  {} -> {}  ({})".format(k, dom, ev))
    for k, have, dom in plan["conflicts"]:
        print("CONFLICT {} has {}, front says {}".format(k, have, dom))
    print("fronts recorded: {}  domains linked: {}  conflicts: {}".format(
        len(plan["fronts"]), len(plan["domains"]), len(plan["conflicts"])))
    if args.write:
        n = apply_links(registry, plan)
        with open(REGISTRY_PATH, "w", encoding="utf-8") as fh:
            json.dump(registry, fh, indent=1, ensure_ascii=False)
            fh.write("\n")
        print("registry: {} changes written".format(n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
