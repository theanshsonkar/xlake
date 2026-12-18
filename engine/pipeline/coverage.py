"""Coverage benchmark: how many well-known must-have programmes do we serve, and why not the rest?

Read-only. Usage: python3 -m pipeline.coverage <shards_dir> [--json-out f] [--region r]
                  [--internships-rows rows.json]

Benchmarks live in ``data/benchmarks/<region>.json`` (india, us, international; one item per
must-have programme with its category, official domain(s) and typical open/close months). Until
region files exist the older per-category files are read through the same normaliser (region
"all"). Every item gets exactly one gap class from ``classify``; see ``GAP_CLASSES``.
"""
import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import date, datetime, timezone
from urllib.parse import urlparse

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators, lifecycle, shards  # noqa: E402
from categories.programme_core import (  # noqa: E402
    BLOCKED_READS, _normalise_programme_url as page_key, verified_not_yet_open)
from core import read_state  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402

BENCH_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "data", "benchmarks")
# Programme shards (the lake has one per category); internships come from D1 rows.
CATEGORIES = ["fellowships", "scholarships", "grants", "research", "startup",
              "community", "open_source", "hackathons", "internship_programmes"]
REGIONS = ("india", "us", "international")
CORE_CATEGORIES = ("scholarships", "fellowships", "research")
BENCH_CATEGORIES = ("scholarships", "fellowships", "research", "internships",
                    "hackathons", "open_source", "community", "grants", "startup")
ROWS_FROM_D1 = ("internships",)  # served rows are passed in by the caller, not read from shards
# D1-judged category -> the lake shard whose rows explain a D1 miss (blocked, closed, withheld, or
# "served in shard, not yet in D1"). Its rows never make an item served: D1 alone decides that.
EXPLAIN_SHARDS = {"internships": "internship_programmes"}
STALE_DAYS = 14
DATE_TOLERANCE_MONTHS = 1
# Last-read outcomes recorded on a row by programme_core.merge_programmes (``read_blocked``).
# One class per benchmark item (deterministic; the reason string says why).
# blocked / unreachable / not_found / unreadable also cover an item with NO lake row whose official
# page could not be read (``core.read_state``): the reason says why, so "missing" means never tried.
GAP_CLASSES = ("served", "missing", "hidden", "blocked", "unreachable", "not_found", "unreadable",
               "stale", "wrong", "closed", "withheld")
# Domains hosting many unrelated programmes: a host match alone proves nothing.
SHARED_DOMAINS = {
    "google.com", "developers.google.com", "research.google", "github.com",
    "microsoft.com", "amazon.com", "aws.amazon.com", "mlh.io", "linuxfoundation.org",
    "mozilla.org", "foundation.mozilla.org", "daad.de", "nsf.gov", "ox.ac.uk",
    "mit.edu", "stanford.edu", "worldbank.org", "facebook.com", "meta.com",
    "devpost.com", "unstop.com", "devfolio.co", "nvidia.com", "figma.com",
    "notion.com", "postman.com", "wikimedia.org", "meta.wikimedia.org",
    "apache.org", "gnome.org", "cncf.io", "jetbrains.com", "docker.com",
    "gov.in", "europa.eu", "ec.europa.eu", "canada.ca", "gov.uk",
}
STOP = {"the", "of", "and", "for", "in", "on", "a", "an", "to", "program", "programme",
        "programs", "2024", "2025", "2026", "2027"}
JUNK_REASONS = {"source_removed", "not_an_opportunity", "junk", "duplicate_junk"}


def tokens(s):
    return {t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if t not in STOP}


# Words naming the kind of programme, not which one: they never count toward a name match
# ("Clarendon Scholarships" is not "Weidenfeld-Hoffmann Scholarships"). Study levels are NOT
# here: on one site they are what tells siblings apart (Commonwealth Master's vs PhD,
# Reliance Undergraduate vs Postgraduate).
GENERIC_WORDS = {
    "scholarship", "scholarships", "scholar", "scholars", "fellowship", "fellowships", "fellow",
    "fellows", "programme", "programmes", "program", "programs", "summer", "winter", "student",
    "students", "research", "internship", "internships", "intern", "interns", "award", "awards",
    "grant", "grants", "scheme", "schemes", "prize", "prizes", "training", "opportunity",
    "opportunities", "application", "applications", "with", "at", "by",
    # the same nouns in the languages of benchmark programme names
    "burslari", "bourse", "bourses", "beca", "becas", "stipendium", "stipendien",
}
_FOLD = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ß": "ss", "æ": "ae", "œ": "oe", "ı": "i"})


def words(s):
    """Name words for matching: lowercase, accents folded (Skłodowska = Sklodowska), apostrophes
    dropped (Master's = Masters), runs of single letters joined (J N Tata = JN Tata, U.S. = US),
    STOP words removed."""
    text = unicodedata.normalize("NFKD", (s or "").lower().translate(_FOLD))
    text = re.sub(r"['\u2019]", "", "".join(c for c in text if not unicodedata.combining(c)))
    text = re.sub(r"\b[a-z](?:[^a-z0-9]+[a-z]\b)+", lambda m: re.sub(r"[^a-z]", "", m.group(0)), text)
    return {t for t in re.findall(r"[a-z0-9]+", text) if t not in STOP}


def distinctive(s):
    """Name words that say WHICH programme (``words`` minus GENERIC_WORDS)."""
    return words(s) - GENERIC_WORDS


def variant_key(s):
    """Comparable form of one programme name: its distinctive words, or all words when none are."""
    return frozenset(distinctive(s) or words(s))


def host(url):
    if not isinstance(url, str) or not url:
        return ""
    h = urlparse(url if "//" in url else "//" + url).hostname or ""
    return h.lower()


def host_matches(h, domain):
    domain = domain.lower().lstrip(".")
    return bool(h) and (h == domain or h.endswith("." + domain))


def row_name(r):
    return r.get("programme_name") or r.get("title") or r.get("name") or ""


def _variants(item):
    """How each name of the item (its name, then each alias) can identify it.

    ("words", d, own): d = the variant's distinctive words, own = those no other programme on the
      item's domain uses (``domain_common``); a row must share an own word, and the score is the
      share of d it holds.
    ("phrase", w): a variant with no own word ("Commonwealth Scholarships" among Commonwealth
      siblings, "EPFL Summer Research" on epfl.ch, an all-generic "Summer Research Fellowship
      Programme"): the row must hold every word of it. Such an alias that sits inside another
      programme's name on the domain (``domain_siblings``) is ambiguous and never matches."""
    common = set(item.get("domain_common") or ())
    siblings = [words(n) for n in item.get("domain_siblings") or ()]
    out = []
    for i, text in enumerate([item.get("name")] + list(item.get("aliases") or [])):
        w = words(text)
        if not w:
            continue
        d = w - GENERIC_WORDS
        if d - common:
            out.append(("words", d, d - common))
        elif i == 0 or not any(w <= sib for sib in siblings):
            out.append(("phrase", w))
    return out


def name_score(item, name):
    """How well ``name`` names the item, 0..1 (best variant, see ``_variants``)."""
    rt = words(name)
    best = 0.0
    for v in _variants(item) if rt else ():
        if v[0] == "phrase":
            score = 1.0 if v[1] <= rt else 0.0
        else:
            shared = v[1] & rt
            score = len(shared) / len(v[1]) if shared & v[2] else 0.0
        best = max(best, score)
    return best


def name_overlap(item, name):
    return name_score(item, name)


def names_item(item, name):
    """True when ``name`` holds most (more than half) of an item name's distinctive words."""
    return name_score(item, name) > 0.5


def name_contained(item, name):
    """True when every distinctive word of the item's name, or of one alias, is in ``name``."""
    rt = words(name)
    return any(v[1] <= rt for v in _variants(item))


def match(item, rows):
    """Rows matching a benchmark item (domain host match + name or specific domain).

    A portal domain (an extra domain that several items list, such as the National
    Scholarship Portal hosting many schemes) needs the whole name or an alias in the row
    name: "Post Matric Scholarship for SC" never matches a Post Matric row for OBC students.
    Names are compared on distinctive words only (``name_score``). ``best_match`` narrows
    the result to the rows that name the item best."""
    # A programme can have several official domains (e.g. Fulbright).
    domains = [item["domain"]] + list(item.get("extra_domains") or [])
    portals = set(item.get("portal_domains") or ())
    out = []
    for r in rows:
        hit = [d for d in domains if any(host_matches(host(r.get(k)), d)
                                         for k in ("official_url", "application_url", "url", "apply_url"))]
        if not hit:
            continue
        own = [d for d in hit if d.lower() not in portals]
        if not own:
            if name_contained(item, row_name(r)):
                out.append(r)
            continue
        # A domain shared by several benchmark items (a ministry site hosting many schemes)
        # proves nothing alone either: the name must match too.
        specific = not item.get("shared_domain") and any(d.lower() not in SHARED_DOMAINS for d in own)
        if specific or names_item(item, row_name(r)):
            out.append(r)
    return out


def best_match(item, rows):
    """The matching rows that name the item best (highest ``name_score``; ties all kept). On the
    programme's own domain an unrelated row never stands in for the item when a row naming it
    exists; when no row names it at all, every domain match is kept."""
    matched = match(item, rows)
    if len(matched) < 2:
        return matched
    scores = [name_score(item, row_name(r)) for r in matched]
    top = max(scores)
    return [r for r, sc in zip(matched, scores) if sc == top]


def is_junk(r):
    return r.get("hidden_reason") in JUNK_REASONS


def load_category(shards_dir, cat):
    for fn in (cat + ".json", cat.replace("_", "-") + ".json"):
        p = os.path.join(shards_dir, fn)
        if os.path.exists(p):
            return shards.read_rows(p)
    return []


# --------------------------------------------------------------------------- #
# Benchmark loading: one normalised item shape for both file layouts
# --------------------------------------------------------------------------- #
def _normalise(raw, region, category=None):
    item = dict(raw)
    item["region"] = region
    item["category"] = item.get("category") or category
    item["organiser"] = item.get("organiser") or item.get("org") or ""
    item.setdefault("extra_domains", [])
    item.setdefault("aliases", [])
    for k in ("opens_month", "closes_month"):
        m = item.get(k)
        item[k] = m if isinstance(m, int) and 1 <= m <= 12 else None
    item["cycle_basis"] = item.get("cycle_basis") or "unknown"
    return item


def _read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_benchmarks(bench_dir=BENCH_DIR, region=None):
    """Every benchmark item, normalised, optionally for one region.

    Reads ``<region>.json`` files when any exist; otherwise the older ``<category>.json``
    lists (region "all", category from the file name)."""
    items = []
    paths = {r: os.path.join(bench_dir, r + ".json") for r in REGIONS}
    if any(os.path.exists(p) for p in paths.values()):
        for r, p in paths.items():
            if os.path.exists(p):
                items += [_normalise(i, r) for i in _read_json(p).get("items", [])]
    else:
        for cat in BENCH_CATEGORIES:
            p = os.path.join(bench_dir, cat + ".json")
            if os.path.exists(p):
                items += [_normalise(i, "all", cat) for i in _read_json(p)]
    mark_shared_domains(items)
    return [i for i in items if region in (None, i["region"])]


def _item_domains(item):
    return {str(x or "").lower() for x in [item.get("domain")] + list(item.get("extra_domains") or [])}


def _programme_groups(items):
    """Items of one domain grouped into programmes: items that share a name or alias
    (``variant_key``) are one programme listed twice (e.g. in two regions). -> [[item]]."""
    groups = []
    for i in items:
        keys = {variant_key(t) for t in [i.get("name")] + list(i.get("aliases") or []) if words(t)}
        joined = [g for g in groups if g[0] & keys]
        for g in joined:
            groups.remove(g)
            keys |= g[0]
        groups.append((keys, [i] + [x for g in joined for x in g[1]]))
    return [g[1] for g in groups]


def mark_shared_domains(items):
    """Flag items whose official domain another item also uses (``shared_domain``), list their
    extra domains that another item also uses (``portal_domains``), and for name matching record,
    per item, the names of the OTHER programmes on its domains (``domain_siblings``) and the
    distinctive words two or more programmes there share (``domain_common``): "commonwealth" on
    cscuk.fcdo.gov.uk says nothing about which Commonwealth scholarship a row is."""
    count, by_domain = {}, {}
    for i in items:
        for d in _item_domains(i):
            count[d] = count.get(d, 0) + 1
            by_domain.setdefault(d, []).append(i)
    common = {id(i): set() for i in items}
    siblings = {id(i): set() for i in items}
    for members in by_domain.values():
        groups = _programme_groups(members)
        if len(groups) < 2:
            continue
        seen = {}
        for g in groups:
            for w in set().union(*(distinctive(i.get("name")) for i in g)):
                seen[w] = seen.get(w, 0) + 1
        shared = {w for w, n in seen.items() if n > 1}
        for g in groups:
            others = {o.get("name") for h in groups if h is not g for o in h}
            for i in g:
                common[id(i)] |= shared
                siblings[id(i)] |= others
    for i in items:
        i["shared_domain"] = count.get(str(i.get("domain") or "").lower(), 0) > 1
        i["portal_domains"] = sorted(d for d in {str(x or "").lower() for x in i.get("extra_domains") or []}
                                     if count.get(d, 0) > 1)
        i["domain_common"] = sorted(common[id(i)])
        i["domain_siblings"] = sorted(n for n in siblings[id(i)] if n)
    return items


def load_benchmark(cat, bench_dir=BENCH_DIR):
    """Items of one category (all regions)."""
    return [i for i in load_benchmarks(bench_dir) if i["category"] == cat]


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
def is_junk(r):
    return r.get("hidden_reason") in JUNK_REASONS


def is_served(r):
    """Served for real: the serving predicate and the quality gate export_d1 applies."""
    return bool(ps.is_serving(r)) and not ps.quality_reason(r)


def _as_date(v):
    try:
        return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def _checked_at(r):
    v = r.get("last_checked_at") or r.get("last_checked")
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def read_blocked(r):
    """The row's last official read was refused (HTTP 403/429 or robots); '' when not."""
    v = r.get("read_blocked")
    return v if v in BLOCKED_READS else ""


def stale_reason(r, today):
    """Why the row's facts are not current, else ''. Hand verification expired / not
    reconfirmed, or the last check is older than STALE_DAYS."""
    if r.get("verification_flag"):
        return str(r["verification_flag"])
    if lifecycle.reason(r) in ("not_reconfirmed", "verification_expired"):
        return str(lifecycle.reason(r))
    t = _checked_at(r)
    if t is not None and (today - t.date()).days > STALE_DAYS:
        return "last_checked_{}d_ago".format((today - t.date()).days)
    return ""


def _month_gap(a, b):
    d = abs(a - b) % 12
    return min(d, 12 - d)


def no_deadline_basis(r):
    """Why a served row legitimately has no current deadline, else ''. From explicit fields only:
    rolling applications; an official statement that deadlines differ by country, institution or
    campus (``deadline_basis`` "varies"); or the next cycle of a recurring programme (upcoming with
    a recorded last deadline, a next-cycle note, a next_cycle basis or a predicted cycle), or a
    valid hand record whose official status quote says it is not open yet
    (``programme_core.verified_not_yet_open``)."""
    if (r.get("programme_status") or r.get("status")) == "rolling" or r.get("deadline_basis") == "rolling":
        return "rolling"
    if r.get("deadline_basis") == "varies":
        return "varies"
    if verified_not_yet_open(r):
        # A fresh or reconfirmed hand record quoting the official page: closed now, the next
        # cycle opens later and no date is stated yet. Judged like a next-cycle row.
        return "next_cycle"
    if lifecycle.state(r) == lifecycle.UPCOMING and (
            r.get("last_deadline") or r.get("next_cycle_hint") or r.get("deadline_basis") == "next_cycle"
            or lifecycle.is_predicted(r)):
        return "next_cycle"
    return ""


def wrong_reason(item, r):
    """Why a SERVED row is wrong for the benchmark item, else ''."""
    domains = [item["domain"]] + list(item.get("extra_domains") or [])
    # The served main link must be the programme's own page; applying through a separate
    # official portal (another host) is normal and not judged here.
    link = r.get("official_url") or r.get("url")
    if link and not any(host_matches(host(link), d) for d in domains):
        return "wrong:link"
    close = item.get("closes_month")
    if close is None:
        return ""
    d = _as_date(r.get("deadline") or r.get("registration_deadline"))
    if d is None:
        return "" if no_deadline_basis(r) else "wrong:no_deadline"
    if item.get("cycle_basis") == "official_page" and _month_gap(d.month, close) > DATE_TOLERANCE_MONTHS:
        return "wrong:dates"
    return ""


def classify(item, rows, today=None, serving=is_served, check_wrong=True, read=None, identified=()):
    """One gap class for a benchmark item against ``rows`` (junk rows are ignored).

    Rules, in order:
      missing   no matching row (and no failed read of the item's own source)
      blocked | unreachable | not_found | unreadable
                no matching row because the item's own source could not be read (``read`` is the last read
                record of its seed, ``core.read_state``); the reason names the failure and the date
      served    a matching row is served and has no ``wrong`` finding; reason says
                "upcoming" when the served row is the next cycle
      stale     every served row is listed / recheck_due with expired/old checks (nothing current served)
      wrong     served rows exist but all fail: wrong:link, wrong:no_deadline, wrong:dates
      hidden    nothing served; a matched row is withheld only as aggregator_only / platform_only
      blocked   nothing served; a matched row's last official read was 403/429/robots
      stale     nothing served; a matched row has an expired verification / old last_checked
      closed    nothing served; the latest verdict is closed (next cycle not yet predicted)
      withheld  nothing served for another reason (quality gate, duplicate, no verdict ...)
    """
    today = today or date.today()
    # The rows that name the item best decide (another programme's row on the same site never does),
    # plus ``identified`` rows known to be the item by identity (``_served_by_owner``: same page).
    matched = best_match(item, [r for r in rows if not is_junk(r)])
    matched += [r for r in identified if not is_junk(r) and not any(r is m for m in matched)]
    out = {"name": item["name"], "region": item.get("region"), "category": item.get("category"),
           "gap": "missing", "reason": "no matching lake row", "tracked": bool(matched),
           "matched": len(matched)}
    if not matched:
        state = (read or {}).get("state")
        if state in read_state.STATES and state != read_state.OK:
            out.update(gap=state, read_state=state, reason="official page {}: {} (last read {})".format(
                state.replace("_", " "), read.get("reason") or "no detail", (read.get("checked_at") or "")[:10] or "?"))
        return out

    def done(gap, reason):
        out.update(gap=gap, reason=reason)
        return out

    served = [r for r in matched if serving(r)]
    if served:
        problems, stale = [], []
        for r in served:
            w = wrong_reason(item, r) if check_wrong else ""
            s = stale_reason(r, today) if lifecycle.is_pending(r) else ""
            if s:
                stale.append(s)
            elif w:
                problems.append(w)
            else:
                upcoming = lifecycle.state(r) == lifecycle.UPCOMING
                return done("served", "served upcoming (next cycle)" if upcoming else "served")
        if problems:
            return done("wrong", problems[0])
        return done("stale", "served only as recheck due: " + stale[0])
    rest = [r for r in matched if not serving(r)]
    for r in rest:
        why = ps.quality_reason(r) if ps.is_serving(r) else None
        if why in aggregators.RULE_WITHHELD_REASONS:
            return done("hidden", "withheld: %s (no official link)" % why)
    for r in rest:
        if read_blocked(r):
            return done("blocked", "last official read refused: " + read_blocked(r))
    for r in rest:
        s = stale_reason(r, today)
        if s and not lifecycle.is_closed(r):
            return done("stale", s)
    for r in rest:
        if lifecycle.is_closed(r):
            return done("closed", "closed: " + str(lifecycle.reason(r) or "deadline_passed"))
    r = rest[0]
    why = ps.quality_reason(r) if ps.is_serving(r) else (r.get("hidden_reason") or "not_servable")
    return done("withheld", "withheld: " + str(why))


def rows_for(category, shards_dir, extra_rows=None):
    """Rows to match a benchmark category against."""
    if category in ROWS_FROM_D1:
        return list((extra_rows or {}).get(category) or [])
    return load_category(shards_dir, category)


def evaluate(items, rows_by_category, today=None, reads=None):
    """-> list of classify results. ``reads`` (item -> last source read record or None, see
    ``benchmark_seeds.item_reader``) explains items that have no lake row. Categories in ROWS_FROM_D1 hold already-served rows
    (a D1 row has no lifecycle): only served/missing are decided by them; a D1 miss is explained by the
    category's EXPLAIN_SHARDS rows when ``rows_by_category`` holds them (``_explained_by_shard``)."""
    today = today or date.today()
    results = []
    for it in items:
        cat = it["category"]
        d1 = cat in ROWS_FROM_D1
        out = classify(it, rows_by_category.get(cat, []), today,
                       serving=(lambda r: True) if d1 else is_served,
                       check_wrong=not d1,
                       read=reads(it) if reads and not d1 else None)
        if out["gap"] in ("withheld", "closed") and not d1:
            out = _served_by_owner(it, rows_by_category, today) or out
        elif out["gap"] == "missing" and not d1:
            out = _served_elsewhere(it, rows_by_category, today) or out
        elif out["gap"] == "missing" and d1:
            out = _explained_by_shard(it, rows_by_category, today, reads) or out
        results.append(out)
    return results


SHARD_SERVED = ("served", "wrong", "stale")  # the shard serves a row: D1 should hold it


def _explained_by_shard(item, rows_by_category, today, reads=None):
    """Why a D1-judged item has no D1 row, from its explanation shard (EXPLAIN_SHARDS): the shard's
    gap (blocked / unreachable / not_found / unreadable / closed / withheld / hidden) with the shard
    named, or "served in shard, not yet in D1", which stays ``missing``: only a D1 row is served.
    None when the category has no explanation shard, its rows were not given, or the shard explains
    nothing (no row and no failed read)."""
    shard = EXPLAIN_SHARDS.get(item["category"])
    if not shard or shard not in rows_by_category:
        return None
    res = classify(item, rows_by_category[shard], today, read=reads(item) if reads else None)
    if res["gap"] == "missing":
        return None
    if res["gap"] in SHARD_SERVED:
        res.update(gap="missing", reason="served in shard {} ({}), not yet in D1".format(shard, res["reason"]))
    else:
        res.update(reason="{} (shard {})".format(res["reason"], shard))
    res.update(category=item["category"])
    return res


def explain_shards(categories):
    """Explanation shards (EXPLAIN_SHARDS) of the given benchmark categories."""
    return sorted({EXPLAIN_SHARDS[c] for c in categories if c in EXPLAIN_SHARDS})


# Row category (programme_core owner names) -> benchmark/shard category.
OWNER_SHARD = {"fellowship": "fellowships", "scholarship": "scholarships", "research": "research",
               "grant": "grants", "internship": "internship_programmes"}


def _is_other_owner_duplicate(r):
    return "duplicate_other_category" in (r.get("hidden_reason"), lifecycle.reason(r))


def _served_by_owner(item, rows_by_category, today):
    """A programme withheld here only because another category owns it (``duplicate_other_category``)
    is judged where it is served: the owner category's rows decide served / wrong / stale (the rows
    naming the item, and the owner's rows for the same official page as the duplicate). Returns the
    owner's result (reason names the owner category), or None when the owner does not serve it."""
    dups = best_match(item, [r for r in rows_by_category.get(item["category"], []) if _is_other_owner_duplicate(r)])
    owners = {r.get("duplicate_of_category") for r in dups}
    for owner in sorted(o for o in owners if o):
        shard = OWNER_SHARD.get(owner)
        if not shard or shard == item["category"] or shard in ROWS_FROM_D1:
            continue
        # The owner's row for the same official page is the same programme, whatever its name.
        pages = {page_key(r.get("official_url")) for r in dups if r.get("duplicate_of_category") == owner} - {""}
        owner_rows = rows_by_category.get(shard, [])
        same_page = [r for r in owner_rows if page_key(r.get("official_url")) in pages]
        res = classify(item, owner_rows, today, identified=same_page)
        if res["gap"] in ("served", "wrong", "stale"):
            res.update(category=item["category"], reason=res["reason"] + " (as {})".format(shard))
            return res
    return None


def _served_elsewhere(item, rows_by_category, today):
    """A must-have with no row in its own category, served by another programme category (Fulbright
    U.S. Student is owned by fellowships; the benchmark lists it as a scholarship). Users get it, so it
    counts, judged by that category's rows. Across categories a domain alone proves nothing: the row
    name must also hold most of the item's distinctive name words (``names_item``). None when no other category serves it."""
    for shard in sorted(set(OWNER_SHARD.values())):
        if shard == item["category"] or shard in ROWS_FROM_D1:
            continue
        rows = [r for r in rows_by_category.get(shard, []) if names_item(item, row_name(r))]
        if not match(item, rows):
            continue
        res = classify(item, rows, today)
        if res["gap"] in ("served", "wrong", "stale"):
            res.update(category=item["category"], reason=res["reason"] + " (as {})".format(shard))
            return res
    return None


def percentages(results):
    """{region: {category: {total, served, tracked, pct, tracked_pct, gaps}}}."""
    out = {}
    for r in results:
        c = out.setdefault(r["region"], {}).setdefault(
            r["category"], {"total": 0, "served": 0, "tracked": 0, "gaps": {}})
        c["total"] += 1
        c["served"] += r["gap"] == "served"
        c["tracked"] += bool(r["tracked"])
        c["gaps"][r["gap"]] = c["gaps"].get(r["gap"], 0) + 1
    for cats in out.values():
        for c in cats.values():
            c["pct"] = round(100.0 * c["served"] / c["total"], 1)
            c["tracked_pct"] = round(100.0 * c["tracked"] / c["total"], 1)
    return out


def compact(pcts):
    """Compact snapshot for health history: {region: {category: [served, total, tracked]}}."""
    return {rg: {cat: [c["served"], c["total"], c["tracked"]] for cat, c in sorted(cats.items())}
            for rg, cats in sorted(pcts.items())}


def run(shards_dir, bench_dir=BENCH_DIR, region=None, extra_rows=None, today=None, reads=None):
    """-> (results, percentages) for every benchmark item."""
    items = load_benchmarks(bench_dir, region)
    cats = {i["category"] for i in items}
    rows_by_cat = {c: rows_for(c, shards_dir, extra_rows) for c in cats}
    for shard in explain_shards(cats):
        rows_by_cat[shard] = load_category(shards_dir, shard)
    results = evaluate(items, rows_by_cat, today, reads)
    return results, percentages(results)


def render_markdown(results, pcts):
    lines = ["# Coverage benchmark", ""]
    order = {c: i for i, c in enumerate(BENCH_CATEGORIES)}
    for rg in sorted(pcts):
        lines += ["## {}".format(rg), "",
                  "| category | kind | benchmark | served | tracked | " + " | ".join(GAP_CLASSES[1:]) + " |",
                  "|---|---|--:|--:|--:|" + "--:|" * (len(GAP_CLASSES) - 1)]
        for cat in sorted(pcts[rg], key=lambda c: order.get(c, 99)):
            c = pcts[rg][cat]
            lines.append("| {} | {} | {} | {:.0f}% ({}) | {:.0f}% | {} |".format(
                cat, "core" if cat in CORE_CATEGORIES else "feeder", c["total"], c["pct"], c["served"],
                c["tracked_pct"], " | ".join(str(c["gaps"].get(g, 0)) for g in GAP_CLASSES[1:])))
        lines.append("")
    lines += ["## Gap list", ""]
    for g in GAP_CLASSES[1:]:
        part = [r for r in results if r["gap"] == g]
        if not part:
            continue
        lines += ["### {} ({})".format(g, len(part)), ""]
        for r in sorted(part, key=lambda r: (r["region"], r["category"], r["name"])):
            lines.append("- [{}/{}] {}: {}".format(r["region"], r["category"], r["name"], r["reason"]))
        lines.append("")
    return "\n".join(lines)


def coverage(items, rows):
    """(tracked, served, missing items) of one category's items against its rows."""
    norm = [_normalise(i, i.get("region", "all"), i.get("category") or "_") for i in items]
    res = evaluate(norm, {"_": rows, **{n["category"]: rows for n in norm}})
    missing = [i for i, r in zip(items, res) if r["gap"] == "missing"]
    return (sum(1 for r in res if r["tracked"]), sum(1 for r in res if r["gap"] == "served"), missing)


def summary_line(shard, rows, bench_dir=BENCH_DIR):
    """One-line coverage for a shard, or None when it has no benchmark."""
    cat = shard.replace("-", "_")
    items = load_benchmark(cat, bench_dir)
    n = len(items)
    if not n:
        return None
    res = evaluate(items, {cat: rows})
    t = sum(1 for r in res if r["tracked"])
    s = sum(1 for r in res if r["gap"] == "served")
    miss = [r["name"] for r in res if r["gap"] == "missing"]
    return "coverage: tracked={}/{} ({:.0f}%) served={}/{} ({:.0f}%) missing={}".format(
        t, n, 100.0 * t / n, s, n, 100.0 * s / n, ", ".join(miss[:5]))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m pipeline.coverage")
    ap.add_argument("shards_dir")
    ap.add_argument("--json-out")
    ap.add_argument("--region", choices=REGIONS)
    ap.add_argument("--internships-rows", help="JSON list of served D1 internship rows")
    args = ap.parse_args(argv)
    bench_cats = {i["category"] for i in load_benchmarks(region=args.region)}
    cats = (bench_cats - set(ROWS_FROM_D1)) | set(explain_shards(bench_cats))
    absent = sorted(c for c in cats if not any(os.path.exists(os.path.join(args.shards_dir, f))
                                               for f in (c + ".json", c.replace("_", "-") + ".json")))
    if absent:  # a shard we cannot read is a failure, never 0% coverage
        print("ERROR: shards not found in {}: {}".format(args.shards_dir, ", ".join(absent)), file=sys.stderr)
        return 2
    extra = {}
    if args.internships_rows:
        extra["internships"] = _read_json(args.internships_rows)
    from pipeline import benchmark_seeds  # lazy: benchmark_seeds imports this module
    results, pcts = run(args.shards_dir, region=args.region, extra_rows=extra, reads=benchmark_seeds.item_reader())
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"percentages": pcts, "results": results}, f, indent=1)
    print(render_markdown(results, pcts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
