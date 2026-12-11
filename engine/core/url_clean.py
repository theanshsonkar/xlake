"""One shared cleaner for URLs lifted out of page text or markdown (pure, no I/O).

Text extraction drags markup along with a link: ``[a](https://x/y)**`` gives ``https://x/y)**``, a
table cell gives ``https://x/y)|``, a list gives ``https://x/y)[``. ``clean_url`` strips that
trailing junk but keeps brackets that belong to the URL (``/wiki/Foo_(bar)``): a closing bracket is
dropped only when it has no opening partner in the URL.
"""
from __future__ import annotations

import re
from typing import List

# Never the last character of a real programme URL; markdown emphasis, table pipes, quotes, sentence punctuation.
_ALWAYS_JUNK = frozenset("*|>\"'`<.,;:!?\\")
_PAIRS = {")": "(", "]": "[", "}": "{"}
_OPENERS = {v: k for k, v in _PAIRS.items()}

_TEXT_URL = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)


def clean_url(value: object) -> str:
    """The URL without trailing markdown/punctuation junk; '' for a non-string or an empty result."""
    if not isinstance(value, str):
        return ""
    url = value.strip()
    while url:
        last = url[-1]
        if last in _ALWAYS_JUNK:
            url = url[:-1]
        elif last in _PAIRS and url.count(last) > url.count(_PAIRS[last]):
            url = url[:-1]  # closing bracket with no opener in the URL
        elif last in _OPENERS and url.count(last) > url.count(_OPENERS[last]):
            url = url[:-1]  # opening bracket with no closer (e.g. a following "[")
        else:
            break
    return url.rstrip()


def is_clean_url(value: object) -> bool:
    """True when cleaning would not change the URL."""
    return isinstance(value, str) and value.strip() == clean_url(value)


def find_urls(text: object) -> List[str]:
    """Every http(s) URL in free text or markdown, cleaned, in order (duplicates kept)."""
    found = (clean_url(match.group(0)) for match in _TEXT_URL.finditer(text if isinstance(text, str) else ""))
    return [url for url in found if url]
