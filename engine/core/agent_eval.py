"""Score answers to realistic agent questions (pure; the runner is ``pipeline/agent_eval.py``).

Each question (``data/measure/agent_eval/queries.json``) names a tool, its arguments and what a good
answer needs (``need``: allowed ``types``, a ``country``, on-topic ``terms_any``, ``deadline``). The
top results of the answer are checked row by row for things an agent (and Firecrawl's success-rate
benchmark) would count as a failure:

- ``empty``: no results;
- ``off_type`` / ``off_country`` / ``off_topic``: the row does not answer the question;
- ``no_official_link`` / ``aggregator_link``: no link, or a link to an aggregator (truth rule);
- ``auth_link``: a sign-in page as the link;
- ``generic_link``: a site front page or the site's general admissions page
  (``core.apply_label.site_apply``), not the programme's own page;
- ``suspect_link`` (reported, not counted wrong): the link's path shares no word with the title,
  org or host, for a person to look at;
- ``past_deadline_open``: a past deadline served as open, listed or recheck_due (or the old unverified);
- ``junk_title``: the engine's own title gate (``serving_quality.title_gate``) refuses the title;
- ``duplicate``: the same title + org twice in the top results;
- ``no_deadline``: a closing-soon question answered with a row without a deadline.

A question passes when it has results, most of its top rows answer it, and none of them is wrong.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional
from urllib.parse import unquote, urlsplit

from core import aggregators, apply_label, jobmeta, name_match, serving_quality

# Served statuses that are not a closed or next-cycle verdict: a past deadline on one is wrong.
# ``unverified`` is the pre-split name (an API or DB not rewritten yet).
_CURRENT_STATUSES = ("open", "listed", "recheck_due", "unverified")
_PENDING_STATUSES = ("listed", "recheck_due", "unverified")

TOP = 5
PASS_RELEVANT_SHARE = 0.6

# Hard faults: one in the top results fails the question.
WRONG = ("aggregator_link", "no_official_link", "auth_link", "past_deadline_open", "junk_title",
         "generic_link", "duplicate")
# Soft faults: the row does not answer the question (counted in the relevant share).
# ``suspect_link`` is neither: it is listed for review only.
OFF = ("off_type", "off_country", "off_topic", "no_deadline")

_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "the of and for in at on a an to by with from www com org edu net gov ac uk in html htm php aspx asp "
    "index page pages en us home default program programs programme programmes".split())


def _words(text: object) -> List[str]:
    return [w for w in _WORD.findall(str(text or "").casefold()) if w not in _STOP and len(w) > 1]


def _text_of(row: Dict) -> str:
    return " ".join(str(row.get(k) or "") for k in ("title", "org", "location", "city")).casefold()


def link_of(row: Dict) -> str:
    return str(row.get("apply_url") or row.get("url") or "").strip()


def _has_term(text: str, terms: Iterable[str]) -> bool:
    for t in terms:
        t = t.casefold()
        if len(t) <= 3:  # short terms (ai, cs, sf) must be whole words
            if re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", text):
                return True
        elif t in text:
            return True
    return False


def _stem_hit(a: Iterable[str], b: Iterable[str]) -> bool:
    """A word of ``a`` shares a 4-letter stem (or equals a short word) with one of ``b``."""
    bs = set(b)
    for w in a:
        for v in bs:
            if w == v or (len(w) >= 4 and len(v) >= 4 and (w[:4] == v[:4] or w in v or v in w)):
                return True
    return False


def link_faults(row: Dict) -> List[str]:
    """Faults of a row's link alone (no question needed)."""
    link = link_of(row)
    if not link:
        return ["no_official_link"]
    out = []
    links = [u for u in (row.get("url"), row.get("apply_url")) if u]
    if any(aggregators.is_aggregator_url(u) for u in links):
        out.append("aggregator_link")
    if serving_quality.is_auth_url(link):
        out.append("auth_link")
    if row.get("type") in ("job",):
        return out
    try:
        parts = urlsplit(link)
    except ValueError:
        return out
    title = row.get("title")
    page = row.get("url") if row.get("url") != link else ""
    host = (parts.hostname or "").lower()
    domain = jobmeta.registrable_domain(host) or host
    # A front page is generic only when no host label (the domain's own name included) belongs to
    # the programme: aspirations.org for "NCWIT Aspirations in Computing" is the programme's site.
    sub = [h for h in host[: -len(domain)].strip(".").split(".") + [domain.split(".")[0]] if h and h not in ("www", "m")]
    known = name_match.tokens(f"{title or ''} {row.get('org') or ''}")
    inits = {name_match.initials(title), name_match.initials(row.get("org"))} - {""}
    front = (parts.path or "/").strip("/") in ("", "en", "en-us", "index.html", "index.php") \
        and not parts.query and not parts.fragment
    own_site = apply_label.related(domain.split(".")[0], name_match.tokens(title), {name_match.initials(title)})
    if (apply_label.site_apply(link, page, title) and not own_site) or (
            front and not any(apply_label.related(w, known, inits) for w in sub)):
        out.append("generic_link")
    else:
        path_words = [w for w in _words(unquote(parts.path or "")) if not w.isdigit() and len(w) > 2]
        name_words = _words(title) + _words(row.get("org")) + _words((parts.hostname or "").replace(".", " "))
        if len(path_words) >= 2 and not _stem_hit(path_words, name_words):
            out.append("suspect_link")
    return out


def row_faults(row: Dict, need: Dict, today: str) -> List[str]:
    out = link_faults(row)
    status = str(row.get("status") or "")
    dl = str(row.get("deadline") or "")[:10]
    if dl and dl < today and status in _CURRENT_STATUSES:
        out.append("past_deadline_open")
    if serving_quality.title_gate(row.get("title")):
        out.append("junk_title")
    types = need.get("types") or []
    if types and row.get("type") not in types:
        out.append("off_type")
    country = need.get("country")
    if country and str(row.get("country") or "").upper() != country.upper():
        out.append("off_country")
    terms = need.get("terms_any") or []
    if terms and not _has_term(_text_of(row), terms):
        out.append("off_topic")
    if need.get("deadline") and not dl:
        out.append("no_deadline")
    return out


def score_answer(query: Dict, answer: Optional[Dict], today: str) -> Dict:
    """One question's verdict. ``answer`` is the tool's JSON payload (``results`` list), or None on error."""
    if answer is None:
        return {"id": query["id"], "error": True, "pass": False, "empty": True, "n": 0, "rows": []}
    results = list(answer.get("results") or [])
    top = results[:TOP]
    need = query.get("need") or {}
    rows = []
    seen = Counter()
    for r in top:
        f = row_faults(r, need, today)
        key = (str(r.get("title") or "").casefold().strip(), str(r.get("org") or "").casefold().strip())
        seen[key] += 1
        if seen[key] > 1:
            f.append("duplicate")
        rows.append({"id": r.get("id"), "title": r.get("title"), "org": r.get("org"), "type": r.get("type"),
                     "country": r.get("country"), "status": r.get("status"), "deadline": r.get("deadline"),
                     "link": link_of(r), "faults": f})
    n = len(top)
    relevant = sum(1 for r in rows if not any(f in OFF for f in r["faults"]))
    wrong = sum(1 for r in rows if any(f in WRONG for f in r["faults"]))
    rel_share = relevant / n if n else 0.0
    return {
        "id": query["id"], "error": False, "empty": n == 0, "n": n, "total": len(results),
        "relevant": relevant, "relevant_share": round(rel_share, 2), "wrong": wrong,
        "official_link": sum(1 for r in rows if "no_official_link" not in r["faults"]
                             and "aggregator_link" not in r["faults"]),
        "with_deadline": sum(1 for r in rows if r["deadline"]),
        # ``unverified``: listed + recheck_due (the old key, kept so trends stay comparable).
        "unverified": sum(1 for r in rows if r["status"] in _PENDING_STATUSES),
        "listed": sum(1 for r in rows if r["status"] == "listed"),
        "recheck_due": sum(1 for r in rows if r["status"] in ("recheck_due", "unverified")),
        "degraded": bool(answer.get("degraded") or answer.get("incomplete")),
        "pass": n > 0 and rel_share >= PASS_RELEVANT_SHARE and wrong == 0,
        "rows": rows,
    }


def summarise(queries: List[Dict], verdicts: List[Dict]) -> Dict:
    """Pass rates overall, per category, region and style; fault counts with examples."""
    by_id = {q["id"]: q for q in queries}

    def rate(vs: List[Dict]) -> Dict:
        n = len(vs)
        rows = sum(v["n"] for v in vs)
        return {
            "questions": n,
            "pass": round(sum(v["pass"] for v in vs) / n, 3) if n else None,
            "empty": sum(v["empty"] for v in vs),
            "relevant_top5": round(sum(v.get("relevant", 0) for v in vs) / rows, 3) if rows else None,
            "official_link": round(sum(v.get("official_link", 0) for v in vs) / rows, 3) if rows else None,
            "deadline": round(sum(v.get("with_deadline", 0) for v in vs) / rows, 3) if rows else None,
            "unverified": round(sum(v.get("unverified", 0) for v in vs) / rows, 3) if rows else None,
            "listed": round(sum(v.get("listed", 0) for v in vs) / rows, 3) if rows else None,
            "recheck_due": round(sum(v.get("recheck_due", 0) for v in vs) / rows, 3) if rows else None,
            "wrong_rows": sum(v.get("wrong", 0) for v in vs),
        }

    groups: Dict[str, Dict[str, List[Dict]]] = {"cat": defaultdict(list), "region": defaultdict(list),
                                                "style": defaultdict(list)}
    for v in verdicts:
        q = by_id.get(v["id"], {})
        for g in groups:
            groups[g][str(q.get(g, "?"))].append(v)
    faults: Counter = Counter()
    examples: Dict[str, List[str]] = defaultdict(list)
    for v in verdicts:
        if v["empty"]:
            faults["empty"] += 1
            examples["empty"].append(v["id"])
        for r in v["rows"]:
            for f in r["faults"]:
                faults[f] += 1
                if len(examples[f]) < 6:
                    examples[f].append(f"{v['id']}: {r['title']} | {r['org']} | {r['link']}"
                                       + (f" | deadline {r['deadline']}" if f == "past_deadline_open" else ""))
    return {
        "overall": rate(verdicts),
        **{g: {k: rate(vs) for k, vs in sorted(d.items())} for g, d in groups.items()},
        "faults": dict(faults.most_common()),
        "examples": dict(examples),
    }
