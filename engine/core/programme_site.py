"""Is a host a programme's own site, not its organisation's front page? (pure, no I/O)

One rule for every caller: ``pipeline.benchmark_seeds`` keeps a bare-homepage seed on such a host,
and ``core.deadline_followup`` treats every page on such a host as a page of the programme (its
date, apply and FAQ pages), so the deadline follow-up and the info hops can read them.

Only for scholarships and fellowships (category and name say so). Any one of:
  run_together   a host label is a run-together of all the words of the name or an alias except kind
                 words (gatescambridge.org for "Gates Cambridge Scholarship"; not kheloindia.gov.in for
                 "Khelo India Athlete Scholarship") and does not end in an organisation word (tatatrusts,
                 bhartifoundation, openphilanthropy stay organisation sites) and is not a company's host
  gov_portal     a government host, or a subdomain of an institution, whose label carries a
                 scholarship-portal word (scholarship.up.gov.in, postmatric-scholarship.cg.nic.in)
  org_acronym    a government host whose label is the organiser's initials plus a country code
                 (cscuk.fcdo.gov.uk for Commonwealth Scholarship Commission); the bare initials
                 (isro.gov.in) are still the organisation
  degree_acronym a label that is the programme's own parenthesised acronym joined to a degree word
                 (master-cne.eu for "... Chemical Nano-Engineering (CNE)"); a bare acronym (iisc.ac.in)
                 may be the organisation and never counts
"""
from __future__ import annotations

import re
from typing import Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

GENERIC_LABELS = {"www", "home", "portal", "en", "web", "apply", "online", "main", "site"}
ACRONYM_SKIP = {"of", "and", "the", "for", "in"}
TYPE_WORDS = ("scholar", "fellow")  # a scholarship/fellowship, not a grant or a community programme
# A host label ending in one of these names an organisation (tatatrusts, bhartifoundation), not a programme.
ORG_WORDS = ("trust", "trusts", "foundation", "foundations", "initiative", "institute", "society", "council",
             "fund", "bank", "group", "corporation", "ministry", "department", "commission", "university",
             "philanthropy")
# An organiser that is a company: its host is the company's front page (adityabirla.com, powergrid.in).
CORPORATE_WORDS = {"corporation", "limited", "ltd", "company", "group", "bank", "inc", "capital", "industries"}
SCHOLAR_CATEGORIES = ("scholarships", "fellowships")
# A scholarship-portal label on a government host (scholarship.up.gov.in, postmatric-scholarship.cg.nic.in).
PORTAL_WORDS = ("scholar", "postmatric", "pms", "epass", "chhatravratti", "chhatravritti")
# Words a run-together host may leave out of the name (gatescambridge for "Gates Cambridge Scholarship").
KIND_WORDS = ("scholar", "fellow", "program", "portal", "award", "scheme")
# Degree words that, joined to the programme's acronym, make a label the programme's own (master-cne).
DEGREE_WORDS = frozenset(("master", "masters", "msc", "mres", "ma", "emjm", "joint", "programme", "program"))
COUNTRY_CODE = re.compile(r"^[a-z]{2}$")
SECOND_LEVEL = {"ac", "edu", "gov", "co", "com", "org", "net", "res", "nic", "go", "gc", "or", "ne"}


def suffix_len(labels: List[str]) -> int:
    """Public-suffix length of a host (2 for ac.in, res.in, gov.in, edu.au, co.uk ...; else 1)."""
    return 2 if len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL else 1


def host_parts(host: str) -> Tuple[List[str], List[str], List[str]]:
    """(labels without www, public suffix labels, the labels before the suffix)."""
    labels = [label for label in (host or "").lower().split(".") if label]
    if labels[:1] == ["www"]:
        labels = labels[1:]
    n = suffix_len(labels)
    return labels, labels[len(labels) - n:], labels[:len(labels) - n]


def is_academic(suffix: List[str]) -> bool:
    return bool(suffix) and (suffix[-1] == "edu" or (len(suffix) == 2 and suffix[0] in ("ac", "edu", "res")))


def is_government(suffix: List[str]) -> bool:
    return "gov" in suffix or suffix == ["nic", "in"] or (len(suffix) == 2 and suffix[0] in ("go", "gc"))


def name_words(name: str, aliases: Iterable[str] = ()) -> List[List[str]]:
    """Consecutive-word source texts: the name and aliases without parentheses, as lowercase words."""
    texts = [name or ""] + list(aliases or [])
    return [re.findall(r"[a-z0-9]+", re.sub(r"\([^)]*\)", " ", t.lower())) for t in texts]


def _acronyms(name: str) -> List[str]:
    return [a.lower() for a in re.findall(r"\(([A-Za-z][A-Za-z0-9]{2,9})\)", name or "")]


def _scholar_category(category: str) -> bool:
    key = (category or "").lower()
    return key in SCHOLAR_CATEGORIES or key + "s" in SCHOLAR_CATEGORIES


def programme_site(host: str, name: str, organiser: str, category: str,
                   aliases: Iterable[str] = ()) -> Optional[str]:
    """The rule (see the module docstring) by which ``host`` is the programme's own site, else None."""
    if not _scholar_category(category) or not any(w in (name or "").lower() for w in TYPE_WORDS):
        return None
    all_labels, suffix, _names = host_parts(host)
    if not all_labels:
        return None
    subdomain = len(all_labels) - len(suffix) >= 2
    raw = [label for label in all_labels if label not in GENERIC_LABELS]
    labels = [label.replace("-", "") for label in raw]
    if (is_government(suffix) or subdomain) and any(w in label for w in PORTAL_WORDS for label in labels):
        return "gov_portal"
    if is_government(suffix):
        initials = "".join(w[0] for w in re.findall(r"[a-z0-9]+", (organiser or "").lower()) if w not in ACRONYM_SKIP)
        if len(initials) >= 3 and any(label.startswith(initials) and COUNTRY_CODE.match(label[len(initials):])
                                      for label in labels):
            return "org_acronym"
    organiser_words = set(re.findall(r"[a-z0-9]+", (organiser or "").lower()))
    if organiser_words & CORPORATE_WORDS or suffix[0] == "co" or suffix == ["com"]:
        return None  # a company's own host is its front page
    for words in name_words(name, aliases):
        for i in range(len(words)):
            for j in range(i + 2, len(words) + 1):
                if any(not w.startswith(KIND_WORDS) for w in words[:i] + words[j:]):
                    continue  # the host must carry every word of the name but the kind words
                run = "".join(words[i:j])
                if run in labels and not run.endswith(ORG_WORDS):
                    return "run_together"
    acronyms = _acronyms(name)
    for label in raw[:len(raw) - len(suffix)] if suffix else raw:
        parts = [p for p in re.split(r"[-_]+", label) if p]
        if len(parts) >= 2 and any(p in acronyms for p in parts) \
                and all(p in acronyms or p in DEGREE_WORDS for p in parts):
            return "degree_acronym"
    return None


def is_programme_site(url_or_host: str, name: str, organiser: str, category: str,
                      aliases: Iterable[str] = ()) -> bool:
    """``programme_site`` of a URL or a bare host."""
    value = url_or_host or ""
    host = (urlsplit(value).hostname or "") if "//" in value else value
    return programme_site(host, name, organiser, category, aliases) is not None
