"""Candidate pairs for a ``difflib.SequenceMatcher`` ratio threshold, without comparing every pair.

``ratio_candidates(names, threshold)`` returns every pair (i, j), i < j, whose
``SequenceMatcher(None, names[i], names[j]).ratio()`` can reach ``threshold`` (plus some that
cannot: callers still compute the ratio). It is a filter, never a judge: a pair it leaves out has
a ratio below the threshold, whichever name is passed first.

Why that holds (character bigrams, prefix filtering). Take two strings of lengths ``la`` and ``lb``,
``L = la + lb``, and ``M`` the characters in SequenceMatcher's matching blocks, so ratio = 2M / L.

1. Length: M <= min(la, lb), so a pair with 2 * min(la, lb) / L below the threshold cannot reach it
   (that is ``real_quick_ratio``). For ratio >= t the shorter string is at least t / (2 - t) of the
   longer, so L >= la * 2 / (2 - t) for either string's length ``la``.
2. Shared bigrams: the matching blocks are equal substrings, in order in both strings, and two
   consecutive blocks always have at least one unmatched character between them in one string
   (SequenceMatcher joins adjacent blocks). So there are at most (la - M) + (lb - M) + 1 blocks. A
   block of length s carries s - 1 bigrams found at the same place in the other string, so the
   strings share (as multisets) at least M - blocks >= 3M - L - 1 bigrams. With M >= t * L / 2 that
   is at least (1.5 t - 1) * L - 1 >= (1.5 t - 1) * 2 / (2 - t) * la - 1, a floor that depends on
   one string alone (``_overlap_floor``, rounded down with a margin).
3. Prefix filter: order all bigram occurrences ("ab" #1, "ab" #2, ...) the same way for every
   string (rarest first). Two multisets sharing at least k elements share one of their first
   |A| - k + 1 elements; a smaller k per string only lengthens its prefix. So only strings whose
   prefixes share an element can reach the threshold. Strings too short to have a positive floor
   are paired with every string of a fitting length.

Pure and standard library only.
"""
from collections import Counter
from typing import Dict, Iterator, List, Sequence, Tuple

_MARGIN = 0.008  # kept off the exact floor coefficient so float rounding never makes the floor too high


def _overlap_floor(length: int, threshold: float) -> int:
    """Bigrams (with repeats) a string of ``length`` characters shares with any string it can reach
    ``threshold`` with; 0 or less means no floor."""
    coefficient = (1.5 * threshold - 1) * 2 / (2 - threshold) - _MARGIN
    return int(coefficient * length) - 1


def _bigram_elements(name: str) -> List[Tuple[str, int]]:
    seen: Counter = Counter()
    out = []
    for k in range(len(name) - 1):
        gram = name[k:k + 2]
        seen[gram] += 1
        out.append((gram, seen[gram]))
    return out


def _lengths_fit(la: int, lb: int, threshold: float) -> bool:
    """SequenceMatcher.real_quick_ratio (the same float arithmetic) reaches ``threshold``."""
    total = la + lb
    return total == 0 or 2.0 * min(la, lb) / total >= threshold


def ratio_candidates(names: Sequence[str], threshold: float) -> Iterator[Tuple[int, int]]:
    """Pairs (i, j), i < j, of ``names`` that may reach ``threshold`` (see the module doc). Each pair
    is yielded once. Below a threshold of 2/3 no string has a floor and every pair of fitting
    lengths is yielded."""
    elements = [_bigram_elements(n) for n in names]
    frequency: Counter = Counter()
    for items in elements:
        frequency.update(items)
    index: Dict[Tuple[str, int], List[int]] = {}
    short: List[int] = []  # no positive floor: compared with every string
    for i, name in enumerate(names):
        found = set(short)
        floor = _overlap_floor(len(name), threshold)
        if floor <= 0:
            found.update(range(i))
            short.append(i)
        else:
            prefix = sorted(elements[i], key=lambda e: (frequency[e], e))[:len(elements[i]) - floor + 1]
            for element in prefix:
                bucket = index.setdefault(element, [])
                found.update(bucket)
                bucket.append(i)
        for j in sorted(found):
            if _lengths_fit(len(names[j]), len(name), threshold):
                yield j, i
