"""Private copy of the programme reads in S3 (layout and stages: ``core.programme_reads``).

    python3 -m pipeline.programme_reads_store save --category CAT [--dry-run]
        after a category run: save this run's reads and the new ``latest``, read them back, and (stage
        ``both``) compare with the repo file. A category's first save stores the whole repo file instead.
    python3 -m pipeline.programme_reads_store whole --category CAT|all [--dry-run]
        by hand: store the repo file again as a new whole copy (after a run that could not save its reads).
    python3 -m pipeline.programme_reads_store check [--wait SECONDS]
        every day: the stored runs rebuild the repo file record by record, and ``latest`` answers the same.
        A difference is looked at again after the wait (a category run may be between its two saves).
    python3 -m pipeline.programme_reads_store fetch
        for a reader: download ``latest`` of the private categories. Reads S3 only.

Exit 0 fine, 1 a difference, a missing file or a failed read or write. Nothing in S3 is deleted, and only
``latest`` is ever replaced. Only counts are printed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional

from core import programme_reads as pr
from core.lake_copies import STAMP
from core.paths import ENGINE_ROOT
from core.public_text import without_emails
from pipeline import lake_store, source_reads

ROOT = "observations/"
DRY = " (dry run: nothing written)"


class Differs(RuntimeError):
    """The two copies do not hold the same reads."""


def key(category: str, kind: str, stamp: str = "") -> str:
    return "{}{}/{}{}.json".format(ROOT, category, kind, "/" + stamp if stamp else "")


def load(name: str, folder: str) -> List[Dict]:
    path = os.path.join(folder, name.replace("/", "_"))
    if not lake_store.load(name, path):
        raise lake_store.StoreError("missing in S3: {}".format(name))
    return pr.read_list(path)


def public_list(path: str) -> List[Dict]:
    """A local file's records without contact addresses, as ``commit_owned`` publishes them."""
    with open(path, encoding="utf-8") as handle:
        value = json.loads(without_emails(handle.read()))
    if not isinstance(value, list):
        raise ValueError("not a list of reads: {}".format(path))
    return value


def store(records: List[Dict], name: str, folder: str) -> None:
    """Save, then read back and compare."""
    path = os.path.join(folder, "out.json")
    pr.write_list(path, records)
    lake_store.save(path, name)
    if load(name, folder) != records:
        raise Differs("{} read back is not what was saved".format(name))


def stamps(category: str, kind: str) -> List[str]:
    prefix = "{}{}/{}/".format(ROOT, category, kind)
    return sorted(os.path.basename(k)[:-len(".json")] for k in lake_store.list_keys(prefix))


def same_answers(category: str, latest: List[Dict], other: List[Dict], what: str) -> None:
    if source_reads.index(latest) != source_reads.index(other):
        raise Differs("{}: latest does not give the same answers as {}".format(category, what))


def save(category: str, now: str, dry_run: bool) -> str:
    stage = pr.STAGE[category]
    if stage == pr.REPO:
        return "{}: kept in the repo only".format(category)
    if not stamps(category, "whole"):
        if stage == pr.PRIVATE:
            raise lake_store.StoreError("{}: private, but S3 has no copy of it".format(category))
        return save_whole(category, now, dry_run)  # the repo file already ends with this run's reads
    observed = public_list(pr.run_path(category))
    with tempfile.TemporaryDirectory() as folder:
        latest = source_reads.compact(load(key(category, "latest"), folder) + observed)
        if stage == pr.BOTH:
            same_answers(category, latest, public_list(pr.repo_path(category)), "the repo file")
        if not dry_run:
            store(observed, key(category, "runs", now), folder)
            store(latest, key(category, "latest"), folder)
    return "{}: {} reads this run, latest holds {}{}".format(
        category, len(observed), len(latest), DRY if dry_run else ", saved and compared")


def save_whole(category: str, now: str, dry_run: bool) -> str:
    """Store the repo file as it is, and ``latest`` from it. Later runs count from here."""
    if pr.STAGE[category] != pr.BOTH:
        return "{}: not in both places, nothing to copy".format(category)
    records = public_list(pr.repo_path(category))
    latest = source_reads.compact(records)
    same_answers(category, latest, records, "the repo file")
    if not dry_run:
        with tempfile.TemporaryDirectory() as folder:
            store(records, key(category, "whole", now), folder)
            store(latest, key(category, "latest"), folder)
    return "{}: whole copy of {} reads, latest holds {}{}".format(
        category, len(records), len(latest), DRY if dry_run else ", saved and compared")


def check(category: str) -> str:
    stage = pr.STAGE[category]
    if stage == pr.REPO:
        return "{}: kept in the repo only".format(category)
    with tempfile.TemporaryDirectory() as folder:
        whole = stamps(category, "whole")
        if not whole:
            raise lake_store.StoreError("{}: no copy in S3 yet".format(category))
        rebuilt = load(key(category, "whole", whole[-1]), folder)
        runs = [s for s in stamps(category, "runs") if s > whole[-1]]
        for stamp in runs:
            rebuilt += load(key(category, "runs", stamp), folder)
        latest = load(key(category, "latest"), folder)
    same_answers(category, latest, rebuilt, "the stored runs")
    size = ""
    if stage == pr.BOTH:
        path = pr.repo_path(category)
        repo = public_list(path)
        if rebuilt != repo:
            raise Differs("{}: {} reads in S3, {} in the repo file, or not the same ones".format(
                category, len(rebuilt), len(repo)))
        size = ", repo file {:.1f} MB".format(os.path.getsize(path) / 1e6)
    return "{}: {} reads match, {} run(s) since the whole copy, last {}{}".format(
        category, len(rebuilt), len(runs), (runs or whole)[-1], size)


def fetch(category: str) -> str:
    if pr.STAGE[category] != pr.PRIVATE:
        return "{}: read from the repo".format(category)
    path = pr.latest_path(category)
    if not lake_store.load(key(category, "latest"), path):
        raise lake_store.StoreError("{}: private, but S3 has no latest".format(category))
    return "{}: {} reads downloaded".format(category, len(pr.read_list(path)))


def _say(text: str) -> None:
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as handle:
            handle.write("- " + text + "\n")


def _failures(work: Callable[[str], str], categories: Iterable[str]) -> Dict[str, str]:
    """{category: why it failed}; one failure does not stop the others."""
    failed = {}
    for category in categories:
        try:
            _say(work(category))
        except (Differs, lake_store.StoreError, OSError, ValueError) as exc:
            failed[category] = str(exc) if str(exc).startswith(category + ":") else "{}: {}".format(category, exc)
    return failed


def check_all(wait: float, sleep=time.sleep, refresh=None) -> Dict[str, str]:
    failed = _failures(check, pr.FILES)
    if failed and wait:
        print("looking again in {:.0f} s: {}".format(wait, "; ".join(failed.values())))
        sleep(wait)
        (refresh or pull)()
        failed = _failures(check, failed)
    return failed


def pull() -> None:
    subprocess.run(["git", "pull", "--quiet", "--ff-only"], cwd=ENGINE_ROOT, check=True)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    one = sub.add_parser("save")
    one.add_argument("--category", required=True, choices=sorted(pr.FILES))
    one.add_argument("--dry-run", action="store_true")
    again = sub.add_parser("whole")
    again.add_argument("--category", required=True, choices=["all", *sorted(pr.FILES)])
    again.add_argument("--dry-run", action="store_true")
    sub.add_parser("check").add_argument("--wait", type=float, default=0)
    sub.add_parser("fetch")
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc).strftime(STAMP)
    if args.command == "check":
        failed = check_all(args.wait)
    elif args.command == "fetch":
        failed = _failures(fetch, pr.FILES)
    else:
        work = save if args.command == "save" else save_whole
        failed = _failures(lambda c: work(c, now, args.dry_run),
                           pr.FILES if args.category == "all" else [args.category])
    for why in failed.values():
        _say("::error::programme reads: " + why)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
