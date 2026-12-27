"""Remove contact addresses from the data files already in the repo (``core.public_text``).

    python3 -m pipeline.scrub_public [--write]      without --write: only counts

New ones are stopped where the workflows commit (``pipeline.commit_owned``).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess

from core.paths import DATA_ROOT
from core.public_text import REMOVED, without_emails


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args(argv)
    names = subprocess.run(["git", "ls-files", "-z", "--", "."], cwd=DATA_ROOT, check=True, capture_output=True).stdout
    for name in filter(None, names.decode().split("\0")):
        path = os.path.join(DATA_ROOT, name)
        try:
            with open(path, encoding="utf-8", newline="") as fh:
                old = fh.read()
        except UnicodeDecodeError:
            continue
        new = without_emails(old)
        if new == old:
            continue
        if name.endswith(".json"):
            json.loads(new)
        print("{}: {} removed".format(name, new.count(REMOVED) - old.count(REMOVED)))
        if args.write:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(new)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
