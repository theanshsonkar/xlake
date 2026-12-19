import copy
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import reference_doc as rd  # noqa: E402
from tests.liveness import lake  # noqa: E402

TODAY = date(2026, 12, 8)
HOME = "https://example.org/fellowship"


def prog(**kw):
    r = {
        "record_type": "programme", "category": "fellowship", "opportunity_type": "fellowship",
        "programme_id": "fellowship-example", "programme_name": "Example Research Fellowship 2027",
        "organizer": "Example Foundation", "official_url": HOME,
        "application_url": "https://example.org/apply",
        "programme_status": "open", "deadline": "2027-03-01", "opening_date": None,
        "eligibility": "Open to undergraduate and PhD students.",
        "funding": "$10,000 stipend", "levels": ["undergraduate", "phd"],
        "location": "not_stated", "summary": "A research fellowship for students.",
        "official_evidence": {
            "deadline": {"quote": "Applications close on March 1, 2027.", "url": HOME},
            "eligibility": {"quote": "Open to undergraduate and PhD students.", "url": HOME},
            "funding": {"quote": "Fellows receive a $10,000 stipend.", "url": HOME},
        },
        "last_checked_at": "2026-12-01T10:00:00+00:00", "first_seen": "2026-01-01T00:00:00+00:00",
        "lifecycle": "open", "lifecycle_at": "2026-01-01T00:00:00+00:00",
        "source_kind": "official", "link_quality": "ok",
    }
    r.update(kw)
    return lake(r)


def predicted_row(**kw):
    r = prog(
        programme_status="closed", deadline=None, last_deadline="2026-03-01",
        lifecycle="upcoming", lifecycle_basis="predicted",
        cycles=[{"opens": None, "deadline": "2025-03-03", "first_seen": "2025-03-01",
                 "evidence": {"quote": "Deadline: March 3, 2025", "source": "archived_official_page",
                              "url": "https://web.archive.org/web/2025id_/" + HOME, "original_url": HOME,
                              "captured_at": "2025-02-01"}},
                {"opens": None, "deadline": "2026-03-01", "first_seen": "2026-01-01"}],
        cycle_prediction={"status": "predicted", "basis": "cycle_history", "expected_opens": None,
                          "expected_deadline": "2027-03-01", "cycles_seen": 2,
                          "evidence": {"quote": "Applications close on March 1, 2026.", "url": HOME},
                          "based_on": "2026-03-01", "predicted_on": "2026-04-01",
                          "expires_after": "2027-03-01"},
        last_checked_at="2026-06-01T00:00:00+00:00")
    r["official_evidence"]["last_deadline"] = {"quote": "Applications close on March 1, 2026.", "url": HOME}
    del r["official_evidence"]["deadline"]
    r.update(kw)
    return r


class FactsTest(unittest.TestCase):
    def test_quoted_facts_with_evidence(self):
        d = rd.reference_doc(prog(), TODAY)
        self.assertEqual(d["facts"]["deadline"], {"value": "2027-03-01", "url": HOME,
                                                  "quote": "Applications close on March 1, 2027."})
        self.assertEqual(d["facts"]["funding"]["value"], "$10,000 stipend")
        self.assertEqual(d["facts"]["eligibility"]["quote"], "Open to undergraduate and PhD students.")
        self.assertEqual(d["facts"]["level"]["value"], ["undergrad", "grad"])
        self.assertEqual(d["state"], "open")
        self.assertFalse(d["predicted"])
        self.assertEqual(d["official_url"], HOME)
        self.assertEqual(d["summary"], "A research fellowship for students.")

    def test_fact_without_quote_is_omitted(self):
        r = prog()
        del r["official_evidence"]["funding"]
        self.assertNotIn("funding", rd.reference_doc(r, TODAY)["facts"])

    def test_aggregator_evidence_is_not_a_quote(self):
        r = prog()
        r["official_evidence"]["funding"]["url"] = "https://unstop.com/o/x"
        self.assertNotIn("funding", rd.reference_doc(r, TODAY)["facts"])

    def test_deadline_quote_must_state_the_date(self):
        r = prog()
        r["official_evidence"]["deadline"]["quote"] = "Apply soon."
        self.assertNotIn("deadline", rd.reference_doc(r, TODAY)["facts"])

    def test_level_only_when_the_quote_names_it(self):
        r = prog()
        r["official_evidence"]["eligibility"]["quote"] = "Open to all."
        self.assertNotIn("level", rd.reference_doc(r, TODAY)["facts"])


class CyclesAndPredictionTest(unittest.TestCase):
    def test_cycles_with_evidence(self):
        d = rd.reference_doc(predicted_row(), TODAY)
        self.assertEqual([c["deadline"] for c in d["cycles"]], ["2025-03-03", "2026-03-01"])
        old, last = d["cycles"]
        self.assertTrue(old["evidence"]["archived"])
        self.assertEqual(old["evidence"]["captured_at"], "2025-02-01")
        self.assertEqual(last["evidence"], {"quote": "Applications close on March 1, 2026.", "url": HOME})

    def test_cycle_without_a_quote_has_no_evidence(self):
        r = prog(cycles=[{"opens": None, "deadline": "2025-03-01", "first_seen": "2025-02-01"}])
        (c,) = rd.reference_doc(r, TODAY)["cycles"]
        self.assertEqual(c, {"deadline": "2025-03-01", "opens": None, "recorded_on": "2025-02-01",
                             "evidence": None})

    def test_prediction(self):
        d = rd.reference_doc(predicted_row(), TODAY)
        self.assertTrue(d["predicted"])
        self.assertEqual(d["state"], "upcoming")
        p = d["prediction"]
        self.assertEqual((p["expected_deadline"], p["basis"], p["cycles_seen"]),
                         ("2027-03-01", "cycle_history", 2))
        self.assertEqual(p["evidence"]["url"], HOME)
        self.assertNotIn("deadline", d["facts"])

    def test_predicted_row_past_its_own_deadline_reads_closed(self):
        r = predicted_row(deadline="2026-07-01")
        d = rd.reference_doc(r, TODAY)
        self.assertEqual((d["state"], d["predicted"]), ("closed", False))
        self.assertIsNotNone(d["prediction"])

    def test_no_prediction_unless_the_engine_served_one(self):
        r = prog(expected_deadline="2027-09-10", next_cycle_hint="next cycle expected around September 2027")
        self.assertIsNone(rd.reference_doc(r, TODAY)["prediction"])
        r = predicted_row()
        r["cycle_prediction"]["status"] = "expired"
        self.assertIsNone(rd.reference_doc(r, TODAY)["prediction"])

    def test_closed_programme_still_gets_a_doc(self):
        r = prog(programme_status="closed", deadline="2026-03-01", lifecycle="closed",
                 lifecycle_reason="deadline_passed")
        r["official_evidence"]["deadline"]["quote"] = "Applications close on March 1, 2026."
        d = rd.reference_doc(r, TODAY)
        self.assertEqual(d["state"], "closed")
        self.assertTrue(d["indexable"])
        self.assertEqual([c["deadline"] for c in d["cycles"]], ["2026-03-01"])

    def test_open_row_past_its_deadline_reads_closed(self):
        r = prog(deadline="2026-11-01")
        self.assertEqual(rd.reference_doc(r, TODAY)["state"], "closed")


class SlugTest(unittest.TestCase):
    def test_years_and_editions_dropped(self):
        cases = {
            "Example Research Fellowship 2027": "example-research-fellowship",
            "Reliance Foundation Scholarships 2026-27": "reliance-foundation-scholarships",
            "Swiss Government Excellence Scholarships 2027–2028": "swiss-government-excellence-scholarships",
            "Scholarship Programme (AY 2026-27)": "scholarship-programme",
            "Chappell Lougee Scholarship, Summer 2027": "chappell-lougee-scholarship",
            "Laidlaw Programme — 2027 Cohort": "laidlaw-programme",
            "Foo Award 27th Edition": "foo-award",
            "XXVII Edition of the Foo Award": "foo-award",
            "The Rhodes Scholarship": "rhodes-scholarship",
            "Pope John Paul II Scholarship": "pope-john-paul-ii-scholarship",
            "Schmidt Sciences AI2050 Fellows": "schmidt-sciences-ai2050-fellows",
            "Women’s Fund": "womens-fund",
        }
        for name, want in cases.items():
            self.assertEqual(rd.slug_base(name), want, name)

    def test_long_name_cut_at_a_word(self):
        s = rd.slug_base("Scheme " * 5 + "for the Education of Students of the Ministry of New and Renewable Energy " * 2)
        self.assertLessEqual(len(s), rd.SLUG_MAX)
        self.assertFalse(s.endswith(("-of", "-and", "-the", "-for")))

    def test_collisions_resolved_deterministically(self):
        a = prog(programme_id="a", first_seen="2025-01-01")
        b = prog(programme_id="b", organizer="Other Trust (OTR)", first_seen="2026-01-01")
        c = prog(programme_id="c", organizer="Other Trust (OTR)", first_seen="2026-02-01")
        want = {"programme:a": "example-research-fellowship",
                "programme:b": "example-research-fellowship-otr",
                "programme:c": "example-research-fellowship-otr-" + rd._id_hash("programme:c")}
        self.assertEqual(rd.slugs_for([c, b, a]), want)
        self.assertEqual(rd.slugs_for([a, b, c]), want)

    def test_withheld_row_does_not_take_the_bare_slug(self):
        dup = prog(programme_id="dup", first_seen="2024-01-01", hidden_reason="duplicate_same_category")
        main = prog(programme_id="main", first_seen="2026-01-01")
        slugs = rd.slugs_for([dup, main])
        self.assertEqual(slugs["programme:main"], "example-research-fellowship")
        self.assertNotEqual(slugs["programme:dup"], "example-research-fellowship")

    def test_hub_paths_are_reserved(self):
        slugs = rd.slugs_for([prog(programme_name="Open", organizer="Acme")])
        self.assertEqual(slugs["programme:fellowship-example"], "open-acme")

    def test_docs_for_uses_resolved_slugs(self):
        docs = rd.docs_for([prog(programme_id="a"), prog(programme_id="b", organizer="Beta Org")], TODAY)
        self.assertEqual(sorted(d["slug"] for d in docs),
                         ["example-research-fellowship", "example-research-fellowship-beta-org"])


class SlugRegistryTest(unittest.TestCase):
    def test_existing_slug_kept_on_rename(self):
        reg = {"ids": {"programme:a": "example-research-fellowship"}}
        renamed = prog(programme_id="a", programme_name="Example Global Scholars Fellowship 2028")
        self.assertEqual(rd.slugs_for([renamed], rd.registry_ids(reg)),
                         {"programme:a": "example-research-fellowship"})
        self.assertEqual(rd.docs_for([renamed], TODAY, rd.registry_ids(reg))[0]["slug"],
                         "example-research-fellowship")

    def test_new_collision_gets_suffix_and_never_moves_the_registered_row(self):
        reg = {"ids": {"programme:b": "example-research-fellowship"}}
        # a was seen first, so without the registry it would take the bare slug
        a = prog(programme_id="a", organizer="Alpha Trust", first_seen="2020-01-01")
        b = prog(programme_id="b", first_seen="2026-01-01")
        slugs = rd.slugs_for([a, b], rd.registry_ids(reg))
        self.assertEqual(slugs, {"programme:b": "example-research-fellowship",
                                 "programme:a": "example-research-fellowship-alpha-trust"})

    def test_removed_rows_slug_never_reused(self):
        reg = rd.update_registry({}, {"programme:old": "example-research-fellowship"})
        reg = rd.update_registry(reg, {})  # the row left the lake
        self.assertEqual(reg["retired"], {"example-research-fellowship": "programme:old"})
        new = prog(programme_id="new")
        slug = rd.slugs_for([new], rd.registry_ids(reg))["programme:new"]
        self.assertNotEqual(slug, "example-research-fellowship")
        self.assertEqual(slug, "example-research-fellowship-foundation")
        # and it stays reserved after the newcomer is registered
        reg = rd.update_registry(reg, {"programme:new": slug})
        self.assertEqual(reg["ids"]["programme:old"], "example-research-fellowship")
        self.assertEqual(reg["retired"], {"example-research-fellowship": "programme:old"})

    def test_returning_id_keeps_its_slug_and_leaves_retired(self):
        reg = rd.update_registry({}, {"programme:a": "x-fellowship"})
        reg = rd.update_registry(reg, {})
        reg = rd.update_registry(reg, {"programme:a": "other"})  # an assignment never changes
        self.assertEqual(reg, {"ids": {"programme:a": "x-fellowship"}, "retired": {}})

    def test_all_options_taken_counts_up(self):
        r = prog(programme_id="z")
        h = "example-research-fellowship-foundation-" + rd._id_hash("programme:z")
        reg = {"ids": {"p1": "example-research-fellowship", "p2": "example-research-fellowship-foundation",
                       "p3": h}}
        self.assertEqual(rd.slugs_for([r], rd.registry_ids(reg))["programme:z"], h + "-2")

    def test_registry_cleaned_on_read(self):
        reg = {"ids": {"programme:b": "dup", "programme:a": "dup", "programme:c": 5, "programme:d": ""}}
        self.assertEqual(rd.registry_ids(reg), {"programme:a": "dup"})
        self.assertEqual(rd.registry_ids(None), {})


class IndexEntryTest(unittest.TestCase):
    def test_quoted_dates_and_levels(self):
        row = prog()
        doc = rd.reference_doc(row, TODAY, "s")
        e = rd.index_entry(doc, row, "2026-12-08")
        self.assertEqual((e["slug"], e["state"], e["predicted"], e["deadline"], e["lastmod"]),
                         ("s", "open", False, "2027-03-01", "2026-12-08"))
        self.assertEqual(e["level"], doc["facts"]["level"]["value"])
        self.assertTrue(e["level"])
        self.assertEqual(sorted(e), sorted(["slug", "id", "title", "org", "state", "predicted", "deadline",
                                            "opens", "country", "level", "indexable", "lastmod", "logo", "tech",
                                            "withheld", "last_confirmed", "audience", "experience_required"]))
        self.assertFalse(e["withheld"])

    def test_withheld_doc_is_marked_in_the_index(self):
        # Another category owns it: the page resolves, listings leave it out (not even "not yet confirmed").
        for reason in ("duplicate_other_category", "duplicate_same_category", "source_removed"):
            row = prog(hidden_reason=reason)
            doc = rd.reference_doc(row, TODAY, "s")
            e = rd.index_entry(doc, row, None)
            self.assertEqual((e["indexable"], e["withheld"]), (False, True), reason)
        row = prog(last_checked_at="2025-01-01T00:00:00+00:00")  # stale: noindex, but not withheld
        e = rd.index_entry(rd.reference_doc(row, TODAY, "s"), row, None)
        self.assertEqual((e["indexable"], e["withheld"]), (False, False))

    def test_logo_official_carried_to_doc_and_index(self):
        logo = "https://example.org/static/logo.png"
        row = prog(logo_url=logo)
        doc = rd.reference_doc(row, TODAY, "s")
        self.assertEqual(doc["logo"], logo)
        self.assertEqual(rd.index_entry(doc, row, None)["logo"], logo)

    def test_logo_on_aggregator_host_is_dropped(self):
        row = prog(logo_url="https://d8it4huxumps7.unstop.com/logo.png")
        doc = rd.reference_doc(row, TODAY, "s")
        icon = "https://www.google.com/s2/favicons?domain=example.org&sz=128"
        self.assertEqual(doc["logo"], icon)
        self.assertEqual(rd.index_entry(doc, row, None)["logo"], icon)

    def test_no_logo_falls_back_to_site_icon(self):
        row = prog()
        doc = rd.reference_doc(row, TODAY, "s")
        self.assertIn("logo", doc)
        self.assertEqual(doc["logo"], "https://www.google.com/s2/favicons?domain=example.org&sz=128")

    def test_predicted_uses_expected_dates(self):
        row = predicted_row()
        doc = rd.reference_doc(row, TODAY, "s")
        self.assertTrue(doc["predicted"])
        e = rd.index_entry(doc, row, None)
        self.assertEqual((e["predicted"], e["deadline"]), (True, "2027-03-01"))


class GateTest(unittest.TestCase):
    def reason(self, row):
        d = rd.reference_doc(row, TODAY)
        self.assertEqual(d["indexable"], d["noindex_reason"] is None)
        return d["noindex_reason"]

    def test_good_row_is_indexable(self):
        self.assertIsNone(self.reason(prog()))

    def test_job_posting_never_indexable(self):
        r = prog(official_url="https://boards.greenhouse.io/acme/jobs/123")
        self.assertEqual(self.reason(r), "job_posting")

    def test_withheld(self):
        self.assertEqual(self.reason(prog(hidden_reason="duplicate_other_category")), "withheld")
        self.assertEqual(self.reason(prog(is_duplicate=True)), "withheld")

    def test_no_verdict(self):
        r = prog()
        for k in ("lifecycle", "lifecycle_at"):
            r.pop(k, None)
        d = rd.reference_doc(r, TODAY)
        self.assertEqual((d["noindex_reason"], d["state"]), ("no_verdict", "recheck_due"))

    def test_official_url_on_an_aggregator(self):
        self.assertEqual(self.reason(prog(official_url="https://unstop.com/o/example")), "no_official_url")

    def test_quality_gate_reason(self):
        self.assertEqual(self.reason(prog(link_quality=["link_dead"])), "link_dead")

    def test_few_quoted_facts(self):
        r = prog()
        r["official_evidence"] = {"funding": r["official_evidence"]["funding"]}
        self.assertEqual(self.reason(r), "few_quoted_facts")

    def test_level_and_eligibility_share_one_quote(self):
        r = prog()
        del r["official_evidence"]["funding"]
        r["official_evidence"]["deadline"]["quote"] = "Apply soon."
        d = rd.reference_doc(r, TODAY)
        self.assertEqual(sorted(d["facts"]), ["eligibility", "level"])
        self.assertEqual(d["noindex_reason"], "few_quoted_facts")

    def test_stale(self):
        self.assertEqual(self.reason(prog(last_checked_at="2026-09-01T00:00:00+00:00")), "stale")
        self.assertEqual(self.reason(prog(last_checked_at=None, last_seen=None)), "stale")

    def test_read_blocked(self):
        self.assertEqual(self.reason(prog(read_blocked=True)), "read_blocked")

    def test_evidence_backed_prediction_replaces_a_recent_check(self):
        r = predicted_row()
        self.assertEqual(r["last_checked_at"][:7], "2026-06")
        self.assertIsNone(self.reason(r))
        r = copy.deepcopy(r)
        r["cycle_prediction"]["evidence"]["url"] = "https://unstop.com/x"
        self.assertEqual(self.reason(r), "stale")


class NoDocTest(unittest.TestCase):
    def test_aggregator_only_row_gets_no_doc(self):
        r = prog(official_url="https://unstop.com/o/1", application_url="https://unstop.com/o/1/apply")
        self.assertIsNone(rd.reference_doc(r, TODAY))
        self.assertEqual(rd.slugs_for([r]), {})

    def test_job_row_gets_no_doc(self):
        job = lake({"platform": "greenhouse", "token": "acme", "job_id": "1", "title": "Engineer",
                    "url": "https://boards.greenhouse.io/acme/jobs/1", "is_live": True})
        self.assertIsNone(rd.reference_doc(job, TODAY))



HACK = "https://hackharvard.io/"
DEVPOST = "https://hackharvard-2027.devpost.com/"


def hack(**kw):
    """A hackathon row as a hand verification leaves it: official page quotes per fact."""
    r = {
        "record_type": "hackathon", "category": "hackathons", "opportunity_type": "hackathon",
        "hackathon_id": HACK, "title": "HackHarvard 2027", "organizer": "HackHarvard",
        "official_url": HACK, "application_url": HACK, "source": "official", "source_kind": "official",
        "start_date": "2027-02-12", "end_date": "2027-02-14", "registration_deadline": "2027-01-10",
        "deadline": "2027-01-10", "location": "Cambridge, MA", "prize": "$10,000 in prizes",
        "eligibility": "Open to undergraduate students.", "summary": "A student hackathon.",
        "official_evidence": {
            "deadline": {"quote": "Applications close January 10, 2027.", "url": HACK},
            "program_dates": {"quote": "February 12-14, 2027 \u00b7 Cambridge, MA", "url": HACK},
            "eligibility": {"quote": "HackHarvard is open to undergraduate students.", "url": HACK},
            "prizes": {"quote": "Over $10,000 in prizes.", "url": HACK},
        },
        "last_checked_at": "2026-12-01T10:00:00+00:00", "first_seen": "2026-01-01T00:00:00+00:00",
        "lifecycle": "open", "lifecycle_at": "2026-01-01T00:00:00+00:00", "link_quality": "ok",
    }
    r.update(kw)
    return lake(r)


def devpost_hack(**kw):
    """A hackathon found on Devpost: dates are the platform's source fields, not quotes."""
    fields = dict(source="devpost", source_kind="aggregator", official_url=DEVPOST, application_url=DEVPOST,
                  hackathon_id=DEVPOST, listed_on=[{"name": "devpost", "url": DEVPOST}],
                  official_evidence={"source": "devpost", "source_url": "https://devpost.com/api/hackathons",
                                     "submission_period_dates": "Jan 10, 2027"})
    fields.update(kw)
    return hack(**fields)


class CategoryDbTest(unittest.TestCase):
    def test_reference_categories_and_their_dbs(self):
        from core import shards
        from pipeline import export_d1, rowshape
        self.assertEqual(rd.CATEGORIES, ("scholarships", "fellowships", "research", "grants", "startup",
                                         "community", "internship_programmes", "hackathons", "open_source"))
        self.assertEqual(rd.CATEGORY_DB["internship_programmes"], "internships")
        self.assertEqual(rd.CATEGORY_DB["open_source"], "open_source")
        # One reference category per DB: slugs never collide in a DB's programme_ref.
        self.assertEqual(len(set(rd.CATEGORY_DB.values())), len(rd.CATEGORY_DB))
        for shard, db in rd.CATEGORY_DB.items():
            self.assertIn(shard, shards.CATEGORY_SHARDS, shard)  # has a slug registry
            # The DB the shard's page rows are served from (export_d1.route by type). Only the scopes
            # whose record type gets a doc count: open_source's contribution rows never get one.
            scopes = [(t, c) for t, c in shards.SHARD_SCOPES[shard] if t in rd.DOC_FACTS]
            self.assertEqual(len(scopes), 1, shard)
            ((rtype, cat),) = scopes
            typ = rowshape._PROGRAMME_TYPES[cat] if rtype == "programme" else rtype
            self.assertEqual(export_d1._TYPE_DB[typ], db, shard)
            self.assertIn(db, export_d1.DB_NAMES, shard)

    def test_open_source_issues_get_no_page(self):
        # The open_source shard holds programmes (pages) and single issues (API-only).
        issue = {"record_type": "contribution", "category": "open-source-contributions",
                 "opportunity_type": "open_source_contribution", "title": "Fix the parser",
                 "official_url": "https://github.com/acme/parser/issues/1", "lifecycle": "open"}
        self.assertEqual(rd.ps.record_type(issue), "contribution")
        self.assertNotIn("contribution", rd.DOC_FACTS)
        self.assertIsNone(rd.reference_doc(issue, TODAY))
        self.assertEqual(rd.slugs_for([issue]), {})


class HackathonDocTest(unittest.TestCase):
    def test_quoted_hackathon_facts(self):
        d = rd.reference_doc(hack(), TODAY)
        self.assertEqual((d["category"], d["id"], d["slug"]), ("hackathons", "hackathon:" + HACK, "hackharvard"))
        f = d["facts"]
        self.assertEqual(f["event_dates"], {"value": {"start": "2027-02-12", "end": "2027-02-14"},
                                            "quote": "February 12-14, 2027 \u00b7 Cambridge, MA", "url": HACK})
        self.assertEqual(f["prizes"], {"value": "$10,000 in prizes", "quote": "Over $10,000 in prizes.", "url": HACK})
        self.assertEqual(f["deadline"]["value"], "2027-01-10")
        self.assertEqual(f["location"]["value"], "Cambridge, MA")  # the dates line names the place
        self.assertEqual(f["eligibility"]["quote"], "HackHarvard is open to undergraduate students.")
        self.assertNotIn("funding", f)
        self.assertTrue(set(f) <= set(rd.HACKATHON_FACT_NAMES))
        self.assertTrue(d["indexable"])

    def test_no_quote_no_event_dates_or_prizes(self):
        r = hack()
        del r["official_evidence"]["program_dates"], r["official_evidence"]["prizes"]
        f = rd.reference_doc(r, TODAY)["facts"]
        self.assertNotIn("event_dates", f)
        self.assertNotIn("prizes", f)
        self.assertNotIn("location", f)

    def test_event_end_only_when_the_quote_states_it(self):
        r = hack()
        r["official_evidence"]["program_dates"]["quote"] = "Hacking starts February 12, 2027."
        self.assertEqual(rd.reference_doc(r, TODAY)["facts"]["event_dates"]["value"],
                         {"start": "2027-02-12", "end": None})
        r["official_evidence"]["program_dates"]["quote"] = "See you in Cambridge, MA soon."
        self.assertNotIn("event_dates", rd.reference_doc(r, TODAY)["facts"])

    def test_prize_quote_must_state_the_amount(self):
        r = hack()
        r["official_evidence"]["prizes"]["quote"] = "Win amazing prizes!"
        self.assertNotIn("prizes", rd.reference_doc(r, TODAY)["facts"])
        r = hack(prize=None)
        r["official_evidence"]["funding"] = {"quote": "HackHarvard is free to attend.", "url": HACK}
        self.assertNotIn("prizes", rd.reference_doc(r, TODAY)["facts"])

    def test_aggregator_evidence_is_not_a_quote(self):
        r = hack()
        for item in r["official_evidence"].values():
            item["url"] = DEVPOST
        self.assertEqual(rd.reference_doc(r, TODAY)["facts"], {})

    def test_aggregator_only_hackathon_gets_no_doc(self):
        r = devpost_hack()
        self.assertIsNone(rd.reference_doc(r, TODAY))
        self.assertEqual(rd.slugs_for([r]), {})

    def test_platform_date_fields_are_never_quoted(self):
        link = {"outcome": "confirmed", "url": HACK, "listing": DEVPOST, "checked_at": "2026-12-01T00:00:00Z",
                "quote": "HackHarvard 2027: February 12-14, 2027"}
        r = devpost_hack(official_url=HACK, source_kind="official", official_link=dict(link))
        d = rd.reference_doc(r, TODAY)
        self.assertEqual(d["official_url"], HACK)
        self.assertNotIn("deadline", d["facts"])  # Devpost's date field, not an official quote
        # The confirmed official page's own quotes are official evidence.
        self.assertEqual(d["facts"]["event_dates"]["url"], HACK)
        r["official_link"]["deadline"] = {"date": "2027-01-10", "quote": "Registration closes January 10, 2027"}
        self.assertEqual(rd.reference_doc(r, TODAY)["facts"]["deadline"],
                         {"value": "2027-01-10", "quote": "Registration closes January 10, 2027", "url": HACK})
        r["official_link"]["deadline"]["date"] = "2027-01-12"  # the page states another date
        self.assertNotIn("deadline", rd.reference_doc(r, TODAY)["facts"])

    def test_index_entry_keeps_no_deadline_without_a_registration_deadline(self):
        r = hack(deadline=None, registration_deadline=None)
        del r["official_evidence"]["deadline"]
        d = rd.reference_doc(r, TODAY)
        self.assertIn("event_dates", d["facts"])
        e = rd.index_entry(d, r, None)
        self.assertIsNone(e["deadline"])
        self.assertEqual(set(e), set(rd.index_entry(rd.reference_doc(prog(), TODAY), prog(), None)))


class MoreCategoriesTest(unittest.TestCase):
    def test_startup_community_and_internship_programmes_get_docs(self):
        for category, shard in (("startup-founder", "startup"), ("community", "community"),
                                ("internship", "internship_programmes")):
            d = rd.reference_doc(prog(category=category, opportunity_type=category), TODAY)
            self.assertEqual(d["category"], shard, category)
            self.assertIn("funding", d["facts"], category)
            self.assertTrue(d["indexable"], category)


if __name__ == "__main__":
    unittest.main()
