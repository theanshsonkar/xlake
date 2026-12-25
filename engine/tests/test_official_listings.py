"""Generic official listing reader: rules per fixture, failed reads, lifecycle, coverage."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import lifecycle as L  # noqa: E402
from core import listing_reader as LR  # noqa: E402
from categories import official_listings as OL  # noqa: E402
from categories import programme_core as core  # noqa: E402
from categories.scholarships import scholarships  # noqa: E402
from pipeline import coverage  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "listings")
NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
SPECS = {s["listing_id"]: s for s in OL.load_specs("scholarship") if not s.get("university_portal")}  # portals: test_university_portals
FIXTURE_OF = {"nsp-central-sector": "nsp_central.html", "nsp-centrally-sponsored": "nsp_sponsored.html",
              "nsp-state": "nsp_state.html", "haryana-har-chhatravratti": "haryana_schemes.html",
              "vidyadhan-programmes": "vidyadhan_apply.html", "mahadbt-schemes": "mahadbt_menu.html"}


def page(listing_id):
    with open(os.path.join(FIX, FIXTURE_OF[listing_id]), encoding="utf-8") as fh:
        return fh.read()


def rows_of(listing_id):
    return LR.parse_listing(page(listing_id), SPECS[listing_id], today=NOW.date())


class RulesPerFixture(unittest.TestCase):
    def test_specs_are_valid_and_cover_every_fixture(self):
        self.assertEqual(set(SPECS), set(FIXTURE_OF))
        self.assertEqual(scholarships.SCHOLARSHIP_CONFIG.listings[0]["listing_id"], "nsp-central-sector")
        for spec in SPECS.values():
            self.assertEqual(LR.validate_spec(spec), [])
        self.assertIn("fields.name is required", LR.validate_spec({"fields": {}}))

    def test_counts_per_fixture(self):
        for listing_id, (total, dated) in {"nsp-central-sector": (13, 12), "nsp-centrally-sponsored": (16, 15),
                                           "nsp-state": (6, 5), "haryana-har-chhatravratti": (14, 14),
                                           "vidyadhan-programmes": (4, 1), "mahadbt-schemes": (55, 0)}.items():
            rows = rows_of(listing_id)
            self.assertEqual((len(rows), sum(1 for r in rows if r["deadline"])), (total, dated), listing_id)
            self.assertTrue(all(r.get("organiser") for r in rows) or listing_id == "vidyadhan-programmes")
            self.assertTrue(all(len(r["text"]) <= 300 for r in rows))

    def test_central_fields(self):
        rows = {r["name"]: r for r in rows_of("nsp-central-sector")}
        nmms = rows["National Means Cum Merit Scholarship"]  # "(Merit Based Scheme)" dropped
        self.assertEqual((nmms["opens"], nmms["deadline"]), ("2026-06-01", "2026-11-15"))
        self.assertEqual(nmms["deadline_quote"], "Student Application Closed on : 15-11-2026")
        self.assertEqual(nmms["organiser"], "Department of School Education & Literacy")
        self.assertTrue(nmms["guidelines_url"].startswith("https://scholarships.gov.in/public/"))
        pragati = rows["AICTE - Pragati Scholarship Scheme For Girl Students ( Technical Degree)"]
        self.assertEqual((pragati["opens"], pragati["deadline"]), ("2026-06-01", "2026-12-31"))
        self.assertEqual(pragati["organiser"], "All India Council For Technical Education")
        # A renewal-only window is not a fresh application deadline: no date is inferred.
        nec = next(r for n, r in rows.items() if n.startswith("Financial Support To The Students Of NER"))
        self.assertIsNone(nec["deadline"])
        self.assertIsNone(nec["opens"])

    def test_commented_markup_and_not_yet_opened(self):
        rows = rows_of("nsp-centrally-sponsored")
        self.assertFalse(any(r["name"].startswith("by ") for r in rows))
        undated = [r for r in rows if not r["deadline"]]
        self.assertEqual(len(undated), 1)
        self.assertIn("NOT YET OPENED", undated[0]["text"])

    def test_scheme_link_rule_and_official_hosts(self):
        spec = dict(SPECS["nsp-central-sector"], official_hosts=["aicte-india.org"])
        spec["fields"] = dict(spec["fields"], scheme_link={"anchor_text": ["Scheme page"]})
        html = ('<div class="row mb-4 border-bottom"><h6>Alpha Scholarship</h6>'
                '<a href="https://www.aicte-india.org/alpha">Scheme page</a></div>'
                '<div class="row mb-4 border-bottom"><h6>Beta Scholarship</h6>'
                '<a href="https://unstop.com/beta">Scheme page</a></div>')
        rows = LR.parse_listing(html, spec)
        self.assertEqual(OL.official_link(spec, rows[0]["scheme_url"]), "https://www.aicte-india.org/alpha")
        self.assertIsNone(OL.official_link(spec, rows[1]["scheme_url"]))  # aggregator: never the link
        self.assertIsNone(OL.official_link(spec, "https://example.org/x"))
        rec = OL.row_record(spec, rows[1], "p", NOW, scholarships.SCHOLARSHIP_CONFIG)
        self.assertEqual(rec["official_url"], spec["official_url"])


class StatePortals(unittest.TestCase):
    def records(self, listing_id):
        run = OL.read_listings([SPECS[listing_id]], scholarships.SCHOLARSHIP_CONFIG,
                               lambda u: (page(listing_id), u), NOW, [])
        return run.records

    def test_haryana_table(self):
        recs = {r["programme_name"]: r for r in self.records("haryana-har-chhatravratti")}
        pose = recs["Promotion of Science Education (POSE) Scholarship Scheme"]
        self.assertEqual((pose["lifecycle"], pose["deadline"]), ("open", "2027-01-12"))
        self.assertEqual(pose["organizer"], "Directorate of Science & Technology, Haryana")
        self.assertEqual(pose["official_url"], "https://harchhatravratti.highereduhry.ac.in/")
        self.assertTrue(pose["guidelines_url"].endswith(".pdf"))
        merit = recs["Merit-cum-Means Scholarship"]
        self.assertEqual((merit["lifecycle"], merit["deadline"], merit["last_deadline"]),
                         ("closed", None, "2024-06-30"))

    def test_vidyadhan_blocks(self):
        rows = {r["name"]: r for r in rows_of("vidyadhan-programmes")}
        mathura = rows["Vidyadhan Mathura Scholarship for Women in STEM – UP"]
        self.assertEqual((mathura["deadline"], mathura["deadline_quote"], mathura["closed_quote"]),
                         ("2026-12-31", "31st December 2026: Application last date", None))
        goa = rows["Vidyadhan Scholarship: Goa 11th Program"]  # the year, "for" and "Program Closed" are not part of the name
        self.assertIsNone(goa["deadline"])  # exam and interview dates are never deadlines
        self.assertTrue(goa["closed_quote"].startswith("The Last date for applications"))
        spec = dict(SPECS["vidyadhan-programmes"], min_rows=1)
        run = OL.read_listings([spec], scholarships.SCHOLARSHIP_CONFIG,
                               lambda u: (page("vidyadhan-programmes"), u), NOW, [])
        rec = next(r for r in run.records if r["programme_name"] == "Vidyadhan Scholarship: Goa 11th Program")
        self.assertEqual((rec["lifecycle"], rec["programme_status"], rec["deadline"], rec["organizer"]),
                         ("closed", "closed", None, "Sarojini Damodaran Foundation"))

    def test_application_portal_only_while_the_scheme_page_says_so(self):
        spec = SPECS["mahadbt-schemes"]
        stated = "<p>{} Portal: (https://mahadbt2.maharashtra.gov.in/)</p>".format(spec["application_portal"]["quote"])

        def links(scheme_page):
            def fetch(url):
                if url == spec["official_url"]:
                    return page("mahadbt-schemes"), url
                if scheme_page is None:
                    raise RuntimeError("http_503")
                return scheme_page, url
            run = OL.read_listings([spec], scholarships.SCHOLARSHIP_CONFIG, fetch, NOW, [])
            self.assertEqual((len(run.records), run.reads[0].outcome), (55, "ok"))
            return {r.get("application_url") for r in run.records}
        self.assertEqual(links(stated), {spec["application_portal"]["url"]})
        self.assertEqual(links("<p>Applications are accepted here.</p>"), {None})
        self.assertEqual(links(None), {None})

    def test_label_names_give_the_body_the_scheme_page_names(self):
        orgs = {r["organiser"] for r in rows_of("mahadbt-schemes")}
        self.assertIn("Maharashtra Council of Agriculture Education and Research (MCAER), Government of Maharashtra", orgs)
        self.assertFalse(any("Rahuri" in o for o in orgs))

    def test_mahadbt_tabs_and_banner_date(self):
        rows = rows_of("mahadbt-schemes")
        self.assertIn("30th June 2025", page("mahadbt-schemes"))
        self.assertFalse(any(r["deadline"] or r["opens"] for r in rows))
        same = "Rajarshi Chhatrapati Shahu Maharaj Shikshan Shulkh Shishyavrutti Yojna(EBC)"
        orgs = {r["organiser"] for r in rows if r["name"] == same}
        self.assertEqual(len(orgs), 4)
        self.assertIn("MAFSU Nagpur, Government of Maharashtra", orgs)
        self.assertEqual(len(set(OL.programme_ids(SPECS["mahadbt-schemes"], rows))), 55)
        self.assertTrue(all("/SchemeData/SchemeData?str=" in r["scheme_url"] for r in rows))

    def test_tab_labels_that_do_not_pair_give_no_rows(self):
        html = page("mahadbt-schemes").replace("<li>MAFSU Nagpur</li>", "")
        self.assertEqual(LR.parse_listing(html, SPECS["mahadbt-schemes"]), [])


class SmallRules(unittest.TestCase):
    def parse(self, html, fields, **spec):
        spec = dict({"official_url": "https://x.example/", "row": {"tag": "tr"},
                     "fields": dict({"name": {"tag": "td"}}, **fields)}, **spec)
        return LR.parse_listing(html, spec, today=NOW.date())

    def test_nth_cell(self):
        html = "<tr><td>1</td><td>Alpha</td></tr><tr><td>2</td></tr>"
        self.assertEqual([r["name"] for r in self.parse(html, {"name": {"tag": "td", "nth": 2}})], ["Alpha"])

    def test_colon_is_required_unless_optional(self):
        html = "<tr><td>A</td><td>Open till 31/12/2026</td></tr>"
        rule = {"label": ["Open till"]}
        self.assertIsNone(self.parse(html, {"deadline": rule}, date_order="dmy")[0]["deadline"])
        rule["colon"] = "optional"
        self.assertEqual(self.parse(html, {"deadline": rule}, date_order="dmy")[0]["deadline"], "2026-12-31")

    def test_date_first_takes_only_the_date_right_before_the_label(self):
        rule = {"label": ["Application last date"], "date_first": True}
        row = lambda text: self.parse("<tr><td>A</td><td>%s</td></tr>" % text, {"deadline": rule})[0]["deadline"]
        self.assertEqual(row("31st December 2026: Application last date"), "2026-12-31")
        self.assertIsNone(row("31st December 2026: Results. Application last date"))
        self.assertIsNone(row("Application last date: 31st December 2026"))

    def test_closed_words_and_a_current_deadline(self):
        fields = {"closed": {"text": ["applications are over"]}}
        self.assertTrue(self.parse("<tr><td>A</td><td>Applications are over</td></tr>", fields)[0]["closed_quote"])
        self.assertIsNone(self.parse("<tr><td>A</td><td>Apply now</td></tr>", fields)[0]["closed_quote"])
        row = {"name": "A", "name_quote": "A", "text": "A", "closed_quote": "applications are over",
               "deadline": "2027-01-10", "deadline_quote": "Open till: 10-01-2027"}
        rec = OL.row_record(SPECS["nsp-state"], row, "p", NOW, scholarships.SCHOLARSHIP_CONFIG)
        self.assertEqual(rec["lifecycle"], "open")

    def test_name_drop_pattern_is_end_only(self):
        rows = self.parse("<tr><td>Class of 2026 Award</td></tr><tr><td>Award 2026</td></tr>", {},
                          name_drop_pattern=r"\s*20\d\d")
        self.assertEqual([r["name"] for r in rows], ["Class of 2026 Award", "Award"])


class JudgeRead(unittest.TestCase):
    spec = {"min_rows": 10, "max_drop": 0.5}

    def test_failed_reads(self):
        self.assertEqual(LR.judge_read(0, None, {}), (False, "zero_rows"))
        self.assertEqual(LR.judge_read(5, None, self.spec), (False, "too_few_rows"))
        self.assertEqual(LR.judge_read(14, 31, self.spec), (False, "sharp_drop"))

    def test_good_reads(self):
        self.assertEqual(LR.judge_read(31, None, self.spec), (True, "ok"))
        self.assertEqual(LR.judge_read(16, 31, self.spec), (True, "ok"))


class RowRecords(unittest.TestCase):
    def records(self, listing_id="nsp-central-sector"):
        run = OL.read_listings([SPECS[listing_id]], scholarships.SCHOLARSHIP_CONFIG,
                               lambda u: (page(listing_id), u), NOW, [])
        return {r["programme_name"]: r for r in run.records}, run

    def test_states_and_evidence(self):
        recs, run = self.records()
        self.assertEqual(run.reads[0].counts, {"open": 10, "closed": 2, "listed": 1})
        nmms = recs["National Means Cum Merit Scholarship"]
        self.assertEqual((nmms["lifecycle"], nmms["programme_status"], nmms["deadline"], nmms["last_deadline"]),
                         ("closed", "closed", None, "2026-11-15"))
        pragati = recs["AICTE - Pragati Scholarship Scheme For Girl Students ( Technical Degree)"]
        self.assertEqual((pragati["lifecycle"], pragati["deadline"], pragati["opening_date"]),
                         ("open", "2026-12-31", "2026-06-01"))
        self.assertEqual(pragati["official_evidence"]["deadline"],
                         {"quote": "Student Application Open till : 31-12-2026",
                          "url": "https://scholarships.gov.in/All-Scholarships"})
        self.assertEqual(pragati["programme_id"],
                         "scholarship-nsp-aicte-pragati-scholarship-scheme-for-girl-students-technical-degree")
        self.assertEqual(pragati["listing_id"], "nsp-central-sector")
        nec = next(r for n, r in recs.items() if n.startswith("Financial Support To The Students Of NER"))
        self.assertEqual(nec["lifecycle"], "listed")  # the listing read found it; no deadline stated
        for rec in recs.values():
            self.assertNotIn("#", rec["programme_id"] + rec["official_url"])
            self.assertTrue(all(e["url"] == rec["listing_url"] and len(e["quote"]) <= 300
                                for e in rec["official_evidence"].values()))
            self.assertLessEqual(len(rec.get("summary") or ""), 300)

    def test_future_opening_is_upcoming(self):
        spec = SPECS["nsp-central-sector"]
        row = {"name": "X Scholarship", "name_quote": "X Scholarship", "text": "X", "organiser": "M",
               "opens": "2027-01-10", "opens_quote": "Scheme Open from : 10-01-2027",
               "deadline": "2027-02-10", "deadline_quote": "Student Application Open till : 10-02-2027"}
        rec = OL.row_record(spec, row, "scholarship-nsp-x", NOW, scholarships.SCHOLARSHIP_CONFIG)
        self.assertEqual(L.infer(rec, NOW.date()), L.UPCOMING)

    def test_ids_are_stable_and_unique(self):
        spec = SPECS["nsp-state"]
        rows = [{"name": "Same Scheme", "organiser": "State of A"}, {"name": "Same Scheme", "organiser": "State of B"},
                {"name": "Other", "organiser": None}]
        self.assertEqual(OL.programme_ids(spec, rows), [
            "scholarship-nsp-state-same-scheme-state-of-a", "scholarship-nsp-state-same-scheme-state-of-b",
            "scholarship-nsp-state-other"])


class CollectRuns(unittest.TestCase):
    """Each listing read goes through programme_core.collect: merge, lifecycle, failure rules."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        d = self.td.name
        self.lake = os.path.join(d, "lake.json")
        self.cfg = core.ProgrammeConfig(
            category="scholarship", opportunity_type="scholarship", source_registry=(),
            observations_path=os.path.join(d, "obs.json"), verifications_path=os.path.join(d, "ver.json"),
            needs_confirmation_floor=True, next_cycle=True, listings=(SPECS["nsp-central-sector"],))
        self.env = mock.patch.dict(os.environ, {"XLAKE_GENERATED_SEEDS_DIR": d})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    def run_with(self, fetch, when=NOW):
        out = io.StringIO()
        with redirect_stdout(out):
            core.collect(self.cfg, fetch=fetch, checked_at=when, lake_path=self.lake,
                         recheck_fetch=lambda u: (200, u, "", None))
        with open(self.lake) as fh:
            return {r["programme_id"]: r for r in json.load(fh)}, out.getvalue()

    def good(self, url):
        return page("nsp-central-sector"), url

    def test_first_read_merges_with_lifecycle(self):
        rows, log = self.run_with(self.good)
        self.assertEqual(len(rows), 13)
        self.assertIn("listing=nsp-central-sector outcome=ok reason=ok rows=13", log)
        states = sorted(L.infer(r) for r in rows.values())
        self.assertEqual(states.count("open"), 10)
        self.assertTrue(all(r.get("lifecycle_at") for r in rows.values()))
        # Two rows of one listing never dedupe into each other (same URL, near-identical names).
        self.assertFalse([r for r in rows.values() if r.get("hidden_reason")])

    def assert_unchanged(self, before, fetch, expect):
        later = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        after, log = self.run_with(fetch, later)
        self.assertIn(expect, log)
        self.assertEqual(before, after)

    def test_failed_zero_row_and_sharp_drop_reads_change_nothing(self):
        before, _ = self.run_with(self.good)

        def boom(url):
            raise RuntimeError("TimeoutError: timed out")
        self.assert_unchanged(before, boom, "outcome=failed reason=timeout")
        self.assert_unchanged(before, lambda u: ("<html><body>maintenance</body></html>", u),
                              "outcome=failed reason=zero_rows rows=0")
        html = page("nsp-central-sector")
        cut = html.index('<div class="accordion-item">', html.index("Ministry of Home Affairs"))
        self.assert_unchanged(before, lambda u: (html[:cut], u), "reason=too_few_rows")
        spec = dict(SPECS["nsp-central-sector"], min_rows=1)
        self.cfg = core.ProgrammeConfig(**dict(self.cfg.__dict__, listings=(spec,)))
        self.assert_unchanged(before, lambda u: (html[:cut], u), "outcome=failed reason=sharp_drop rows=2 last_good=13")

    def test_blocked_read_labels_only(self):
        before, _ = self.run_with(self.good)

        def forbidden(url):
            raise RuntimeError("http_403")
        after, log = self.run_with(forbidden, datetime(2026, 12, 8, 12, tzinfo=timezone.utc))
        self.assertIn("outcome=blocked reason=http_403", log)
        for pid, row in after.items():
            self.assertEqual(row["read_blocked"], "http_403")
            self.assertEqual({k: v for k, v in row.items() if k != "read_blocked"}, before[pid])
        cleared, _ = self.run_with(self.good, datetime(2026, 12, 9, 12, tzinfo=timezone.utc))
        self.assertFalse(any("read_blocked" in r for r in cleared.values()))

    def test_good_read_withdraws_missing_row_and_restores_it(self):
        before, _ = self.run_with(self.good)
        html = page("nsp-central-sector")
        start = html.index("AICTE - Swanath Scholarship Scheme (Technical Diploma)")
        block = html.rindex('<div class="row mb-4', 0, start)
        end = html.index('<div class="row mb-4', start)
        pid = "scholarship-nsp-aicte-swanath-scholarship-scheme-technical-diploma"
        self.assertEqual(before[pid]["lifecycle"], "open")
        after, log = self.run_with(lambda u: (html[:block] + html[end:], u), datetime(2026, 12, 8, 12, tzinfo=timezone.utc))
        self.assertIn("withdrawn=1", log)
        self.assertEqual((after[pid]["lifecycle"], after[pid]["hidden_reason"]), ("closed", "source_removed"))
        self.assertEqual(after[pid]["lifecycle_reason"], "source_removed")
        back, log = self.run_with(self.good, datetime(2026, 12, 9, 12, tzinfo=timezone.utc))
        self.assertIn("returned=1", log)
        self.assertEqual((back[pid]["lifecycle"], back[pid]["hidden_reason"]), ("open", None))
        self.assertEqual(back[pid]["last_checked_at"], "2026-12-09T12:00:00+00:00")

    def test_seed_read_of_the_listing_url_never_closes_listing_rows(self):
        self.run_with(self.good)
        lake = core.shards.read_rows(self.lake)
        obs = [{"official_url": "https://scholarships.gov.in/All-Scholarships", "programme_id": "other-seed",
                "state": "closed", "result": "non_actionable", "official_evidence": {}}]
        merged = core.merge_programmes([], obs, self.lake, os.path.join(self.td.name, "o2.json"),
                                       "2026-12-08T00:00:00+00:00")
        self.assertEqual([L.infer(r) for r in merged], [L.infer(r) for r in lake])

    def test_retire_orphans_leaves_listing_rows_alone(self):
        rows, _ = self.run_with(self.good)
        out = core.retire_orphans("scholarship", ["https://other.org/"], list(rows.values()), "2026-12-08T00:00:00+00:00")
        self.assertFalse(any(r.get("hidden_reason") for r in out))


class BenchmarkCoverage(unittest.TestCase):
    def test_india_nsp_items_match_listing_rows(self):
        records = []
        for listing_id in (i for i in FIXTURE_OF if i.startswith("nsp-")):
            spec = dict(SPECS[listing_id], min_rows=1)  # fixtures are trimmed pages
            run = OL.read_listings([spec], scholarships.SCHOLARSHIP_CONFIG,
                                   lambda u, i=listing_id: (page(i), u), NOW, [])
            self.assertEqual(run.reads[0].outcome, "ok")
            records += run.records
        items = {i["name"]: i for i in coverage.load_benchmarks(region="india")}

        def names(item):
            return {r["programme_name"] for r in coverage.match(items[item], records)}
        expect = {
            "National Means-cum-Merit Scholarship": "National Means Cum Merit Scholarship",
            "Pragati Scholarship for Girls (Technical Education)": "AICTE - Pragati Scholarship Scheme For Girl Students ( Technical Degree)",
            "Saksham Scholarship for Specially Abled": "AICTE - Saksham Scholarship Scheme For Specially Abled Student ( Technical Degree)",
            "Swanath Scholarship": "AICTE - Swanath Scholarship Scheme (Technical Diploma)",
            "Prime Minister's Special Scholarship Scheme J&K and Ladakh": "PM USP Special Scholarship Scheme For Jammu Kashmir And Ladakh",
            "Post Matric Scholarship for SC Students": "Post Matric Scholarship For SC Students - Delhi",
            "Post Matric Scholarship for ST Students": "Post Matric Scholarship To ST Students - Assam",
            "PM YASASVI (OBC/EBC/DNT)": "PM YASASVI Post Matric Scholarship Scheme For OBC EBC And DNT - Delhi",
            "Scholarship for Children of Beedi/Cine/Mine Workers":
                "Financial Assistance For Education To The Wards Of Beedi/Cine/Iomc/Lsdm- Post Matric",
        }
        for item, row_name in expect.items():
            self.assertIn(row_name, names(item), item)
        # A portal domain needs the whole name: OBC or SC rows never stand in for minorities or ST.
        self.assertEqual(names("Post Matric Scholarship for Minorities"), set())
        self.assertFalse(any("OBC" in n or " SC " in n for n in names("Post Matric Scholarship for ST Students")))
        served = coverage.classify(items["Post Matric Scholarship for SC Students"], records, NOW.date(),
                                   serving=lambda r: L.infer(r, NOW.date()) == "open")
        self.assertEqual(served["gap"], "served")


if __name__ == "__main__":
    unittest.main()
