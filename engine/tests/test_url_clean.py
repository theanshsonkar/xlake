"""Trailing markdown/punctuation junk on extracted URLs: the shared cleaner and every place that uses it."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as core
from categories.fellowships import fellowships
from categories.hub_seeds import _normalise_url, merge_generated_seeds
from categories.research import harvest
from core import page_subject, serving_quality
from core.seed_filters import heal_seed_urls
from core.url_clean import clean_url, find_urls, is_clean_url
from pipeline import source_reads

JUNK = {
    "https://build.a16z.com/fellowships/fde)**": "https://build.a16z.com/fellowships/fde",
    "https://hai.stanford.edu/research/fellowship-programs)**": "https://hai.stanford.edu/research/fellowship-programs",
    "https://www.nvidia.com/en-us/research/graduate-fellowships/)|": "https://www.nvidia.com/en-us/research/graduate-fellowships/",
    "https://onlineportal.iitrpr.ac.in/sia-21)[": "https://onlineportal.iitrpr.ac.in/sia-21",
    "https://dev.to/)**": "https://dev.to/",
    "https://x.org/a].": "https://x.org/a",
    "https://x.org/a\"": "https://x.org/a",
    "https://x.org/a>,": "https://x.org/a",
    "https://x.org/a.": "https://x.org/a",
    "https://x.org/a**": "https://x.org/a",
}
BALANCED = [
    "https://en.wikipedia.org/wiki/Summer_of_Code_(program)",
    "https://x.org/event-(virtual)",
    "https://x.org/a[1]",
    "https://x.org/fellowships/",
]


class CleanUrlTests(unittest.TestCase):
    def test_trailing_junk_is_stripped(self):
        for raw, expected in JUNK.items():
            self.assertEqual(clean_url(raw), expected, raw)

    def test_balanced_brackets_are_kept(self):
        for url in BALANCED:
            self.assertEqual(clean_url(url), url)
            self.assertTrue(is_clean_url(url))

    def test_balanced_bracket_then_junk(self):
        self.assertEqual(clean_url("https://en.wikipedia.org/wiki/Foo_(bar))**"), "https://en.wikipedia.org/wiki/Foo_(bar)")
        self.assertEqual(clean_url("https://en.wikipedia.org/wiki/Foo_(bar)."), "https://en.wikipedia.org/wiki/Foo_(bar)")

    def test_non_strings_and_empty(self):
        self.assertEqual(clean_url(None), "")
        self.assertEqual(clean_url(")**"), "")
        self.assertFalse(is_clean_url("https://x.org/a)**"))

    def test_find_urls_in_markdown_and_text(self):
        text = ("**[Fellowship](https://build.a16z.com/fellowships/fde)** and | [Row](https://hai.stanford.edu/p)| next "
                "[Wiki](https://en.wikipedia.org/wiki/Foo_(bar)) see https://x.org/a, then https://y.org/b.")
        self.assertEqual(find_urls(text), [
            "https://build.a16z.com/fellowships/fde", "https://hai.stanford.edu/p",
            "https://en.wikipedia.org/wiki/Foo_(bar)", "https://x.org/a", "https://y.org/b"])


class ExtractionTests(unittest.TestCase):
    def test_markdown_extraction_has_no_junk_and_no_duplicates(self):
        text = ("**[FDE](https://build.a16z.com/fellowships/fde)**\n"
                "| [Stanford](https://hai.stanford.edu/research/fellowship-programs) | open |\n"
                "- [Wiki](https://en.wikipedia.org/wiki/Foo_(bar))\n")
        urls = [url for url, _ in harvest.parse_markdown_links(text)]
        self.assertEqual(urls, [
            "https://build.a16z.com/fellowships/fde",
            "https://hai.stanford.edu/research/fellowship-programs",
            "https://en.wikipedia.org/wiki/Foo_(bar)"])

    def test_bare_url_and_csv_extraction(self):
        self.assertEqual(harvest.parse_bare_urls("see (https://x.org/a) and **https://y.org/b**"),
                         [("https://x.org/a", ""), ("https://y.org/b", "")])
        links = harvest.parse_csv_links("name,url\nFDE,https://build.a16z.com/fellowships/fde)**\n")
        self.assertEqual([u for u, _ in links], ["https://build.a16z.com/fellowships/fde"])

    def test_seed_url_normalisation_cleans_first(self):
        self.assertEqual(_normalise_url("https://build.a16z.com/fellowships/fde)**"),
                         "https://build.a16z.com/fellowships/fde")
        self.assertEqual(_normalise_url("https://en.wikipedia.org/wiki/Foo_(bar)"),
                         "https://en.wikipedia.org/wiki/Foo_(bar)")


def seed(url, pid, **extra):
    value = {"source_id": "hub-" + pid, "programme_id": pid, "programme_name": "FDE Fellowship",
             "organizer": "a16z.com", "official_url": url, "allowed_path_hints": ["fellowships/fde)**"],
             "check_cadence": "monthly"}
    value.update(extra)
    return value


class HealSeedTests(unittest.TestCase):
    def test_junk_seed_keeps_its_id_and_loses_dead_strikes(self):
        healed = heal_seed_urls([seed("https://build.a16z.com/fellowships/fde)**", "fellowships-hub-x-f58861", dead_strikes=21)])
        self.assertEqual(len(healed), 1)
        self.assertEqual(healed[0]["official_url"], "https://build.a16z.com/fellowships/fde")
        self.assertEqual(healed[0]["programme_id"], "fellowships-hub-x-f58861")
        self.assertEqual(healed[0]["allowed_path_hints"], ["fellowships/fde"])
        self.assertNotIn("dead_strikes", healed[0])

    def test_clean_seed_is_untouched(self):
        original = seed("https://build.a16z.com/fellowships/fde", "p1", dead_strikes=3, allowed_path_hints=["x"])
        self.assertEqual(heal_seed_urls([original]), [original])

    def test_junk_seed_next_to_its_clean_twin_is_dropped(self):
        clean = seed("https://x.org/a", "clean-id")
        junk = seed("https://x.org/a)**", "junk-id")
        for order in ([junk, clean], [clean, junk]):
            self.assertEqual([s["programme_id"] for s in heal_seed_urls(order)], ["clean-id"])

    def test_two_junk_seeds_for_one_url_collapse(self):
        out = heal_seed_urls([seed("https://x.org/a)**", "id1"), seed("https://x.org/a)|", "id2")])
        self.assertEqual([s["programme_id"] for s in out], ["id1"])

    def test_load_generated_seeds_heals(self):
        with tempfile.TemporaryDirectory() as directory:
            fields = {"source_id", "programme_id", "programme_name", "organizer", "official_url",
                      "allowed_path_hints", "check_cadence"}
            data = [seed("https://build.a16z.com/fellowships/fde)**", "fellowships-hub-x-f58861", dead_strikes=2)]
            Path(directory, "fellowships.json").write_text(json.dumps(data), encoding="utf-8")
            with mock.patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: directory}):
                loaded = core.load_generated_seeds("fellowships")
        self.assertEqual(loaded[0]["official_url"], "https://build.a16z.com/fellowships/fde")
        self.assertEqual(loaded[0]["programme_id"], "fellowships-hub-x-f58861")
        self.assertNotIn("dead_strikes", loaded[0])
        self.assertTrue(fields <= set(loaded[0]))

    def test_merge_heals_stored_junk_and_keeps_the_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fellowships.json"
            path.write_text(json.dumps([seed("https://build.a16z.com/fellowships/fde)**", "old-id", dead_strikes=5,
                                             first_seen="2026-10-10T09:00:00Z", last_seen="2026-12-06T00:00:00Z")]),
                            encoding="utf-8")
            produced = [seed("https://build.a16z.com/fellowships/fde", "new-id-from-clean-hash")]
            merged, _ = merge_generated_seeds("fellowships", produced, path, now="2026-12-11T00:00:00Z")
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["programme_id"], "old-id")
        self.assertEqual(merged[0]["official_url"], "https://build.a16z.com/fellowships/fde")
        self.assertEqual(merged[0]["first_seen"], "2026-10-10T09:00:00Z")
        self.assertNotIn("dead_strikes", merged[0])

    def test_committed_generated_seeds_have_no_junk_urls(self):
        directory = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "data", "operations", "generated_seeds")
        for name in sorted(os.listdir(directory)):
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                for entry in json.load(handle):
                    self.assertTrue(is_clean_url(entry.get("official_url")), (name, entry.get("official_url")))


class HealedRowTests(unittest.TestCase):
    def test_serving_gate_flags_every_junk_suffix(self):
        for url in ("https://x.org/a)**", "https://x.org/a)|", "https://x.org/a)[", "https://x.org/a)"):
            self.assertEqual(serving_quality.title_gate("Real Fellowship", url), "malformed_url", url)
        self.assertIsNone(serving_quality.title_gate("Real Fellowship", "https://en.wikipedia.org/wiki/Foo_(bar)"))

    def test_url_change_resets_link_health_on_the_claimed_row(self):
        seed_ = fellowships.SOURCE_BY_ID["fellowship-thiel"]
        record, _ = fellowships.parse_programme(
            seed_, "<html><body><h1>Thiel Fellowship</h1><p>Applications are open until December 1, 2099.</p></body></html>",
            __import__("datetime").datetime(2026, 12, 1, tzinfo=__import__("datetime").timezone.utc))
        old = {"record_type": "programme", "programme_id": seed_["programme_id"],
               "official_url": seed_["official_url"] + ")**", "link_fail_count": 2, "read_blocked": "http_403"}
        with tempfile.TemporaryDirectory() as directory:
            lake, obs = os.path.join(directory, "lake.json"), os.path.join(directory, "obs.json")
            Path(lake).write_text(json.dumps([old]), encoding="utf-8")
            rows = fellowships.merge_programmes([record], [], lake, obs, now="2026-12-11T00:00:00+00:00")
        row = next(r for r in rows if r.get("programme_id") == seed_["programme_id"])
        self.assertEqual(len([r for r in rows if r.get("programme_id") == seed_["programme_id"]]), 1)
        self.assertEqual(row["official_url"], seed_["official_url"])
        self.assertNotIn("link_fail_count", row)
        self.assertNotIn("read_blocked", row)

    def test_junk_url_observations_are_not_reads_of_the_clean_url(self):
        junk_url, clean = "https://x.org/a)**", "https://x.org/a"
        observations = [
            {"source_id": "s1", "programme_id": "p1", "official_url": junk_url, "checked_at": "2026-11-22T00:00:00+00:00",
             "result": "non_actionable", "state": "dead", "reason": "http_404"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "fellowship_programmes_observations.json").write_text(json.dumps(observations), encoding="utf-8")
            reads = source_reads.Reads(directory)
            self.assertIsNone(reads.of("fellowships", source_id="s1", url=clean))
            observations.append({"source_id": "s1", "programme_id": "p1", "official_url": clean,
                                 "checked_at": "2026-12-11T00:00:00+00:00", "result": "actionable", "state": "ok"})
            Path(directory, "fellowship_programmes_observations.json").write_text(json.dumps(observations), encoding="utf-8")
            fresh = source_reads.Reads(directory).of("fellowships", source_id="s1", url=clean)
        self.assertEqual(fresh["state"], "ok")


class GenericNameTests(unittest.TestCase):
    def test_title_segment_names_the_programme(self):
        self.assertEqual(page_subject.name_from_headings("Become a Fellow | Horizon Fellowship", "Become a Fellow"),
                         "Horizon Fellowship")
        self.assertEqual(page_subject.name_from_headings("Anthropic Fellows Program 2026", ""),
                         "Anthropic Fellows Program 2026")

    def test_h1_is_preferred_when_it_names_the_programme(self):
        self.assertEqual(page_subject.name_from_headings("Home - Example Org", "The Example Fellowship"),
                         "The Example Fellowship")

    def test_no_programme_heading_gives_none(self):
        self.assertIsNone(page_subject.name_from_headings("Overview | Example University", "Welcome"))
        self.assertIsNone(page_subject.name_from_headings("Apply now", "Apply for the fellowship"))

    def test_only_generic_names_are_replaced(self):
        html = "<html><head><title>Become a Fellow | Horizon Fellowship</title></head><body><h1>Become a Fellow</h1></body></html>"
        self.assertEqual(page_subject.name_for_generic_seed("Apply / details", html), "Horizon Fellowship")
        self.assertEqual(page_subject.name_for_generic_seed("Overview", html), "Horizon Fellowship")
        self.assertEqual(page_subject.name_for_generic_seed("Some Other Fellowship", html), "Some Other Fellowship")
        self.assertEqual(page_subject.name_for_generic_seed("Overview", "<html></html>"), "Overview")


if __name__ == "__main__":
    unittest.main()
