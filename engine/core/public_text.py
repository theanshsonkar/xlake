"""Contact addresses never go into the public repo (pure).

``without_emails`` works on the raw text of a data file (JSON, JSON lines, CSV), so formatting stays as it
is and JSON stays valid. Kept: addresses inside a web link (part of the URL) and image names (``logo@2x.png``).
"""
from __future__ import annotations

import re

REMOVED = "[removed]"
# Consumed first, so they are never cut: a JSON escape ("\\nname@x.org") and a web link.
_TOKEN = re.compile(
    r"\\(?:u[0-9a-fA-F]{4}|.)"
    r"|https?://[^\s\"'<>\\]+"
    r"|(?P<email>[\w.%+-]+@[\w-]+(?:\.[\w-]+)*\.(?!(?:png|jpe?g|gif|svg|webp|avif|ico)\b)[A-Za-z]{2,}\b)", re.I)


def without_emails(text: str) -> str:
    if "@" not in text:
        return text
    return "".join(_TOKEN.sub(lambda m: REMOVED if m["email"] else m[0], line) if "@" in line else line
                   for line in text.splitlines(keepends=True))
