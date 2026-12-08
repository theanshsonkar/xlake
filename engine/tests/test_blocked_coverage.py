"""Benchmark items with no lake row get the reason their official page could not be read, and a
blocked primary falls back to a benchmark alternate URL (data, validated against aggregators)."""
import glob
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import read_state as rs  # noqa: E402
from core.seed_filters import non_page_host_reason  # noqa: E402
from pipeline import benchmark_seeds as bs  # noqa: E402
from pipeline import coverage, source_reads  # noqa: E402

TODAY = date(2026, 12, 8)
URL = "https://peacecorps.example.org/apply/"


def item(**kw):
    base = {"name": "Alpha Fellowship", "organiser": "Alpha Org", "category": "fellowships", "region": "us",
            "official_url": URL, "domain": "peacecorps.example.org", "extra_domains": [], "aliases": [],
            "opens_month": None, "closes_month": None, "cycle_basis": "unknown", "http_status": 200,
            "note": "", "shared_domain": False}
    base.update(kw)
    return base


def seed_id(it):
    return bs.make_seed(it, "fellowships")["source_id"]


def failed(it, reason, url=None, at="2026-12-08T00:00:00+00:00"):
    return {"source_id": seed_id(dict(it, official_url=url or it["official_url"])), "official_url": url or it["official_url"],
            "checked_at": at, "result": "failed", "state": "failed", "reason": reason}


def reads_with(observations):
    tmp = tempfile.TemporaryDirectory()
    name = source_reads.OBSERVATION_FILES["fellowships"]
    with open(os.path.join(tmp.name, name), "w") as handle:
        json.dump(observations, handle)
    reads = source_reads.Reads(tmp.name)
    reads._tmp = tmp
    return reads


def no_existing(cat):
    return []


class CoverageClassTests(unittest.TestCase):
    """One test per class of the no-row item."""

    def gap(self, reason):
        it = item()
        reads = reads_with([failed(it, reason)])
        with patch.object(bs, "_EXISTING", no_existing):
            out = coverage.evaluate([it], {"fellowships": []}, TODAY, reads=bs.item_reader(reads))[0]
        return out

    def test_blocked(self):
        out = self.gap("http_403")
        self.assertEqual(out["gap"], "blocked")
        self.assertIn("http_403", out["reason"])
        self.assertIn("2026-12-08", out["reason"])
        self.assertFalse(out["tracked"])

    def test_unreachable(self):
        self.assertEqual(self.gap("tls")["gap"], "unreachable")

    def test_not_found(self):
        self.assertEqual(self.gap("http_404")["gap"], "not_found")

    def test_unreadable(self):
        self.assertEqual(self.gap("empty or unparsable official response")["gap"], "unreadable")

    def test_never_read_or_ok_stays_missing(self):
        it = item()
        with patch.object(bs, "_EXISTING", no_existing):
            for obs in ([], [dict(failed(it, ""), result="non_actionable", state="needs_confirmation", reason="")],
                        [failed(it, "generated seed rejected: x")]):
                out = coverage.evaluate([it], {"fellowships": []}, TODAY, reads=bs.item_reader(reads_with(obs)))[0]
                self.assertEqual(out["gap"], "missing")

    def test_row_wins_over_read(self):
        row = {"record_type": "programme", "programme_name": "Alpha Fellowship", "official_url": URL,
               "programme_status": "closed", "is_live": False, "last_checked_at": "2026-12-01T00:00:00+00:00"}
        it = item()
        out = coverage.classify(it, [row], TODAY, serving=lambda r: False, read={"state": "blocked", "reason": "x"})
        self.assertNotEqual(out["gap"], "blocked" if not out["tracked"] else "x")
        self.assertTrue(out["tracked"])

    def test_existing_seed_covering_the_item_is_read(self):
        it = item()
        seed = {"source_id": "fellowship-alpha", "official_url": URL, "programme_name": "Alpha Fellowship"}
        obs = [{"source_id": "fellowship-alpha", "official_url": URL, "checked_at": "2026-12-08T00:00:00+00:00",
                "result": "failed", "state": "failed", "reason": "http_429"}]
        with patch.object(bs, "_EXISTING", lambda cat: [seed]):
            out = coverage.evaluate([it], {"fellowships": []}, TODAY, reads=bs.item_reader(reads_with(obs)))[0]
        self.assertEqual(out["gap"], "blocked")

    def test_counts_per_class_in_report(self):
        res = [dict(coverage.classify(item(), [], TODAY, read={"state": "blocked", "reason": "http_403",
                                                              "checked_at": "2026-12-08"}))]
        md = coverage.render_markdown(res, coverage.percentages(res))
        self.assertIn("unreachable", md)
        self.assertIn("not_found", md)
        self.assertIn("### blocked (1)", md)


class AlternateTests(unittest.TestCase):
    ALT = "https://partner.example.gov/alpha"

    def test_alternates_exclude_aggregators_assets_and_primary(self):
        it = item(alternate_urls=["https://unstop.com/x", "https://placehold.it/1", URL, "ftp://a.org/x",
                                  "https://devpost.com/y", self.ALT, "https://cdn.example.org/a.png", 5])
        self.assertEqual(bs.alternate_urls(it), [self.ALT])

    def test_benchmark_files_have_no_aggregator_alternates(self):
        for path in glob.glob(os.path.join(coverage.BENCH_DIR, "*.json")):
            data = json.load(open(path))
            for entry in data.get("items", []) if isinstance(data, dict) else data:
                for url in entry.get("alternate_urls") or []:
                    self.assertEqual(bs.alternate_urls({"official_url": "", "alternate_urls": [url]}), [url],
                                     "{}: {} is not a usable official alternate".format(entry.get("name"), url))

    def generate(self, it, obs):
        with patch.object(bs, "_EXISTING", no_existing):
            return bs.generate([it], reads=reads_with(obs))[0]["fellowships"]

    def test_healthy_primary_is_kept(self):
        it = item(alternate_urls=[self.ALT])
        self.assertEqual(self.generate(it, [])[0]["official_url"], URL)

    def test_blocked_primary_uses_first_untried_alternate(self):
        it = item(alternate_urls=[self.ALT, "https://other.example.org/z"])
        seed = self.generate(it, [failed(it, "http_403")])[0]
        self.assertEqual(seed["official_url"], self.ALT)
        self.assertEqual(seed["alternate_for"], URL)

    def test_each_obstructed_state_switches(self):
        for reason in ("http_403", "timeout", "empty or unparsable official response"):
            it = item(alternate_urls=[self.ALT])
            self.assertEqual(self.generate(it, [failed(it, reason)])[0]["official_url"], self.ALT, reason)

    def test_not_found_primary_does_not_switch(self):
        it = item(alternate_urls=[self.ALT])
        self.assertEqual(self.generate(it, [failed(it, "http_404")])[0]["official_url"], URL)

    def test_failed_alternate_is_skipped_for_the_next(self):
        second = "https://other.example.org/z"
        it = item(alternate_urls=[self.ALT, second])
        obs = [failed(it, "http_403"), failed(it, "tls", url=self.ALT)]
        self.assertEqual(self.generate(it, obs)[0]["official_url"], second)

    def test_all_alternates_failed_keeps_primary(self):
        it = item(alternate_urls=[self.ALT])
        obs = [failed(it, "http_403"), failed(it, "tls", url=self.ALT)]
        self.assertEqual(self.generate(it, obs)[0]["official_url"], URL)

    def test_alternate_with_ok_read_is_used(self):
        it = item(alternate_urls=[self.ALT])
        ok = dict(failed(it, "", url=self.ALT), result="non_actionable", state="needs_confirmation", reason="")
        self.assertEqual(self.generate(it, [failed(it, "http_403"), ok])[0]["official_url"], self.ALT)

    def test_no_reads_means_no_switch(self):
        it = item(alternate_urls=[self.ALT])
        with patch.object(bs, "_EXISTING", no_existing):
            self.assertEqual(bs.generate([it])[0]["fellowships"][0]["official_url"], URL)


class PlaceholderHostTests(unittest.TestCase):
    def test_rejects_placeholder_cdn_and_asset_urls(self):
        for url in ("https://placehold.it/15/adff6e/000000?text=+", "https://camo.githubusercontent.com/a1cc/6874", "https://via.placeholder.com/x",
                    "https://d1.cloudfront.net/a", "https://cdn.example.org/page", "https://images.example.org/",
                    "https://example.org/logo.png", "https://i.imgur.com/a"):
            self.assertEqual(non_page_host_reason(url), "asset_host", url)

    def test_keeps_programme_pages(self):
        for url in ("https://www.chevening.org/apply", "https://thielfellowship.org/", "https://example.edu/a.html",
                    "https://www.nvidia.com/en-us/research/"):
            self.assertIsNone(non_page_host_reason(url), url)

    def test_seed_filters_and_loader_drop_them(self):
        from categories import hub_seeds
        from core.seed_filters import _merge_seed_filter_reason
        url = "https://placehold.it/15/adff6e/000000?text=+"
        self.assertEqual(_merge_seed_filter_reason("scholarships", "Swedish Institute Scholarships", url), "asset_host")
        self.assertEqual(hub_seeds._seed_filter_reason("scholarships", "Swedish Institute Scholarships", url), "asset_host")

    def test_generated_seed_file_has_none(self):
        base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "operations",
                            "generated_seeds")
        for path in glob.glob(os.path.join(base, "*.json")):
            for seed in json.load(open(path, encoding="utf-8")):
                self.assertIsNone(non_page_host_reason(seed.get("official_url")), (path, seed.get("official_url")))


if __name__ == "__main__":
    unittest.main()
