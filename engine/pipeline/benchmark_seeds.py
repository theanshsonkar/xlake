"""Generate programme seeds for benchmark items no collector reads yet.

Usage (from ``engine/``): python3 -m pipeline.benchmark_seeds [--check] [--seeds-dir D]

Every benchmark item (``data/benchmarks/<region>.json``) in a programme category that no existing
seed covers becomes one seed in ``generated_seeds/benchmark_<category>.json``; the existing
programme readers (``programme_core.load_generated_seeds``) then read it like any other seed, so
the row is served with official evidence from the programme's own page. Pure data, no per-site code.

Deterministic: sorted output, no timestamps, so a second run changes nothing (``--check`` exits 1
when the files on disk differ). Seeds carry no cycle hint: the benchmark has no evidence quote for
one, and a hint without evidence would be an invented fact.

Skipped (reported by reason): ``covered`` (an existing seed has the same URL, or the same
registrable domain plus name/alias overlap), ``needs_deep_link`` (bare homepage of a domain shared
by several benchmark items or of a big organisation), ``dead_link`` (benchmark http_status 404/410),
``discontinued`` (note says so), ``duplicate_in_benchmark``, ``not_programme_category``.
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

from pipeline import coverage  # noqa: E402

ENGINE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEEDS_DIR = os.path.join(ENGINE_ROOT, "data", "operations", "generated_seeds")
SEED_ORIGIN = "benchmark"
SOURCE_PREFIX = "bench-"
# Benchmark category -> collector stem (the name programme_core.load_generated_seeds takes).
CATEGORY_STEM = {
    "scholarships": "scholarships", "fellowships": "fellowships", "research": "research",
    "grants": "grants", "community": "community", "open_source": "open_source",
    "startup": "startup_founder",
}
NOT_PROGRAMME = ("hackathons", "internships")
REGION_HINT = {"india": "India", "us": "US", "international": "Global"}
DEAD_STATUS = (404, 410)
DISCONTINUED = re.compile(r"discontinu|\bended\b|no cycle|no longer|defunct|\bsuspended\b|\bwound down\b", re.I)
# Institution hosts: governments, universities, research bodies. Their bare homepage is the whole
# organisation, not one programme, unless the host carries a programme-specific label.
INSTITUTION_HOST = re.compile(
    r"(\.|^)(?:gov(?:\.[a-z]{2})?|nic\.in|edu(?:\.[a-z]{2})?|ac\.[a-z]{2}|go\.(?:jp|kr)|gc\.ca|res\.in"
    r"|europa\.eu|cern|embl\.org|ethz\.ch|epfl\.ch|mpg\.de|oist\.jp)$")
BIG_ORG_SUFFIXES = tuple(sorted(coverage.SHARED_DOMAINS))
GENERIC_LABELS = {"www", "home", "portal", "en", "web", "apply", "online", "main", "site", "gov", "nic", "in"}
GENERIC_TOKENS = {
    "national", "scholarship", "scholarships", "fellowship", "fellowships", "programme", "program",
    "scheme", "portal", "education", "rural", "india", "indian", "state", "central", "government",
    "student", "students", "higher", "research", "summer", "internship", "training", "global",
    "foundation", "institute", "university", "visiting", "young", "digital",
}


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


def _is_institution(host):
    return (any(coverage.host_matches(host, d) for d in BIG_ORG_SUFFIXES)
            or bool(INSTITUTION_HOST.search(host)))


PROGRAMME_NOUN_LABEL = re.compile(
    r"scholar|fellow|grant|award|prize|mentor|ambassador|outreach|hack|accelerat|incubat|bursar|stipend|programme|program")


def _organiser_words(item):
    """The organiser's words plus its acronym (Indian Space Research Organisation -> isro)."""
    words = re.findall(r"[a-z0-9]+", (item.get("organiser") or "").lower())
    initials = "".join(w[0] for w in words if w not in coverage.STOP)
    return set(words) | ({initials} if len(initials) >= 3 else set())


def _name_words(item):
    return [t for t in re.findall(r"[a-z0-9]+", (item.get("name") or "").lower())
            if len(t) >= 3 and t not in coverage.STOP]


def _specific_tokens(item):
    """Words that name this programme: not generic, and not just the organiser's own name."""
    organiser = _organiser_words(item)
    return [t for t in _name_words(item) if t not in GENERIC_TOKENS and t not in organiser]


def _host_labels(host):
    return [l for l in host.split(".")[:-1] if l not in GENERIC_LABELS]


def _org_homepage(item, host):
    """True when a bare homepage is an organisation's front page rather than the programme's own site.

    Institution hosts (governments, universities, research bodies, big platforms) need a host label
    that names the programme (the organiser's own acronym does not count). Other hosts are the
    programme's own site when the programme is the organisation itself, or the host names it."""
    labels = _host_labels(host)
    words = _specific_tokens(item)
    if _is_institution(host):
        return not any(w in label or label in words for label in labels for w in words)
    if set(_name_words(item)) <= _organiser_words(item):
        return False  # the programme is the organisation itself (Atlas Corps, Venture for America)
    if any(PROGRAMME_NOUN_LABEL.search(label) for label in labels):
        return False
    return not (words and all(any(w in label for label in labels) for w in words))


def existing_seeds(category):
    """Seeds the readers already have for a collector category (static + hub + finder), excluding
    anything this generator wrote."""
    import importlib
    stem = CATEGORY_STEM[category]
    module = {
        "scholarships": "categories.scholarships.scholarships", "fellowships": "categories.fellowships.fellowships",
        "research": "categories.research.research", "grants": "categories.grants.grants",
        "community": "categories.community.programmes", "open_source": "categories.open_source.programmes",
        "startup_founder": "categories.startup_founder.programmes",
    }[stem]
    mod = importlib.import_module(module)
    seeds = list(getattr(mod, "STATIC_SOURCE_REGISTRY", None) or mod.SOURCE_REGISTRY)
    for name in (stem, "finder_" + stem):
        path = os.path.join(SEEDS_DIR, name + ".json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                seeds += [s for s in json.load(handle) if isinstance(s, dict)]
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


def _homepage_needs_deep_link(item, distinct_names):
    host = coverage.host(item["official_url"])
    domain = str(item.get("domain") or "").lower()
    if len((distinct_names or {}).get(domain, ())) > 1:
        return True  # several different programmes live on this domain
    return _org_homepage(item, host)


def skip_reason(item, seeds, distinct_names=None):
    """Why an item gets no seed, else ''. First match wins."""
    if item.get("http_status") in DEAD_STATUS:
        return "dead_link"
    if DISCONTINUED.search(item.get("note") or ""):
        return "discontinued"
    url = item.get("official_url") or ""
    if not url.startswith(("https://", "http://")) or not item.get("name"):
        return "invalid_item"
    if _bare_homepage(url) and _homepage_needs_deep_link(item, distinct_names):
        return "needs_deep_link"
    if covered_by(item, seeds):
        return "covered"
    return ""


def generate(benchmarks=None):
    """-> (seeds_by_category {cat: [seed]}, report {cat: Counter}, deep_links [item])."""
    items = benchmarks if benchmarks is not None else coverage.load_benchmarks()
    seeds_out = {cat: [] for cat in CATEGORY_STEM}
    report = defaultdict(Counter)
    deep_links = []
    distinct_names = _distinct_names_by_domain(items)
    taken = set()
    for item in items:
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
                deep_links.append(item)
            continue
        taken.add(key)
        seeds_out[cat].append(make_seed(item, CATEGORY_STEM[cat]))
        report[cat]["generated"] += 1
    for cat in seeds_out:
        seeds_out[cat].sort(key=lambda s: s["source_id"])
    return seeds_out, report, deep_links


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
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(wanted)
    return changed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the files on disk differ")
    ap.add_argument("--seeds-dir", default=SEEDS_DIR)
    args = ap.parse_args(argv)
    seeds, report, deep_links = generate()
    changed = write(seeds, args.seeds_dir, check=args.check)
    for cat in sorted(report):
        print("{:14} {}".format(cat, " ".join("{}={}".format(k, v) for k, v in sorted(report[cat].items()))))
    print("generated_total={} needs_deep_link={}".format(sum(len(v) for v in seeds.values()), len(deep_links)))
    for item in deep_links:
        print("needs_deep_link {} | {} | {}".format(item["category"], item["name"], item["official_url"]))
    if changed:
        print("{} {}".format("would change" if args.check else "wrote", ", ".join(os.path.basename(p) for p in changed)))
    return 1 if (args.check and changed) else 0


if __name__ == "__main__":
    sys.exit(main())
