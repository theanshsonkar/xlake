"""Who may apply, by citizenship or residence (pure, no I/O).

``applicant_countries(row)`` reads a programme row's own official evidence and
returns one explicit result::

    {"mode": "only" | "open" | "unknown",
     "countries": [ISO-2, ...],   # mode "only": the citizenships/residencies named
     "groups":    [GROUP, ...],   # mode "only": named groups with no fixed list here
     "except":    [ISO-2, ...],   # mode "open": "any country except ..." exclusions
     "evidence":  {"quote", "url", "kind"} | None}

* ``only``    -- an official quote restricts applicants to named citizenships or
  residencies ("Applicants must be U.S. citizens or permanent residents",
  "Applicant must be an Indian national", "legal residents of Washington state").
  ``countries`` and/or ``groups`` is never empty.
* ``open``    -- an official quote says any nationality may apply ("open to all
  nationalities", "international students are eligible", "a citizen of any country
  outside the United Kingdom" -> except ``["GB"]``).
* ``unknown`` -- nothing explicit, or official quotes that contradict each other.

Precision over recall: a wrong restriction hides a real opportunity from people who
may apply, so every verdict needs a quote that says it.

* Evidence is a stored ``official_evidence`` quote with an http(s), non-aggregator
  url. Quotes about mentors, advisors, hosts or reviewers are not about applicants.
* The programme's location is never evidence (a US programme may take anyone),
  nor is enrolment ("enrolled at a U.S. college"), nor a bare "worldwide" word.
* An official programme title that names its applicants ("Fulbright-Nehru
  Fellowships for Indian Citizens") counts only when no quote decides: kind
  ``official_title`` when the title is itself a stored official quote, kind
  ``programme_name`` for the curated seed name of an official-source row.
* ``intl_eligible`` / ``international_eligibility`` flags carry no quote of their own
  and ``international_eligibility="confirmed"`` is set by any "international" word,
  so neither decides a verdict here; their quotes are read like any other.

Named groups (no fixed member list is kept, so they are not expanded):
``EU``, ``EEA``, ``COMMONWEALTH``, ``LMIC`` (developing / low- and middle-income
countries), ``AFRICA``.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit
from typing import Any, Dict, Iterator, List, Optional, Tuple

from core import aggregators

MODES = ("only", "open", "unknown")
QUOTE_MAX = 300

# --------------------------------------------------------------------------- #
# Vocabulary: names / demonyms -> ISO 3166-1 alpha-2, and named groups
# --------------------------------------------------------------------------- #
# Case-sensitive tokens (would collide with ordinary words in lower case).
_CASED = {"US": "US", "U.S.": "US", "U.S": "US", "USA": "US", "U.S.A.": "US",
          "UK": "GB", "U.K.": "GB", "EU": "EU", "EEA": "EEA"}
_NAMES = {
    "US": ("united states of america", "united states", "american"),
    "IN": ("india", "indian"),
    "GB": ("united kingdom", "british", "great britain"),
    "CA": ("canada", "canadian"), "AU": ("australia", "australian"),
    "NZ": ("new zealand",), "IE": ("ireland", "irish"),
    "DE": ("germany", "german"), "FR": ("france", "french"),
    "JP": ("japan", "japanese"), "CN": ("china", "chinese"),
    "SG": ("singapore", "singaporean"), "ZA": ("south africa", "south african"),
    "NG": ("nigeria", "nigerian"), "KE": ("kenya", "kenyan"), "GH": ("ghana", "ghanaian"),
    "PK": ("pakistan", "pakistani"), "BD": ("bangladesh", "bangladeshi"),
    "LK": ("sri lanka", "sri lankan"), "NP": ("nepal", "nepali", "nepalese"),
    "BT": ("bhutan", "bhutanese"), "MX": ("mexico", "mexican"), "BR": ("brazil", "brazilian"),
    "IL": ("israel", "israeli"), "CH": ("switzerland", "swiss"), "NL": ("netherlands", "dutch"),
    "SE": ("sweden", "swedish"), "NO": ("norway", "norwegian"), "DK": ("denmark", "danish"),
    "FI": ("finland", "finnish"), "IT": ("italy", "italian"), "ES": ("spain", "spanish"),
    "KR": ("south korea", "korean"), "TW": ("taiwan", "taiwanese"),
    "PH": ("philippines", "filipino"), "ID": ("indonesia", "indonesian"),
    "EG": ("egypt", "egyptian"), "AE": ("united arab emirates",),
}
# Sub-national places that name a residence inside one country.
_US_STATES = (
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington state", "washington", "west virginia", "wisconsin", "wyoming", "puerto rico",
)  # "georgia" is left out: it is also a country.
_IN_STATES = (
    "andhra pradesh", "arunachal pradesh", "assam", "bihar", "chhattisgarh", "goa", "gujarat",
    "haryana", "himachal pradesh", "jharkhand", "karnataka", "kerala", "madhya pradesh",
    "maharashtra", "manipur", "meghalaya", "mizoram", "nagaland", "odisha", "punjab", "rajasthan",
    "sikkim", "tamil nadu", "telangana", "tripura", "uttar pradesh", "uttarakhand", "west bengal",
    "jammu and kashmir", "ladakh", "delhi", "puducherry", "chandigarh",
)
_GROUPS = {
    "EU": ("european union",),
    "EEA": ("european economic area",),
    "COMMONWEALTH": ("commonwealth countries", "commonwealth nations", "commonwealth country",
                     "commonwealth member countries", "commonwealth member states", "commonwealth"),
    "LMIC": ("low- and middle-income countries", "low and middle income countries",
             "low- and middle-income country", "low and middle income country",
             "developing countries", "developing country", "lmics", "lmic"),
    "AFRICA": ("african countries", "african country", "africa", "african"),
}
_GROUP_CODES = frozenset(_GROUPS) | {"EU", "EEA"}

_LOWER: Dict[str, str] = {}
for _code, _names in _NAMES.items():
    for _n in _names:
        _LOWER[_n] = _code
for _n in _US_STATES:
    _LOWER[_n] = "US"
for _n in _IN_STATES:
    _LOWER[_n] = "IN"
for _code, _names in _GROUPS.items():
    for _n in _names:
        _LOWER[_n] = _code


def _alt(words) -> str:
    return "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in sorted(words, key=len, reverse=True))


# One place name. "American Indian" / "Indian tribe" (tribal membership) and the
# US "Commonwealth of Massachusetts" are not national names.
_PLACE = (r"(?:(?-i:" + _alt(_CASED) + r")(?![\w.])"
          r"|(?i:(?<!american\s)(?:" + _alt(_LOWER) + r"))\b(?!\s+(?:tribes?\b|nations?\b|reservations?\b|of\s+(?:massachusetts|virginia|pennsylvania|kentucky)))"
          r")")
_THE = r"(?:(?:the|an?)\s+)?(?:(?:certain|eligible|participating|selected)\s+)?(?:(?:state|commonwealth)\s+of\s+)?"
_LIST = r"(?:" + _THE + _PLACE + r"(?:\s*(?:,|/|\bor\b|\band\b|,\s*or\b|,\s*and\b)\s*" + _THE + _PLACE + r")*)"
_PLACE_RE = re.compile(_PLACE)

_STATUS = (r"(?:citizens?|citizenship|nationals?|nationality|passport\s+holders?|"
           r"(?:lawful\s+|legal\s+)?(?:permanent\s+)?residents?|residency|domicile)")
_PEOPLE = r"(?:students?|applicants?|candidates?|scholars?|youth)"
_DEMONYM_PLURAL = r"(?:Indians|Americans|Canadians|Nigerians|Kenyans|Pakistanis|Bangladeshis|Nepalis|Ghanaians|Australians)"

# --------------------------------------------------------------------------- #
# Patterns
# --------------------------------------------------------------------------- #
_I = re.I
# "<names> citizens / nationals / permanent residents / citizenship"
_PREFIX_STATUS = re.compile(r"(?P<list>" + _LIST + r")(?:\s*\([A-Z.]{2,5}\))?\s+(?:state\s+)?" + _STATUS + r"\b", _I)
# "citizen(s) of / residents of / domiciled in / reside in <names>"
_SUFFIX_STATUS = re.compile(
    r"\b(?<!overseas\s)(?:citizens?(?:ship)?|nationals?|nationality|passport|(?:lawful\s+|legal\s+|bona\s+fide\s+)?(?:permanent\s+)?residents?|"
    r"domiciled?|domicile\s+certificate|resid(?:e|ing|ence)|living|live)\s+(?:of|in|from)\s+(?P<list>" + _LIST + r")", _I)
# "<names> students" / "students from <names>" (weaker: needs a strong restriction cue)
_PREFIX_PEOPLE = re.compile(r"(?P<list>" + _LIST + r")\s+" + _PEOPLE + r"\b", _I)
_SUFFIX_PEOPLE = re.compile(r"\b" + _PEOPLE + r"\s+from\s+(?P<list>" + _LIST + r")", _I)
# "open to Indians"
_DEMONYM_PEOPLE = re.compile(r"\b(?:open|available|limited|restricted)\s+(?:only\s+)?to\s+(?P<list>" + _DEMONYM_PLURAL + r")\b")

# A sentence that sets a requirement on applicants.
_FRAME = re.compile(
    r"\b(?:must|only|exclusively|eligible|eligibility|open\s+to|available\s+to|restricted|limited\s+to|"
    r"requirements?|required|need\s+to\s+be|have\s+to\s+be|who\s+are|"
    r"can\s+apply|may\s+apply|apply\s+if)\b|^\W*be\b", _I)  # a list item "Be a citizen of ..."
_STRONG = re.compile(r"\b(?:must|only|exclusively|restricted|limited\s+to|(?:is|are)\s+eligible|eligible\s+to\s+apply)\b", _I)
# Requirements on people who are not the applicant.
_NON_APPLICANT = re.compile(
    r"\b(?:mentors?|advisors?|advisers?|supervisors?|reviewers?|judges?|referees?|recommenders?|"
    r"hosts?|host\s+institutions?|faculty\s+sponsors?|principal\s+investigators?\s+at)\b", _I)
# "not a U.S. citizen" / "non-U.S. citizens" -- people outside the group are being discussed.
_NOT_GROUP = re.compile(r"\b(?:not\s+(?:an?\s+)?|non-?\s*)" + _LIST + r"\s+" + _STATUS, _I)
# ... which is still a restriction when they are refused.
_REFUSED = re.compile(
    r"\b(?:non-?\s*)(?P<list>" + _LIST + r")\s+" + _STATUS + r"[^.;]{0,40}?\b(?:are\s+not|is\s+not|not\s+eligible|ineligible|cannot|may\s+not)\b", _I)

# "Japanese citizens are not eligible", "Students of French nationality ... are not eligible": the named people
# are shut out, so everyone else is not. Judged on the words from the last break up to the refusal.
_SHUT_OUT = re.compile(r"\b(?:(?:are|is|will)\s+not\s+(?:be\s+)?(?:eligible|able\s+to\s+apply|permitted\s+to\s+apply)|"
                       r"(?:are|is)\s+ineligible|(?:cannot|may\s+not|can\s*not)\s+apply)\b(?P<after>[^.;]*)", _I)
_BREAK = re.compile(r"[.;:(](?=\s|\w)(?<!\.[A-Z]\.)(?<!\b[A-Z]\.)")
# Only some of the named people (dual citizens, those living elsewhere) or people outside the group.
_PART_OF_GROUP = re.compile(r"\b(?:must|only|exclusively|non|not|dual|with|while|living|residing|attending|outside|unless|"
                            r"current(?:ly)?|under|over)\b", _I)
# Refused something else than applying: "not eligible to defer their contribution", "not eligible for the State Grant".
_REFUSED_ELSEWHERE = re.compile(r"^\s*(?:to\s+(?!apply\b|participate\b)|for\s+(?!(?:this|the)\s+(?:programme|program|scholarship|"
                                r"fellowship|award|grant)\b|consideration\b))|\b(?:unless|except\w*)\b", _I)
# "Both US and non-US citizens are eligible", "You don't need to be a U.S. citizen".
_EITHER = re.compile(
    r"\b" + _LIST + r"\s+(?:" + _STATUS + r"\s+)?(?:and|or)\s+non-?\s*" + _LIST + r"\s+" + _STATUS +
    r"\s+(?:are|is|may|can)\s+(?!not\b)(?:be\s+)?(?:both\s+)?(?:eligible|apply|welcome)|"
    r"\b(?:do\s+not|don['\u2019]?t)\s+(?:need|have)\s+to\s+be\s+(?:an?\s+)?" + _LIST + r"\s+(?:citizens?|nationals?)", _I)

_OPEN = re.compile(
    r"\b(?:open\s+to\s+(?:all\s+)?(?:nationalities|international\s+(?:students?|applicants?|candidates?))|"
    r"open\s+to\s+(?:\S+\s+){1,6}(?:and|or)\s+international\s+(?:students?|applicants?|candidates?)|"
    r"international\s+(?:students?|applicants?|candidates?|scholars?)\s+(?:are\s+)?(?:also\s+)?(?:welcome|eligible|encouraged\s+to\s+apply|can\s+apply|may\s+apply)|"
    r"(?:applicants?|students?|candidates?|researchers?|people)\s+from\s+(?:any|all)\s+countr(?:y|ies)|"
    r"(?:from|in)\s+any\s+country|citizens?\s+of\s+any\s+country|"
    r"regardless\s+of\s+(?:their\s+)?(?:nationality|citizenship|country\s+of\s+origin)|"
    r"(?:of\s+)?(?:any|all)\s+nationalit(?:y|ies)|no\s+(?:nationality|citizenship)\s+restrictions?|"
    r"irrespective\s+of\s+(?:their\s+)?(?:nationality|citizenship)|"
    r"welcomes?\s+applications\s+(?:from|for)\s+(?:\S+\s+){0,3}(?:international\s+students|students\s+worldwide|(?:\S+\s+){0,2}worldwide)|"
    r"(?:students?|applicants?|candidates?|researchers?)\s+from\s+all\s+over\s+the\s+world|"
    r"(?:applicants?|students?)\s+from\s+foreign\s+countries|from\s+all\s+countries\s+to\s+apply|"
    r"in\s+every\s+country|"
    r"(?:citizens?|nationals?)\s+and\s+non-?\s*\S+\s+(?:citizens?|nationals?)\s+(?:are\s+)?(?:both\s+)?eligible|"
    r"open\s+to\s+[^.;]{0,120}?\bworldwide|open\s+(?:to\s+applicants\s+)?worldwide)", _I)
# Negated openness ("not open to international students") is never open.
_OPEN_NEGATED = re.compile(r"\b(?:not|never)\s+(?:\w+\s+){0,2}open\s+to\s+(?:all\s+)?(?:nationalities|international)|"
                           r"international\s+(?:students?|applicants?)\s+(?:are\s+)?(?:not|in)eligible", _I)
_EXCEPT = re.compile(
    r"\b(?:any|all|every)\s+(?:other\s+)?(?:countr(?:y|ies)|nationalit(?:y|ies))\s+"
    r"(?:except(?:\s+for)?|other\s+than|outside(?:\s+of)?|but|apart\s+from|excluding)\s+(?P<list>" + _LIST + r")", _I)
_EXCEPT_ANY = re.compile(r"\b(?:any|all|every)\s+(?:other\s+)?(?:countr(?:y|ies)|nationalit(?:y|ies))\s+"
                         r"(?:except|other\s+than|outside|but|apart\s+from|excluding)\b", _I)

_MUST_BE_NON = re.compile(r"\bmust\s+be\s+(?:an?\s+)?non-?\s*(?P<list>" + _LIST + r")\s+(?:citizens?|nationals?)\b", _I)
# Openness for part of the programme only.
_PARTIAL = re.compile(r"\b(?:at\s+some|some\s+of|certain|selected|select)\b", _I)
# "Non-NYU students who are U.S. citizens are also eligible": a second door, not the rule.
_RESIDENT_ONLY = re.compile(r"\bmust\s+(?:be\s+)?(?:currently\s+)?(?:living|live|reside|residing|resident|domiciled|based)\b", _I)
_ALSO = re.compile(r"\balso\s+(?:be\s+)?eligible\b", _I)
# "We also expressly invite applications from residents of the United States who are ...":
# an invitation or encouragement names people who are welcome, not the only people who
# may apply (a restriction says must / only / restricted / limited to).
_INVITE = re.compile(r"\b(?:invit(?:e|es|ed|ing)|encourag(?:e|es|ed|ing)|welcom(?:e|es|ed|ing))\s+"
                     r"(?:\w+\s+){0,2}(?:applications?|applicants?|candidates?|nominations?|students?|people|"
                     r"individuals|those|you|to\s+apply)\b", _I)

# A requirement list item that starts with the status: "U.S. citizen or permanent resident."
_LEADING_STATUS = re.compile(r"\W*(?:(?:" + _LIST + r")\s+" + _STATUS + r"|(?:an?\s+)?(?:citizens?|nationals?))\b", _I)

_TITLE = re.compile(r"\bfor\s+(?P<list>" + _LIST + r")\s+(?:" + _STATUS + r"|" + _PEOPLE + r")\b", _I)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _codes(text: str) -> List[str]:
    """ISO-2 codes and group codes named in a matched list, in order, deduplicated."""
    out: List[str] = []
    for m in _PLACE_RE.finditer(text):
        tok = m.group(0)
        code = _CASED.get(tok) or _LOWER.get(re.sub(r"\s+", " ", tok.casefold()))
        if code and code not in out:
            out.append(code)
    return out


def countries_named(text: Any) -> List[str]:
    """ISO-2 country codes (named groups left out) a text names, in order, deduplicated."""
    return _split(_codes(str(text or "")))[0]


def _split(codes: List[str]) -> Tuple[List[str], List[str]]:
    return [c for c in codes if c not in _GROUP_CODES], [c for c in codes if c in _GROUP_CODES]


def _verdict(mode: str, countries=(), groups=(), excepted=()) -> Dict[str, Any]:
    return {"mode": mode, "countries": list(countries), "groups": list(groups), "except": list(excepted)}


def _shut_out(text: str) -> Optional[Dict[str, Any]]:
    """Verdict of a sentence that refuses named citizens or residents: open except them; unknown (mode "") when it
    refuses only some of them or something else than applying; None when it is no such sentence."""
    text = re.sub(r"\s*\([^()]*\)", "", text)  # an aside is not the rule
    for m in _SHUT_OUT.finditer(text):
        subject = _BREAK.split(text[:m.start()])[-1]
        named = [c for p in (_PREFIX_STATUS, _SUFFIX_STATUS) for hit in p.finditer(subject) for c in _codes(hit.group("list"))]
        if not named:
            continue
        if _PART_OF_GROUP.search(subject) or _REFUSED_ELSEWHERE.search(m.group("after")):
            return _verdict("")
        countries, groups = _split(list(dict.fromkeys(named)))
        return _verdict("open", excepted=countries) if countries and not groups else _verdict("")
    return None


# "Domestic students" on an Australian or New Zealand university's page is a defined status: citizens and permanent
# residents of either country (each counts the other's citizens as domestic).
_DOMESTIC_OF = {"au": ["AU", "NZ"], "nz": ["NZ", "AU"]}
_DOMESTIC = re.compile(
    r"\b(?:must\s+be|(?:open|available|restricted|limited)\s+(?:only\s+)?to|for|only)\s+(?:an?\s+|all\s+|new\s+|commencing\s+)*domestic\s+"
    r"(?:\w+\s+){0,2}?" + _PEOPLE + r"\b|^(?:student|applicant|enrol?ment|citizenship)\s+(?:type|status)\s*[:.]*\s*domestic\b", _I)


def _domestic(text: str, url: Any) -> Optional[Dict[str, Any]]:
    codes = _DOMESTIC_OF.get((urlsplit(str(url or "")).hostname or "").rsplit(".", 1)[-1].casefold())
    if codes and _DOMESTIC.search(text) and not re.search(r"\binternational\b|\bnon-?domestic\b|\bnot\b", text, _I):
        return _verdict("only", codes)
    return None


def classify_quote(quote: Any, url: Any = None) -> Optional[Dict[str, Any]]:
    """Verdict one official quote states about applicants' citizenship/residence, or None. ``url``: the
    official page it is on (a national university's "domestic students")."""
    text = re.sub(r"\s+", " ", str(quote or "")).strip()
    if not text or text.endswith("?"):
        return None  # a question ("Are international students eligible?") states nothing
    domestic = _domestic(text, url)
    if domestic:
        return domestic
    m = _EXCEPT.search(text)
    if m:
        countries, _ = _split(_codes(m.group("list")))
        return _verdict("open", excepted=countries)
    m = _MUST_BE_NON.search(text)
    if m:  # "Must be a non-US citizen": anyone but them
        countries, _ = _split(_codes(m.group("list")))
        if countries:
            return _verdict("open", excepted=countries)
    if _RESIDENT_ONLY.search(text) and _OPEN.search(text):
        return None  # "Open to all nationalities but must be living in Thailand" is not open to all
    if _EXCEPT_ANY.search(text) or _EITHER.search(text):
        return _verdict("open")
    if _OPEN.search(text) and not _OPEN_NEGATED.search(text):
        # "At some of our partner schools, international students are eligible" is not open.
        return None if _PARTIAL.search(text) else _verdict("open")
    framed = _FRAME.search(text) or _LEADING_STATUS.match(text)
    if _NON_APPLICANT.search(text) or _ALSO.search(text) or not framed:
        return None
    if _INVITE.search(text) and not _STRONG.search(text):
        return None
    refused = _REFUSED.search(text)
    if refused:
        countries, groups = _split(_codes(refused.group("list")))
        return _verdict("only", countries, groups) if countries or groups else None
    if _NOT_GROUP.search(text):
        return None  # "applicants who are not US citizens may work remotely"
    shut = _shut_out(text)
    if shut:
        return shut if shut["mode"] else None
    found: List[str] = []
    for pattern in (_PREFIX_STATUS, _SUFFIX_STATUS):
        for hit in pattern.finditer(text):
            found += _codes(hit.group("list"))
    for hit in _DEMONYM_PEOPLE.finditer(text):  # "open to Indians"
        found += _demonym_codes(hit.group("list"))
    if not found and _STRONG.search(text):  # "<names> students": only with a strong restriction
        for pattern in (_PREFIX_PEOPLE, _SUFFIX_PEOPLE):
            for hit in pattern.finditer(text):
                found += _codes(hit.group("list"))
    countries, groups = _split(list(dict.fromkeys(found)))
    return _verdict("only", countries, groups) if countries or groups else None


def _demonym_codes(word: str) -> List[str]:
    code = _LOWER.get(word.casefold().rstrip("s"))
    return [code] if code else []


def _official_url(url: Any) -> bool:
    return isinstance(url, str) and url.startswith(("http://", "https://")) and not aggregators.is_aggregator_url(url)


# Evidence keys read first: they are the statements about who may apply.
_ORDER = ("eligibility", "international_eligibility", "eligibility_qualifier", "requirements")
_SKIP = ("programme_name", "organizer", "official_url", "application_url")


def _quotes(row: dict) -> Iterator[Tuple[str, str, str]]:
    """(evidence key, quote, url) for every usable official quote on the row."""
    ev = row.get("official_evidence")
    if not isinstance(ev, dict):
        return
    keys = [k for k in _ORDER if k in ev] + [k for k in ev if k not in _ORDER and k not in _SKIP]
    for key in keys:
        item = ev.get(key)
        if not isinstance(item, dict):
            continue
        quote = re.sub(r"\s+", " ", str(item.get("quote") or "")).strip()
        if quote and len(quote) <= QUOTE_MAX and _official_url(item.get("url")):
            yield key, quote, item["url"]


def _title_verdict(row: dict) -> Optional[Dict[str, Any]]:
    """A restriction named in the programme's official title (only when no quote decides)."""
    ev = row.get("official_evidence") if isinstance(row.get("official_evidence"), dict) else {}
    item = ev.get("programme_name") if isinstance(ev.get("programme_name"), dict) else {}
    quoted = re.sub(r"\s+", " ", str(item.get("quote") or "")).strip()
    if quoted and _official_url(item.get("url")):
        title, url, kind = quoted, item["url"], "official_title"
    elif row.get("source_confirmation") == "official_source" and _official_url(row.get("official_url")):
        title, url, kind = str(row.get("programme_name") or "").strip(), row["official_url"], "programme_name"
    else:
        return None
    m = _TITLE.search(title)
    if not m:
        return None
    countries, groups = _split(_codes(m.group("list")))
    if not countries and not groups:
        return None
    out = _verdict("only", countries, groups)
    out["evidence"] = {"quote": title[:QUOTE_MAX], "url": url, "kind": kind}
    return out


UNKNOWN = {"mode": "unknown", "countries": [], "groups": [], "except": [], "evidence": None}


def applicant_countries(row: dict) -> Dict[str, Any]:
    """Explicit applicant-country verdict for one programme row (see module docstring)."""
    if not isinstance(row, dict):
        return dict(UNKNOWN)
    only: List[Tuple[Dict[str, Any], Dict[str, str]]] = []
    opened: List[Tuple[Dict[str, Any], Dict[str, str]]] = []
    for key, quote, url in _quotes(row):
        verdict = classify_quote(quote, url)
        if verdict:
            proof = {"quote": quote, "url": url, "kind": "official_quote"}
            (only if verdict["mode"] == "only" else opened).append((verdict, proof))
    if only and opened:
        return dict(UNKNOWN)  # official statements disagree: never guess
    if only:
        countries = list(dict.fromkeys(c for v, _ in only for c in v["countries"]))
        groups = list(dict.fromkeys(g for v, _ in only for g in v["groups"]))
        out = _verdict("only", countries, groups)
        out["evidence"] = only[0][1]
        return out
    if opened:
        excepted = list(dict.fromkeys(c for v, _ in opened for c in v["except"]))
        out = _verdict("open", excepted=excepted)
        out["evidence"] = opened[0][1]
        return out
    return _title_verdict(row) or dict(UNKNOWN)


def matches(verdict: Dict[str, Any], applicant: str) -> Optional[bool]:
    """Reference semantics for consumers: may someone from ``applicant`` (ISO-2) apply?

    True (open and not excepted, or listed), False (excepted, or restricted to other
    countries with no named group), None (unknown, or restricted to a named group)."""
    code = (applicant or "").upper()
    mode = verdict.get("mode")
    if mode == "open":
        return code not in verdict.get("except", [])
    if mode == "only":
        if code in verdict.get("countries", []):
            return True
        return None if verdict.get("groups") else False
    return None
