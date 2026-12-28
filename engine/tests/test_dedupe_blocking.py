"""Within-category twin detection compares only rows that can be twins (blocking), with the same
decisions as comparing every pair. The all-pairs code it replaced is kept here as the reference."""
import copy
import difflib
import importlib
import io
import os
import random
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Dict, List, Tuple

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))
from categories import programme_core as core  # noqa: E402
from core import lifecycle, similar_pairs  # noqa: E402

NOW = "2026-12-20T00:00:00Z"


# ---- reference: the all-pairs implementation (as of 2026-12-20, with same_named_programme and _same_call_page), used only to prove
# equivalence ----

def reference_dedupe_within_category(lake_rows: List[Dict], now: str) -> int:
    core.release_hub_homepage_twins(lake_rows)
    by_cat: Dict[str, List[Dict]] = {}
    for row in lake_rows:
        if (row.get("record_type") == "programme" and row.get("category") in core.PROGRAMME_CATEGORIES
                and not row.get("hidden_reason")):
            by_cat.setdefault(row["category"], []).append(row)
    hidden = 0
    norm = core._normalise_programme_url
    for rows in by_cat.values():
        for a in rows:
            ka, aa = norm(a.get("official_url")), norm(a.get("application_url"))
            if not ka.endswith("/") or ka.count("/") != 1 or aa.count("/") < 1 or aa.endswith("/") and aa.count("/") == 1:
                continue
            twin = next((b for b in rows if b is not a and not b.get("hidden_reason") and aa
                         and not (core.is_hub_discovered(b) and not core.is_hub_discovered(a))
                         and not core._two_calls_on_one_form(a, b)
                         and norm(b.get("application_url") or b.get("official_url")) == aa), None)
            if twin is not None:
                lifecycle.transition(a, lifecycle.HIDDEN, now, reason="duplicate_same_category")
                a["duplicate_of"] = twin.get("programme_id")
                hidden += 1
        rows = [r for r in rows if not r.get("hidden_reason")]
        parent = list(range(len(rows)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        keys = [norm(r.get("official_url")) for r in rows]
        names = [core.programme_similarity_name(r) for r in rows]
        applies = [norm(r.get("application_url")) for r in rows]
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                if not (keys[i] and keys[j] and names[i] and names[j]):
                    continue
                if rows[i].get("listing_id") and rows[i].get("listing_id") == rows[j].get("listing_id"):
                    continue
                same_core = core.same_programme_name(rows[i], rows[j])
                ratio = difflib.SequenceMatcher(None, names[i], names[j]).ratio()
                if (ratio < 0.85 and not same_core) or core.variant_conflict(names[i], names[j]):
                    continue
                path_i, path_j = keys[i].split("/", 1)[1].rstrip("/"), keys[j].split("/", 1)[1].rstrip("/")
                paths_agree = core._same_page_family(path_i, path_j)
                same_site = core.registrable_host(keys[i]) == core.registrable_host(keys[j])
                if applies[i] and applies[i] == applies[j]:
                    if not (same_site and not paths_agree and core.names_differ(names[i], names[j])):
                        parent[find(i)] = find(j)
                    continue
                if same_site and paths_agree:
                    parent[find(i)] = find(j)
                elif same_site and core.same_programme_pages(rows[i], rows[j], path_i, path_j):
                    parent[find(i)] = find(j)
        buckets: Dict[tuple, List[int]] = {}
        for i, row in enumerate(rows):
            org, words = core.organiser_key(row), core._programme_words(row)
            if keys[i] and org and words:
                buckets.setdefault((org, words), []).append(i)
        for members in buckets.values():
            for x, i in enumerate(members):
                for j in members[x + 1:]:
                    if (find(i) != find(j) and core.registrable_host(keys[i]) != core.registrable_host(keys[j])
                            and not (rows[i].get("listing_id") and rows[i].get("listing_id") == rows[j].get("listing_id"))
                            and core.same_organiser_programme(rows[i], rows[j])):
                        parent[find(i)] = find(j)
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                if find(i) != find(j) and core.same_named_programme(rows[i], rows[j]):
                    parent[find(i)] = find(j)
        twin_keys = [core._TwinKeys.of(r) for r in rows]
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                if find(i) != find(j) and core._same_call_page(rows[i], rows[j], twin_keys[i], twin_keys[j]):
                    parent[find(i)] = find(j)
        groups: Dict[int, List[Dict]] = {}
        for i, row in enumerate(rows):
            groups.setdefault(find(i), []).append(row)
        for group in groups.values():
            if len(group) < 2:
                continue
            winner = core.twin_winner(group)
            for row in group:
                if row is winner:
                    continue
                lifecycle.transition(row, lifecycle.HIDDEN, now, reason="duplicate_same_category")
                row["duplicate_of"] = winner.get("programme_id")
                hidden += 1
    return hidden


def reference_hub_curated_duplicates(lake_rows: List[Dict]) -> List[Tuple[Dict, Dict]]:
    by_cat: Dict[str, Tuple[List[Dict], List[Dict]]] = {}
    verified_only: Dict[str, List[Dict]] = {}
    for row in lake_rows:
        if row.get("record_type") != "programme" or row.get("category") not in core.PROGRAMME_CATEGORIES or row.get("listing_id"):
            continue
        hubs, curated = by_cat.setdefault(row["category"], ([], []))
        if core.is_hub_discovered(row):
            if not row.get("hidden_reason"):
                hubs.append(row)
        elif ((not row.get("hidden_reason") and lifecycle.servable(row))
              or row.get("hidden_reason") in core.HUB_DUPLICATE_HIDDEN_OK):
            curated.append(row)
        elif row.get("manually_verified"):
            verified_only.setdefault(row["category"], []).append(row)
    pairs = []
    for cat, (hubs, curated) in by_cat.items():
        for hub in hubs:
            pool = curated + (verified_only.get(cat, []) if lifecycle.is_pending(hub) else [])
            twin = core.hub_curated_twin(hub, pool)
            if twin is not None:
                pairs.append((hub, twin))
    return pairs


def _quiet(fn, *args):
    with redirect_stdout(io.StringIO()):
        return fn(*args)


def _ids(pairs):
    return [(h.get("programme_id"), t.get("programme_id")) for h, t in pairs]


class _Compare:
    """Wraps the live functions: every call also runs the reference on a deep copy and records any
    difference (return value, or any field of any row afterwards)."""

    def __init__(self):
        self.calls = 0
        self.differences = []

    def dedupe(self, live_fn):
        def wrapped(lake_rows, now):
            before = copy.deepcopy(lake_rows)
            expected = _quiet(reference_dedupe_within_category, before, now)
            got = live_fn(lake_rows, now)
            self.calls += 1
            if got != expected or before != lake_rows:
                self.differences.append(("dedupe_within_category", got, expected,
                                         [r.get("programme_id") for r in lake_rows]))
            return got
        return wrapped

    def hubs(self, live_fn):
        def wrapped(lake_rows):
            expected = _ids(reference_hub_curated_duplicates(lake_rows))
            got = live_fn(lake_rows)
            self.calls += 1
            if _ids(got) != expected:
                self.differences.append(("hub_curated_duplicates", _ids(got), expected))
            return got
        return wrapped


# Test modules whose fixtures reach dedupe_within_category / hide_hub_duplicates (directly or via collect).
FIXTURE_MODULES = (
    "test_programme_twin_rules", "test_programme_owners", "test_page_mismatch", "test_linkcheck",
    "test_programmes", "test_programme_improvements", "test_official_listings", "test_university_portals",
    "test_listing_precedence", "test_fellowships", "test_hackathons", "test_status_recall", "test_deadline_recall",
    "test_verification_reconfirm", "test_audit_reread", "test_recheck", "test_listed_page", "test_pdf_deadlines",
    "test_programme_read_budget", "test_bot_challenge", "test_internship_lists", "test_health_report",
    "test_company_discovery",
)


class FixtureEquivalenceTest(unittest.TestCase):
    def test_every_existing_fixture_decides_the_same(self):
        compare = _Compare()
        live_dedupe, live_hubs = core.dedupe_within_category, core.hub_curated_duplicates
        core.dedupe_within_category = compare.dedupe(live_dedupe)
        core.hub_curated_duplicates = compare.hubs(live_hubs)
        try:
            if TESTS not in sys.path:
                sys.path.insert(0, TESTS)
            suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromModule(importlib.import_module(m))
                                       for m in FIXTURE_MODULES)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        finally:
            core.dedupe_within_category, core.hub_curated_duplicates = live_dedupe, live_hubs
        self.assertTrue(result.wasSuccessful(), [str(t) for t, _ in result.failures + result.errors][:5])
        self.assertGreater(compare.calls, 60)
        self.assertEqual(compare.differences, [])


# ---- randomised rows with planted twins of every rule kind ----

FIRST = "John Mary Priya Arjun Wei Fatima Carlos Amina Kenji Olga Liam Sara Ravi Elena Kwame Ana".split()
LAST = "Smith Patel Chen Okafor Garcia Kim Novak Singh Mensah Rossi Ivanova Haddad Silva Tanaka".split()
FIELDS = "Engineering Nursing Music Physics Data Science Law Policy Journalism Biology Design".split()
SHAPES = ("{f} {l} Memorial Scholarship", "{l} Family Endowed Scholarship", "{l} Scholarship in {d}",
          "{d} Excellence Fellowship", "{f} {l} {d} Award", "{l} Foundation Graduate Scholarship",
          "{l} {d} Research Grant", "National {d} Fellowship Program", "{l} Undergraduate Scholarship",
          "{l} Postgraduate Scholarship", "{l} Diploma Scholarship", "{l} Degree Scholarship", "{l} Prize", "{f}")
HOSTS = ["{}.org".format(w.lower()) for w in LAST] + ["uni.ac.uk", "college.edu", "school.co.in", "b.academicworks.com",
                                                     "c.academicworks.com"]
TAILS = ("", "apply", "about", "en", "2026", "2027", "seattle", "denver")


def _url(rnd, host=None, path=None):
    host = host or rnd.choice(HOSTS)
    if path is None:
        path = rnd.choice(("", "scholarships/{}".format(rnd.randrange(40)), "p/{}".format(rnd.randrange(15)),
                           "final-call", "application-process"))
    return "https://{}{}/{}".format(rnd.choice(("", "www.")), host, path)


def _name(rnd):
    return rnd.choice(SHAPES).format(f=rnd.choice(FIRST), l=rnd.choice(LAST), d=rnd.choice(FIELDS))


def _twin_of(rnd, base, k):
    twin = dict(base, programme_id="{}-t{}".format(base["programme_id"], k))
    kind = rnd.randrange(14)
    url = base["official_url"].rstrip("/")
    if kind == 0:  # same page with a generic or a distinguishing tail
        twin["official_url"] = "{}/{}".format(url, rnd.choice(TAILS))
    elif kind == 1:  # name gains or loses an award noun / filler / a letter
        twin["programme_name"] = rnd.choice((base["programme_name"] + " Program", base["programme_name"].replace(
            "Scholarship", "Scholarships"), "The " + base["programme_name"], base["programme_name"][:-1]))
    elif kind == 2:  # same application page on another site
        twin["official_url"] = _url(rnd)
        twin["application_url"] = base.get("application_url") or base["official_url"]
        base["application_url"] = twin["application_url"]
    elif kind == 3:  # one organiser on two sites
        twin["official_url"] = _url(rnd, host="{}-alt.org".format(k % 7))
        if not core.organiser_key(base):
            base["organizer"] = twin["organizer"] = rnd.choice(LAST) + " Foundation"
    elif kind == 4:  # two pages of one site, same organiser and deadline
        twin["official_url"] = _url(rnd, host=url.split("/")[2].replace("www.", ""))
        twin["deadline"] = base.get("deadline") or "2027-03-01"
        base["deadline"] = twin["deadline"]
        twin["programme_name"] = rnd.choice((base["programme_name"], base["programme_name"].replace(
            "Scholarship", "Fellowship Programme").replace("Award", "Prize")))
        if not core.organiser_key(base):
            base["organizer"] = twin["organizer"] = rnd.choice(LAST) + " Foundation"
    elif kind == 5:  # a level word apart
        twin["programme_name"] = base["programme_name"].replace("Scholarship", "Diploma Scholarship", 1)
    elif kind == 6:  # homepage row applying at the other row's page
        twin["official_url"] = "https://{}/".format(url.split("/")[2])
        twin["application_url"] = base["official_url"]
    elif kind == 7:  # a hub-discovered copy
        twin["programme_id"] = "scholarship-hub-{}-{}".format(k, rnd.randrange(999))
        twin["programme_name"] = " ".join(base["programme_name"].split()[:3])
        twin["official_url"] = "{}/{}".format(url, rnd.choice(("guide", "", "apply")))
    elif kind == 8:  # another row of the same listing, or of another listing at one list page
        twin["listing_id"] = rnd.choice((base.get("listing_id") or "list-a", "list-b", None))
    elif kind == 9:  # different organiser stated
        twin["organizer"] = rnd.choice(LAST) + " Trust"
    elif kind == 10:  # different deadline
        twin["deadline"] = "2027-0{}-15".format(rnd.randrange(1, 9))
    elif kind == 11:  # one name written another way: its bracketed acronym or a year added, on any site
        words = base["programme_name"].split()
        twin["programme_name"] = rnd.choice(("{} ({})".format(base["programme_name"], "".join(w[0] for w in words)),
                                             "{} 2027".format(base["programme_name"])))
        twin["official_url"] = rnd.choice((_url(rnd), "{}/{}".format(url, rnd.choice(TAILS))))
        if not core.organiser_key(base):
            base["organizer"] = twin["organizer"] = rnd.choice(LAST) + " Foundation"
    elif kind == 12:  # the organiser's name leads one name; or an organiser name extends the other's, one site
        org = core.organiser_key(base) and base["organizer"] or rnd.choice(LAST) + " Foundation"
        base["organizer"] = org
        if rnd.random() < 0.5:
            twin["organizer"] = org
            twin["programme_name"] = "{} {}".format(org, base["programme_name"])
        else:
            twin["organizer"] = "{} of {}".format(org, rnd.choice(FIELDS))
            twin["official_url"] = _url(rnd, host=url.split("/")[2].replace("www.", ""))
    else:  # same everything
        pass
    return twin


def random_rows(seed: int, n: int = 600) -> List[Dict]:
    rnd = random.Random(seed)
    rows = []
    for k in range(n // 2):
        host = rnd.choice(HOSTS)
        r = {"record_type": "programme", "category": rnd.choice(("scholarship", "scholarship", "fellowship")),
             "programme_id": "scholarship-{}".format(k), "programme_name": _name(rnd),
             "organizer": rnd.choice((None, host, "not stated", rnd.choice(LAST) + " Foundation", host.split(".")[0].title())),
             "official_url": _url(rnd, host=host), "lifecycle": rnd.choice(("open", "open", "listed", "closed")),
             "deadline": rnd.choice((None, None, "2027-03-01", "2027-01-15"))}
        if rnd.random() < 0.25:
            r["application_url"] = _url(rnd, host=rnd.choice((host, "apply.example.org")),
                                        path=rnd.choice(("apply", "portal/{}".format(rnd.randrange(5)), "")))
        if rnd.random() < 0.15:
            r["listing_id"] = rnd.choice(("list-a", "list-b", "list-c"))
            r["official_url"] = rnd.choice((r["official_url"], "https://{}/opportunities".format(host)))
        if rnd.random() < 0.1:
            r["programme_id"] = "scholarship-hub-{}-{}".format(host.split(".")[0], k)
        if rnd.random() < 0.05:
            r["manually_verified"] = True
        if rnd.random() < 0.03:
            r["hidden_reason"] = rnd.choice(("duplicate_same_category", "source_removed"))
            r["duplicate_of"] = "scholarship-hub-x-1"
        rows.append(r)
    for k in range(n - len(rows)):
        rows.append(_twin_of(rnd, rnd.choice(rows), k))
    rnd.shuffle(rows)
    return rows


class RandomisedEquivalenceTest(unittest.TestCase):
    def test_planted_twins_decide_the_same(self):
        merged_any = 0
        for seed in range(2):
            rows = random_rows(seed)
            self.assertEqual(_ids(core.hub_curated_duplicates(rows)), _ids(reference_hub_curated_duplicates(rows)), seed)
            ref = copy.deepcopy(rows)
            expected = _quiet(reference_dedupe_within_category, ref, NOW)
            got = _quiet(core.dedupe_within_category, rows, NOW)
            self.assertEqual(got, expected, seed)
            self.assertEqual(rows, ref, seed)  # same hidden rows, duplicate_of targets and lifecycle
            self.assertEqual(_ids(core.hub_curated_duplicates(rows)), _ids(reference_hub_curated_duplicates(rows)), seed)
            merged_any += got
        self.assertGreater(merged_any, 100)  # the planted twins do merge


class RatioCandidatesTest(unittest.TestCase):
    def test_every_pair_reaching_the_threshold_is_a_candidate(self):
        rnd = random.Random(3)
        base = ["".join(rnd.choice("abcde ") for _ in range(rnd.randrange(1, 30))) for _ in range(40)]
        names = []
        for name in base:  # near copies: edits, swaps, repeats
            names.append(name)
            for _ in range(2):
                chars = list(name)
                for _ in range(rnd.randrange(4)):
                    op, pos = rnd.randrange(3), rnd.randrange(len(chars) + 1)
                    if op == 0:
                        chars.insert(pos, rnd.choice("abcde "))
                    elif chars and op == 1:
                        del chars[min(pos, len(chars) - 1)]
                    elif chars:
                        chars[min(pos, len(chars) - 1)] = rnd.choice("abcde ")
                names.append("".join(chars))
        names += ["", "a", "ab", "abcd", "a b c"]
        for threshold in (0.6, 0.85, 0.95):
            got = set(similar_pairs.ratio_candidates(names, threshold))
            self.assertTrue(all(i < j for i, j in got))
            for i in range(len(names)):
                for j in range(i + 1, len(names)):
                    if max(difflib.SequenceMatcher(None, names[i], names[j]).ratio(),
                           difflib.SequenceMatcher(None, names[j], names[i]).ratio()) >= threshold:
                        self.assertIn((i, j), got, (threshold, names[i], names[j]))

    def test_far_names_are_not_candidates(self):
        names = ["john smith memorial scholarship", "maria garcia endowed award in nursing",
                 "john smith memorial scholarships"]
        self.assertEqual(set(similar_pairs.ratio_candidates(names, 0.85)), {(0, 2)})


def portal_shaped_rows(n_portal: int, n_other: int, seed: int = 11) -> List[Dict]:
    """Rows like a scholarship run with university portals: many listing rows on one platform host."""
    rnd = random.Random(seed)
    rows = []
    for k in range(n_portal):
        tenant = "u{}.academicworks.com".format(k % 17)
        url = "https://{}/opportunities".format(tenant) if k % 20 == 0 else "https://{}/opportunities/{}".format(tenant, k)
        rows.append({"record_type": "programme", "category": "scholarship", "programme_id": "s-portal-{}".format(k),
                     "programme_name": _name(rnd), "organizer": "University {}".format(k % 17), "official_url": url,
                     "listing_id": "portal-u{}".format(k % 17), "lifecycle": "open",
                     "deadline": rnd.choice((None, "2027-03-01"))})
    for k in range(n_other):
        host = "{}{}.org".format(rnd.choice(LAST).lower(), k % 900)
        r = {"record_type": "programme", "category": "scholarship", "programme_id": "s-{}".format(k),
             "programme_name": _name(rnd), "organizer": host.split(".")[0].title(), "official_url": _url(rnd, host=host),
             "lifecycle": "open", "deadline": rnd.choice((None, "2027-01-31"))}
        if k % 4 == 0:
            r["application_url"] = "https://{}/apply".format(host)
        rows.append(r)
    return rows


class PerformanceTest(unittest.TestCase):
    def test_eight_thousand_rows_well_under_the_ci_budget(self):
        # 8,000 rows here (18,000 in a portal run): all pairs took about 25 minutes; blocking about 2 s.
        rows = portal_shaped_rows(6500, 1500)
        start = time.perf_counter()
        _quiet(core.dedupe_within_category, rows, NOW)
        _quiet(core.hide_hub_duplicates, rows, NOW)
        self.assertLess(time.perf_counter() - start, 30)


if __name__ == "__main__":
    unittest.main()
