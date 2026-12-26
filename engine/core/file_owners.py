"""Who writes which committed operational file: one writer per file.

Every workflow that commits data to the repo commits only the files its owner entry matches
(``pipeline.commit_owned``), and only the ones its own run changed. A file with two writers lets the run that
checked out first push its stale copy over the other's fresh one, so no path may match two owners
(tests/test_file_owners.py checks it against every file in ``data/operations``).

Paths are repo-relative. Patterns use ``fnmatch`` (``*`` also crosses ``/``). Pure data and functions.
"""

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

OPS = "engine/data/operations/"


@dataclass(frozen=True)
class Owner:
    name: str
    patterns: Tuple[str, ...]
    # Whether a file this run deleted is deleted on the branch too. Only owners that regenerate a whole
    # family of files (and whose old commit step removed files) do; everyone else only adds and updates.
    propagate_deletions: bool = False
    # Files that people also edit by hand (the board registry). A change that reached the branch after this
    # run checked out is merged line by line with the run's copy instead of being replaced; a conflict fails
    # the commit, so a hand edit is never lost.
    merge_hand_edits: bool = False

    def owns(self, path: str) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in self.patterns)


def _ops(*names: str) -> Tuple[str, ...]:
    return tuple(OPS + name for name in names)


# Category run -> (operational file prefix, org_names stem, hub seed stem or None, extra files).
# The file prefixes are the collectors' own (categories/<category>/*: observations_path, verifications_path);
# the seed stem is core.seed_health.stem_for_category of the collector's config category.
_CATEGORY_FILES: Dict[str, Tuple[Optional[str], Optional[str], Optional[str], Tuple[str, ...]]] = {
    "hackathons": (None, "hackathons", None, ()),
    "fellowships": ("fellowship_programme", "fellowships", "fellowships", ()),
    "scholarships": ("scholarship_programme", "scholarships", "scholarships", ("nsp_schemes.json",)),
    "grants": ("grant_programme", "grants", "grants", ()),
    "research": ("research_programme", "research", "research", ()),
    "open_source": ("programme", "open_source", "open_source", ()),
    "startup": ("startup_founder_programme", "startup", "startup_founder", ()),
    "community": ("community_programme", "community", "community", ()),
    "internship_programmes": ("internship_programme", "internship_programmes", "internship_programmes", ()),
}
CATEGORIES = tuple(_CATEGORY_FILES)

# hub-seeds writes these seed files (categories.hub_seeds.main --category choices), and the ones it only routes
# seeds into (hub_seeds.ROUTE_TARGETS: an internship programme found on a fellowship/scholarship/grant list).
HUB_LIST_STEMS = ("fellowships", "scholarships", "grants", "startup_founder", "community", "research", "open_source")
HUB_ROUTED_ONLY_STEMS = ("internship_programmes",)
HUB_SEED_STEMS = HUB_LIST_STEMS + HUB_ROUTED_ONLY_STEMS


def _category_owner(category: str) -> Owner:
    prefix, org_stem, seed_stem, extra = _CATEGORY_FILES[category]
    names: List[str] = []
    if prefix:
        names += [prefix + "s_observations.json", prefix + "s_deadline_followups.json",
                  prefix + "_verifications.json"]
    if org_stem:
        names.append("org_names/{}.json".format(org_stem))
    if seed_stem:
        names.append("seed_health/{}.json".format(seed_stem))
    names += list(extra)
    return Owner("category:" + category, _ops(*names))


_FIXED_OWNERS = (
    Owner("hub-seeds", _ops(*("generated_seeds/{}.json".format(stem) for stem in HUB_SEED_STEMS))),
    Owner("list-leads", _ops("list_leads.json", "company_tags.json", "generated_seeds/list_*.json"),
          propagate_deletions=True),
    Owner("cc-discovery", _ops("cc_discovery_cache.json", "generated_seeds/cc_*.json"), propagate_deletions=True),
    Owner("reu-leads", _ops("reu_leads.json", "generated_seeds/reu_*.json")),
    Owner("university-programmes", _ops("university_scan.json", "generated_seeds/uni_*.json")),
    Owner("deep-links", _ops("deep_links.json", "generated_seeds/benchmark_*.json"), propagate_deletions=True),
    Owner("sweep", _ops("runs.jsonl", "tier_state.json")),
    Owner("page-reader", _ops("pagereader_rows.json", "pagereader_state.json")),
    Owner("data-health", _ops("health_history.json")),
    Owner("discovery-refresh", _ops("registry.json", "discovery_review.json", "discovery_pending_enrichment.json",
                                      "board_checks.json"),
          merge_hand_edits=True),
    Owner("rendered-pages", _ops("rendered_cache/*"), propagate_deletions=True),
)
# Written by hand only (no workflow commits them): reu_pages.json (reviewed REU pages, pipeline.reu_leads), generated_seeds/finder_*, generated_seeds/found_* (pipeline.found_seeds), generated_seeds/review_rejected.json.
HAND_EDITED = _ops("generated_seeds/finder_*.json", "generated_seeds/found_*.json", "generated_seeds/review_rejected.json",
                   "reu_pages.json")


def owner(name: str, category: Optional[str] = None) -> Owner:
    """The owner entry for a workflow (``category`` names the category run's category)."""
    if name == "category":
        if category not in _CATEGORY_FILES:
            raise KeyError("unknown category {!r}".format(category))
        return _category_owner(category)
    if category:
        raise KeyError("--category applies to the category owner only")
    for entry in _FIXED_OWNERS:
        if entry.name == name:
            return entry
    raise KeyError("unknown owner {!r}".format(name))


def all_owners() -> Tuple[Owner, ...]:
    return tuple(_category_owner(category) for category in CATEGORIES) + _FIXED_OWNERS


def owners_of(path: str) -> List[str]:
    """Names of every owner whose patterns match ``path`` (one at most, by the rule)."""
    return [entry.name for entry in all_owners() if entry.owns(path)]


# A change from ``git status``: (kind, path) with kind "modified", "added" or "deleted".
Change = Tuple[str, str]


def select(entry: Owner, changes: Iterable[Change],
           paths: Optional[Sequence[str]] = None) -> Tuple[List[Change], List[Change], List[Change]]:
    """Split a run's changes into (to commit, skipped, refused).

    Without ``paths``: every owned change is committed (a deletion only when the owner propagates
    deletions); every other change is skipped (not committed). With ``paths`` (an explicit list): only changes
    to those paths count, and any of them the owner does not own is refused."""
    wanted = set(paths) if paths is not None else None
    commit: List[Change] = []
    skipped: List[Change] = []
    refused: List[Change] = []
    for kind, path in changes:
        if wanted is not None and path not in wanted:
            continue
        if not entry.owns(path):
            (refused if wanted is not None else skipped).append((kind, path))
        elif kind == "deleted" and not entry.propagate_deletions:
            skipped.append((kind, path))
        else:
            commit.append((kind, path))
    return commit, skipped, refused
