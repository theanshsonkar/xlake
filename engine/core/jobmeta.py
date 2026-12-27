"""Deterministic job-posting metadata helpers (no network, no AI).

Shared by the ATS adapters, the sweep, the dedupe step and the publisher:
URL canonicalisation, employment type / workplace / level normalisation,
salary parsing, posted-date normalisation, company-domain derivation and a
JSON-LD ``JobPosting`` reader for pages.
"""
from __future__ import annotations

import html as _html
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from core import aggregators

# --------------------------------------------------------------------------- #
# URL canonicalisation
# --------------------------------------------------------------------------- #
_TRACKING_PARAMS = {
    "gh_src", "lever-source", "lever-origin", "ref", "refid", "ref_id",
    "source", "src", "fbclid", "gclid", "mc_cid", "mc_eid", "_hsenc", "_hsmi",
    "trk", "trkinfo", "sid", "campaign", "referrer", "referral",
}
_APPLY_SUFFIX = re.compile(r"/(apply|application)$", re.I)


def canonical_url(url: Optional[str]) -> str:
    """Normalise a posting URL for comparison. Never used for id hashing.

    Strips tracking parameters (utm_*, gh_src, lever-source, ref, source...),
    the fragment, default ports, trailing slashes and a trailing /apply or
    /application segment; lower-cases scheme and host; sorts what remains.
    ``gh_jid`` is kept: on company-hosted Greenhouse pages it IS the identity.
    """
    if not url or not isinstance(url, str):
        return ""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url.strip().rstrip("/").lower()
    if not p.netloc:
        return url.strip().rstrip("/").lower()
    host = (p.hostname or "").lower()
    if p.port and p.port not in (80, 443):
        host = "{}:{}".format(host, p.port)
    query = sorted(
        (k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_"))
    path = _APPLY_SUFFIX.sub("", p.path.rstrip("/"))
    return urlunsplit(((p.scheme or "https").lower(), host, path,
                       urlencode(query), ""))


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #
def clean_text(s: Optional[str], limit: Optional[int] = None) -> str:
    """HTML -> single-spaced plain text (handles double-escaped HTML)."""
    if not s:
        return ""
    s = _html.unescape(str(s))
    s = re.sub(r"(?i)<\s*(br|/p|/li|/div|/h[1-6])\s*/?>", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = _html.unescape(s)
    s = " ".join(s.split())
    return s[:limit] if limit else s


def snippet(s: Optional[str], limit: int = 300) -> Optional[str]:
    """Plain-text snippet of at most ``limit`` chars, cut at a word boundary."""
    s = clean_text(s)
    if not s:
        return None
    if len(s) <= limit:
        return s
    cut = s[:limit]
    if s[limit] != " " and " " in cut:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ,;:-") or s[:limit]


# --------------------------------------------------------------------------- #
# Employment type / workplace / level
# --------------------------------------------------------------------------- #
def norm_employment_type(value) -> Optional[str]:
    """full-time | part-time | internship | contract | temporary | apprenticeship."""
    if not value:
        return None
    v = re.sub(r"[^a-z]+", " ", str(value).lower()).strip()
    if not v:
        return None
    if "intern" in v or "co op" in v or "coop" in v:
        return "internship"
    if "apprentic" in v:
        return "apprenticeship"
    if "part" in v and "time" in v or v == "parttime":
        return "part-time"
    if "full" in v and "time" in v or v == "fulltime" or v == "regular" or v == "permanent":
        return "full-time"
    if any(w in v for w in ("contract", "freelance", "consultant")):
        return "contract"
    if any(w in v for w in ("temp", "seasonal")):
        return "temporary"
    return None


def norm_workplace(value) -> Optional[str]:
    """remote | hybrid | onsite."""
    if value is None or value == "":
        return None
    if value is True:
        return "remote"
    v = re.sub(r"[^a-z]+", " ", str(value).lower()).strip()
    if "hybrid" in v:
        return "hybrid"
    if "remote" in v or "telecommut" in v or "work from home" in v:
        return "remote"
    if "on site" in v or "onsite" in v or "in office" in v or "office" == v:
        return "onsite"
    return None


_HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
_REMOTE_RE = re.compile(r"\b(remote|work from home|wfh|distributed)\b", re.I)


def workplace_from_text(*texts) -> Optional[str]:
    blob = " ".join(t for t in texts if t)
    if not blob:
        return None
    if _HYBRID_RE.search(blob):
        return "hybrid"
    if _REMOTE_RE.search(blob):
        return "remote"
    return None


# The posting's own sentence or labelled field naming where the work is done. Only these
# forms: a passing "hybrid cloud", "remote sensing" or "our remote-first company" says nothing
# about this job, and two different answers in one text are no answer.
_WORKPLACE_WORD = r"(hybrid|remote|on[\s-]?site)"
_WORKPLACE_STATEMENTS = tuple(re.compile(p, re.I) for p in (
    r"\b(?:workplace type|remote type|work arrangement|work model|work mode|location type)\s*[:\u2013-]\s*"
    r"(?:fully |100% )?" + _WORKPLACE_WORD + r"\b",
    r"\bthis (?:role|position|job) (?:is|will be|has been designed as)\s+(?:an? )?['\u2018\u2019\"]?(?:fully |100% )?"
    + _WORKPLACE_WORD + r"\b(?!\s*(?:or|and|eligible|friendly|optional|/|cloud|sensing))",
    r"\bthis is an? (?:full[- ]time,? )?(?:fully |100% )?" + _WORKPLACE_WORD + r"\s+(?:role|position|job)\b",
    r"\bthis (?:role|position) requires (?:you )?to (?:be|work) (?:fully )?(on[\s-]?site)\b",
))


def stated_workplace(text: Optional[str]) -> Optional[str]:
    """remote | hybrid | onsite as the posting's text states it for this job, else None."""
    found = {norm_workplace(m.group(1).lower().replace("-", " ").replace("onsite", "on site"))
             for rx in _WORKPLACE_STATEMENTS for m in rx.finditer(text or "")}
    return found.pop() if len(found) == 1 else None


_TITLE_EMPLOYMENT = (
    (re.compile(r"\b(interns?|internships?|co-?op|working student|werkstudent)\b", re.I), "internship"),
    (re.compile(r"\bapprentice(ship)?\b", re.I), "apprenticeship"),
    (re.compile(r"\b(part[- ]time)\b", re.I), "part-time"),
    (re.compile(r"\b(contract|contractor|freelance|fixed[- ]term)\b", re.I), "contract"),
    (re.compile(r"\b(temporary|seasonal)\b", re.I), "temporary"),
)


def employment_from_title(title: Optional[str]) -> Optional[str]:
    for rx, label in _TITLE_EMPLOYMENT:
        if rx.search(title or ""):
            return label
    return None


_LEVEL_RULES = (
    (re.compile(r"\b(interns?|internships?|co-?op|trainee|working student)\b", re.I), "intern"),
    (re.compile(r"\b(new[- ]?grad(uate)?s?|graduate (program|scheme|engineer|developer)|"
                r"campus|university grad(uate)?|early careers?)\b", re.I), "new_grad"),
    (re.compile(r"\b(entry[- ]level|entry level)\b", re.I), "entry"),
    (re.compile(r"\b(junior|jr\.?|associate (software|engineer|developer|analyst))\b", re.I), "junior"),
)


def detect_level(title: Optional[str], employment_type: Optional[str] = None,
                 seniority_hint: Optional[str] = None) -> Optional[str]:
    """intern | new_grad | entry | junior from title keywords / ATS hints."""
    if employment_type == "internship":
        return "intern"
    for rx, label in _LEVEL_RULES:
        if rx.search(title or ""):
            return label
    hint = (seniority_hint or "").lower()
    if hint:
        if "intern" in hint:
            return "intern"
        if "entry" in hint:
            return "entry"
        if "junior" in hint:
            return "junior"
    return None


def region_of(bucket: Optional[str]) -> str:
    """Coarse audience region tag from a location bucket."""
    if bucket in ("us_located", "us_remote"):
        return "us"
    if bucket in ("india_located", "india_remote"):
        return "india"
    if bucket in ("remote_global", "global_hiring"):
        return "global"
    return "other"


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #
def to_iso(value, now: Optional[datetime] = None) -> Optional[str]:
    """Normalise epoch ms/s, ISO strings and Workday 'Posted N Days Ago'."""
    if value in (None, "", 0):
        return None
    now = now or datetime.now(timezone.utc)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e11:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    low = s.lower()
    if low.startswith("posted"):
        if "today" in low:
            return now.date().isoformat()
        if "yesterday" in low:
            return (now - timedelta(days=1)).date().isoformat()
        m = re.search(r"(\d+)\+?\s*day", low)
        if m and "+" not in low:
            return (now - timedelta(days=int(m.group(1)))).date().isoformat()
        return None  # "30+ days ago": unknown, not a date
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s
    return None


# --------------------------------------------------------------------------- #
# Salary
# --------------------------------------------------------------------------- #
_CURRENCY = {"$": "USD", "us$": "USD", "usd": "USD", "£": "GBP", "gbp": "GBP",
             "€": "EUR", "eur": "EUR", "₹": "INR", "inr": "INR", "cad": "CAD",
             "c$": "CAD", "aud": "AUD", "a$": "AUD", "sgd": "SGD", "chf": "CHF"}
_CUR_RE = r"(?:US\$|USD|C\$|CAD|A\$|AUD|SGD|CHF|GBP|EUR|INR|\$|£|€|₹)"
_NUM_RE = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_RANGE_RE = re.compile(
    r"(?P<c1>{c})\s?(?P<a>{n})\s?(?P<ak>[kK])?\s?(?:[-–—]|to)\s?(?P<c2>{c})?\s?"
    r"(?P<b>{n})\s?(?P<bk>[kK])?(?P<tail>[^.;\n]{{0,28}})".format(c=_CUR_RE, n=_NUM_RE))
_INTERVALS = (("hour", ("hour", "/hr", "/h", "per hr", "hourly")),
              ("month", ("month", "/mo")),
              ("week", ("week", "/wk")),
              ("day", ("day", "daily")),
              ("year", ("year", "annual", "/yr", "p.a", "per annum", "yearly")))


def _interval_of(text: str) -> Optional[str]:
    t = (text or "").lower()
    # The period named first: "per month, 40 hours a week" is monthly pay.
    found = [(t.find(k), name) for name, keys in _INTERVALS for k in keys if k in t]
    return min(found, key=lambda f: f[0])[1] if found else None


def norm_interval(value) -> Optional[str]:
    v = str(value or "").lower()
    for name in ("year", "month", "week", "day", "hour"):
        if name in v:
            return name
    return None


def format_salary(lo, hi, currency: Optional[str], interval: Optional[str]) -> str:
    def f(x):
        return "{:,.0f}".format(x) if float(x).is_integer() else "{:,.2f}".format(x)
    amt = f(lo) if hi in (None, lo) else "{}-{}".format(f(lo), f(hi))
    out = "{} {}".format(currency, amt).strip() if currency else amt
    return out + (" per {}".format(interval) if interval else "")


def salary_fields(lo, hi, currency, interval) -> Dict:
    """Structured salary -> extra.salary_* keys (empty dict if no amount)."""
    nums = [x for x in (lo, hi) if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0]
    if not nums:
        return {}
    lo_v, hi_v = (min(nums), max(nums)) if len(nums) == 2 else (nums[0], nums[0])
    out = {"salary_min": lo_v, "salary_max": hi_v,
           "salary_text": format_salary(lo_v, hi_v, currency, interval)}
    if currency:
        out["salary_currency"] = currency
    if interval:
        out["salary_interval"] = interval
    return out


_BONUS = re.compile(r"\b(?:sign(?:ing)?[\s-]*(?:on)?|referral|retention|relocation|joining)\s+(?:bonus|package|allowance|assistance|incentive)\b", re.I)


# A range with no stated period that the words around it give to something else: "Costs are
# often $500K-$800K per patient", a budget or a deal size a role manages.
_NOT_PAY = re.compile(r"\b(?:costs?|budgets?|revenue|funding|raised|valuation|portfolio|deals?|contracts? (?:valued?|sizes?)|"
                      r"acv|arr|spend|savings?|per (?:patient|customer|client|user|unit|project|deal))\b", re.I)


# Where the posting itself says its dollars are US dollars.
_SAYS_USD = re.compile(r"US\$|\bUSD\b|U\.?S\.? dollars?", re.I)


# Said just before a range: it counts pay that is not certain, or is not pay.
_NOT_BASE = re.compile(r"\bote\b|on[\s-]target|total\s+(?:target|cash|comp\w*|rewards?)|"
                       r"target\s+(?:annual\s+)?comp\w*|annual\s+target|"
                       r"(?:bonus|equity|stock|rsus?|reimbursement|allowance|401\s?\(?k\)?)\b[^.$£€₹]{0,25}$", re.I)


# Said right after the figures: they are total earnings ("$240,000 - $300,000 OTE").
_TOTAL_AFTER = re.compile(r"^[\s,(*]*(?:(?:USD|EUR|GBP|CAD|AUD)[\s,(*]+)?(?:OTE\b|on[\s-]target|"
                          r"total\s+(?:target\s+)?(?:comp|cash|earnings))", re.I)


# A second range with no currency of its own ("USD 115,000 - 218,000 in Colorado // 109,000 -
# 251,500 in ..."): which place's pay applies is not told.
_BARE_RANGE = re.compile(r"(?<![\d$£€₹.,])(\d{2,3},\d{3})(?:\.\d+)?\s?[-–—]\s?(\d{2,3},\d{3})")


def _other_range(match: "re.Match", after: str) -> bool:
    first = (match.group("a").split(".")[0], match.group("b").split(".")[0])
    return any(m.groups() != first for m in _BARE_RANGE.finditer(after))


def parse_salary_text(text: Optional[str]) -> Dict:
    """The pay range a text states: {} when it states none, or several different ones in one
    currency and period (which applies is not told). Find an explicit currency range ('$120,000 - $150,000') in text. Read the whole
    posting text, not a cut copy: pay is usually stated near its end. ``salary_bare_dollar``
    marks a currency read from a bare "$" in a text that never says US dollars."""
    ranges = _stated_ranges(text or "")
    if not ranges:
        return {}
    first = ranges[0]
    same = {(f["salary_min"], f["salary_max"]) for f in ranges
            if all(f.get(k) == first.get(k) for k in ("salary_currency", "salary_interval"))}
    return first if len(same) == 1 else {}


def _stated_ranges(text: str) -> List[Dict]:
    """Every range of ``text`` that reads as pay, in order."""
    found: List[Dict] = []
    for m in _RANGE_RE.finditer(text):
        tail = m.group("tail") or ""
        if re.match(r"\s*(million|billion|m\b|bn\b|b\b|%|employees|users|customers)", tail, re.I):
            continue
        try:
            lo = float(m.group("a").replace(",", ""))
            hi = float(m.group("b").replace(",", ""))
        except ValueError:
            continue
        if m.group("ak"):
            lo *= 1000
        if m.group("bk") or (m.group("ak") and hi < 1000):
            hi *= 1000
        if m.group("bk") and not m.group("ak") and lo < 1000 and lo * 1000 <= hi:
            lo *= 1000  # "$55-60k": the k is both amounts'
        if lo > hi:
            continue
        # "$5,000 - $7,500 sign-on bonus" is not the pay.
        if _BONUS.search(tail) or _BONUS.search(re.split(r"[.;\n]", text[max(0, m.start() - 40):m.start()])[-1]):
            continue
        clause = re.split(r"[.;\n]\s", text[max(0, m.start() - 110):m.start()])[-1]
        if _NOT_BASE.search(clause) or _TOTAL_AFTER.search(text[m.end("b"):m.end("b") + 40]) or _other_range(m, text[m.end("b"):m.end("b") + 100]):
            continue
        interval = _interval_of(tail)
        if not interval and lo >= 8000:
            if _NOT_PAY.search(clause) or _NOT_PAY.search(tail):
                continue
            interval = "year"
        if interval == "year" and lo < 8000:
            continue
        # "$138,000 - $208,000 CAD": the code written after the range names the dollar.
        code = re.match(r"\s*(CAD|AUD|SGD)\b", tail)
        cur = code.group(1) if code and m.group("c1") == "$" else _CURRENCY.get((m.group("c1") or "").lower())
        fields = salary_fields(lo, hi, cur, interval)
        if fields:
            if m.group("c1") == "$" and not code and (m.group("c2") or "$") == "$" and not _SAYS_USD.search(text):
                fields["salary_bare_dollar"] = True
            found.append(fields)
    return found


# --------------------------------------------------------------------------- #
# Served posting facts: publishing date and stated pay
# --------------------------------------------------------------------------- #
# Greenhouse's ``posted_at`` falls back to ``updated_at`` when a job has no
# ``first_published`` (adapters.boards): the two are then the same string. An
# edit date is never served as a posting date.
_UPDATED_AT_FALLBACK = ("greenhouse",)
# A posting dated this long before we first saw it is not believed.
POSTED_MAX_AGE_DAYS = 3 * 365


def _day(value) -> Optional[datetime]:
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d")
    except ValueError:
        return None


def posted_date(row: dict, today: Optional[str] = None) -> Optional[str]:
    """The platform's publishing date of a job or internship lake row (YYYY-MM-DD), else None.
    Never an edit date, a date in the future (one day of time-zone slack) or one more than
    ``POSTED_MAX_AGE_DAYS`` before the row was first seen."""
    stated, listed = row.get("posted_at"), row.get("posted_on")
    if row.get("platform") in _UPDATED_AT_FALLBACK:
        raw = stated if stated and str(stated) != str(listed or "") else None
    else:
        raw = stated or to_iso(listed)
    day = _day(raw) if isinstance(raw, str) else None
    if day is None:
        return None
    now = _day(today) or _day(datetime.now(timezone.utc).date().isoformat())
    seen = _day(row.get("first_seen")) or now
    if day > now + timedelta(days=1) or (seen - day).days > POSTED_MAX_AGE_DAYS:
        return None
    return day.strftime("%Y-%m-%d")


# Platforms whose postings are the employer's own (a board, or its careers site). Pay
# read from a list or an aggregator is not the company's own statement and is not served.
PAY_PLATFORMS = frozenset((
    "greenhouse", "lever", "ashby", "workable", "workday", "smartrecruiters", "personio",
    "recruitee", "keka", "amazon", "eightfold", "successfactors", "phenom", "zohorecruit",
    "darwinbox", "kula", "oracle", "careersite", "gem", "breezy", "teamtailor",
    "employerfeed",
))
# Rough units per US dollar. Used only to judge whether an amount is plausible for its
# period; no converted amount is ever served. A currency not listed here is not known.
_PER_USD = {"USD": 1.0, "CAD": 1.4, "AUD": 1.5, "NZD": 1.7, "SGD": 1.35, "HKD": 7.8, "CHF": 0.9,
            "GBP": 0.8, "EUR": 0.92, "SEK": 10.5, "NOK": 11.0, "DKK": 6.9, "PLN": 4.0, "ILS": 3.6,
            "AED": 3.67, "JPY": 150.0, "INR": 85.0, "BRL": 5.5, "MXN": 19.0, "ZAR": 18.0}
_LOW_WAGE_CURRENCIES = frozenset(("INR", "BRL", "MXN", "ZAR", "PLN"))
_PER_YEAR = {"year": 1, "month": 12, "week": 52, "day": 260, "hour": 2080}
_PAY_MAX_USD_YEAR = 1_000_000
_PAY_MAX_USD_MONTH = 30_000  # more a month is a yearly amount under the wrong label
_PAY_MAX_SPREAD = 5  # max / min of one stated range


def _amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        return None
    return int(value) if float(value).is_integer() else round(float(value), 2)


# Where "$" alone is read as another dollar or a peso.
_OTHER_DOLLAR_COUNTRIES = frozenset(("CA", "AU", "NZ", "SG", "HK", "MX", "AR", "CL", "CO", "TW"))


def bare_dollar(row: dict, country: Optional[str]) -> bool:
    """The row's "USD" is only our reading of a bare "$" in the posting's text, for a job in a
    country with a dollar or peso of its own: the currency is not stated."""
    if str(row.get("salary_currency") or "").upper() != "USD" or country not in _OTHER_DOLLAR_COUNTRIES:
        return False
    if row.get("salary_bare_dollar"):  # read so from the whole text, which the lake's copy may cut short
        return True
    text = row.get("description") or ""
    if _SAYS_USD.search(text):
        return False
    return parse_salary_text(text).get("salary_min") == _amount(row.get("salary_min"))


def served_pay(row: dict, country: Optional[str] = None) -> Optional[Dict]:
    """``{min, max, currency, period}`` as the employer's own posting states it (the lake's
    ``salary_*``: structured board fields, else a range in its own text), else None. Dropped,
    never repaired or estimated: no known currency or period, min above max, a range wider
    than ``_PAY_MAX_SPREAD``, or an amount implausible for its period. A dollar amount is
    served only for a US or unplaced posting (elsewhere "$" may mean a local dollar or peso)."""
    if row.get("platform") not in PAY_PLATFORMS:
        return None
    lo, hi = _amount(row.get("salary_min")), _amount(row.get("salary_max"))
    cur = str(row.get("salary_currency") or "").strip().upper()
    period = row.get("salary_interval")
    if lo is None or hi is None or lo > hi or hi > lo * _PAY_MAX_SPREAD:
        return None
    if cur not in _PER_USD or period not in _PER_YEAR or (cur == "USD" and country not in (None, "US")):
        return None
    if cur in _LOW_WAGE_CURRENCIES:
        floor = 1_200 if period == "year" else 400
    else:
        floor = 15_000 if period == "year" else 5_000
    yearly = _PER_YEAR[period] / _PER_USD[cur]
    if lo * yearly < floor or hi * yearly > _PAY_MAX_USD_YEAR:
        return None
    if period == "month" and hi / _PER_USD[cur] > _PAY_MAX_USD_MONTH:
        return None
    return {"min": lo, "max": hi, "currency": cur, "period": period}


# --------------------------------------------------------------------------- #
# Company domain
# --------------------------------------------------------------------------- #
_ATS_HOST_SUFFIXES = (
    "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "myworkdayjobs.com",
    "myworkdaysite.com", "smartrecruiters.com", "eightfold.ai", "keka.com",
    "zohorecruit.com", "zoho.com", "darwinbox.in", "darwinbox.com", "personio.de",
    "personio.com", "recruitee.com", "successfactors.com", "successfactors.eu",
    "icims.com", "jobvite.com", "taleo.net", "phenompeople.com", "unstop.com", "github.com",
    "github.io", "linkedin.com", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "youtube.com", "google.com", "workday.com", "oraclecloud.com",
    "bamboohr.com", "breezy.hr", "applytojob.com", "teamtailor.com", "jobs.lever.co",
    "kula.ai", "jobs.gem.com", "api.gem.com",
)
_STRIP_PREFIXES = {"www", "careers", "career", "jobs", "job", "apply", "work", "join",
                   "talent", "hiring", "boards", "recruiting", "en", "us"}
_SLD = {"co", "com", "org", "net", "ac", "gov", "edu"}


def is_ats_host(host: str) -> bool:
    host = (host or "").lower()
    return any(host == s or host.endswith("." + s) for s in _ATS_HOST_SUFFIXES)


def registrable_domain(host: str) -> Optional[str]:
    host = (host or "").lower().strip(".")
    if not host or "." not in host or re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        return None
    labels = host.split(".")
    while len(labels) > 2 and labels[0] in _STRIP_PREFIXES:
        labels.pop(0)
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SLD:
        labels = labels[-3:]
    else:
        labels = labels[-2:]
    return ".".join(labels)


def domain_from_url(url: Optional[str]) -> Optional[str]:
    """Employer domain from a URL, or None for ATS/social hosts."""
    if not url or not isinstance(url, str):
        return None
    try:
        host = urlsplit(url if "//" in url else "//" + url).hostname or ""
    except ValueError:
        return None
    if not host or is_ats_host(host):
        return None
    return registrable_domain(host)


def _name_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def domain_matches_name(domain: str, *names: str) -> bool:
    """True if the domain's main label and a company name overlap (safety net
    for domains scraped from free text, where the first URL may be a partner's)."""
    label = _name_key(domain.split(".")[0])
    if len(label) < 3:
        return False
    for n in names:
        k = _name_key(n)
        if len(k) >= 3 and (label in k or k in label):
            return True
    return False


_URL_IN_TEXT = re.compile(
    r"(?:https?://)?(?:www\.)?((?:[a-z0-9-]+\.)+[a-z]{2,})(?:/[^\s<>\"']*)?", re.I)


def domain_from_text(text: Optional[str], *names: str) -> Optional[str]:
    """First URL-like domain in free text that matches a company name."""
    for m in _URL_IN_TEXT.finditer(text or ""):
        d = domain_from_url(m.group(0))
        if d and domain_matches_name(d, *names):
            return d
    return None


# One list for links, logos and names: core.aggregators (old names kept as aliases).
_AGGREGATOR_LOGO_HOSTS = aggregators.AGGREGATOR_HOSTS
AGGREGATOR_NAMES = aggregators.AGGREGATOR_NAMES


def is_board_key(name) -> bool:
    """A job board's registry key or host standing where a name should be: one token with no space that is a
    multi-part board key (Workday ``host|tenant|site``, Oracle ``host|site``, Eightfold ``tenant|domain``) or
    a bare ATS host (``acme.wd5.myworkdayjobs.com``). Never an employer name."""
    text = str(name or "").strip()
    if not text or any(c.isspace() for c in text):
        return False
    if "|" in text:
        return True
    host = text.lower().split("://", 1)[-1].split("/", 1)[0]
    return "." in host and is_ats_host(host)


# Endings a token carries from the employer's domain ("silnahealth.com", "eastenergyllc-com") or its ATS.
_TOKEN_ENDING = re.compile(r"(?:\.(?:com|io|ai|co|net|org|app|dev|tech)|-com|-ats|-+)$", re.IGNORECASE)


def token_name(token) -> str:
    """A readable name from a board token, for when nothing states one: domain endings dropped, words split
    on hyphens, underscores and dots, lower-case words capitalised. Spacing and capitals the token does not
    carry are never guessed."""
    text = str(token or "").strip()
    words = re.sub(r"[-_.\s]+", " ", _TOKEN_ENDING.sub("", text) or text).split()
    return " ".join(word.capitalize() if word.islower() else word for word in words)


def shown_name(name: str, token) -> str:
    """``name``, made readable when it is only the board's lower-case token standing where a name should be."""
    token = str(token or "").strip()
    if name and name.islower() and name.casefold() == token.casefold():
        return token_name(name)
    return name


def real_company(name, host: str = "", labels=()) -> str:
    """The employer name, or '' when empty, a job board/aggregator, just an application-platform host, or a
    board key / ATS host (``is_board_key``). A board's own page title standing as the name ("Rubrik Job
    Board", "Careers at Tide") gives the name inside it (``board_title_name``; ``labels``: the board's tenant
    and the employer's domain label, which keep a name that is itself the label, "Ace IT Careers" on
    aceitcareers). ``host``: the row's official page host or URL (an aggregator's own name stands on its
    organiser-run hosts, ``aggregators.is_unofficial_org``)."""
    name = str(name or "").strip()
    if not name or is_board_key(name):
        return ""
    name = board_title_name(name, labels)
    if not name or aggregators.is_unofficial_org(name, host) or is_board_key(name):
        return ""
    return name


# A board's own page title used as the employer's name. One word list: the generic words a board puts around
# the employer's name ("Careers at X", "X Careers", "X Job Board", "X Careers Page", "X Early Careers",
# "X - University Jobs", "X - Invitation Only Job Board").
_BOARD_NOUN = r"(?:jobs?|careers?)(?:\s+(?:board|page|site|portal))?"
_BOARD_PREFIX = re.compile(r"^(?:careers?|jobs?)\s+(?:at|with)\s+(\S.*)$", re.I)
_BOARD_SUFFIX = re.compile(r"^(\S.*?)\s+(?:(?:early|campus|student|graduate)\s+)?" + _BOARD_NOUN + r"$", re.I)
_BOARD_SEPARATOR = re.compile(r"\s+[-|–—:]\s+")
# Words a separated board segment may carry besides the board noun ("DRW - University Jobs").
_BOARD_SEGMENT_WORDS = frozenset({"university", "early", "campus", "student", "students", "graduate", "graduates",
                                  "invitation", "only", "external", "internal", "global", "open", "current"})
_BOARD_SEGMENT = re.compile(r"^((?:[\w-]+\s+){0,3})" + _BOARD_NOUN + r"$", re.I)
# A name left with only these words names no employer ("Student Program Job Board").
_NO_EMPLOYER_WORDS = frozenset({"student", "students", "program", "programs", "programme", "programmes",
                                "university", "early", "campus", "graduate", "graduates", "intern", "interns",
                                "internship", "internships", "the", "our", "team", "global", "external",
                                "internal", "invitation", "only", "open", "current"})
_BOARD_ONLY = re.compile(r"^(?:(?:early|campus|student|graduate|university)\s+)?" + _BOARD_NOUN + r"$", re.I)
_BOARD_JOINER_END = re.compile(r"(?:\b(?:of|and|for|the|at|in)|&)$", re.I)


# What an applicant system or a syndicated copy of a board adds around the employer's name: "Mapei Candidate
# Experience Site", "UL Solutions External", "Linamar Career Site - New", "Stone - Indeed", "Rithum LinkedIn
# Board", "Teneo external feed for LinkedIn". Dropped from the end, one after another.
_FEED = r"(?:linkedin|indeed|glassdoor|ziprecruiter)"
_BOARD_TAILS = tuple(re.compile(p, re.I) for p in (
    r"\s*(?:[-|–—]\s*)?(?:external\s+)?(?:job\s+)?(?:feed\s+|board\s+|jobs\s+)?(?:for\s+)?" + _FEED + r"(?:\s+(?:board|jobs|feed))?$",
    r"\s+(?:[-|–—]\s*)?candidate\s+experience(?:\s+external)?(?:\s+site)?$",
    r"\s+(?:[-|–—]\s*)?career(?:s)?\s+(?:section|opportunities|site)(?:\s+[-–—]\s+new|\s+us)?$",
    r"\s+(?:[-|–—]\s*)?(?:minimal\s+(?:template\s+)?)?external(?:\s+(?:web)?site)?$",
))
_BOARD_LEAD = re.compile(r"^(?:careers?|jobs?)\s*[@|]\s*(\S.*)$", re.I)


def _strip_board_tails(name: str) -> str:
    """``name`` without the words a board adds to it (``_BOARD_TAILS``, "Careers @ X"); '' when nothing else is left."""
    lead = _BOARD_LEAD.match(name)
    name = lead.group(1).strip() if lead else name
    changed = True
    while changed and name:
        changed = False
        for tail in _BOARD_TAILS:
            m = tail.search(" " + name)
            if m:
                name, changed = (" " + name)[:m.start()].strip(), True
    return name


def _label_key(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def board_title_name(name, labels=()) -> str:
    """The employer name inside a board's own page title ("Rubrik Job Board" -> "Rubrik", "Careers at
    Eucalyptus" -> "Eucalyptus", "Five Rings LLC - Careers" -> "Five Rings LLC", "Businessolver - Invitation
    Only Job Board" -> "Businessolver"); any other name unchanged. '' when only generic words are left
    ("Student Program Job Board"). A name that run together is the board's tenant or the employer's domain
    label (``labels``) is the employer's own name and is kept ("Ace IT Careers" on aceitcareers)."""
    text = " ".join(str(name or "").split())
    if not text:
        return ""
    if _label_key(text) in {_label_key(label) for label in labels if label}:
        return text
    text = _strip_board_tails(text)
    if not text:
        return ""
    if _BOARD_ONLY.match(text):
        return ""  # "Careers", "Job Board": a board's page title with no name in it
    parts = _BOARD_SEPARATOR.split(text)
    segment = _BOARD_SEGMENT.match(parts[-1]) if len(parts) > 1 else None
    if segment and all(w.casefold() in _BOARD_SEGMENT_WORDS for w in segment.group(1).split()):
        rest = " - ".join(parts[:-1])
    else:
        m = _BOARD_PREFIX.match(text) or _BOARD_SUFFIX.match(text)
        if not m:
            return text
        rest = m.group(1)
    rest = rest.strip(" -|–—:")
    if rest == text:
        return text
    words = [w.casefold() for w in _NAME_WORD.findall(rest)]
    if words and all(w in _NO_EMPLOYER_WORDS for w in words):
        return ""
    if not words or _BOARD_JOINER_END.search(rest):
        return text  # "Ministry of Jobs": the board word is part of the name
    return rest


_ENTITY_CODE = re.compile(r"^(?=\S*\d)[A-Za-z0-9_.-]{1,10}$")  # "01", "0911", "WM001": a legal-entity code
_CAPS_CODE = re.compile(r"^[A-Z]{2,6}$")
_NAME_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_NAME_JOINERS = frozenset({"the", "of", "and", "for", "at", "in", "de", "la", "le", "du", "des", "und", "et"})


def _names_label(words: List[str], label: str) -> bool:
    """The words name ``label`` (a board tenant): run together, initials, or a 4+ letter word inside it."""
    main = [w for w in words if w not in _NAME_JOINERS] or words
    if not label or not main:
        return False
    if label in ("".join(words), "".join(main), "".join(w[0] for w in main), "".join(w[0] for w in words)):
        return True
    return any(len(w) >= 4 and (w in label or (len(label) >= 4 and label in w)) for w in main)


def hiring_org_name(raw, tenant: str = "") -> str:
    """The employer a board's own structured ``hiringOrganization`` names (Workday CXS detail), with a leading
    legal-entity code dropped: a token holding a digit ("01 VITALANT", "WM001 William & Mary"), or a 2-6
    capital-letter code when the rest of the name names the board's tenant ("CLEMU Clemson University" on
    tenant clemson, "UBC The University of British Columbia" on ubc). "IBM Research" on tenant ibm keeps its
    first word (the rest does not name the tenant). '' when nothing usable is left (``real_company``)."""
    text = " ".join(str(raw or "").split())
    parts = text.split(" ")
    if len(parts) > 1:
        first, rest = parts[0], " ".join(parts[1:])
        label = re.sub(r"[^a-z0-9]", "", str(tenant or "").lower())
        rest_words = [w.casefold() for w in _NAME_WORD.findall(rest)]
        if any(c.isalpha() for c in rest) and (
                _ENTITY_CODE.match(first)
                or (_CAPS_CODE.match(first) and _names_label(rest_words, label))):
            text = rest
    return real_company(text)


def favicon_logo(domain: Optional[str], size: int = 128) -> Optional[str]:
    """Google favicon URL for a company domain; never for a job board/aggregator or an
    application platform, whose icon would wrongly stand in for the real organiser's logo."""
    domain = (domain or "").strip().lower()
    if (not domain or is_ats_host(domain) or aggregators.is_aggregator_host(domain)
            or aggregators.is_platform_host(domain)):
        return None
    return "https://www.google.com/s2/favicons?domain={}&sz={}".format(domain, size)


# --------------------------------------------------------------------------- #
# JSON-LD JobPosting (pages)
# --------------------------------------------------------------------------- #
_LD_RE = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.I | re.S)


def _walk_ld(node, out: List[dict]) -> None:
    if isinstance(node, list):
        for n in node:
            _walk_ld(n, out)
    elif isinstance(node, dict):
        t = node.get("@type")
        types = t if isinstance(t, list) else [t]
        if "JobPosting" in types:
            out.append(node)
        for v in node.values():
            if isinstance(v, (list, dict)):
                _walk_ld(v, out)


def jsonld_jobs(page_html: Optional[str]) -> List[dict]:
    """Every schema.org ``JobPosting`` object in a page's JSON-LD blocks
    (top level, lists and ``@graph``), in page order. Unparseable blocks are skipped."""
    postings: List[dict] = []
    for m in _LD_RE.finditer(page_html or ""):
        try:
            _walk_ld(json.loads(_html.unescape(m.group(1).strip()), strict=False), postings)
        except (ValueError, TypeError):
            continue
    return postings


def parse_jsonld_job(page_html: Optional[str]) -> Dict:
    """Extract salary, validThrough, posted date, employment type, workplace and
    hiring-organization identity from a page's JSON-LD ``JobPosting``."""
    postings = jsonld_jobs(page_html)
    return jsonld_meta(postings[0]) if postings else {}


def jsonld_meta(j: dict) -> Dict:
    """Structured fields of one JSON-LD ``JobPosting`` object (see parse_jsonld_job)."""
    if not isinstance(j, dict):
        return {}
    out: Dict = {}
    if j.get("datePosted"):
        out["posted_at"] = to_iso(str(j["datePosted"])) or str(j["datePosted"])[:25]
    if j.get("validThrough"):
        out["deadline"] = str(j["validThrough"])[:10]
    et = j.get("employmentType")
    if isinstance(et, list):
        # The first value we can name: ["OTHER", "INTERN", "FULL_TIME"] is an internship.
        et = next((x for x in et if norm_employment_type(x)), None)
    if norm_employment_type(et):
        out["employment_type"] = norm_employment_type(et)
    if str(j.get("jobLocationType", "")).upper() == "TELECOMMUTE":
        out["workplace"] = "remote"
    bs = j.get("baseSalary")
    if isinstance(bs, dict):
        cur = bs.get("currency")
        val = bs.get("value")
        if isinstance(val, dict):
            lo, hi = val.get("minValue", val.get("value")), val.get("maxValue", val.get("value"))
            unit = val.get("unitText")
        else:
            lo = hi = val
            unit = None
        try:
            lo = float(lo) if lo is not None else None
            hi = float(hi) if hi is not None else None
        except (TypeError, ValueError):
            lo = hi = None
        out.update(salary_fields(lo, hi, cur, norm_interval(unit)))
    org = j.get("hiringOrganization")
    if isinstance(org, dict):
        if org.get("name"):
            out["company_display_name"] = str(org["name"]).strip()
        dom = domain_from_url(org.get("sameAs") or org.get("url"))
        if dom:
            out["company_domain"] = dom
    return out
