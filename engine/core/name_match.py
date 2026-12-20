"""Programme-name token matching (pure, no I/O).

Two names, or a name and a page heading / URL path, are compared word by word:

* ``tokens(text)``   normalised words (NFKC, case-folded, punctuation and the
  connective words in ``STOPWORDS`` dropped; a plural ``-s`` is folded, but not
  in -ss/-us/-is/-as words such as "atlas").
* ``same_word(a, b)`` equal, or both at least 5 letters long and one edit apart
  (insert, delete, substitute or swap two neighbours): "gloablink" = "globalink".
  Short words must match exactly (MIT vs MIS is not a typo).
* ``covers(small, big)`` every word of ``small`` has a ``same_word`` in ``big``.
* ``initials(text)``  the initials of a name's capitalised words ("Robertson
  Foundation for Government" -> "rfg"), used to accept acronyms.

Callers decide what a match means (``core.page_subject``, the hub-duplicate pass in
``categories.programme_core``); this module only compares words.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import Iterable, List

STOPWORDS = frozenset((
    "the", "a", "an", "of", "for", "and", "or", "in", "at", "on", "to", "by", "with", "from",
    "de", "la", "le", "des", "du", "y", "et", "und", "fur", "für",
))
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_MIN_FUZZY = 5


def _fold(word: str) -> str:
    if len(word) > 3 and word.endswith("s") and word[-2] not in "suia":  # "fellows", not "atlas"/"campus"
        return word[:-1]
    return word


def tokens(text: object) -> List[str]:
    """Normalised words of ``text`` in order (stopwords dropped, plural -s folded)."""
    s = unicodedata.normalize("NFKC", str(text or "")).casefold()
    s = re.sub(r"['’]s\b", "", s)
    s = re.sub(r"(?<=\w)\.(?=\w)", "", s)  # "Ph.D." -> "phd"
    return [_fold(w) for w in _WORD.findall(s) if w not in STOPWORDS]


_ACRONYM = re.compile(r"\(\s*([^\W\d_]{2,12})\s*\)")
_YEAR = re.compile(r"^(?:19|20)\d\d$")


def _collapse_acronyms(text: str, spell_out: bool = False) -> str:
    """A spelled-out name followed by its acronym in brackets is the acronym: "Legislative Assistants to
    Members of Parliament (LAMP) Fellowship" -> "LAMP Fellowship". Only when the acronym's letters are the
    initials of the words right before it (with or without stopwords); any other bracket is left alone.
    ``spell_out``: keep the spelled-out words and drop the acronym instead ("Broad Summer Research
    Program (BSRP)" -> "Broad Summer Research Program")."""
    out, last = [], 0
    for m in _ACRONYM.finditer(text):
        before = text[last:m.start()]
        words = list(re.finditer(r"[^\W\d_][\w'’-]*", before))
        acronym = m.group(1).casefold()
        cut = None
        for k in range(len(acronym), min(len(words), 3 * len(acronym)) + 1):
            tail = [w.group(0).casefold() for w in words[-k:]]
            if tail[0] in STOPWORDS:
                continue
            if acronym in ("".join(w[0] for w in tail), "".join(w[0] for w in tail if w not in STOPWORDS)):
                cut = words[-k].start()
                break
        if cut is None:
            out.append(text[last:m.end()])
        else:
            out.append(before if spell_out else before[:cut] + m.group(1))
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def name_words(text: object) -> List[str]:
    """``tokens`` of a programme or organiser name, as one name may be written several ways: a bracketed
    acronym replaces its spelled-out words, a run of single letters is one initialism ("K C", "K. C." and
    "K.C." are "kc"), and year numbers are dropped."""
    return list(_name_words(unicodedata.normalize("NFKC", str(text or "")), False))


def spelled_name_words(text: object) -> List[str]:
    """``name_words`` with a bracketed acronym dropped where it stands for the words before it, so the
    spelled-out words stay: "Broad Summer Research Program (BSRP)" -> broad summer research program."""
    return list(_name_words(unicodedata.normalize("NFKC", str(text or "")), True))


@lru_cache(maxsize=65536)
def _name_words(text: str, spell_out: bool) -> tuple:
    out: List[str] = []
    run = ""
    for word in tokens(_collapse_acronyms(text, spell_out)):
        if len(word) == 1 and word.isalpha():
            run += word
            continue
        if run:
            out.append(run)
            run = ""
        if not _YEAR.match(word):
            out.append(word)
    if run:
        out.append(run)
    return tuple(out)


def _one_edit(a: str, b: str) -> bool:
    """Optimal-string-alignment distance <= 1 (one insert/delete/substitute/adjacent swap)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = [i for i in range(la) if a[i] != b[i]]
        if len(diff) == 1:
            return True
        return len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]
    if la > lb:
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def same_word(a: str, b: str) -> bool:
    if a == b:
        return True
    if min(len(a), len(b)) < _MIN_FUZZY or a.isdigit() or b.isdigit():
        return False
    return _one_edit(a, b)


def covers(small: Iterable[str], big: Iterable[str]) -> bool:
    """Every word of ``small`` has a ``same_word`` in ``big`` (an empty ``small`` covers nothing)."""
    small, big = list(small), list(big)
    return bool(small) and all(any(same_word(w, b) for b in big) for w in small)


def initials(text: object) -> str:
    """Initials of the capitalised words of ``text`` ("Robertson Foundation for Government" -> "rfg")."""
    words = re.findall(r"[^\W\d_][\w'’-]*", unicodedata.normalize("NFKC", str(text or "")))
    return "".join(w[0] for w in words if w[0].isupper()).casefold()
