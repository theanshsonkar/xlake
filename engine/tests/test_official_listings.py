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
              "nsp-state": "nsp_state.html"}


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
                                           "nsp-state": (6, 5)}.items():
            rows = rows_of(listing_id)
            self.assertEqual((len(rows), sum(1 for r in rows if r["deadline"])), (total, dated), listing_id)
            self.assertTrue(all(r["organiser"] for r in rows))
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
        for listing_id in FIXTURE_OF:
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
