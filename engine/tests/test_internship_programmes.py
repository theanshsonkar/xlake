"""The internship programme category: seeds, records, verifications and serving route."""
import os
import sys
import unittest
from unittest import mock
from datetime import datetime, timezone
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as core  # noqa: E402
from categories.internship_programmes import programmes as ip  # noqa: E402
from core import aggregators, shards  # noqa: E402
from core.opportunity_text import quote_has_date  # noqa: E402
from pipeline import export_d1 as ex, sync_d1  # noqa: E402
from tests.test_sync_d1 import FakeClient  # noqa: E402

CHECKED_AT = datetime(2026, 12, 11, tzinfo=timezone.utc)
PAGE = ("<html><body><h1>Summer Placement Programme</h1>"
        "<p>Applications are accepted on a rolling basis for this official internship programme.</p>"
        "<a href='/apply'>Apply</a></body></html>")


class InternshipProgrammeCategoryTest(unittest.TestCase):
    def test_config(self):
        c = ip.INTERNSHIP_CONFIG
        self.assertEqual((c.category, c.opportunity_type), ("internship", "internship_programme"))
        self.assertTrue(c.needs_confirmation_floor)
        self.assertTrue(c.next_cycle)
        self.assertTrue(c.observations_path.endswith("internship_programmes_observations.json"))
        self.assertTrue(c.verifications_path.endswith("internship_programme_verifications.json"))

    def test_hand_seeds_are_official_programme_pages(self):
        # The title gate judges a year against the clock; production applies it to generated seeds only.
        reviewed = mock.patch.object(core, "datetime", wraps=datetime,
                                     **{"now.return_value": datetime(2027, 1, 2, tzinfo=timezone.utc)})
        ids = [s["programme_id"] for s in ip.STATIC_SOURCE_REGISTRY]
        self.assertGreaterEqual(len(ids), 6)
        self.assertEqual(len(ids), len(set(ids)))
        for seed in ip.STATIC_SOURCE_REGISTRY:
            with self.subTest(seed=seed["programme_id"]):
                self.assertEqual(set(core.REQUIRED_SEED_FIELDS) - set(seed), set())
                self.assertTrue(seed["programme_id"].startswith("internship-"))
                url = seed["official_url"]
                self.assertFalse(aggregators.is_aggregator_url(url))
                host = urlparse(url).hostname
                self.assertFalse(any(bad in host for bad in ("linkedin", "naukri", "internshala", "unstop")))
                with reviewed:
                    self.assertEqual(core.programme_title_ok(seed["programme_name"], url, "internship"), (True, "ok"))

    def test_record_category_type_and_serving_route(self):
        seed = ip.STATIC_SOURCE_REGISTRY[0]
        record, observation = ip.parse_programme(seed, PAGE, CHECKED_AT)
        self.assertIsNotNone(record)
        self.assertEqual((record["record_type"], record["category"], record["opportunity_type"]),
                         ("programme", "internship", "internship_programme"))
        self.assertEqual(shards.shard_of(record), "internship_programmes")
        std = ex.to_standard(record)
        self.assertEqual(std["type"], "internship")
        self.assertEqual(std["id"], "programme:" + seed["programme_id"])

    def test_a_found_page_with_several_lengths_shows_none(self):
        seed = dict(ip.STATIC_SOURCE_REGISTRY[0], fact_policy="strong")
        for rounds, want in (("<p>The programme lasts 8 weeks.</p>", "8 weeks"),
                             ("<p>The spring programme lasts 12 weeks.</p><p>The summer programme lasts 8 weeks.</p>", None)):
            record, _ = ip.parse_programme(seed, PAGE.replace("<a href", rounds + "<a href"), CHECKED_AT)
            self.assertEqual(record.get("duration"), want, rounds)

    def test_hand_verifications_are_valid_and_quote_backed(self):
        records = ip.load_verifications()
        self.assertTrue(records)
        for rec in records:
            with self.subTest(rec=rec["programme_id"]):
                self.assertIn(rec["programme_id"], ip.SOURCE_BY_ID)
                self.assertEqual(core.validate_verification(rec), (True, ""))
                for entry in rec["official_evidence"].values():
                    self.assertLessEqual(len(entry["quote"]), 300)
                    self.assertEqual(urlparse(entry["url"]).hostname,
                                     urlparse(ip.SOURCE_BY_ID[rec["programme_id"]]["official_url"]).hostname)
                for field in ("deadline", "opening_date"):  # a checked date stands in its own quote
                    if rec.get(field):
                        self.assertTrue(quote_has_date(rec["official_evidence"][field]["quote"], rec[field]))

    def test_facts_only_records_are_not_served_without_a_read(self):
        facts_only = [rec for rec in ip.load_verifications() if not rec.get("programme_status")]
        rows = ip.apply_verifications([], facts_only, CHECKED_AT)
        self.assertTrue(rows)
        self.assertEqual({k: v for k, v in ex.route(rows).items() if v}, {})


class InternshipProgrammeSyncTest(unittest.TestCase):
    """The shard is a guest in the internships DB: it writes only its own rows."""

    def row(self, seed):
        record, _ = ip.parse_programme(seed, PAGE, CHECKED_AT)
        record.update(programme_status="open", is_live=True, lifecycle="open",
                      last_checked_at=CHECKED_AT.isoformat())
        return record

    def test_rows_sync_into_internships_db_under_own_src(self):
        rows = [self.row(s) for s in ip.STATIC_SOURCE_REGISTRY[:2]]
        routed = ex.route(rows)
        self.assertEqual(len(routed["internships"]), 2)
        client = FakeClient()
        st = sync_d1.sync("internship_programmes", client, rows=rows, now=CHECKED_AT, log=lambda *_: None)
        self.assertEqual(st.c["inserted"], len(routed["internships"]))
        self.assertEqual(st.meters["internships"].key, "d1:internship_programmes:internships")
        got = client.q("xlake-internships", "SELECT id, src, type FROM opportunities ORDER BY id")
        self.assertTrue(all(src == "internship_programmes" and typ == "internship" for _, src, typ in got))
        self.assertTrue(all(i.startswith("programme:internship-") for i, _, _ in got))


if __name__ == "__main__":
    unittest.main()
