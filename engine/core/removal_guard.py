"""One rule for removing rows from a serving store (D1 delete, Supabase soft-retire).

The guard is a backstop against a sharp drop in what is SERVED. Each removal is one of
  * rule: the row is still in the shard and a serving/quality rule withholds it
    (aggregator_only, duplicate_of, senior_job, non_tech, single_institution, a quality-gate reason). Always applied.
  * hidden_already: still in the shard, not served for a liveness reason (a lifecycle
    state, a liveness or withheld hidden_reason, deadline passed) and the store ALREADY
    hides it (``already_hidden_d1`` / ``already_hidden_supabase``): removing it changes
    nothing users see. Always applied.
  * newly_unserved: a liveness removal of a row the store still serves. A bug that
    flips many rows to closed lands here, so it is guarded.
  * missing: gone from the shard (possibly a bad read). Guarded.
Guarded removals (newly_unserved + missing) are compared with the owned rows the store
currently serves; past the ratio they are skipped (callers keep their own thresholds).

Pure; used by pipeline/sync_d1 and pipeline/publish_supabase.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Dict, Iterable, List, Mapping

from core import lifecycle

RULE, LIVENESS = "rule", "liveness"
NOT_SERVING = "not_serving"  # fallback reason: unknown, so treated as liveness (guarded)
# Every liveness reason comes from core/lifecycle: its states, the hidden_reason values
# its retire/withdraw steps write, and the deadline event. Any other reason is a rule.
LIVENESS_REASONS = (frozenset(lifecycle.STATES) | {lifecycle.UNVERIFIED} | lifecycle.NOT_SERVED_HIDDEN
                    | lifecycle.LIVENESS_HIDDEN
                    | {lifecycle.DEADLINE_PASSED, NOT_SERVING})
# D1 ``status`` values the API serves (as pipeline/health_report.SERVED_STATUSES): the live
# and pending states, and the pre-split ``unverified`` a row not rewritten yet still holds.
D1_SERVED_STATUSES = ("open", "upcoming", "listed", "recheck_due", "unverified")


def reason_key(why: str) -> str:
    """Group key of an exclusion reason ("duplicate_of:<id>" -> "duplicate_of")."""
    return str(why or NOT_SERVING).split(":")[0]


def classify(why: str) -> str:
    """RULE or LIVENESS for an exclusion reason."""
    return LIVENESS if reason_key(why) in LIVENESS_REASONS else RULE


def _past(deadline, today: date) -> bool:
    return isinstance(deadline, str) and len(deadline) >= 10 and deadline[:10] < today.isoformat()


def already_hidden_d1(row: Mapping, today: date) -> bool:
    """The D1 row is not served now: a non-serving status, or a deadline before today.
    A row with no status read is not assumed hidden."""
    status = row.get("status")
    return (status is not None and status not in D1_SERVED_STATUSES) or _past(row.get("deadline"), today)


def already_hidden_supabase(row: Mapping, today: date) -> bool:
    """The Supabase row is not served now: soft-retired columns, or a deadline before today."""
    return lifecycle.is_retired_projection(row) or _past(row.get("deadline"), today)


HiddenFn = Callable[[Mapping, date], bool]


@dataclass
class Split:
    rule: Dict[str, int] = field(default_factory=dict)           # reason -> n, applied
    hidden_already: List[str] = field(default_factory=list)      # applied
    newly_unserved: List[str] = field(default_factory=list)      # guarded
    newly_reasons: Dict[str, int] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)             # guarded

    @property
    def guarded_ids(self) -> List[str]:
        return self.newly_unserved + self.missing

    def format(self, guarded: int = 0) -> str:
        """'present=N (rule: a=1, b=2; hidden_already: n) newly_unserved=K (closed=k) missing=M guarded=G'.
        present = the always-applied present-in-shard removals (rule + hidden_already)."""
        rule = ", ".join("%s=%d" % kv for kv in sorted(self.rule.items())) or "none"
        newly = ", ".join("%s=%d" % kv for kv in sorted(self.newly_reasons.items()))
        return "present=%d (rule: %s; hidden_already: %d) newly_unserved=%d%s missing=%d guarded=%d" % (
            sum(self.rule.values()) + len(self.hidden_already), rule, len(self.hidden_already),
            len(self.newly_unserved), " (%s)" % newly if newly else "", len(self.missing), guarded)


def split(remove_ids: Iterable[str], explained: Mapping[str, str], stored: Mapping[str, Mapping],
          hidden: HiddenFn, today: date) -> Split:
    """Classify removals. ``explained``: {id: reason} for rows present in the shard but not
    served; ``stored``: {id: row as the store has it} (for ``hidden``)."""
    out = Split()
    rule, newly = Counter(), Counter()
    for i in remove_ids:
        if i not in explained:
            out.missing.append(i)
            continue
        why = explained[i]
        if classify(why) == RULE:
            rule[reason_key(why)] += 1
        elif hidden(stored.get(i) or {}, today):
            out.hidden_already.append(i)
        else:
            out.newly_unserved.append(i)
            newly[reason_key(why)] += 1
    out.rule, out.newly_reasons = dict(rule), dict(newly)
    return out


def guard_base(owned_rows: Iterable[Mapping], hidden: HiddenFn, today: date, sp: Split) -> int:
    """Guard denominator: owned rows the store currently serves, minus the rule removals."""
    served = sum(1 for r in owned_rows if not hidden(r, today))
    return max(served - sum(sp.rule.values()), 1)
