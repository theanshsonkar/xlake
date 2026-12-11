"""Source read states from the programme observation files (I/O around ``core.read_state``).

``Reads`` loads, per benchmark category, the latest read state of every source (by ``source_id``) and
of every official URL, from ``data/operations/<kind>_programmes_observations.json``. Observation
files are large, so a category is loaded on first use. A missing or unreadable file means "no reads
known" (never a state): coverage then keeps its old answer. Mapping a benchmark item to its sources
lives in ``pipeline.benchmark_seeds`` (it owns the seed format).
"""
import json
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import read_state  # noqa: E402
from core.paths import OPERATIONS_DIR  # noqa: E402
from core.url_clean import is_clean_url  # noqa: E402

# Benchmark category -> observation file written by that category's collector.
OBSERVATION_FILES = {
    "scholarships": "scholarship_programmes_observations.json",
    "fellowships": "fellowship_programmes_observations.json",
    "research": "research_programmes_observations.json",
    "grants": "grant_programmes_observations.json",
    "community": "community_programmes_observations.json",
    "open_source": "programmes_observations.json",
    "startup": "startup_founder_programmes_observations.json",
    "internships": "internship_programmes_observations.json",
}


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


class Reads:
    """Latest read state per source id and per official URL, per category."""

    def __init__(self, operations_dir=OPERATIONS_DIR):
        self.dir = operations_dir
        self._index = {}

    def _load(self, category):
        if category not in self._index:
            by_source, by_url = {}, {}
            name = OBSERVATION_FILES.get(category)
            path = os.path.join(self.dir, name) if name else ""
            try:
                with open(path, encoding="utf-8") as handle:
                    observations = json.load(handle)
                if isinstance(observations, list):
                    # A read of a junk-suffixed URL (markdown dragged in by link extraction) is not a read of
                    # the real page: the healed URL gets a fresh read instead of inheriting its failures.
                    observations = [o for o in observations if isinstance(o, dict)
                                    and is_clean_url(o.get("official_url") or "")]
                    by_source = read_state.latest_by_source(observations)
                    by_url = read_state.latest_by(observations, lambda o: url_key(o.get("official_url")))
            except (OSError, ValueError):
                pass
            self._index[category] = (by_source, by_url)
        return self._index[category]

    def of(self, category, source_id=None, url=None):
        """Latest state record for a source id and/or URL (the newer when both are known), or None."""
        by_source, by_url = self._load(category)
        return newest([by_source.get(source_id) if source_id else None, by_url.get(url_key(url)) if url else None])
