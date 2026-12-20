import json
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import featured as fe  # noqa: E402
from core import org_logo  # noqa: E402
from pipeline import ref_featured as rf  # noqa: E402
from pipeline import ref_index as ri  # noqa: E402
from tests.test_reference_doc import prog  # noqa: E402

TODAY = "2026-12-20"


def cand(slug, **kw):
    base = dict(slug=slug, famous=False, status=fe.OPEN, logo=False, tech=False, funding=0, organisers=("org:" + slug,),
                region="world")
    if "organiser" in kw:
        kw["organisers"] = ("org:" + kw.pop("organiser"),)
    base.update(kw)
    return fe.Candidate(**base)


def slugs(cs):
    return [c.slug for c in cs]


class ScoreTest(unittest.TestCase):
    def test_famous_first_whatever_else(self):
        got = fe.select([cand("a", status=fe.OPEN, logo=True, tech=True, funding=4),
                         cand("b", famous=True, status=fe.LISTED)])
        self.assertEqual(slugs(got), ["b", "a"])

    def test_open_to_students_before_experienced_only_whatever_its_fame(self):
        got = fe.select([cand("exp", experienced=True, famous=True, logo=True, tech=True, funding=4),
                         cand("plain", status=fe.LISTED)])
        self.assertEqual(slugs(got), ["plain", "exp"])
        got = fe.select([cand("e2", experienced=True), cand("e1", experienced=True, famous=True)])
        self.assertEqual(slugs(got), ["e1", "e2"])  # among experienced-only ones the usual order holds

    def test_status_order_open_closing_soon_upcoming_listed(self):
        got = fe.select([cand("l", status=fe.LISTED), cand("u", status=fe.UPCOMING),
                         cand("s", status=fe.CLOSING_SOON), cand("o", status=fe.OPEN)])
        self.assertEqual(slugs(got), ["o", "s", "u", "l"])

    def test_logo_before_none(self):
        self.assertEqual(slugs(fe.select([cand("a"), cand("b", logo=True)])), ["b", "a"])

    def test_tech_before_other(self):
        self.assertEqual(slugs(fe.select([cand("a"), cand("b", tech=True)])), ["b", "a"])

    def test_higher_funding_tier_first_unstated_last(self):
        got = fe.select([cand("none"), cand("small", funding=1), cand("big", funding=4)])
        self.assertEqual(slugs(got), ["big", "small", "none"])

    def test_term_order_logo_over_tech_over_funding(self):
        got = fe.select([cand("f", funding=4), cand("t", tech=True), cand("l", logo=True)])
        self.assertEqual(slugs(got), ["l", "t", "f"])

    def test_ties_by_slug_and_deterministic(self):
        cs = [cand(s) for s in "edcba"]
        first = slugs(fe.select(cs))
        random.Random(1).shuffle(cs)
        self.assertEqual(first, ["a", "b", "c", "d", "e"])
        self.assertEqual(slugs(fe.select(cs)), first)


class StatusTest(unittest.TestCase):
    def test_open_and_closing_soon(self):
        self.assertEqual(fe.status_rank("open", None, False, TODAY), fe.OPEN)
        self.assertEqual(fe.status_rank("open", "2027-01-03", False, TODAY), fe.CLOSING_SOON)  # 14 days
        self.assertEqual(fe.status_rank("open", "2027-01-04", False, TODAY), fe.OPEN)
        self.assertEqual(fe.status_rank("open", TODAY, False, TODAY), fe.CLOSING_SOON)

    def test_predicted_deadline_is_never_closing_soon(self):
        self.assertEqual(fe.status_rank("open", "2026-12-25", True, TODAY), fe.OPEN)

    def test_upcoming_and_listed(self):
        self.assertEqual(fe.status_rank("upcoming", None, False, TODAY), fe.UPCOMING)
        self.assertEqual(fe.status_rank("listed", None, False, TODAY), fe.LISTED)

    def test_closed_and_recheck_due_never(self):
        for s in ("closed", "recheck_due", "withdrawn", None):
            self.assertIsNone(fe.status_rank(s, None, False, TODAY))

    def test_institution_only(self):
        self.assertTrue(fe.institution_only("institution_students"))
        self.assertTrue(fe.institution_only("institution_entrants"))
        self.assertFalse(fe.institution_only("open"))
        self.assertFalse(fe.institution_only(None))


class FundingTest(unittest.TestCase):
    def test_tiers_per_currency(self):
        self.assertEqual(fe.funding_tier(None, None), 0)
        self.assertEqual(fe.funding_tier(0, "USD"), 0)
        self.assertEqual(fe.funding_tier(True, "USD"), 0)
        self.assertEqual(fe.funding_tier(1_000, "USD"), 1)
        self.assertEqual(fe.funding_tier(5_000, "USD"), 2)
        self.assertEqual(fe.funding_tier(30_000, "EUR"), 3)
        self.assertEqual(fe.funding_tier(150_000, "GBP"), 4)
        # rupee bands are their own, not a converted dollar figure
        self.assertEqual(fe.funding_tier(50_000, "INR"), 1)
        self.assertEqual(fe.funding_tier(1_200_000, "INR"), 3)
        # a currency with no bands counts as stated only
        self.assertEqual(fe.funding_tier(10_000_000, "JPY"), 1)


class VarietyTest(unittest.TestCase):
    def test_at_most_three_per_organiser(self):
        got = fe.select([cand("a%d" % i, organiser="acme") for i in range(5)] + [cand("z", organiser="other")])
        self.assertEqual(slugs(got), ["a0", "a1", "a2", "z"])

    def test_organiser_counted_by_name_and_by_site(self):
        keys = fe.organiser_keys("AISES", "www.aises.org")
        self.assertEqual(keys, ("org:aises", "site:aises.org"))
        self.assertEqual(fe.organiser_keys(None, "foo.github.io"), ("site:foo.github.io",))
        cs = [cand("a%d" % i, organisers=fe.organiser_keys("Name %d" % i, "x.aises.org")) for i in range(5)]
        self.assertEqual(slugs(fe.select(cs)), ["a0", "a1", "a2"])

    def test_one_programme_per_name(self):
        got = fe.select([cand("lfx-1", name=fe.name_key("LFX Mentorship"), famous=True),
                         cand("lfx-2", name=fe.name_key("LFX mentorship."), famous=True), cand("z", name="z")])
        self.assertEqual(slugs(got), ["lfx-1", "z"])

    def test_organiser_cap_holds_even_when_short(self):
        got = fe.select([cand("a%d" % i, organiser="acme") for i in range(5)], limit=4)
        self.assertEqual(len(got), 3)

    def test_region_cap_while_others_have_candidates(self):
        cs = [cand("us%d" % i, region="US", famous=True) for i in range(6)] + [cand("in%d" % i, region="IN")
                                                                              for i in range(3)]
        got = fe.select(cs, limit=4)
        self.assertEqual(sorted(c.region for c in got), ["IN", "IN", "US", "US"])

    def test_region_cap_lifts_when_no_other_region_left(self):
        cs = [cand("us%d" % i, region="US") for i in range(6)] + [cand("in0", region="IN")]
        got = fe.select(cs, limit=4)
        self.assertEqual(sorted(c.region for c in got), ["IN", "US", "US", "US"])
        self.assertEqual(slugs(got), ["in0", "us0", "us1", "us2"])  # score order, not fill order

    def test_field_cap_while_others_have_candidates(self):
        cs = [cand("t%d" % i, tech=True) for i in range(10)] + [cand("o%d" % i) for i in range(10)]
        got = fe.select(cs, limit=10)
        self.assertEqual(sum(1 for c in got if c.tech), 7)  # MAX_FIELD_SHARE of 10
        self.assertEqual(slugs(got)[:7], ["t%d" % i for i in range(7)])

    def test_limit(self):
        self.assertEqual(len(fe.select([cand("x%03d" % i) for i in range(400)])), fe.LIMIT)


def entry(slug, **kw):
    e = {"slug": slug, "id": "programme:" + slug, "title": slug.title(), "org": "Org " + slug, "logo": None,
         "state": "open", "predicted": False, "last_confirmed": "2026-12-19", "deadline": None, "opens": None,
         "country": None, "level": [], "indexable": True, "lastmod": "2026-12-19", "withheld": False,
         "tech": False, "audience": "student", "experience_required": None}
    e.update(kw)
    return e


class ChooseTest(unittest.TestCase):
    def choose(self, es, rows=None, served=None, famous=()):
        rows = rows or {e["id"]: prog(programme_id=e["slug"]) for e in es}
        served = set(rows) if served is None else served
        st = rf.Stats()
        return rf.choose(es, rows, served, set(famous), TODAY, st=st), st

    def test_entry_is_the_index_entry_plus_rank_and_famous(self):
        es = [entry("b"), entry("a")]
        got, st = self.choose(es, famous={"programme:b"})
        self.assertEqual([g["slug"] for g in got], ["b", "a"])
        self.assertEqual(got[0], dict(es[0], featured_rank=1, famous=True))
        self.assertEqual(got[1], dict(es[1], featured_rank=2, famous=False))
        self.assertEqual((st.candidates, st.chosen, st.famous), (2, 2, 1))
        self.assertIn("featured fellowships: candidates=2 chosen=2 famous=1 with_logo=0 experienced=0 "
                      "by_region=US:0,IN:0,world:2",
                      st.line("fellowships"))

    def test_never_closed_recheck_due_withheld_unlinkable_or_unserved(self):
        es = [entry("ok"), entry("closed", state="closed"), entry("stale", state="listed", last_confirmed="2026-11-01"),
              entry("held", withheld=True), entry("noindex", indexable=False), entry("unserved")]
        rows = {e["id"]: prog(programme_id=e["slug"]) for e in es}
        got, _ = self.choose(es, rows, served=set(rows) - {"programme:unserved"})
        self.assertEqual([g["slug"] for g in got], ["ok"])

    def test_listed_recently_confirmed_is_a_candidate(self):
        got, _ = self.choose([entry("l", state="listed", last_confirmed="2026-12-15")])
        self.assertEqual([g["slug"] for g in got], ["l"])

    def test_experienced_only_ranks_after_open_ones_by_the_apis_rule(self):
        # audience experienced, or an experience_required sentence (the API: audience = 'experienced' OR
        # experience_required IS NOT NULL), as the served row carries them (rowshape.to_standard)
        es = [entry("senior"), entry("fresh")]
        rows = {"programme:senior": prog(programme_id="senior",
                                         eligibility="Applicants must have at least 5 years of professional experience."),
                "programme:fresh": prog(programme_id="fresh", eligibility="Open to all undergraduates.")}
        got, st = self.choose(es, rows, famous={"programme:senior"})
        self.assertEqual([g["slug"] for g in got], ["fresh", "senior"])
        self.assertEqual(st.experienced, 1)
        self.assertIn(" experienced=1 ", st.line("grants"))

    def test_new_experienced_only_statements_rank_after_open_ones(self):
        # owner rule 2026-12-20: working journalists / mid-career / a doctorate held rank last, even when famous
        es = [entry("ksj"), entry("phd"), entry("fresh")]
        rows = {"programme:ksj": prog(programme_id="ksj", eligibility="Be full-time journalists, whether on staff or freelance."),
                "programme:phd": prog(programme_id="phd", eligibility="Applicants must hold a PhD in a relevant field."),
                "programme:fresh": prog(programme_id="fresh", eligibility="Open to all undergraduates.")}
        got, st = self.choose(es, rows, famous={"programme:ksj", "programme:phd"})
        self.assertEqual([g["slug"] for g in got][0], "fresh")
        self.assertEqual(st.experienced, 2)

    def test_ranked_last_is_the_apis_rule(self):
        from core import audience
        self.assertTrue(audience.ranked_last("experienced", None))
        self.assertTrue(audience.ranked_last("postdoc", "Applicants need 3 years of experience."))
        self.assertFalse(audience.ranked_last("student", None))
        self.assertFalse(audience.ranked_last("unknown", ""))

    def test_never_an_own_university_award(self):
        es = [entry("open"), entry("uni")]
        rows = {"programme:open": prog(programme_id="open"),
                "programme:uni": prog(programme_id="uni", scope="institution_students")}
        got, _ = self.choose(es, rows)
        self.assertEqual([g["slug"] for g in got], ["open"])

    def test_verified_logo_ranks_first_and_s2_or_aggregator_never_counts(self):
        crisp = "https://b.example.org/logo.svg"
        es = [entry("a", logo=crisp), entry("b", logo=crisp), entry("c", logo=org_logo.S2_PREFIX + "x.org"),
              entry("d", logo="https://devpost.com/logo.png")]
        rows = {"programme:a": prog(programme_id="a"),  # never checked: not verified
                "programme:b": prog(programme_id="b", host_logo={"state": "crisp", "url": crisp}),
                "programme:c": prog(programme_id="c", host_logo={"state": "crisp", "url": org_logo.S2_PREFIX + "x.org"}),
                "programme:d": prog(programme_id="d", host_logo={"state": "crisp", "url": "https://devpost.com/logo.png"})}
        got, st = self.choose(es, rows)
        self.assertEqual(got[0]["slug"], "b")
        self.assertEqual(st.with_logo, 1)

    def test_served_funding_amount_ranks(self):
        es = [entry("small"), entry("big")]
        big = prog(programme_id="big", funding="$50,000 award", funding_amount=50000, funding_currency="USD")
        big["official_evidence"]["funding"] = {"quote": "Each scholar receives $50,000.", "url": big["official_url"]}
        rows = {"programme:small": prog(programme_id="small"), "programme:big": big}
        got, _ = self.choose(es, rows)
        self.assertEqual([g["slug"] for g in got], ["big", "small"])

    def test_famous_ids_uses_the_coverage_matcher(self):
        item = {"name": "Programme Number A Fellowship", "domain": "example.org", "aliases": [],
                "extra_domains": []}
        rows = [prog(programme_id="p0", programme_name="Programme Number A Fellowship"),
                prog(programme_id="p1", programme_name="Something Else Entirely", official_url="https://other.org/")]
        self.assertEqual(rf.famous_ids("fellowships", rows, [item]), {"programme:p0"})

    def test_benchmarks_load_for_every_reference_category(self):
        for cat in ("scholarships", "fellowships", "research", "grants", "startup", "community",
                    "internship_programmes", "hackathons", "open_source"):
            self.assertTrue(rf._bench(cat), cat)


class FeaturedRowsTest(unittest.TestCase):
    def test_one_row_hash_ignores_generated_at(self):
        items = [dict(entry("a"), featured_rank=1, famous=False)]
        a = rf.rows("fellowships", items, {}, "2026-12-20T00:00:00Z")
        b = rf.rows("fellowships", items, {}, "2026-12-21T00:00:00Z")
        self.assertEqual(list(a), ["fellowships/featured"])
        v = a["fellowships/featured"]
        self.assertEqual(set(v.value), {"generated_at", "count", "entries"})
        self.assertEqual((v.value["count"], v.value["entries"]), (1, items))
        self.assertEqual(v.hash_basis, b["fellowships/featured"].hash_basis)
        self.assertNotEqual(v.value, b["fellowships/featured"].value)

    def test_split_into_parts_when_too_big_and_stale_parts_go(self):
        items = [dict(entry("s%03d" % i), featured_rank=i + 1, famous=False) for i in range(30)]
        size = len(ri._json(items[0]))
        stored = {"fellowships/featured/part/%d" % n: {"doc_hash": "x"} for n in (1, 2, 3, 4, 5, 6, 7, 8, 9)}
        st = rf.Stats()
        out = rf.rows("fellowships", items, stored, "2026-12-20T00:00:00Z", max_bytes=size * 10, st=st)
        parts = [k for k, v in out.items() if "/part/" in k and v is not None]
        self.assertGreater(len(parts), 1)
        self.assertEqual(st.parts, len(parts))
        self.assertEqual(list(out)[len(parts)], "fellowships/featured")  # parts first, then the manifest
        meta = out["fellowships/featured"].value
        self.assertEqual((meta["count"], meta["parts"]), (30, len(parts)))
        got = [e for k in parts for e in out[k].value["entries"]]
        self.assertEqual(got, items)
        for k in parts:
            self.assertLessEqual(len(ri._json(out[k].value)), size * 10)
        self.assertEqual(sorted(k for k, v in out.items() if v is None),
                         sorted("fellowships/featured/part/%d" % n for n in range(len(parts) + 1, 10)))

    def test_back_to_one_row_deletes_every_part(self):
        out = rf.rows("fellowships", [], {"fellowships/featured/part/1": {"doc_hash": "x"}}, "t")
        self.assertIsNone(out["fellowships/featured/part/1"])
        self.assertEqual(json.loads(ri._json(out["fellowships/featured"].value))["count"], 0)


if __name__ == "__main__":
    unittest.main()
