"""Source read states from the programme observation files (I/O around ``core.read_state``).

``Reads`` loads, per benchmark category, the latest read state of every source (by ``source_id``) and
of every official URL. ``core.programme_reads`` says where they are kept: for a category still in the
repo a missing or unreadable file means "no reads known" (never a state) and coverage keeps its old
answer; for a private one the workflow downloads them first (``pipeline.programme_reads_store fetch``)
and a missing file is an error. Files are large, so a category is loaded on first use. Mapping a benchmark item to its sources
lives in ``pipeline.benchmark_seeds`` (it owns the seed format).
"""
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import programme_reads, read_state  # noqa: E402
from core.paths import OPERATIONS_DIR  # noqa: E402
from core.url_clean import is_clean_url  # noqa: E402

# Benchmark category -> the category run that reads it (only one name differs).
RUN_CATEGORY = {**{category: category for category in programme_reads.FILES}, "internships": "internship_programmes"}
OBSERVATION_FILES = {name: programme_reads.FILES[category] for name, category in RUN_CATEGORY.items()}


def url_key(url):
    from categories.programme_core import _normalise_programme_url
    return _normalise_programme_url(url) if url else None


def newest(records):
    """The most recent record (None entries ignored), or None."""
    records = [r for r in records if r]
    return max(records, key=lambda r: r["checked_at"]) if records else None


def best_of_sources(records):
    """One read for an item read through several sources: an ``ok`` read when any source was read
    fine (the official site is reachable), else the newest failure."""
    records = [r for r in records if r]
    return newest([r for r in records if r["state"] == read_state.OK] or records)


def index(observations):
    """(latest state record per source id, latest per official URL)."""
    # A read of a junk-suffixed URL (markdown dragged in by link extraction) is not a read of
    # the real page: the healed URL gets a fresh read instead of inheriting its failures.
    clean = _clean(observations)
    return read_state.latest_by_source(clean), read_state.latest_by(clean, _observed_url)


def compact(observations):
    """The few reads that give the same ``index`` as all of them, also after later reads are added."""
    return programme_reads.compact(_clean(observations), _observed_url)


def _clean(observations):
    return [o for o in observations if isinstance(o, dict) and is_clean_url(o.get("official_url") or "")]


def _observed_url(observation):
    return url_key(observation.get("official_url"))


class Reads:
    """Latest read state per source id and per official URL, per category."""

    def __init__(self, operations_dir=OPERATIONS_DIR):
        self.dir = operations_dir
        self._index = {}

    def _load(self, category):
        if category not in self._index:
            self._index[category] = index(self._observations(category))
        return self._index[category]

    def _observations(self, category):
        run = RUN_CATEGORY.get(category)
        if run is None:
            return []
        if self.dir == OPERATIONS_DIR and programme_reads.STAGE[run] == programme_reads.PRIVATE:
            return programme_reads.read_list(programme_reads.latest_path(run))
        try:
            return programme_reads.read_list(os.path.join(self.dir, programme_reads.FILES[run]))
        except (OSError, ValueError):
            return []

    def of(self, category, source_id=None, url=None):
        """Latest state record for a source id and/or URL (the newer when both are known), or None."""
        by_source, by_url = self._load(category)
        return newest([by_source.get(source_id) if source_id else None, by_url.get(url_key(url)) if url else None])
