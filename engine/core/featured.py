"""Featured selection: a category's showcase of at most ``LIMIT`` programmes, by one rule (pure, stdlib only).

The site's category pages and Browse show a curated list instead of the whole index. This module decides which
programmes and in what order; ``pipeline.ref_featured`` builds the candidates from a category's reference-index
entries and lake rows and stores the result as ``<cat>/featured``. No row is hand-picked: every term below is a
rule over stored facts.

Who can be a candidate (``status_rank`` gives None otherwise, and the caller drops own-institution awards with
``institution_only``): a programme with an indexable reference page whose served status (the API's rule,
``pipeline.ref_summary.served_status``) is open, upcoming or listed. Never closed, recheck_due, withheld, or an
award only for one institution's own students or entrants (``core.audience.INSTITUTION_SCOPES``).

Score: candidates sort by this key, the earlier term deciding (``score_key``):

0. open to students and freshers: an experienced-only programme (``experienced``: its served ``audience`` is
   ``experienced`` or it states ``experience_required``, ``core.audience.ranked_last``, the API's own rule) ranks
   after every programme that is not, whatever its fame;
1. famous: it matches a benchmark must-have programme (``data/benchmarks``, ``pipeline.coverage`` matcher) - first;
2. status (``STATUS_ORDER``): open with no deadline within ``CLOSING_SOON_DAYS`` (or none stated), then open and
   closing soon (a confirmed, not predicted, deadline within ``CLOSING_SOON_DAYS``), then upcoming, then listed;
3. logo: its served logo is the organiser's own crisp logo, verified on its site (``core.org_logo.verified``:
   never an aggregator or platform icon, an s2 favicon or an unchecked stored logo);
4. tech: a tech programme (``core.tech_field``) before others (tech first, owner decision 2026-12-16);
5. funding: a higher stated per-person amount tier first (``funding_tier``: tiers per currency, no exchange
   rates; an unstated amount is lowest);
6. slug (ties).

Selection (``select``), a deterministic greedy fill in score order:

- at most ``MAX_PER_ORGANISER`` programmes per organiser (always), counted both by organiser name and by the
  official site's registrable domain (``organiser_keys``: "AISES" and "American Indian Science and Engineering
  Society" on aises.org are one organiser; a shared hosting domain such as github.io counts by full host);
- one programme per name (always): two rows with the same name (``name_key``) never both show;
- no region (``region_of``: US, IN, world) takes more than ``MAX_REGION_SHARE`` of ``LIMIT``, and no field
  (``tech`` / ``other``, the one field classification the engine has: ``core.tech_field``) more than
  ``MAX_FIELD_SHARE``, while another region / field still has a choosable candidate (passes in score order repeat
  until nothing more fits; a last pass without the caps fills what only caps blocking each other left open).

The chosen list is returned in score order: its position is the ``featured_rank``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core import audience
from core import official_link
from core.org_names import HOSTING_HOSTS

LIMIT = 300
MAX_PER_ORGANISER = 3
MAX_REGION_SHARE = 0.5
MAX_FIELD_SHARE = 0.7
# The API's default "closing soon" window (xlake-frontend mcp/src/tools.ts, deadlines_closing_soon days=14).
CLOSING_SOON_DAYS = 14

OPEN, CLOSING_SOON, UPCOMING, LISTED = "open", "closing_soon", "upcoming", "listed"
STATUS_ORDER = (OPEN, CLOSING_SOON, UPCOMING, LISTED)
REGIONS = ("US", "IN", "world")
FIELDS = ("tech", "other")

# Per-person amount tiers per currency: the thresholds above "stated" (tier 1), each one tier higher. These are
# bands within one currency, not exchange rates; a currency not listed here counts as "stated" only.
_MAJOR = (5_000, 25_000, 100_000)
FUNDING_TIERS: Dict[str, Tuple[int, ...]] = {
    "USD": _MAJOR, "EUR": _MAJOR, "GBP": _MAJOR, "CHF": _MAJOR, "CAD": _MAJOR, "AUD": _MAJOR, "NZD": _MAJOR,
    "SGD": _MAJOR,
    "INR": (200_000, 1_000_000, 4_000_000),
}

_ISO_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True)
class Candidate:
    slug: str
    famous: bool
    status: str        # one of STATUS_ORDER (``status_rank``)
    logo: bool
    tech: bool
    funding: int       # ``funding_tier``
    organisers: Tuple[str, ...]  # ``organiser_keys``
    region: str        # ``region_of``
    name: str = ""     # ``name_key``
    experienced: bool = False  # experienced-only (``core.audience.ranked_last`` of the served row)

    @property
    def field(self) -> str:
        return "tech" if self.tech else "other"


def status_rank(served: Any, deadline: Any, predicted: bool, today: str,
                soon_days: int = CLOSING_SOON_DAYS) -> Optional[str]:
    """The featured status of an entry served as ``served`` on ``today`` (YYYY-MM-DD), else None (not a
    candidate: closed, recheck_due, anything else)."""
    if served == "open":
        d = deadline[:10] if isinstance(deadline, str) and _ISO_DAY.match(deadline) else None
        last = (date.fromisoformat(today) + timedelta(days=soon_days)).isoformat()
        return CLOSING_SOON if d and not predicted and today <= d <= last else OPEN
    if served == "upcoming":
        return UPCOMING
    if served == "listed":
        return LISTED
    return None


def institution_only(scope: Any) -> bool:
    """An award only for one institution's own students or entrants: never featured."""
    return scope in audience.INSTITUTION_SCOPES


def funding_tier(amount: Any, currency: Any) -> int:
    """0 unstated; 1 stated; 2.. per ``FUNDING_TIERS`` threshold reached in its own currency."""
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
        return 0
    return 1 + sum(1 for t in FUNDING_TIERS.get(str(currency or "").upper(), ()) if amount >= t)


def region_of(country: Any) -> str:
    c = country.strip().upper() if isinstance(country, str) else ""
    return c if c in ("US", "IN") else "world"


def name_key(text: Any) -> str:
    """A name's letters and digits, case folded ("LFX Mentorship" and "LFX mentorship." are one name)."""
    return re.sub(r"[^0-9a-z]+", "", str(text or "").casefold())


def organiser_keys(org: Any, host: Any = "") -> Tuple[str, ...]:
    """Whom a programme counts against for ``MAX_PER_ORGANISER``: its organiser's name (``name_key``) and its
    official site (the host's registrable domain; the full host on a shared hosting domain, ``HOSTING_HOSTS``)."""
    keys = []
    name = name_key(org)
    if name:
        keys.append("org:" + name)
    h = str(host or "").lower().strip(".")
    if h:
        site = official_link.registrable(h) or h
        keys.append("site:" + (h if site in HOSTING_HOSTS else site))
    return tuple(keys)


def score_key(c: Candidate) -> tuple:
    return (c.experienced, not c.famous, STATUS_ORDER.index(c.status), not c.logo, not c.tech, -c.funding, c.slug)


def select(candidates: Sequence[Candidate], limit: int = LIMIT, per_org: int = MAX_PER_ORGANISER,
           region_share: float = MAX_REGION_SHARE, field_share: float = MAX_FIELD_SHARE) -> List[Candidate]:
    """The featured list, in score order (see the module docstring)."""
    ranked = sorted({c.slug: c for c in candidates}.values(), key=score_key)
    dims = (("region", lambda c: c.region, int(limit * region_share)),
            ("field", lambda c: c.field, int(limit * field_share)))
    by_org: Dict[str, List[Candidate]] = {}
    for c in ranked:
        for o in c.organisers:
            by_org.setdefault(o, []).append(c)
    chosen: List[Candidate] = []
    taken = set()
    names = set()
    gone = set()  # slugs no longer choosable: taken, an organiser full, or the name shown
    per: Dict[str, int] = {}
    count = {d: {} for d, _, _ in dims}   # chosen per group
    left = {d: {} for d, _, _ in dims}    # still choosable per group (not taken, organiser not full)
    for c in ranked:
        for d, g, _ in dims:
            left[d][g(c)] = left[d].get(g(c), 0) + 1

    by_name: Dict[str, List[Candidate]] = {}
    for c in ranked:
        if c.name:
            by_name.setdefault(c.name, []).append(c)

    def drop(c: Candidate) -> None:
        if c.slug in gone:
            return
        gone.add(c.slug)
        for d, g, _ in dims:
            left[d][g(c)] -= 1

    def blocked(c: Candidate) -> bool:
        return (c.slug in taken or (c.name and c.name in names)
                or any(per.get(o, 0) >= per_org for o in c.organisers))

    def take(c: Candidate) -> None:
        chosen.append(c)
        taken.add(c.slug)
        drop(c)
        for d, g, _ in dims:
            count[d][g(c)] = count[d].get(g(c), 0) + 1
        if c.name:
            names.add(c.name)
            for other in by_name[c.name]:
                drop(other)
        for o in c.organisers:
            per[o] = per.get(o, 0) + 1
            if per[o] == per_org:  # the organiser's other candidates are no longer choosable
                for other in by_org[o]:
                    drop(other)

    def capped(c: Candidate) -> bool:
        """Its region or field is at its cap while another region / field still has a choosable candidate."""
        return any(count[d].get(g(c), 0) >= cap and sum(left[d].values()) - left[d][g(c)] > 0 for d, g, cap in dims)

    def fill(with_caps: bool) -> bool:
        progress = False
        for c in ranked:
            if len(chosen) >= limit:
                break
            if blocked(c) or (with_caps and capped(c)):
                continue
            take(c)
            progress = True
        return progress

    while len(chosen) < limit and fill(True):
        pass
    fill(False)  # caps that only block each other never leave the list short
    return sorted(chosen, key=score_key)
