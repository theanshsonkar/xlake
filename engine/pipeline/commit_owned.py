"""Commit and push the operational files a workflow owns, and only the ones its run changed.

    python3 -m pipeline.commit_owned --owner <name> [--category <cat>] -m "<message>" [--ref main] [--path P ...]

Ownership is ``core.file_owners`` (one writer per file). Among the owner's paths, the files this run changed
against its checkout's HEAD (modified, new; deleted only for owners that propagate deletions) are saved aside;
then, up to 5 times: fetch ``origin <ref>``, check it out fresh, put back only those files, commit as the bot and
push ``HEAD:<ref>``. A file the run did not change is never written, so a run that checked out before another
writer's push can no longer put an old copy back. Changed files the owner does not own are left out with a
warning; with ``--path``, a listed changed file the owner does not own is refused (exit 2).
The repo is public: contact addresses are taken out of every file on the way (``core.public_text``).

Exit 0: pushed, or nothing to commit. 1: every push attempt failed. 2: refused or bad arguments.
Run from anywhere inside the repo; ``--path`` values are relative to the current directory.
"""

import argparse
import os
import random
import subprocess
import sys
import tempfile
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import file_owners  # noqa: E402
from core.public_text import without_emails  # noqa: E402

BOT_NAME = "opportunity-lake-bot"
BOT_EMAIL = "bot@users.noreply.github.com"
WORK_BRANCH = "ci-save"
ATTEMPTS = 5


class Git:
    """The git plumbing this command needs, run at the top of the work tree that holds ``cwd`` (status paths,
    pathspecs and ``rev:path`` are all repo-relative there)."""

    def __init__(self, cwd: str):
        self.cwd = cwd
        self.cwd = self.root()

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(("git",) + args, cwd=self.cwd, check=check, capture_output=True)

    def root(self) -> str:
        return self.run("rev-parse", "--show-toplevel").stdout.decode().strip()

    def changes(self) -> List[file_owners.Change]:
        """Every change in the work tree and index against HEAD, untracked files included."""
        out = self.run("status", "--porcelain=v1", "-z", "--untracked-files=all").stdout.decode("utf-8", "surrogateescape")
        return parse_status(out)

    def fetch(self, ref: str) -> None:
        self.run("fetch", "--quiet", "origin", ref)

    def checkout_fetched(self) -> None:
        self.run("reset", "--quiet", "--hard")
        self.run("checkout", "--quiet", "-f", "-B", WORK_BRANCH, "FETCH_HEAD")

    def blob(self, rev: str, path: str) -> Optional[str]:
        """The blob id of ``path`` at ``rev``, or None when it is not there."""
        result = self.run("rev-parse", "--verify", "--quiet", "{}:{}".format(rev, path), check=False)
        if result.returncode != 0:
            return None
        return result.stdout.decode().strip() or None

    def show(self, rev: str, path: str) -> bytes:
        return self.run("show", "{}:{}".format(rev, path)).stdout

    def merge_text(self, ours: bytes, base: bytes, theirs: bytes) -> Optional[bytes]:
        """Line-by-line three-way merge (``git merge-file``); None on a conflict."""
        with tempfile.TemporaryDirectory() as tmp:
            names = []
            for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
                names.append(os.path.join(tmp, name))
                with open(names[-1], "wb") as handle:
                    handle.write(data)
            result = subprocess.run(("git", "merge-file", "-p") + tuple(names), cwd=self.cwd, capture_output=True)
        return result.stdout if result.returncode == 0 else None

    def stage(self, path: str) -> None:
        self.run("add", "--", path)

    def stage_deletion(self, path: str) -> None:
        self.run("rm", "--quiet", "--cached", "--ignore-unmatch", "--", path)

    def has_staged(self) -> bool:
        return self.run("diff", "--cached", "--quiet", check=False).returncode != 0

    def commit(self, message: str) -> None:
        self.run("-c", "user.name=" + BOT_NAME, "-c", "user.email=" + BOT_EMAIL, "commit", "--quiet", "-m", message)

    def push(self, ref: str) -> bool:
        result = self.run("push", "--quiet", "origin", "HEAD:" + ref, check=False)
        if result.returncode != 0:
            print(result.stderr.decode(errors="replace").strip(), file=sys.stderr, flush=True)
        return result.returncode == 0


def parse_status(porcelain_z: str) -> List[file_owners.Change]:
    """``git status --porcelain=v1 -z`` -> [(kind, path)]; a rename is a deletion plus an addition."""
    changes: List[file_owners.Change] = []
    items = porcelain_z.split("\0")
    index = 0
    while index < len(items):
        item = items[index]
        index += 1
        if len(item) < 4:
            continue
        code, path = item[:2], item[3:]
        if "R" in code or "C" in code:
            source = items[index] if index < len(items) else ""
            index += 1
            if "R" in code and source:
                changes.append(("deleted", source))
            changes.append(("added", path))
        elif code == "??" or "A" in code:
            changes.append(("added", path))
        elif "D" in code:
            changes.append(("deleted", path))
        else:
            changes.append(("modified", path))
    return changes


def _public(data: bytes) -> bytes:
    """The file as it may be published; a file that is not text goes through unchanged."""
    try:
        return without_emails(data.decode("utf-8")).encode("utf-8")
    except UnicodeDecodeError:
        return data


def _save(root: str, commit: Sequence[file_owners.Change]) -> Dict[str, Optional[Tuple[bytes, int]]]:
    """path -> (bytes, mode) for files to write, None for files to delete."""
    saved: Dict[str, Optional[Tuple[bytes, int]]] = {}
    for kind, path in commit:
        if kind == "deleted":
            saved[path] = None
            continue
        full = os.path.join(root, path)
        with open(full, "rb") as handle:
            saved[path] = (_public(handle.read()), os.stat(full).st_mode & 0o777)
    return saved


def _apply(git: Git, root: str, saved: Dict[str, Optional[Tuple[bytes, int]]]) -> None:
    for path, content in sorted(saved.items()):
        full = os.path.join(root, path)
        if content is None:
            if os.path.lexists(full):
                os.unlink(full)
            git.stage_deletion(path)
            continue
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as handle:
            handle.write(content[0])
        os.chmod(full, content[1])
        git.stage(path)


def commit_owned(git: Git, entry: file_owners.Owner, message: str, ref: str = "main",
                 paths: Optional[Sequence[str]] = None, attempts: int = ATTEMPTS,
                 sleep: Callable[[float], None] = time.sleep) -> int:
    root = git.root()
    commit, skipped, refused = file_owners.select(entry, git.changes(), paths)
    if refused:
        for kind, path in refused:
            print("commit_owned: refused: {} is not owned by {} ({})".format(path, entry.name, kind), flush=True)
        return 2
    # A changed operational file this owner may not commit is worth a warning (another writer's file);
    # anything else the run left behind (shards, logs) is only counted.
    operational = [(kind, path) for kind, path in skipped if path.startswith(file_owners.OPS)]
    for kind, path in operational[:20]:
        print("::warning::commit_owned: not committed by {} (not its file, or a deletion it does not "
              "propagate): {} {}".format(entry.name, kind, path), flush=True)
    if len(operational) > 20:
        print("::warning::commit_owned: ... and {} more not committed".format(len(operational) - 20), flush=True)
    if len(skipped) > len(operational):
        print("commit_owned {}: {} other changed path(s) left uncommitted".format(
            entry.name, len(skipped) - len(operational)), flush=True)
    if not commit:
        print("commit_owned {}: nothing to commit".format(entry.name), flush=True)
        return 0
    saved = _save(root, commit)
    base = {path: git.blob("HEAD", path) for path in saved}
    base_text = {path: git.show("HEAD", path) for path in saved
                 if entry.merge_hand_edits and base[path] is not None}
    print("commit_owned {}: {} file(s) changed by this run -> {}".format(entry.name, len(saved), ref), flush=True)
    warned = set()
    for attempt in range(1, attempts + 1):
        git.fetch(ref)
        apply = dict(saved)
        for path in sorted(saved):
            if git.blob("FETCH_HEAD", path) == base[path]:
                continue
            mergeable = (entry.merge_hand_edits and saved[path] is not None and base[path] is not None
                         and git.blob("FETCH_HEAD", path) is not None)
            if mergeable:
                merged = git.merge_text(saved[path][0], base_text[path], git.show("FETCH_HEAD", path))
                if merged is None:
                    print("::error::commit_owned: {} was edited on {} since this run checked out and the edit "
                          "conflicts with this run's change; nothing committed".format(path, ref), flush=True)
                    return 1
                apply[path] = (merged, saved[path][1])
                print("commit_owned {}: merged a change made to {} on {} since checkout".format(
                    entry.name, path, ref), flush=True)
            elif path not in warned:
                # Only this owner should write the file: a change since our checkout is a second writer
                # (a hand edit or an overlapping run of the same workflow). This run's copy replaces it.
                print("::warning::commit_owned: {} changed on {} since this run checked out; "
                      "replacing it with this run's copy".format(path, ref), flush=True)
                warned.add(path)
        git.checkout_fetched()
        _apply(git, root, apply)
        if not git.has_staged():
            print("commit_owned {}: nothing to commit".format(entry.name), flush=True)
            return 0
        git.commit(message)
        if git.push(ref):
            print("commit_owned {}: pushed on attempt {}".format(entry.name, attempt), flush=True)
            return 0
        if attempt < attempts:
            sleep(attempt * 5 + random.randint(0, 9))
    print("commit_owned {}: push failed after {} attempts".format(entry.name, attempts), flush=True)
    return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--owner", required=True, help="owner name in core.file_owners (category for a category run)")
    parser.add_argument("--category", help="the category, for --owner category")
    parser.add_argument("-m", "--message", required=True)
    parser.add_argument("--ref", default="main", help="branch to push to (default main)")
    parser.add_argument("--path", action="append", dest="paths", help="commit only these paths (refuse unowned ones)")
    args = parser.parse_args(argv)
    try:
        entry = file_owners.owner(args.owner, args.category)
    except KeyError as exc:
        print("commit_owned: {}".format(exc.args[0]), file=sys.stderr)
        return 2
    git = Git(os.getcwd())
    paths = None
    if args.paths:
        root = os.path.realpath(git.root())
        paths = [os.path.relpath(os.path.realpath(p), root).replace(os.sep, "/") for p in args.paths]
    return commit_owned(git, entry, args.message, ref=args.ref, paths=paths)


if __name__ == "__main__":
    raise SystemExit(main())
