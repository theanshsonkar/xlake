"""Read Y Combinator's public company directory into ``data/operations/company_tags.json``.

    python3 -m pipeline.company_tags [--if-older-days 7] [--dry-run]

Then each registry board with no company domain whose company name could be one of them is read, and
confirmed when a posting names that company's website. A board that could not be read keeps what
was confirmed before.

robots.txt and per-host delays apply (``discover_companies.fetch_html``). A read that fails on any
page, or comes back far smaller than the stored one, writes nothing: the stored file stays.
"""

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Callable, Dict, List, Optional

from adapters.boards import list_board
from core import company_sources as cs
from core import company_tags as tags
from pipeline.discover_companies import MAX_YC_PAGES, YC_URLS, Fetch, fetch_html

MIN_COMPANIES = 1000
MIN_SHARE_OF_STORED = 0.8
REGISTRY = os.path.join(os.path.dirname(tags.PATH), "registry.json")
WORKERS = 8  # boards read at once; the adapters keep the per-host delay


def collect(fetch: Fetch = fetch_html):
    """(companies, error). Every page YC serves (at most MAX_YC_PAGES; it lists active companies
    first, so what is past that is not labelled anyway) or nothing."""
    base = YC_URLS["all"]
    out, seen, page, total = [], set(), 1, 1
    while page <= min(total, MAX_YC_PAGES):
        url = base + ("?page={}".format(page) if page > 1 else "")
        body, error = fetch(url)
        if not error:
            error, companies, total, current = cs.yc_listing_page(body, "all")
        if error:
            return [], "{}: {}".format(url, error)
        if current != page:
            return [], "{}: page {} of {} served".format(url, current, total)
        for c in companies:
            slug = c["ref"].split(":", 1)[1]
            if slug and slug not in seen:
                seen.add(slug)
                out.append([slug, c["name"], tags.own_domain(c["website"]), c["status"]])
        page += 1
    return sorted(out), None


def confirm_boards(registry: List[dict], companies: List[list], stored: Dict[str, list],
                   read: Callable = list_board) -> Dict[str, list]:
    """``"platform|token": [slug, posting URL]`` for boards whose own postings name the company's website."""
    directory = tags.Directory(companies)
    slugs = {c[0] for c in companies}
    registered = {"{}|{}".format(e.get("platform"), e.get("token")) for e in registry}
    # Confirmed elsewhere too (pipeline.yc_boards): kept while the board is registered and listed.
    confirmed = {k: v for k, v in stored.items() if k in registered and v[0] in slugs}
    todo = []
    for entry in registry:
        if entry.get("company_domain") or entry.get("platform") == "unstop":
            continue
        company = directory.candidate(entry.get("company"))
        if company:
            todo.append((entry["platform"], entry["token"], company))

    def check(item):
        platform, token, (slug, _name, domain, _status) = item
        key = "{}|{}".format(platform, token)
        try:
            result = read(platform, token)
        except Exception as error:  # one board never fails the run
            print("company_tags: board={} error={}".format(key, error))
            return key, stored.get(key)
        for posting in result.postings:
            if posting.description and tags.names_website(posting.description, domain):
                return key, [slug, posting.url]
        kept = stored.get(key)
        return key, kept if kept and kept[0] == slug else None

    with ThreadPoolExecutor(WORKERS) as pool:
        for key, value in pool.map(check, todo):
            if value:
                confirmed[key] = value
    return dict(sorted(confirmed.items()))


def refresh(stored: dict, fetch: Fetch, today: date):
    """(new document, None) or (None, why the stored one is kept)."""
    companies, error = collect(fetch)
    if error:
        return None, error
    floor = max(MIN_COMPANIES, MIN_SHARE_OF_STORED * len(stored.get("companies") or []))
    if len(companies) < floor:
        return None, "read {} companies, below the floor of {}".format(len(companies), int(floor))
    return {"source": YC_URLS["all"], "evidence": tags.EVIDENCE_URL, "checked": today.isoformat(),
            "companies": companies}, None


def dumps(doc: dict) -> str:
    """One company or board a line, so a weekly change reads as a diff."""
    head = {k: v for k, v in doc.items() if k not in ("companies", "boards")}
    companies = ",\n".join(json.dumps(c, ensure_ascii=False) for c in doc["companies"])
    boards = ",\n".join("{}: {}".format(json.dumps(k), json.dumps(v)) for k, v in doc.get("boards", {}).items())
    return (json.dumps(head)[:-1] + ',\n"boards": {\n' + boards + '\n},\n"companies": [\n' + companies + "\n]}\n")


def age_days(stored: dict, today: date) -> Optional[int]:
    try:
        return (today - date.fromisoformat(stored["checked"])).days
    except (KeyError, TypeError, ValueError):
        return None


def main(argv: Optional[List[str]] = None, fetch: Fetch = fetch_html, path: str = tags.PATH,
         registry_path: str = REGISTRY, read_board: Callable = list_board) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--if-older-days", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    today = date.fromisoformat(time.strftime("%Y-%m-%d", time.gmtime()))
    stored = tags.read(path)
    age = age_days(stored, today)
    if age is not None and age < args.if_older_days:
        print("company_tags: outcome=fresh age_days={}".format(age))
        return 0
    doc, error = refresh(stored, fetch, today)
    if error:
        print("company_tags: outcome=failed kept={} reason={}".format(len(stored.get("companies") or []), error))
        return 0
    with open(registry_path, encoding="utf-8") as handle:
        registry = json.load(handle)
    doc["boards"] = confirm_boards(registry, doc["companies"], stored.get("boards") or {}, read_board)
    print("company_tags: outcome=ok companies={} boards_confirmed={}".format(len(doc["companies"]), len(doc["boards"])))
    if not args.dry_run:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(dumps(doc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
