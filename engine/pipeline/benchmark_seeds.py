"""Generate programme seeds for benchmark items no collector reads yet.

Usage (from ``engine/``): python3 -m pipeline.benchmark_seeds [--check] [--seeds-dir D]

Every benchmark item (``data/benchmarks/<region>.json``) in a programme category that no existing
seed covers becomes one seed in ``generated_seeds/benchmark_<category>.json``; the existing
programme readers (``programme_core.load_generated_seeds``) then read it like any other seed, so
the row is served with official evidence from the programme's own page. Pure data, no per-site code.

Deterministic: sorted output, no timestamps, so a second run changes nothing (``--check`` exits 1
when the files on disk differ). Seeds carry no cycle hint: the benchmark has no evidence quote for
one, and a hint without evidence would be an invented fact.

Alternate routes: an item may list ``alternate_urls`` (official pages on the organiser's own or a partner
official domain, never an aggregator). When the primary URL's last read was blocked, unreachable or unreadable
(``core.read_state``), the seed uses the first alternate whose last read was ok or never tried; the choice is data,
never code, and a seed records ``alternate_for`` (the primary URL).

Skipped (reported by reason): ``covered`` (a hand seed has the same URL, or the same
registrable domain plus name/alias overlap), ``needs_deep_link`` (bare homepage of a domain shared
by several benchmark items or of a big organisation; ``pipeline.deep_links`` resolves these to the programme's own page and
passes the confirmed URLs back as the ``deep_links`` override map), ``dead_link`` (benchmark http_status 404/410),
``discontinued`` (note says so), ``duplicate_in_benchmark``, ``not_programme_category``, ``board_postings``
(the item says ``"seed": false``: its official URL is a job-postings search, whose single postings the
board sweep reads; e.g. a company's "Internships India" job search).
"""
import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from urllib.parse import urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators, read_state  # noqa: E402
from core.seed_filters import non_page_host_reason  # noqa: E402
from pipeline import coverage, source_reads  # noqa: E402

ENGINE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEEDS_DIR = os.path.join(ENGINE_ROOT, "data", "operations", "generated_seeds")
SEED_ORIGIN = "benchmark"
SOURCE_PREFIX = "bench-"
# Benchmark category -> collector stem (the name programme_core.load_generated_seeds takes).
CATEGORY_STEM = {
    "scholarships": "scholarships", "fellowships": "fellowships", "research": "research",
    "grants": "grants", "community": "community", "open_source": "open_source",
    "startup": "startup_founder", "internships": "internship_programmes",
}
NOT_PROGRAMME = ("hackathons",)
REGION_HINT = {"india": "India", "us": "US", "international": "Global"}
DEAD_STATUS = (404, 410)
DISCONTINUED = re.compile(r"discontinu|\bended\b|no cycle|no longer|defunct|\bsuspended\b|\bwound down\b", re.I)
# Bare-homepage rule (see homepage_reject_reason). Generic words never identify a programme.
BIG_ORG_SUFFIXES = tuple(sorted(coverage.SHARED_DOMAINS))
GENERIC_LABELS = {"www", "home", "portal", "en", "web", "apply", "online", "main", "site"}
GENERIC_TOKENS = {
    "scholarship", "scholarships", "fellowship", "fellowships", "fellows", "fellow", "scholars", "scholar",
    "programme", "programmes", "program", "programs", "scheme", "award", "awards", "summer", "research",
    "training", "foundation", "trust", "society", "national", "international", "india", "indian", "global",
    "conference", "internship", "internships", "grant", "grants", "portal", "state", "central", "government",
    "student", "students", "higher", "education", "institute", "university", "visiting", "young", "digital",
    "ambassadors", "ambassador", "mentorship", "challenge", "initiative", "centre", "center", "council",
}
MIN_TOKEN = 4
# A host that names the programme with one of these words in a label is its own site (lampfellowship.org).
PROGRAMME_WORDS = ("scholar", "fellow", "program", "corps", "prize", "award", "yatra", "intern")
ACRONYM_SKIP = {"of", "and", "the", "for", "in"}
# Dedicated-programme-site rule (see _is_programme_site).
TYPE_WORDS = ("scholar", "fellow")  # the item is a scholarship/fellowship, not a grant or a community programme
# A host label ending in one of these names an organisation (tatatrusts, bhartifoundation), not a programme.
ORG_WORDS = ("trust", "trusts", "foundation", "foundations", "initiative", "institute", "society", "council",
             "fund", "bank", "group", "corporation", "ministry", "department", "commission", "university",
             "philanthropy")
# An organiser that is a company: its host is the company's front page (adityabirla.com, powergrid.in).
CORPORATE_WORDS = {"corporation", "limited", "ltd", "company", "group", "bank", "inc", "capital", "industries"}
SCHOLAR_CATEGORIES = ("scholarships", "fellowships")
# A scholarship-portal label on a government host (scholarship.up.gov.in, postmatric-scholarship.cg.nic.in).
PORTAL_WORDS = ("scholar", "postmatric", "pms", "epass", "chhatravratti", "chhatravritti")
# Words a run-together host may leave out of the name (gatescambridge for "Gates Cambridge Scholarship";
# kheloindia is not "Khelo India Athlete Scholarship").
KIND_WORDS = ("scholar", "fellow", "program", "portal", "award", "scheme")
COUNTRY_CODE = re.compile(r"^[a-z]{2}$")
SECOND_LEVEL = {"ac", "edu", "gov", "co", "com", "org", "net", "res", "nic", "go", "gc", "or", "ne"}



def seed_files(seeds_dir=SEEDS_DIR):
    return {cat: os.path.join(seeds_dir, "benchmark_{}.json".format(stem)) for cat, stem in CATEGORY_STEM.items()}


LANG_PATH = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2})?$", re.I)


def _bare_homepage(url):
    """Homepage only: no path (or just a language segment such as /en) and no query."""
    p = urlsplit(url)
    path = (p.path or "/").strip("/")
    return (path == "" or bool(LANG_PATH.match(path))) and not p.query


def _norm_name(name):
    return " ".join(sorted(coverage.tokens(name)))


def _distinct_names_by_domain(items):
    names = defaultdict(set)
    for i in items:
        names[str(i.get("domain") or "").lower()].add(_norm_name(i.get("name")))
    return names


def _suffix_len(labels):
    """Public-suffix length of a host (2 for ac.in, res.in, gov.in, edu.au, co.uk ...; else 1)."""
    return 2 if len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL else 1


def _host_parts(host):
    labels = [l for l in host.split(".") if l]
    if labels[:1] == ["www"]:
        labels = labels[1:]
    n = _suffix_len(labels)
    return labels, labels[len(labels) - n:], labels[:len(labels) - n]


def _is_academic(suffix):
    return suffix[-1] == "edu" or (len(suffix) == 2 and suffix[0] in ("ac", "edu", "res"))


def _is_government(suffix):
    return "gov" in suffix or suffix == ["nic", "in"] or (len(suffix) == 2 and suffix[0] in ("go", "gc"))


def _tokens(text):
    return {t for t in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(t) >= MIN_TOKEN and t not in GENERIC_TOKENS}


def _name_variants(item):
    """Distinctive-token sets for the name, each alias and any parenthesised acronym."""
    organiser = coverage.tokens(item.get("organiser"))
    # An alias that is just the organiser's name (Scholarship America) names the organisation, not the programme.
    aliases = [a for a in item.get("aliases") or [] if not organiser or coverage.tokens(a) != organiser]
    texts = [item.get("name") or ""] + aliases
    variants = []
    for text in texts:
        variants.append(_tokens(re.sub(r"\([^)]*\)", " ", text)))
        variants += [_tokens(m) for m in re.findall(r"\(([^)]*)\)", text)]
    return [v for v in variants if v]


def _organiser_tokens(item):
    """Organiser words, parenthesised acronyms, and the initials acronym (with and without a leading
    "The"): Indian Space Research Organisation -> isro; The World Academy of Sciences -> twas."""
    text = (item.get("organiser") or "").lower()
    words = re.findall(r"[a-z0-9]+", text)
    out = set(words)
    # Run-together forms of the organiser's leading words (powergrid for Power Grid Corporation).
    out |= {"".join(words[:n]) for n in range(2, len(words) + 1)}
    for sep in (ACRONYM_SKIP, ACRONYM_SKIP - {"the"}):
        initials = "".join(w[0] for w in words if w not in sep)
        if len(initials) >= 3:
            out.add(initials)
    return out


def _org_is_programme(item, host_text):
    organiser = coverage.tokens(item.get("organiser"))
    if not organiser:
        return False
    if coverage.tokens(item.get("name")) == organiser:
        return True
    # An alias that is the organiser counts only when the name is built on it ("Teach For America Corps"),
    # not when the programme just belongs to the organisation ("Dream Award" of Scholarship America).
    name = coverage.tokens(item.get("name"))
    return any(coverage.tokens(a) == organiser and organiser <= name and all(t in host_text for t in _tokens(a))
               for a in item.get("aliases") or [])


def _names_programme(item, labels, host_text):
    """The host (not just the organisation) identifies this programme: (i) a distinctive name token
    that is not an organiser token, (ii) a name token plus a programme word in a label, or (iii) the
    organisation is the programme (Teach For America)."""
    variants = _name_variants(item)
    name_tokens = {t for v in variants for t in v}
    organiser = _organiser_tokens(item)
    if any(t in host_text and t not in organiser for t in name_tokens):
        return True
    if any(t in host_text for t in name_tokens) and any(w in label for w in PROGRAMME_WORDS for label in labels):
        return True
    return _org_is_programme(item, host_text)


def _name_words(item):
    """Consecutive-word source texts: the name and aliases without parentheses, as lowercase words."""
    texts = [item.get("name") or ""] + list(item.get("aliases") or [])
    return [re.findall(r"[a-z0-9]+", re.sub(r"\([^)]*\)", " ", t.lower())) for t in texts]


def _is_programme_site(item, labels, suffix):
    """The host is itself this scholarship/fellowship's own site, not its organisation's front page.

    Only for scholarship and fellowship items (category and name say so). Any one of:
      run_together   a host label is a run-together of all the words of the name or an alias except kind
                     words (gatescambridge.org for "Gates Cambridge Scholarship"; not kheloindia.gov.in for
                     "Khelo India Athlete Scholarship") and
                     does not end in an organisation word (tatatrusts, bhartifoundation, openphilanthropy
                     stay organisation sites) and is not a company's host (adityabirla.com)
      gov_portal     a government host, or a subdomain of an institution, whose label carries a
                     scholarship-portal word (scholarship.up.gov.in, postmatric-scholarship.cg.nic.in,
                     pmsonline.bihar.gov.in, harchhatravratti.highereduhry.ac.in)
      org_acronym    a government host whose label is the organiser's initials plus a country code
                     (cscuk.fcdo.gov.uk for Commonwealth Scholarship Commission); the bare initials
                     (isro.gov.in) are still the organisation"""
    if item.get("category") not in SCHOLAR_CATEGORIES or \
            not any(w in (item.get("name") or "").lower() for w in TYPE_WORDS):
        return False
    subdomain = len(labels) - len(suffix) >= 2
    labels = [l.replace("-", "") for l in labels if l not in GENERIC_LABELS]
    if (_is_government(suffix) or subdomain) and any(w in l for w in PORTAL_WORDS for l in labels):
        return True
    if _is_government(suffix):
        initials = "".join(w[0] for w in re.findall(r"[a-z0-9]+", (item.get("organiser") or "").lower())
                           if w not in ACRONYM_SKIP)
        if len(initials) >= 3 and any(l.startswith(initials) and COUNTRY_CODE.match(l[len(initials):])
                                      for l in labels):
            return True
    organiser_words = set(re.findall(r"[a-z0-9]+", (item.get("organiser") or "").lower()))
    if organiser_words & CORPORATE_WORDS or suffix[0] == "co" or suffix == ["com"]:
        return False  # a company's own host is its front page
    for words in _name_words(item):
        for i in range(len(words)):
            for j in range(i + 2, len(words) + 1):
                if any(not w.startswith(KIND_WORDS) for w in words[:i] + words[j:]):
                    continue  # the host must carry every word of the name but the kind words
                run = "".join(words[i:j])
                if run in labels and not run.endswith(ORG_WORDS):
                    return True
    return False


def homepage_reject_reason(item):
    """Why a bare-homepage seed must wait for a deep link, else ''.

    A homepage page can yield a row from an unrelated notice on an organisation's front page, so it is
    kept only when the host itself names this programme:
      (kept)             the host is the scholarship/fellowship's own site: see _is_programme_site
      academic_root      host is the root of an academic/research institution (iisc.ac.in); a dedicated
                         subdomain (urop.mit.edu) is fine
      org_front_page     the host only names the organisation (isro.gov.in, hdfcbank.com): see _names_programme
      gov_partial_name   government host: every distinctive token of one name variant must be in the host
                         (startupindia.gov.in is not "Startup India Seed Fund Scheme"; studyinindia.gov.in is
                         "Study in India")
      big_org_root       the root of a big platform or organisation (github.com)"""
    labels, suffix, names = _host_parts(coverage.host(item["official_url"]))
    if _is_academic(suffix) and len(names) == 1:
        return "academic_root"
    if _is_programme_site(item, labels, suffix):
        return ""
    host_text = "".join(l for l in labels if l not in GENERIC_LABELS)
    if not _names_programme(item, [l for l in labels if l not in GENERIC_LABELS], host_text):
        return "org_front_page"
    variants = _name_variants(item)
    if _is_government(suffix) and not any(all(t in host_text for t in v) for v in variants):
        return "gov_partial_name"
    host = ".".join(labels)
    if any(host == d or host == "www." + d for d in BIG_ORG_SUFFIXES):
        return "big_org_root"
    return ""


def existing_seeds(category):
    """Hand seeds (the collector's static registry) a collector category already has, excluding
    anything this generator wrote. Generated hub and finder seeds never count: they change with
    every regeneration, so a must-have "covered" by one today loses its own seed (and its served row
    is retired as an orphan) when that hub link moves, and the hub row's title is the link text
    ("Learn more about ..."). Twins of one programme are resolved downstream (duplicate rules)."""
    import importlib
    stem = CATEGORY_STEM[category]
    module = {
        "scholarships": "categories.scholarships.scholarships", "fellowships": "categories.fellowships.fellowships",
        "research": "categories.research.research", "grants": "categories.grants.grants",
        "community": "categories.community.programmes", "open_source": "categories.open_source.programmes",
        "startup_founder": "categories.startup_founder.programmes",
        "internship_programmes": "categories.internship_programmes.programmes",
    }[stem]
    mod = importlib.import_module(module)
    seeds = list(mod.STATIC_SOURCE_REGISTRY)
    return [s for s in seeds
            if s.get("seed_origin") != SEED_ORIGIN and not str(s.get("source_id", "")).startswith(SOURCE_PREFIX)]


def covered_by(item, seeds):
    """True when an existing seed reads this item (same URL, or ``coverage.match`` on the seed)."""
    key = _url_key(item["official_url"])
    rows = [{"official_url": s.get("official_url"), "programme_name": s.get("programme_name")} for s in seeds]
    if any(_url_key(r["official_url"]) == key for r in rows):
        return True
    return bool(coverage.match(item, rows))


def _url_key(url):
    from categories.programme_core import _normalise_programme_url
    return _normalise_programme_url(url)


def make_seed(item, stem):
    url = item["official_url"]
    host = coverage.host(url)
    slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")[:40]
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:6]
    path = (urlsplit(url).path or "/").strip("/")
    return {
        "source_id": "{}{}-{}-{}".format(SOURCE_PREFIX, stem, slug, digest),
        "programme_id": "{}-bench-{}-{}".format(stem, slug, digest),
        "programme_name": item["name"],
        "organizer": item["organiser"] or item["name"],
        "official_url": url,
        "allowed_path_hints": [path],
        "check_cadence": "monthly",
        "region_hint": REGION_HINT[item["region"]],
        "seed_origin": SEED_ORIGIN,
    }


def alternate_urls(item):
    """The item's usable alternate URLs, in order: http(s), not the primary, not an aggregator, not a
    placeholder/CDN/asset host. Anything else is ignored, so an aggregator can never become the route."""
    primary = _url_key(item.get("official_url") or "")
    out, seen = [], {primary}
    for url in item.get("alternate_urls") or []:
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        if aggregators.is_aggregator_url(url) or non_page_host_reason(url) or _url_key(url) in seen:
            continue
        seen.add(_url_key(url))
        out.append(url)
    return out


def _read_of_url(reads, item, stem, url):
    """Last read of ``url`` as this item's seed would be read: by the seed's id or by URL."""
    return reads.of(item["category"], make_seed(dict(item, official_url=url), stem)["source_id"], url)


def choose_url(item, reads):
    """The URL to seed for ``item``: the primary, or the first alternate whose last read was ok or never
    tried when the primary is blocked / unreachable / unreadable. ``reads`` is a ``source_reads.Reads``."""
    stem = CATEGORY_STEM.get(item.get("category"))
    if reads is None or stem is None:
        return item["official_url"]
    primary = _read_of_url(reads, item, stem, item["official_url"])
    if not primary or primary["state"] not in read_state.OBSTRUCTED:
        return item["official_url"]
    for url in alternate_urls(item):
        last = _read_of_url(reads, item, stem, url)
        if last is None or last["state"] == read_state.OK:
            return url
    return item["official_url"]


def item_read(item, reads):
    """The last read of the sources that serve ``item`` (the seed generated for its primary URL or any
    alternate, and every existing seed covering it), or None when none was ever read. Used by coverage to
    say WHY an item has no lake row."""
    stem = CATEGORY_STEM.get(item.get("category"))
    if reads is None or stem is None or not item.get("official_url"):
        return None
    records = [_read_of_url(reads, item, stem, url) for url in [item["official_url"]] + alternate_urls(item)]
    for seed in _EXISTING(item["category"]):
        if covered_by(item, [seed]):
            records.append(reads.of(item["category"], seed.get("source_id"), seed.get("official_url")))
    return source_reads.best_of_sources(records)


def item_reader(reads=None):
    """``coverage.evaluate(reads=...)`` callable: benchmark item -> last read record or None."""
    reads = reads or source_reads.Reads()
    return lambda item: item_read(item, reads)


def _homepage_detail(item, distinct_names):
    domain = str(item.get("domain") or "").lower()
    if len((distinct_names or {}).get(domain, ())) > 1:
        return "shared_domain"  # several different programmes live on this domain
    return homepage_reject_reason(item)


def skip_reason(item, seeds, distinct_names=None):
    """Why an item gets no seed, else ''. First match wins."""
    if item.get("seed") is False:
        return "board_postings"
    if item.get("http_status") in DEAD_STATUS:
        return "dead_link"
    if DISCONTINUED.search(item.get("note") or ""):
        return "discontinued"
    url = item.get("official_url") or ""
    if not url.startswith(("https://", "http://")) or not item.get("name"):
        return "invalid_item"
    if _bare_homepage(url) and _homepage_detail(item, distinct_names):
        return "needs_deep_link"
    if covered_by(item, seeds):
        return "covered"
    return ""


def generate(benchmarks=None, deep_links=None, reads=None):
    """-> (seeds_by_category {cat: [seed]}, report {cat: Counter}, deep_links [item]).

    ``deep_links`` is an override map {core.deep_links.item_key: confirmed programme URL}
    (``pipeline.deep_links``): an item with an entry is seeded with that URL instead of its front page.
    ``reads`` (``source_reads.Reads``) lets a blocked/unreachable/unreadable primary fall back to an alternate URL."""
    from core.deep_links import item_key
    items = benchmarks if benchmarks is not None else coverage.load_benchmarks()
    overrides = deep_links or {}
    seeds_out = {cat: [] for cat in CATEGORY_STEM}
    report = defaultdict(Counter)
    waiting = []
    distinct_names = _distinct_names_by_domain(items)
    taken = set()
    for item in items:
        if item_key(item) in overrides:
            item = dict(item, official_url=overrides[item_key(item)])
        if reads is not None and item.get("alternate_urls"):
            chosen = choose_url(item, reads)
            if chosen != item["official_url"]:
                item = dict(item, official_url=chosen, alternate_for=item["official_url"])
        cat = item["category"]
        if cat in NOT_PROGRAMME or cat not in CATEGORY_STEM:
            report[cat]["not_programme_category"] += 1
            continue
        key = (cat, _url_key(item.get("official_url") or ""))
        if key in taken:
            report[cat]["duplicate_in_benchmark"] += 1
            continue
        reason = skip_reason(item, _EXISTING(cat), distinct_names)
        if reason:
            report[cat][reason] += 1
            if reason == "needs_deep_link":
                waiting.append(dict(item, deep_link_reason=_homepage_detail(item, distinct_names)))
            continue
        taken.add(key)
        seed = make_seed(item, CATEGORY_STEM[cat])
        if item.get("alternate_for"):
            seed["alternate_for"] = item["alternate_for"]
        seeds_out[cat].append(seed)
        report[cat]["generated"] += 1
    for cat in seeds_out:
        seeds_out[cat].sort(key=lambda s: s["source_id"])
    return seeds_out, report, waiting


_CACHE = {}


def _EXISTING(cat):
    if cat not in _CACHE:
        _CACHE[cat] = existing_seeds(cat)
    return _CACHE[cat]


def render(seeds):
    return json.dumps(seeds, indent=1, ensure_ascii=False) + "\n"


def write(seeds_by_cat, seeds_dir=SEEDS_DIR, check=False):
    """Write each category file (removing a stale one when it has no seeds). -> list of changed paths."""
    changed = []
    for cat, path in seed_files(seeds_dir).items():
        seeds = seeds_by_cat.get(cat) or []
        current = open(path, encoding="utf-8").read() if os.path.isfile(path) else None
        wanted = render(seeds) if seeds else None
        if current == wanted:
            continue
        changed.append(path)
        if check:
            continue
        if wanted is None:
            os.remove(path)
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(wanted)
    return changed


def main(argv=None):
    from core.deep_links import overrides
    from pipeline import deep_links as deep_link_run
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the files on disk differ")
    ap.add_argument("--seeds-dir", default=SEEDS_DIR)
    ap.add_argument("--deep-links", default=deep_link_run.STATE_PATH, help="deep-link state file (confirmed URLs)")
    args = ap.parse_args(argv)
    items = coverage.load_benchmarks()
    seeds, report, deep_links = generate(
        items, overrides(deep_link_run.load_state(args.deep_links), items), source_reads.Reads())
    changed = write(seeds, args.seeds_dir, check=args.check)
    for cat in sorted(report):
        print("{:14} {}".format(cat, " ".join("{}={}".format(k, v) for k, v in sorted(report[cat].items()))))
    print("generated_total={} needs_deep_link={}".format(sum(len(v) for v in seeds.values()), len(deep_links)))
    for item in deep_links:
        print("needs_deep_link {} | {} | {} | {}".format(
            item["category"], item["name"], item["official_url"], item["deep_link_reason"]))
    if changed:
        print("{} {}".format("would change" if args.check else "wrote", ", ".join(os.path.basename(p) for p in changed)))
    return 1 if (args.check and changed) else 0


if __name__ == "__main__":
    sys.exit(main())
