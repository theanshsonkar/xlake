"""Per-category lake shards.

Jobs/internships stay in the main lake (``lake/opportunities.json``). Every
other category lives in its own shard (``lake/shards/<name>.json``) so a run
only restores, mutates, syncs and publishes that one category.

A row belongs to a shard by ``(record_type, category)``; anything that matches
no shard (jobs, internships, unknown programme categories) stays in main, so a
split never loses a row.
"""
from __future__ import annotations

import json
import os
from typing import Dict, Iterable, List, Optional, Tuple

from core import lifecycle
from core.paths import LAKE_DIR

SHARDS_DIR = os.path.join(LAKE_DIR, "shards")
# Slug registries (reference-site URLs) live beside the shards, not among them, so
# tools that read every *.json in the shards directory never see them.
SLUGS_DIR = os.path.join(LAKE_DIR, "slugs")
S3_SHARD_PREFIX = "lake/shards"
MAIN = "main"

# shard -> [(record_type, category or None for any)]
SHARD_SCOPES: Dict[str, List[Tuple[str, Optional[str]]]] = {
    "hackathons": [("hackathon", None)],
    "fellowships": [("programme", "fellowship")],
    "scholarships": [("programme", "scholarship")],
    "grants": [("programme", "grant")],
    "research": [("programme", "research")],
    "open_source": [("programme", "open-source-programmes"), ("contribution", None)],
    "startup": [("programme", "startup-founder")],
    "community": [("programme", "community")],
    "internship_programmes": [("programme", "internship")],
}

# Jobs/internships shard by ATS platform (the row's own `platform`, which is
# stable even when is_internship flips). `jobs-other` is the catch-all, so a
# job row always has a shard and a split never loses one.
JOB_SHARD_PLATFORMS: Dict[str, Tuple[str, ...]] = {
    "jobs-greenhouse": ("greenhouse",),
    "jobs-lever": ("lever",),
    "jobs-ashby": ("ashby",),
    "jobs-workable": ("workable",),
    "jobs-workday": ("workday",),
    "jobs-keka": ("keka",),
    # Employers' own careers sites, read page by page (adapters/careersite): a slow, polite crawl
    # with its own leg, so it never uses up the time of the quick board feeds in jobs-other.
    "jobs-careersite": ("careersite",),
    "jobs-internships": ("unstop", "zshah101-list"),
}
JOB_OTHER = "jobs-other"
JOB_SHARDS = list(JOB_SHARD_PLATFORMS) + [JOB_OTHER]
CATEGORY_SHARDS = list(SHARD_SCOPES)
ALL_SHARDS = CATEGORY_SHARDS + JOB_SHARDS


def is_job_shard(name: str) -> bool:
    return name in JOB_SHARDS


def job_shard_of_platform(platform: Optional[str]) -> str:
    for name, plats in JOB_SHARD_PLATFORMS.items():
        if platform in plats:
            return name
    return JOB_OTHER


# Drop guard: ignore tiny shards (a 3 -> 1 change is noise, not data loss).
DROP_GUARD_MIN_ROWS = 10
DROP_GUARD_RATIO = 0.5


def shard_of(row: dict) -> str:
    """Return the shard name for a row, or MAIN."""
    if not isinstance(row, dict):
        return MAIN
    rtype, cat = row.get("record_type"), row.get("category")
    if not rtype:  # job / internship row
        return job_shard_of_platform(row.get("platform"))
    for name, scopes in SHARD_SCOPES.items():
        for t, c in scopes:
            if rtype == t and (c is None or cat == c):
                return name
    return MAIN


def split_rows(rows: Iterable[dict]) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {MAIN: [], **{n: [] for n in ALL_SHARDS}}
    for r in rows:
        out[shard_of(r)].append(r)
    return out


def combine(main_rows: Iterable[dict], shards: Dict[str, List[dict]]) -> List[dict]:
    """Whole lake = main rows + shard rows. A present shard is authoritative:
    main rows of that shard's categories (stale pre-migration copies) are
    dropped so nothing is duplicated."""
    present = set(shards)
    out = [r for r in main_rows if shard_of(r) not in present]
    for name in sorted(shards):
        out.extend(shards[name])
    return out


def hidden_path(name: str, shards_dir: str = SHARDS_DIR) -> str:
    """Companion hidden store of a job shard (not published)."""
    if not is_job_shard(name):
        raise ValueError("only job shards have a hidden store: %r" % name)
    return os.path.join(shards_dir, name + ".hidden.json")


def slugs_path(name: str, slugs_dir: str = SLUGS_DIR) -> str:
    """Slug registry of a category shard (reference-site URLs; shape in
    ``pipeline.reference_doc.update_registry``): ``lake/slugs/<name>.json`` in S3."""
    if name not in CATEGORY_SHARDS:
        raise ValueError("only category shards have a slug registry: %r" % name)
    return os.path.join(slugs_dir, name + ".json")


def load_slugs(name: str, slugs_dir: str = SLUGS_DIR) -> Optional[dict]:
    """The slug registry of a category shard, or None when there is none yet."""
    p = slugs_path(name, slugs_dir)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("invalid slug registry shape in {}".format(p))
    return data


def save_slugs(name: str, registry: dict, slugs_dir: str = SLUGS_DIR) -> str:
    p = slugs_path(name, slugs_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(registry, fh, ensure_ascii=False, indent=0, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, p)
    return p


def shard_path(name: str, shards_dir: str = SHARDS_DIR) -> str:
    if name not in ALL_SHARDS:
        raise ValueError("unknown shard %r (valid: %s)" % (name, ", ".join(ALL_SHARDS)))
    return os.path.join(shards_dir, name + ".json")


def read_rows(path: str) -> List[dict]:
    """Load a lake file (main lake, shard, hidden store or a collector's working
    copy); [] when it does not exist. Every row passes through ``lifecycle.migrate``,
    so rows written before the single lifecycle field enter the engine in the
    current shape. This is the one way lake rows are read from disk."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError("invalid lake file shape in {}".format(path))
    return lifecycle.migrate_rows(data)


def save_shard_hidden(name: str, rows: List[dict], shards_dir: str = SHARDS_DIR) -> str:
    p = hidden_path(name, shards_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False)
    os.replace(tmp, p)
    return p


def load_shard(name: str, shards_dir: str = SHARDS_DIR) -> Optional[List[dict]]:
    p = shard_path(name, shards_dir)
    return read_rows(p) if os.path.exists(p) else None


def save_shard(name: str, rows: List[dict], shards_dir: str = SHARDS_DIR) -> str:
    p = shard_path(name, shards_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False)
    os.replace(tmp, p)
    return p


def load_all_shards(shards_dir: str = SHARDS_DIR) -> Dict[str, List[dict]]:
    out = {}
    for name in ALL_SHARDS:
        rows = load_shard(name, shards_dir)
        if rows is not None:
            out[name] = rows
    return out


def load_whole_lake(main_path: str, shards_dir: str = SHARDS_DIR) -> List[dict]:
    """Main lake combined with any shards present locally."""
    main = read_rows(main_path) if os.path.exists(main_path) else []
    return combine(main, load_all_shards(shards_dir))


def drop_guard(previous: int, new: int, forced: bool = False) -> Optional[str]:
    """Return an error message if the shard shrank by more than 50%."""
    if forced or previous < DROP_GUARD_MIN_ROWS:
        return None
    if new < previous * DROP_GUARD_RATIO:
        return ("row count dropped %d -> %d (>%d%%); refusing. Re-run with "
                "retire_force including this category if intended."
                % (previous, new, int((1 - DROP_GUARD_RATIO) * 100)))
    return None
