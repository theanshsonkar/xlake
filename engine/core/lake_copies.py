"""Names of the dated shard copies in S3 (pure): every live run leaves one under ``archive/shards/``,
a restore leaves the data it replaced under ``archive/before-restore/``."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Dict, Iterable, NamedTuple, Optional

RUNS, BEFORE_RESTORE = "archive/shards/", "archive/before-restore/"
STAMP = "%Y%m%dT%H%M%SZ"
_KEY = re.compile(r"(archive/(?:shards|before-restore)/)([a-z_-]+)(\.hidden)?-(\d{8}T\d{6}Z)\.json\.gz")


class Copy(NamedTuple):
    folder: str
    shard: str
    hidden: bool
    stamp: str

    @property
    def at(self) -> datetime:
        return datetime.strptime(self.stamp, STAMP).replace(tzinfo=timezone.utc)


def parse(key: str) -> Optional[Copy]:
    m = _KEY.fullmatch(key)
    return Copy(m[1], m[2], bool(m[3]), m[4]) if m else None


def key_of(folder: str, name: str, stamp: str) -> str:
    """``name``: the shard, or ``<shard>.hidden``."""
    return "{}{}-{}.json.gz".format(folder, name, stamp)


def of_shard(keys: Iterable[str], shard: str) -> Dict[str, Dict[bool, str]]:
    """{stamp: {hidden?: key}} of one shard's copies that hold its main file."""
    out: Dict[str, Dict[bool, str]] = {}
    for key in keys:
        c = parse(key)
        if c and c.shard == shard:
            files = out.setdefault(c.stamp, {})
            if c.hidden in files:
                raise ValueError("two copies carry the time {}".format(c.stamp))
            files[c.hidden] = key
    return {stamp: files for stamp, files in sorted(out.items()) if False in files}
