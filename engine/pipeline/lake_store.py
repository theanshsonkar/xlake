"""Python side of ``scripts/lake_s3.sh``, the one way lake files move between S3 and disk."""
from __future__ import annotations

import os
import subprocess
from typing import List, Optional

from core.paths import ENGINE_ROOT

SCRIPT = os.path.join(ENGINE_ROOT, "scripts", "lake_s3.sh")
NOT_FOUND, DAMAGED_CODE = 44, 45


class StoreError(RuntimeError):
    """S3 did not answer or refused: nothing is known about the object."""


class Damaged(ValueError):
    """The object exists but cannot be read as a lake file."""


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", SCRIPT, *args], capture_output=True, text=True)


def _checked(*args: str) -> str:
    done = _run(*args)
    if done.returncode:
        raise StoreError("{} failed: {}".format(" ".join(args[:2]), done.stderr.strip()[-300:]))
    return done.stdout


def list_keys(prefix: str) -> List[str]:
    return _checked("list", prefix).split()


def etag(key: str) -> Optional[str]:
    """The object's fingerprint, or None when there is no such object."""
    done = _run("etag", key)
    if done.returncode == NOT_FOUND:
        return None
    if done.returncode:
        raise StoreError("etag {} failed: {}".format(key, done.stderr.strip()[-300:]))
    return done.stdout.strip()


def load(key: str, path: str) -> bool:
    """Download to ``path``; False when there is no such object."""
    done = _run("get", key, path)
    if done.returncode == NOT_FOUND:
        return False
    if done.returncode == DAMAGED_CODE:
        raise Damaged(done.stderr.strip()[-300:])
    if done.returncode:
        raise StoreError("get {} failed: {}".format(key, done.stderr.strip()[-300:]))
    return True


def save(path: str, key: str) -> None:
    _checked("save", path, key)


def copy(key: str, new_key: str) -> None:
    _checked("copy", key, new_key)


def folder(prefix: str, path: str) -> None:
    _checked("folder", prefix, path)
