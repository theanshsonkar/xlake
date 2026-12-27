"""Put one shard back to a dated copy. Practice by default: shows what would change, writes nothing.

    python3 -m pipeline.restore_shard SHARD                                 list the copies
    python3 -m pipeline.restore_shard SHARD --backup STAMP                  practice
    python3 -m pipeline.restore_shard SHARD --backup STAMP --copy           full run on a copy, under restore-copy/
    python3 -m pipeline.restore_shard SHARD --backup STAMP --execute CODE   real (owner's approval first)

CODE is printed by the practice run and stands for exactly that copy over exactly that current data:
when either has changed since, the real run refuses. Before writing, the current data is copied, byte
for byte, to ``archive/before-restore/``; that copy can be restored the same way. Nothing is ever deleted.
Only the lake shard is written: serving stores and indexes follow with the shard's next live run.
Exit 0 done, 1 refused or failed. Only counts are printed.
"""
from __future__ import annotations

import argparse
import collections
import filecmp
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Dict, List, NamedTuple, Optional

from core import lake_copies, lifecycle, shards
from pipeline import lake_store
from pipeline.publish_supabase import stable_id

READABLE, DAMAGED, ABSENT = "readable", "damaged", "absent"


class Refused(RuntimeError):
    """The restore is not safe or not allowed as asked; nothing was written."""


class Plan(NamedTuple):
    shard: str
    stamp: str
    sources: Dict[str, str]           # lake file name -> key of the dated copy
    current: Dict[str, Optional[str]]  # lake file name -> fingerprint now, None when absent
    code: str


def lake_key(name: str, root: str = "") -> str:
    return "{}{}/{}.json".format(root, shards.S3_SHARD_PREFIX, name)


def file_names(shard: str) -> List[str]:
    """The shard's lake files; the main file last, so it is replaced only after its companion."""
    return ([shard + ".hidden"] if shards.is_job_shard(shard) else []) + [shard]


def copies(shard: str) -> Dict[str, Dict[bool, str]]:
    return lake_copies.of_shard(
        lake_store.list_keys(lake_copies.RUNS + shard) + lake_store.list_keys(lake_copies.BEFORE_RESTORE + shard), shard)


def make_plan(shard: str, stamp: str, root: str = "") -> Plan:
    found = copies(shard).get(stamp)
    if not found:
        raise Refused("no copy of {} from {}".format(shard, stamp))
    sources = {shard + (".hidden" if hidden else ""): key for hidden, key in found.items()}
    current = {name: lake_store.etag(lake_key(name, root)) for name in file_names(shard)}
    for name, tag in current.items():
        if tag and name not in sources:
            raise Refused("the copy has no {} file but the lake has one: they would not match".format(name))
    parts = [shard, stamp] + ["{}={}<{}".format(n, current[n], lake_store.etag(sources[n])) for n in sorted(sources)]
    return Plan(shard, stamp, sources, current, hashlib.sha256("|".join(parts).encode()).hexdigest()[:12])


def rows_of(path: str) -> Dict[str, tuple]:
    """{id: (content hash, state)}"""
    return {stable_id(r): (hashlib.sha1(json.dumps(r, sort_keys=True).encode()).digest(), lifecycle.state(r))
            for r in shards.read_rows(path)}


def load_backup(plan: Plan, name: str, path: str) -> Dict[str, tuple]:
    """Download one file of the copy and check that it is a whole, non-empty file of this shard."""
    try:
        if not lake_store.load(plan.sources[name], path):
            raise Refused("the copy {} is gone".format(plan.sources[name]))
        rows = shards.read_rows(path)
    except ValueError as exc:
        raise Refused("the copy of {} cannot be used: {}".format(name, exc))
    if not rows and name == plan.shard:
        raise Refused("the copy of {} is empty".format(name))
    strangers = sum(1 for r in rows if shards.shard_of(r) != plan.shard)
    if strangers:
        raise Refused("{} rows in the copy of {} belong to another shard".format(strangers, name))
    del rows
    return rows_of(path)


def load_current(name: str, path: str) -> tuple:
    """(state, rows): a damaged file is what a restore is for; an unanswered read stops it (StoreError)."""
    try:
        if not lake_store.load(lake_key(name), path):
            return ABSENT, {}
        return READABLE, rows_of(path)
    except ValueError:
        return DAMAGED, {}


def compare(name: str, state: str, now: Dict[str, tuple], then: Dict[str, tuple]) -> str:
    def states(rows):
        return " ".join("{}={}".format(k, v) for k, v in sorted(collections.Counter(s for _, s in rows.values()).items()))
    both = now.keys() & then.keys()
    changed = sum(1 for k in both if now[k][0] != then[k][0])
    return "\n".join([
        "{}: the file now is {}".format(name, state),
        "  rows now {} ({})".format(len(now), states(now)),
        "  rows in the copy {} ({})".format(len(then), states(then)),
        "  would come back {}, would leave the lake {}, would change {}, same {}".format(
            len(then.keys() - now.keys()), len(now.keys() - then.keys()), changed, len(both) - changed)])


def apply(plan: Plan, folder: str, now: str, root: str = "") -> None:
    """Save the current files, then write the copy's files (already in ``folder``) and read them back."""
    kept = {}
    for name in (n for n in file_names(plan.shard) if plan.current[n]):
        kept[name] = lake_copies.key_of(root + lake_copies.BEFORE_RESTORE, name, now)
        lake_store.copy(lake_key(name, root), kept[name])
        print("current {} saved as {}".format(name, kept[name]))
    for name in file_names(plan.shard):
        if lake_store.etag(lake_key(name, root)) != plan.current[name]:
            raise Refused("{} changed while this ran".format(name))
    names = [n for n in file_names(plan.shard) if n in plan.sources]
    try:
        for name in names:
            lake_store.save(os.path.join(folder, name), lake_key(name, root))
        for name in names:
            back = os.path.join(folder, name + ".back")
            if not lake_store.load(lake_key(name, root), back) or not filecmp.cmp(back, os.path.join(folder, name), False):
                raise lake_store.StoreError("{} read back differs from the copy".format(name))
    except (lake_store.StoreError, ValueError) as exc:
        raise RuntimeError("STOPPED PART WAY: {}. The data from before is safe: --backup {}".format(
            exc, now if kept else "(there was none)"))
    print("restored {} to {}: {}".format(plan.shard, plan.stamp, ", ".join(lake_key(n, root) for n in names)))


def run(shard: str, stamp: str, to_copy: bool, code: Optional[str], now: str) -> None:
    plan = make_plan(shard, stamp)
    if code is not None and code != plan.code:
        raise Refused("the code does not match: the data or the copy is not what the practice run saw. Practice again")
    with tempfile.TemporaryDirectory() as folder:
        for name in plan.sources:
            then = load_backup(plan, name, os.path.join(folder, name))
            print(compare(name, *load_current(name, os.path.join(folder, name + ".now")), then))
        if to_copy:
            root = "restore-copy/{}/".format(now)
            for name in (n for n in file_names(shard) if plan.current[n]):
                lake_store.copy(lake_key(name), lake_key(name, root))
            apply(make_plan(shard, stamp, root), folder, now, root)
            print("ON A COPY ONLY, under {}. The lake was not touched".format(root))
        elif code is not None:
            apply(plan, folder, now)
        else:
            print("PRACTICE: nothing was written. Code for this exact restore: {}".format(plan.code))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("shard", choices=shards.ALL_SHARDS)
    ap.add_argument("--backup", metavar="STAMP")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--copy", action="store_true", help="do the whole restore on a copy")
    mode.add_argument("--execute", metavar="CODE", help="write the lake; CODE from the practice run")
    args = ap.parse_args(argv)
    if not args.backup and (args.copy or args.execute is not None):
        ap.error("--copy and --execute need --backup")
    try:
        if args.backup:
            run(args.shard, args.backup, args.copy, args.execute, datetime.now(timezone.utc).strftime(lake_copies.STAMP))
        else:
            for stamp, files in copies(args.shard).items():
                print(stamp, files[False])
    except (Refused, lake_store.StoreError) as exc:
        print("::error::REFUSED, the lake was not changed: {}".format(exc))
        return 1
    except RuntimeError as exc:
        print("::error::{}".format(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
