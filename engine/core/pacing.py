"""Request pacing for shared job-board services (Workday), with one explicit state per cluster.

Workday serves every tenant from one cluster (``wd5.myworkdayjobs.com``) and answers HTTP 429
for the whole cluster. Two different things come back as 429, and they are handled differently:

  - a plain rate limit (optionally with ``Retry-After``): the cluster COOLS DOWN for
    Retry-After (or an exponential wait when none is given), then is asked again, slower;
  - a bot challenge (Cloudflare ``cf-mitigated: challenge``, or a challenge page body): bot
    protection, never something to wait out or get around. The cluster is EXHAUSTED for the
    run at once and asked again only on the next run.

States of one cluster (``ClusterPace.state``) and the one transition function ``transition``:

    | from \\ event | succeeded           | rate_limited                         | challenged | cooldown_over | deadline  |
    |--------------|---------------------|--------------------------------------|------------|---------------|-----------|
    | ok           | ok (strikes reset)  | cooling, or exhausted (see below)    | exhausted  | ok            | ok        |
    | cooling      | cooling             | cooling (longer), or exhausted       | exhausted  | ok            | exhausted |
    | exhausted    | exhausted           | exhausted                            | exhausted  | exhausted     | exhausted |

  ``rate_limited`` exhausts the cluster instead of cooling it when: waiting is not enabled for
  this process (only the sweep enables it; admission and other callers keep the old hard stop),
  the strike limit is reached, the site asks for longer than ``max_cooldown``, or the cooldown
  would end after the run's deadline. ``exhausted`` is terminal for the run and records why.

Every 429 also doubles the cluster's request interval (up to ``max_slowdown`` times): a cluster
that pushed back is read more slowly for the rest of the run.

The scheduler side (``run_lanes``): boards of one cluster run in ONE lane, one board after
another, so a cluster never sees parallel requests from us; lanes run in parallel. Before each
board the lane asks ``may_start``: past the run's deadline, or with its cluster exhausted, the
rest of the lane is DEFERRED (not attempted, not failed; read on a later run). A board
already being read at the deadline may finish within ``GRACE_SECONDS``; optional detail reads
stop at the deadline itself.

Pure decisions with an injected clock; the only I/O-adjacent code is the thread pool in
``run_lanes``. No AI.
"""
from __future__ import annotations

import email.utils
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Policy: the numbers, in one place
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PacePolicy:
    # Seconds between two requests to one cluster (one request at a time per cluster).
    # 2026-12-13: at 0.3 s Workday answered 429 after one to three pages.
    interval: float = 2.0
    # Cooldown after a plain 429 that gives no Retry-After: base, doubled per strike.
    base_cooldown: float = 60.0
    # Longest cooldown we wait out inside a run. A site asking for longer is left for the
    # next run (exhausted), never asked early.
    max_cooldown: float = 900.0
    # Consecutive 429s (without a success between them) after which the cluster is left
    # alone for the rest of the run.
    max_strikes: int = 4
    # The interval doubles per 429, up to this factor.
    max_slowdown: float = 8.0


# Service suffix -> policy. A politeness key (core.robots.politeness_key) ending in the
# suffix is paced by this module; every other host keeps the plain per-host throttle.
POLICIES: Dict[str, PacePolicy] = {
    "myworkdayjobs.com": PacePolicy(),
    "myworkdaysite.com": PacePolicy(),
}


def policy_for(key: str) -> Optional[PacePolicy]:
    key = (key or "").lower()
    for suffix, policy in POLICIES.items():
        if key == suffix or key.endswith("." + suffix):
            return policy
    return None


def is_paced(key: str) -> bool:
    return policy_for(key) is not None


def parse_retry_after(value: Optional[str], now_epoch: Optional[float] = None) -> Optional[float]:
    """Seconds asked for by a Retry-After header (delta-seconds or HTTP-date), else None."""
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc).timestamp() if now_epoch is None else now_epoch
    return max(0.0, when.timestamp() - now)


# --------------------------------------------------------------------------- #
# The state machine
# --------------------------------------------------------------------------- #
OK, COOLING, EXHAUSTED = "ok", "cooling", "exhausted"
STATES = (OK, COOLING, EXHAUSTED)

SUCCEEDED, RATE_LIMITED, CHALLENGED, COOLDOWN_OVER, DEADLINE = (
    "succeeded", "rate_limited", "challenged", "cooldown_over", "deadline")
EVENTS = (SUCCEEDED, RATE_LIMITED, CHALLENGED, COOLDOWN_OVER, DEADLINE)

# Why a cluster is exhausted (ClusterPace.reason).
R_CHALLENGE = "challenge"            # bot protection answered: never waited out
R_NO_WAIT = "rate_limited"           # waiting not enabled in this process
R_STRIKES = "strikes"                # max_strikes consecutive 429s
R_RETRY_AFTER = "retry_after_too_long"
R_BUDGET = "budget"                  # the cooldown would end after the run's deadline


@dataclass
class ClusterPace:
    """What one cluster has told us this run. Only ``transition`` changes it."""
    policy: PacePolicy
    state: str = OK
    reason: Optional[str] = None      # why exhausted
    until: float = 0.0                # monotonic end of the current cooldown
    strikes: int = 0                  # consecutive 429s
    slowdown: float = 1.0
    # Counters for the run report.
    requests: int = 0
    rate_limited: int = 0
    challenged: int = 0
    waited: float = 0.0
    retry_after: List[float] = field(default_factory=list)

    def interval(self) -> float:
        return self.policy.interval * self.slowdown


def transition(c: ClusterPace, event: str, now: float, *, retry_after: Optional[float] = None,
               deadline: Optional[float] = None, wait_enabled: bool = True) -> ClusterPace:
    """Apply one event to one cluster (see the module table). Mutates and returns ``c``."""
    if event not in EVENTS:
        raise ValueError("unknown pacing event: {}".format(event))
    if c.state == EXHAUSTED:
        return c  # terminal for the run
    p = c.policy

    if event == SUCCEEDED:
        if c.state == OK:
            c.strikes = 0
        return c

    if event == COOLDOWN_OVER:
        if c.state == COOLING and now >= c.until:
            c.state = OK
        return c

    if event == DEADLINE:
        if c.state == COOLING:
            _exhaust(c, R_BUDGET)
        return c

    if event == CHALLENGED:
        c.challenged += 1
        return _exhaust(c, R_CHALLENGE)

    # RATE_LIMITED
    c.rate_limited += 1
    c.strikes += 1
    c.slowdown = min(p.max_slowdown, c.slowdown * 2.0)
    if retry_after is not None:
        c.retry_after.append(round(retry_after, 1))
    if not wait_enabled:
        return _exhaust(c, R_NO_WAIT)
    if c.strikes >= p.max_strikes:
        return _exhaust(c, R_STRIKES)
    if retry_after is not None and retry_after > p.max_cooldown:
        return _exhaust(c, R_RETRY_AFTER)
    backoff = p.base_cooldown * (2 ** (c.strikes - 1))
    wait = min(p.max_cooldown, max(backoff, retry_after or 0.0))
    until = now + wait
    if deadline is not None and until > deadline:
        return _exhaust(c, R_BUDGET)
    c.state, c.until = COOLING, until
    return c


def _exhaust(c: ClusterPace, reason: str) -> ClusterPace:
    c.state, c.reason = EXHAUSTED, reason
    return c


# --------------------------------------------------------------------------- #
# The run-wide pacer (thread-safe registry of ClusterPace)
# --------------------------------------------------------------------------- #
GO, WAIT, REFUSE = "go", "wait", "refuse"

# Error prefix of a request the pacer refused to send. A board whose FIRST request is
# refused was never read: the sweep counts it as deferred, not failed.
DEFERRED_PREFIX = "paced_deferred"


# A board already being read when the deadline passes may finish its listing pages for
# this long; after that its read stops (a partial read: never retires anything).
GRACE_SECONDS = 300.0


class Pacer:
    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 deadline: Optional[float] = None, wait_enabled: bool = False,
                 grace: float = GRACE_SECONDS) -> None:
        self.clock = clock
        self.deadline = deadline
        self.wait_enabled = wait_enabled
        self.grace = grace
        self._clusters: Dict[str, ClusterPace] = {}
        self._lock = threading.Lock()

    # -- lookups -----------------------------------------------------------
    def _get(self, key: str) -> Optional[ClusterPace]:
        policy = policy_for(key)
        if policy is None:
            return None
        key = key.lower()
        c = self._clusters.get(key)
        if c is None:
            c = self._clusters[key] = ClusterPace(policy)
        return c

    def state(self, key: str) -> str:
        with self._lock:
            c = self._get(key)
            return c.state if c else OK

    def interval(self, key: str) -> float:
        """Minimum seconds between requests to this key (0 when not paced)."""
        with self._lock:
            c = self._get(key)
            return c.interval() if c else 0.0

    def past_deadline(self) -> bool:
        return self.deadline is not None and self.clock() >= self.deadline

    # -- decisions ---------------------------------------------------------
    def gate(self, key: str, wait: bool) -> Tuple[str, object]:
        """Before one request: (GO, None) | (WAIT, seconds) | (REFUSE, error).

        ``wait`` is the caller's willingness to wait out a cooldown (a board listing page:
        yes; an optional detail read: no). Never blocks."""
        with self._lock:
            c = self._get(key)
            if c is None:
                return GO, None
            now = self.clock()
            if c.state == COOLING:
                if now >= c.until:
                    transition(c, COOLDOWN_OVER, now)
                elif self.deadline is not None and now >= self.deadline:
                    transition(c, DEADLINE, now)
            if c.state == EXHAUSTED:
                return REFUSE, "{}_exhausted_{}".format(DEFERRED_PREFIX, c.reason)
            if c.state == COOLING:
                if not (wait and self.wait_enabled):
                    return REFUSE, "{}_cooling".format(DEFERRED_PREFIX)
                return WAIT, max(0.0, c.until - now)
            if self.deadline is not None and now >= self.deadline + (self.grace if wait else 0.0):
                # Optional reads stop at the deadline; a listing in flight may finish its
                # board within the grace period, then stops too.
                return REFUSE, "{}_budget".format(DEFERRED_PREFIX)
            c.requests += 1
            return GO, None

    def note_waited(self, key: str, seconds: float) -> None:
        with self._lock:
            c = self._get(key)
            if c:
                c.waited += seconds

    def on_success(self, key: str) -> None:
        with self._lock:
            c = self._get(key)
            if c:
                transition(c, SUCCEEDED, self.clock())

    def on_429(self, key: str, retry_after: Optional[str] = None,
               challenge: bool = False) -> str:
        """Record a 429; returns the cluster's new state."""
        with self._lock:
            c = self._get(key)
            if c is None:
                return OK
            now = self.clock()
            if challenge:
                transition(c, CHALLENGED, now)
            else:
                transition(c, RATE_LIMITED, now, retry_after=parse_retry_after(retry_after),
                           deadline=self.deadline, wait_enabled=self.wait_enabled)
            return c.state

    def may_start(self, lane_key: Optional[str]) -> Optional[str]:
        """Why a new board in this lane must not start now (deferred), else None."""
        if self.past_deadline():
            return "budget"
        if lane_key:
            with self._lock:
                c = self._get(lane_key)
                if c is not None and c.state == EXHAUSTED:
                    return "cluster_exhausted_{}".format(c.reason)
        return None

    def report(self) -> Dict[str, Dict]:
        with self._lock:
            return {k: {"state": c.state, "reason": c.reason, "requests": c.requests,
                        "rate_limited": c.rate_limited, "challenged": c.challenged,
                        "waited_s": round(c.waited, 1), "slowdown": c.slowdown,
                        "retry_after_s": list(c.retry_after)}
                    for k, c in sorted(self._clusters.items())}


# The process-wide pacer. Waiting is off until a run that has a wall-clock budget (the
# sweep) calls ``configure``; every other caller keeps the old behaviour (a 429 ends the
# cluster for the process, nothing is waited out).
PACER = Pacer()


def configure(budget_seconds: Optional[float], wait_enabled: bool = True,
              clock: Callable[[], float] = time.monotonic) -> Pacer:
    """Start a fresh run-wide pacer. ``budget_seconds`` (None or <= 0: no deadline) is the
    wall-clock window in which new boards may start and cooldowns may be waited out."""
    global PACER
    deadline = clock() + budget_seconds if budget_seconds and budget_seconds > 0 else None
    PACER = Pacer(clock=clock, deadline=deadline, wait_enabled=wait_enabled)
    return PACER


def reset_for_tests() -> None:
    global PACER
    PACER = Pacer()


def is_deferred_error(error: Optional[str]) -> bool:
    return bool(error) and DEFERRED_PREFIX in str(error)


# --------------------------------------------------------------------------- #
# Lanes: one cluster, one board at a time; clusters in parallel
# --------------------------------------------------------------------------- #
Lane = Tuple[Optional[str], List]


def run_lanes(lanes: Sequence[Lane], fetch: Callable, workers: int,
              may_start: Callable[[Optional[str]], Optional[str]]) -> Iterator[Tuple[object, object, Optional[str]]]:
    """Run ``fetch(item)`` for every item, lane by lane. Yields ``(item, result, None)`` per
    item as it finishes, or ``(item, None, reason)`` for an item deferred because
    ``may_start(lane_key)`` refused it (that item and the rest of its lane). An exception
    raised by ``fetch`` is re-raised in the consumer."""
    total = sum(len(items) for _key, items in lanes)
    if not total:
        return
    out: "queue.Queue" = queue.Queue()
    _ERR = object()

    def work(lane_key, items):
        for i, item in enumerate(items):
            why = may_start(lane_key)
            if why:
                for rest in items[i:]:
                    out.put((rest, None, why))
                return
            try:
                result = fetch(item)
            except BaseException as exc:  # noqa: BLE001 - re-raised in the consumer
                out.put((_ERR, exc, None))
                for rest in items[i + 1:]:
                    out.put((rest, None, "lane_aborted"))
                return
            out.put((item, result, None))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for lane_key, items in lanes:
            pool.submit(work, lane_key, list(items))
        for _ in range(total):
            item, result, why = out.get()
            if item is _ERR:
                raise result
            yield item, result, why
