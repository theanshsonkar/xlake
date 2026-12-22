"""Find the official job boards of the active companies in the YC directory.

    python3 -m pipeline.yc_boards --limit 150 --max-seconds 900 --out out/yc-boards.jsonl

For each active company with its own website (``data/operations/company_tags.json``):
  1. its careers page is read for a board link (``pipeline.resolve``);
  2. the platforms' public APIs are asked for a board under the company's name.
Either way the board counts only on the evidence ``core.board_proof`` accepts. Writes candidate
rows for ``pipeline.admit_boards --extra-candidates``, which applies the admission rules.

Bounded and resumable: ``--state`` remembers what was checked, so each run takes the next
companies, and a company is asked again after ``RECHECK_DAYS``. ``--out`` holds this run's finds. robots.txt and per-host delays
apply to every request (``adapters.boards``, ``pipeline.resolve``); company sites are read in
parallel, each platform host one request at a time.
"""

import argparse
import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from adapters.boards import _request, list_board
from core import board_proof as proof
from core import company_tags as tags
from core.paths import DISCOVERY_CACHE_DIR, REGISTRY_PATH
from pipeline import resolve

GUESS_PLATFORMS = ("ashby", "greenhouse", "lever")  # public APIs, one request a guess
WORKERS = 16  # company sites read at once
RECHECK_DAYS = 45
SAVE_EVERY = 50
STATE_PATH = os.path.join(DISCOVERY_CACHE_DIR, "yc_boards.json")


def targets(directory_doc: dict, registry: list) -> list:
    """``(slug, name, domain)`` of active companies with a domain of their own that no registered
    or confirmed board covers yet, in a stable mixed order."""
    directory = tags.Directory(directory_doc.get("companies") or [], directory_doc.get("boards") or {})
    covered = {e["slug"] if isinstance(e, dict) else e[0] for e in directory.by_board.values()}
    for entry in registry:
        found = directory.match(entry.get("platform"), entry.get("token"), entry.get("company"),
                                entry.get("company_domain"))
        if found:
            covered.add(found[0][0])
    out = [(slug, name, domain) for domain, (slug, name, _d, status) in directory.by_domain.items()
           if status.lower() == "active" and slug not in covered]
    return sorted(out, key=lambda c: hashlib.sha1(c[0].encode()).hexdigest())


def check_board(company, platform, token, linked, careers_url="", read=list_board, fetch=_request):
    """``(found or None, outcome)`` for one board that could be ``company``'s."""
    slug, name, domain = company
    result = read(platform, token)
    if result.error:
        return None, result.error
    if not result.postings:
        return None, "empty"
    named = next((p for p in result.postings
                  if p.description and tags.names_website(p.description, domain)), None)
    resembles = proof.token_resembles(platform, token, slug, name, domain)
    stated, page_url = None, ""
    if platform in proof.BOARD_PAGES:
        page_url = proof.BOARD_PAGES[platform].format(token)
        _status, body, error = fetch(page_url, want_json=False)
        stated = None if error else proof.stated_website(platform, body)
    why = proof.judge(domain, stated, named is not None, linked, resembles)
    if not why:
        return None, "unproven stated={}".format(stated)
    evidence = {"board_page": page_url, "own_link": careers_url,
                "posting": named.url if named else ""}[why]
    return {"slug": slug, "company": name, "domain": domain, "platform": platform, "token": token,
            "why": why, "evidence_url": evidence, "careers_url": careers_url,
            "jobs": len(result.postings)}, "found"


class State:
    """What each company was checked for: ``{slug: {at, done: [step], found, seen: [outcome]}}``."""

    def __init__(self, path: str, today: date):
        self.path, self.today, self.lock, self.writes = path, today, threading.Lock(), 0
        try:
            with open(path, encoding="utf-8") as handle:
                self.data = json.load(handle)
        except (OSError, ValueError):
            self.data = {}

    def fresh(self, slug: str) -> dict:
        with self.lock:
            entry = self.data.get(slug)
            if not entry or (self.today - date.fromisoformat(entry["at"])).days >= RECHECK_DAYS:
                entry = self.data[slug] = {"at": self.today.isoformat(), "done": [], "found": None,
                                           "seen": []}
            return entry

    def record(self, slug: str, step: str, found=None, note: str = "") -> None:
        with self.lock:
            entry = self.data[slug]
            if step:
                entry["done"].append(step)
            if found and not entry["found"]:
                entry["found"] = found
            if note:
                entry["seen"].append(note)
            self.writes += 1
            if self.writes % SAVE_EVERY == 0:
                self._save()

    def save(self) -> None:
        with self.lock:
            self._save()

    def _save(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(self.data, handle)
        os.replace(self.path + ".tmp", self.path)


def run(companies: list, state: State, deadline: float = float("inf")) -> None:
    """Check ``companies`` (careers pages and platform guesses side by side)."""

    def wanted(company, step):
        if time.monotonic() >= deadline:
            return None
        entry = state.fresh(company[0])
        return None if entry["found"] or step in entry["done"] else entry

    def by_site(company):
        if wanted(company, "site") is None:
            return
        slug, name, domain = company
        try:
            res = resolve.resolve(name, domain)
            found, note = None, "site: {}".format(res.platform or res.error or "no board")
            if res.platform and res.token and res.readable:
                found, outcome = check_board(company, res.platform, res.token, True, res.careers_url)
                note = "site: {}|{} {}".format(res.platform, res.token, outcome)
        except Exception as error:  # one company never fails the run
            state.record(slug, "", note="site error: {}".format(error))
            return
        state.record(slug, "site", found, note)

    def by_guess(platform):
        for company in companies:
            if wanted(company, platform) is None:
                continue
            slug, _name, domain = company
            found, notes, complete = None, [], True
            for token in proof.guess_tokens(slug, domain):
                try:
                    found, outcome = check_board(company, platform, token, False)
                except Exception as error:
                    outcome = "error {}".format(error)
                if found:
                    break
                if "429" in outcome or "rate_limited" in outcome or outcome.startswith("error"):
                    complete = False  # not asked: the next run asks again
                elif outcome != "http_404":
                    notes.append("guess: {}|{} {}".format(platform, token, outcome))
            state.record(slug, platform if complete else "", found, "; ".join(notes))

    with ThreadPoolExecutor(WORKERS + len(GUESS_PLATFORMS)) as pool:
        guesses = [pool.submit(by_guess, p) for p in GUESS_PLATFORMS]
        with ThreadPoolExecutor(WORKERS) as sites:
            list(sites.map(by_site, companies))
        for job in guesses:
            job.result()
    state.save()


def candidate_row(found: dict) -> dict:
    """The ``admit_boards --extra-candidates`` row of one proven board."""
    return {"platform": found["platform"], "token": found["token"], "company": found["company"],
            "company_domain": found["domain"], "source": "company-list:yc",
            "careers_url": found["careers_url"] or found["evidence_url"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit", type=int, help="at most N companies not yet fully checked")
    parser.add_argument("--max-seconds", type=float)
    parser.add_argument("--state", default=STATE_PATH)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    with open(REGISTRY_PATH, encoding="utf-8") as handle:
        registry = json.load(handle)
    state = State(args.state, date.fromisoformat(time.strftime("%Y-%m-%d", time.gmtime())))
    companies = targets(tags.read(), registry)
    steps = {"site", *GUESS_PLATFORMS}
    todo = [c for c in companies if not state.fresh(c[0])["found"]
            and not steps <= set(state.fresh(c[0])["done"])][:args.limit]
    deadline = time.monotonic() + args.max_seconds if args.max_seconds else float("inf")
    run(todo, state, deadline)
    have = {(e.get("platform"), str(e.get("token")).lower()) for e in registry}
    # Only this run's finds: a board admission refused once must not use its checks every day.
    found = [state.data[c[0]]["found"] for c in todo]
    rows = [candidate_row(f) for f in found if f and (f["platform"], f["token"].lower()) not in have]
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        handle.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    print("yc_boards: uncovered={} taken={} new_unregistered={}".format(
        len(companies), len(todo), len(rows)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
