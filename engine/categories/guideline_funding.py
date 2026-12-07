"""Award amounts from official scheme guideline PDFs.

Official listing rows (``categories.official_listings``) carry the scheme's guideline
link (``guidelines_url``, e.g. the National Scholarship Portal's "Specifications" PDF).
Those PDFs state the award ("Rs. 50,000 per annum"), which the listing page never does.
For each programme row with a ``guidelines_url`` this fetches the PDF (cached, capped,
robots-respecting, text via ``pdftotext`` when installed) and writes the quote-backed
amount onto the row. A PDF that cannot be read leaves the row untouched.
(Formerly ``categories/scholarships/nsp.py``, whose page parsing is now listing data.)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional
from urllib import request
from urllib.parse import quote

from core import robots
from core.paths import OPERATIONS_DIR
from categories import programme_enrich as enrich

# Cache of PDF reads keyed by URL; the file keeps its first name so earlier reads carry over.
CACHE_PATH = os.path.join(OPERATIONS_DIR, "nsp_schemes.json")
MAX_PDFS_PER_RUN = 40
CACHE_DAYS = 30
UA = "opportunity-radar (+official-source reader)"
_RS = re.compile(r"(?:Rs\.?|\u20b9|INR)\s?(?P<num>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s?(?P<mult>lakhs?|lacs?|crores?)?", re.I)
_PERIOD = re.compile(r"^[^.;]{0,25}?(?:(?P<month>per\s+month|monthly|p\.?m\b|/\s?month)|(?P<year>per\s+annum|per\s+year|p\.?a\b|annually|/\s?year|yearly))", re.I)
_AWARD_BEFORE = re.compile(r"(?:amount of scholarship|rate of scholarship|scholarships?[^.]{0,60}rate of|at the rate of|maintenance allowance|stipend\s*@)", re.I)
_NOT_AWARD = re.compile(r"(?:income|ceiling|maximum|exceed|not more than|less than|below|limit|\bfees?\b|tuition|parental|family|reimburs|books?|stationery|hostel|living|course)", re.I)
_MULT = {"lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "crore": 1e7, "crores": 1e7}


def amount_from_text(text: str):
    """(funding_text, quote) from guideline text, or (None, None) when unclear.

    Only award statements count ("Amount of scholarship: Rs. 50,000 per annum",
    "at the rate of Rs. 8,000 per month"); income limits, fee ceilings and
    reimbursements are skipped. Several different rates (per level or
    component) are ambiguous and return nothing rather than one misleading figure.
    """
    text = re.sub(r"\s+", " ", (text or "").replace("\xa0", " "))
    hits = []
    for match in _RS.finditer(text):
        before = text[max(0, match.start() - 70):match.start()]
        after = text[match.end():match.end() + 60]
        period = _PERIOD.match(after)
        if not period or not _AWARD_BEFORE.search(before) or _NOT_AWARD.search(before[-45:]):
            continue
        try:
            number = float(match.group("num").replace(",", "")) * _MULT.get((match.group("mult") or "").casefold(), 1)
        except ValueError:
            continue
        if number < 100:
            continue
        hits.append(("month" if period.group("month") else "year", number,
                     text[max(0, match.start() - 90):match.end() + 70].strip()))
    if not hits:
        return None, None
    unit = hits[0][0]
    amounts = {h[1] for h in hits if h[0] == unit}
    if len(amounts) != 1 or any(h[0] != unit for h in hits):
        return None, None  # several rates (levels/components): not one honest number
    return "\u20b9{} scholarship per {}".format(enrich.format_inr(amounts.pop()), unit), hits[0][2]


def pdf_text(url: str) -> Optional[str]:
    if not shutil.which("pdftotext") or not robots.allowed(url)[0]:
        return None
    try:
        req = request.Request(quote(url, safe=":/%?=&;()"), headers={"User-Agent": UA})
        with request.urlopen(req, timeout=60) as response:
            data = response.read(8_000_000)
        with tempfile.NamedTemporaryFile(suffix=".pdf") as handle:
            handle.write(data)
            handle.flush()
            return subprocess.run(["pdftotext", handle.name, "-"], capture_output=True, text=True,
                                  timeout=60, check=True).stdout
    except Exception:
        return None


def _fresh(entry: Dict, now: datetime) -> bool:
    try:
        age = now - datetime.fromisoformat(entry["fetched_at"])
        return age.days < CACHE_DAYS
    except (KeyError, ValueError, TypeError):
        return False


def enrich_rows(rows: Iterable[Dict], fetch_pdf: Callable[[str], Optional[str]] = pdf_text,
                cache_path: str = CACHE_PATH, now: Optional[datetime] = None) -> List[Dict]:
    rows = list(rows)
    targets = [r for r in rows if r.get("record_type") == "programme" and r.get("guidelines_url")]
    if not targets:
        return rows
    now = now or datetime.now(timezone.utc)
    try:
        with open(cache_path) as handle:
            cache = json.load(handle)
    except (OSError, ValueError):
        cache = {}
    budget = MAX_PDFS_PER_RUN
    for row in targets:
        url = row["guidelines_url"]
        entry = cache.get(url)
        if not entry or not _fresh(entry, now):
            if budget <= 0:
                continue
            budget -= 1
            text = fetch_pdf(url)
            if text is None:
                continue
            funding, quote_text = amount_from_text(text)
            entry = {"funding": funding, "quote": quote_text, "fetched_at": now.isoformat(timespec="seconds")}
            cache[url] = entry
        if entry.get("funding") and str(row.get("funding") or "not_stated") in ("not_stated", "None", "needs_confirmation"):
            row["funding"] = entry["funding"]
            row.update(enrich.normalise_funding(entry["funding"]))
            evidence = row.get("official_evidence")
            if not isinstance(evidence, dict):
                evidence = row["official_evidence"] = {}
            evidence["funding"] = {"quote": entry["quote"], "url": url}
    if cache:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w") as handle:
            json.dump(cache, handle, indent=1, sort_keys=True)
    return rows
