"""Read facts about generated hub seeds, kept apart from the seed registry itself.

A hub seed file (``data/operations/generated_seeds/<stem>.json``) is written only by hub-seeds. What the
category run learns when it reads a seed's page lives in its own file, written only by that category run:

    data/operations/seed_health/<stem>.json   {official_url: {"dead_strikes": int, "last_confirmed": str|null}}

``dead_strikes``   consecutive reads that found the page gone (HTTP 404 or DNS failure); any other read
                   that is not a failure resets it. hub-seeds drops a seed at 2 or more.
``last_confirmed`` the last read in which the seed's own page showed the programme; hub-seeds keeps such a
                   seed past its hub's expiry.

An entry, when present, is authoritative for both facts. A URL with no entry falls back to the legacy
values stored inside the seed entry (written there before this file existed); the first update carries
those values over, so no strike is lost.

Pure functions plus a small loader; writing is the caller's (programme_core).
"""

import json
import os
from typing import Dict, Iterable, Optional, Tuple

DIR_NAME = "seed_health"
# Read states in which the seed's own page showed the programme (a row was made from it).
CONFIRMING_STATES = frozenset({"actionable", "needs_confirmation", "closed"})
# Dead-read reasons that count as a strike (the page or host is gone, not merely unreachable).
STRIKE_REASONS = frozenset({"http_404", "dns"})
SUPPRESS_AT = 2

# Collector config category -> generated seed file stem. Categories not listed use their own name.
_CATEGORY_STEMS = {"fellowship": "fellowships", "scholarship": "scholarships", "grant": "grants",
                   "internship": "internship_programmes"}


def stem_for_category(category: str) -> str:
    """The seed file stem a collector's config category tracks (``ProgrammeConfig.category``)."""
    return _CATEGORY_STEMS.get(category, category)


def health_path(generated_dir: str, stem: str) -> str:
    """``seed_health/<stem>.json`` beside the ``generated_seeds`` directory."""
    return os.path.join(os.path.dirname(os.path.normpath(generated_dir)), DIR_NAME, stem + ".json")


def load(path: str) -> Dict[str, Dict]:
    """The health map at ``path``; a missing or unreadable file is an empty map (legacy values apply)."""
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {url: entry for url, entry in loaded.items() if isinstance(url, str) and isinstance(entry, dict)}


def _legacy(seed: Dict) -> Dict:
    return {"dead_strikes": int(seed.get("dead_strikes") or 0), "last_confirmed": seed.get("last_confirmed") or None}


def facts(seed: Dict, health: Dict[str, Dict]) -> Tuple[int, Optional[str]]:
    """(dead_strikes, last_confirmed) for a seed: its health entry when present, else its legacy values."""
    entry = health.get(seed.get("official_url")) if isinstance(seed, dict) else None
    source = entry if entry is not None else _legacy(seed or {})
    return int(source.get("dead_strikes") or 0), (source.get("last_confirmed") or None)


def overlay(seed: Dict, health: Dict[str, Dict]) -> Dict:
    """A copy of ``seed`` whose ``dead_strikes`` / ``last_confirmed`` are the effective values (a zero or
    unknown value is left out, as in the seed files)."""
    if not isinstance(seed, dict) or seed.get("official_url") not in health:
        return seed
    strikes, confirmed = facts(seed, health)
    value = {k: v for k, v in seed.items() if k not in ("dead_strikes", "last_confirmed")}
    if strikes:
        value["dead_strikes"] = strikes
    if confirmed:
        value["last_confirmed"] = confirmed
    return value


def update(health: Dict[str, Dict], tracked: Iterable[Dict], observations: Iterable[Dict]) -> Dict[str, Dict]:
    """The new health map after a category run.

    ``tracked``: the hub seeds this run knows (entries of the hub seed file). Only their URLs are kept, so a
    seed hub-seeds dropped loses its facts, as it did when they lived in the seed entry. A tracked URL with no
    entry starts from its legacy in-seed values. Each observation then applies in order: a dead read for a
    strike reason adds a strike, any other read that is not ``failed`` resets strikes, a confirming read with
    a ``checked_at`` stamps ``last_confirmed``."""
    out: Dict[str, Dict] = {}
    for seed in tracked:
        url = seed.get("official_url") if isinstance(seed, dict) else None
        if not isinstance(url, str) or not url or url in out:
            continue
        strikes, confirmed = facts(seed, health)
        out[url] = {"dead_strikes": strikes, "last_confirmed": confirmed}
    for observation in observations:
        entry = out.get(observation.get("official_url"))
        if entry is None:
            continue
        state = observation.get("state")
        if state == "dead" and str(observation.get("reason") or "") in STRIKE_REASONS:
            entry["dead_strikes"] += 1
        elif state != "failed":
            entry["dead_strikes"] = 0
        if state in CONFIRMING_STATES and observation.get("checked_at"):
            entry["last_confirmed"] = str(observation["checked_at"])
    return {url: out[url] for url in sorted(out)}
