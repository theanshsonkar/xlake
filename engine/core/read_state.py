"""Source read state: how the last read of an official page went (pure, no I/O).

One explicit state per source, derived from the programme-read observations
(``data/operations/<kind>_programmes_observations.json``: ``source_id``, ``official_url``,
``checked_at``, ``result``, ``state``, ``reason``):

  ok          the page was read (the result may still hold no opportunity)
  blocked     the site refused us: HTTP 401/403/429, robots, a bot challenge (also one answered
              with HTTP 200: ``core.bot_challenge``)
  not_found   HTTP 404/410
  unreachable TLS, timeout, DNS, connection refused/reset, 5xx, redirect loop, other HTTP errors
  unreadable  answered but empty or unparsable (for example a JavaScript-only page)

A refusal says something about our runner, never about the programme (some sites answer 200 from
other networks), so no state here closes or retires anything. Failures that are not about the
read at all (a generated seed rejected by a filter, an invalid seed URL, a request cap, a
non-programme page) have no state (``None``): they never replace an earlier read.

Transitions: the state of a source is the state of its latest classifiable observation, so a
later ``ok`` clears an earlier failure and a later failure replaces ``ok``. Never bypass bot
protection: ``blocked`` sources are retried politely, never worked around.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, Optional

OK, BLOCKED, NOT_FOUND, UNREACHABLE, UNREADABLE = "ok", "blocked", "not_found", "unreachable", "unreadable"
STATES = (OK, BLOCKED, NOT_FOUND, UNREACHABLE, UNREADABLE)
# States that stop a benchmark item being read: they replace "missing" in coverage and make a
# benchmark alternate URL eligible. ``not_found`` is a dead link, not an obstacle an alternate fixes.
OBSTRUCTED = (BLOCKED, UNREACHABLE, UNREADABLE)

# Fetch-failure buckets that mean the site refused us (stored as ``read_blocked`` on a row).
# ``bot_challenge``: a challenge page answered with HTTP 200 (``core.bot_challenge``).
BLOCKED_REASONS = ("http_403", "http_429", "robots_blocked", "bot_challenge")

_SUCCESS_RESULTS = ("actionable", "non_actionable", "closed", "needs_confirmation")
_STATUS = re.compile(r"\bhttp[_ ]?(\d{3}|[1-5]xx)\b|\b(40[134]|410|429|5\d\d)\b")
_BLOCK_WORDS = ("robots", "challenge", "cf-mitigated", "captcha", "bot protection", "access denied")
_UNREADABLE_WORDS = ("empty or unparsable", "unparsable", "empty response")
_UNREACHABLE_WORDS = (
    "timeout", "timed out", "tls", "ssl", "certificate", "dns", "name or service", "nodename",
    "no address associated", "temporary failure", "getaddrinfo", "connection refused", "connection reset",
    "connectionreset", "remotedisconnected", "remote end closed", "urlerror", "errno", "no route",
    "network is unreachable", "too_many_redirects", "exception",
)
# Not about the read: no state.
_NOT_A_READ = ("generated seed rejected", "invalid_seed", "capped", "missing_programme_noun",
               "unicodeencodeerror")


def classify_reason(reason: Any) -> Optional[str]:
    """State of a failed read from its recorded reason (a bucket such as ``http_403`` or raw text
    such as ``RuntimeError: URLError: ...``); ``None`` when the reason is not about the read."""
    text = str(reason or "").lower().strip()
    if not text or any(word in text for word in _NOT_A_READ):
        return None
    if any(word in text for word in _BLOCK_WORDS):
        return BLOCKED
    match = _STATUS.search(text)
    if match:
        code = match.group(1) or match.group(2)
        if code in ("401", "403", "429"):
            return BLOCKED
        if code in ("404", "410"):
            return NOT_FOUND
        return UNREACHABLE  # 5xx, 3xx, other 4xx: the read could not be completed
    if any(word in text for word in _UNREADABLE_WORDS):
        return UNREADABLE
    if any(word in text for word in _UNREACHABLE_WORDS):
        return UNREACHABLE
    return None


def classify_observation(observation: Dict[str, Any]) -> Optional[str]:
    """State of one observation, or ``None`` when it says nothing about the read."""
    result, state = observation.get("result"), observation.get("state")
    failed = result == "failed" or state in ("failed", "dead")
    if not failed:
        return OK if (result in _SUCCESS_RESULTS or state in _SUCCESS_RESULTS) else None
    return classify_reason(observation.get("reason"))


def _record(observation: Dict[str, Any], state: str) -> Dict[str, Any]:
    return {"state": state, "reason": str(observation.get("reason") or ""),
            "checked_at": str(observation.get("checked_at") or ""),
            "source_id": observation.get("source_id"), "official_url": observation.get("official_url")}


def source_key(observation: Dict[str, Any]) -> Optional[str]:
    return str(observation["source_id"]) if observation.get("source_id") else None


def newest_by(observations: Iterable[Dict[str, Any]], key) -> Dict[str, Dict[str, Any]]:
    """``{key(observation): its newest classifiable observation}`` (later in the list wins a tie;
    ``key`` returns ``None``/'' to skip an observation)."""
    best: Dict[str, Dict[str, Any]] = {}
    for observation in observations:
        k = key(observation)
        if not k or classify_observation(observation) is None:
            continue
        if k not in best or str(observation.get("checked_at") or "") >= str(best[k].get("checked_at") or ""):
            best[k] = observation
    return best


def latest(observations: Iterable[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The state record of the newest classifiable observation."""
    return latest_by(observations, lambda o: "all").get("all")


def latest_by(observations: Iterable[Dict[str, Any]], key) -> Dict[str, Dict[str, Any]]:
    """``{key(observation): state record}`` for every key with a classifiable observation."""
    return {k: _record(o, classify_observation(o)) for k, o in newest_by(observations, key).items()}


def latest_by_source(observations: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``{source_id: state record}``."""
    return latest_by(observations, source_key)
