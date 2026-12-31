"""Where each category's programme reads (observations) are kept, and their compact form (pure but for ``record``).

A category moves through three stages, one at a time and only forwards:

  repo     every run appends to ``data/operations/<file>`` in the repo; readers use that file
  both     the same, and each run also saves its own reads to private S3; readers still use the repo file
  private  S3 only; readers use S3's ``latest``

In S3, under ``observations/<category>/``: ``whole/<time>`` (the repo file as it was), ``runs/<time>``
(one run's reads, never rewritten) and ``latest`` (the newest read of every source and URL: all a reader needs).
"""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Callable, Dict, Iterable, List, Optional

from core import read_state
from core.paths import LAKE_DIR, OPERATIONS_DIR

REPO, BOTH, PRIVATE = "repo", "both", "private"

FILES: Dict[str, str] = {
    "scholarships": "scholarship_programmes_observations.json",
    "fellowships": "fellowship_programmes_observations.json",
    "research": "research_programmes_observations.json",
    "grants": "grant_programmes_observations.json",
    "community": "community_programmes_observations.json",
    "open_source": "programmes_observations.json",
    "startup": "startup_founder_programmes_observations.json",
    "internship_programmes": "internship_programmes_observations.json",
}
STAGE: Dict[str, str] = {category: PRIVATE for category in FILES}

# On disk beside the lake, never committed: this run's reads, and S3's ``latest`` as downloaded for a reader.
RUN_DIR = os.path.join(LAKE_DIR, "observations", "run")
LATEST_DIR = os.path.join(LAKE_DIR, "observations", "latest")


def category_of(path: str) -> Optional[str]:
    """The category whose repo file ``path`` is; None for any other path (a test's, a tool's own copy)."""
    folder, name = os.path.split(os.path.abspath(path)) if path else ("", "")
    if folder != os.path.abspath(OPERATIONS_DIR):
        return None
    return next((category for category, file in FILES.items() if file == name), None)


def repo_path(category: str) -> str:
    return os.path.join(OPERATIONS_DIR, FILES[category])


def run_path(category: str) -> str:
    return os.path.join(RUN_DIR, category + ".json")


def latest_path(category: str) -> str:
    return os.path.join(LATEST_DIR, category + ".json")


def read_list(path: str) -> List[Dict[str, Any]]:
    """The records of an observations file; raises when it is missing or not a list."""
    with open(path, encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, list):
        raise ValueError("not a list of reads: {}".format(path))
    return value


def write_list(path: str, records: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".reads-", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(records, handle, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _append(path: str, observed: List[Dict[str, Any]]) -> None:
    write_list(path, (read_list(path) if os.path.exists(path) else []) + observed)


def record(path: str, observed: List[Dict[str, Any]]) -> None:
    """Keep one run's reads where the category's stage says. A collector calls this once per run."""
    category = category_of(path)
    stage = STAGE[category] if category else REPO
    if stage != PRIVATE:
        _append(path, observed)
    if stage != REPO:
        _append(run_path(category), observed)


def compact(observations: Iterable[Dict[str, Any]], url_key: Callable) -> List[Dict[str, Any]]:
    """Only the reads that are the newest of their source or their URL, in their own order:
    ``newest_by`` gives the same answers for the result, also after later reads are added to it."""
    observations = list(observations)
    keep = {id(o) for key in (read_state.source_key, url_key)
            for o in read_state.newest_by(observations, key).values()}
    return [o for o in observations if id(o) in keep]
