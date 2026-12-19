"""Common Crawl discovery: index planning, CDX lines, pre-filter, dedupe, cache and loading (offline)."""
import gzip
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import cc_discovery as cc  # noqa: E402

TODAY = date(2026, 12, 16)


def cdx(url, status="200", mime="text/html"):
    host = cc.host_of(url)
    key = cc.surt_host(host) + ")" + (url.split(host, 1)[1] or "/").lower()
    return "{} 20261110000000 {}".format(key, json.dumps({"url": url, "status": status, "mime": mime}))


CDX_FIXTURE = "\n".join([
    cdx("https://www.cs.example.edu/summer-research-program/"),
    cdx("https://www.cs.example.edu/news/2023/scholarship-winners"),
    cdx("https://www.cs.example.edu/files/reu-flyer.pdf", mime="application/pdf"),
    cdx("https://www.cs.example.edu/reu/", status="301"),
    "not a cdx line",
])


class SurtAndBlocksTests(unittest.TestCase):
    def test_surt_host_drops_www(self):
        self.assertEqual(cc.surt_host("www.cs.MIT.edu"), "edu,mit,cs")

    def test_range_covers_domain_and_subdomains_only(self):
        start, end = cc.surt_range("mit.edu")
        for key in ("edu,mit)/", "edu,mit,cs)/reu", "edu,mit,www)/x"):
            self.assertTrue(start <= key < end, key)
        for key in ("edu,mit-west)/", "edu,mitre)/", "edu,mis)/"):
            self.assertFalse(start <= key < end, key)
        start, end = cc.surt_range("ac.uk")
        self.assertTrue(start <= "uk,ac,ox)/study" < end)
        self.assertFalse(start <= "uk,co,bbc)/" < end)

    def test_blocks_and_joined_range_reads(self):
        text = "\n".join([
            "com,a)/ 1\tcdx-00000.gz\t0\t100\t1",
            "edu,a)/ 1\tcdx-00000.gz\t100\t100\t2",
            "edu,mit)/x 1\tcdx-00000.gz\t200\t100\t3",
            "edu,mit,www)/y 1\tcdx-00001.gz\t0\t50\t4",
            "edu,n)/ 1\tcdx-00001.gz\t50\t50\t5",
        ])
        blocks = cc.parse_cluster(text)
        first, last = cc.blocks_for([b[0] for b in blocks], *cc.surt_range("mit.edu"))
        self.assertEqual((first, last), (1, 4))  # block 1 may hold edu,mit) keys before block 2's first key
        reads = cc.range_requests(blocks, first, last)
        self.assertEqual(reads, [("cdx-00000.gz", 100, 200, 1, 3), ("cdx-00001.gz", 0, 50, 3, 4)])
        self.assertEqual(len(cc.range_requests(blocks, 0, 3, max_blocks=2)), 2)

    def test_gunzip_concatenated_members(self):
        data = gzip.compress(b"a\n") + gzip.compress(b"b\n")
        self.assertEqual(cc.gunzip_members(data), "a\nb\n")
        self.assertEqual(cc.gunzip_members(data + gzip.compress(b"c\n")[:5]), "a\nb\n")


class CdxLinesTests(unittest.TestCase):
    def test_only_html_200_in_range(self):
        urls = cc.parse_cdx_lines(CDX_FIXTURE)
        self.assertEqual(urls, ["https://www.cs.example.edu/summer-research-program/",
                                "https://www.cs.example.edu/news/2023/scholarship-winners"])
        start, end = cc.surt_range("other.edu")
        self.assertEqual(cc.parse_cdx_lines(CDX_FIXTURE, start, end), [])


class PrefilterTests(unittest.TestCase):
    def test_routes(self):
        cases = {
            "https://www.cs.cmu.edu/summer-research-program": "research",
            "https://eecs.example.edu/reu/": "research",
            "https://cse.iitb.ac.in/internship-program/": "internship_programmes",
            "https://physics.ox.ac.uk/study/scholarships": "scholarships",
            "https://ai.example.org/fellowship": "fellowships",
            "https://engineering.example.edu/student-ambassadors": "community",
            "https://www.example.edu/scholarships": "scholarships",  # every field (owner decision 2026-12-19)
        }
        for url, category in cases.items():
            self.assertEqual(cc.prefilter(url), (category, ""), url)

    def test_rejects(self):
        cases = {
            "https://cs.example.edu/news/2023/scholarship": "campus_segment",
            "https://cs.example.edu/fellowship-2024": "past_year",
            "https://cs.example.edu/about-us": "no_programme_word",
            "https://cs.example.edu/scholarship?id=3": "query",
            "https://cs.example.edu/people/fellowship": "campus_segment",
            "https://cs.example.edu/reu/flyer.pdf": "file_or_dated",
            "https://cs.example.edu/alumni/scholarships": "campus_segment",
        }
        for url, reason in cases.items():
            self.assertEqual(cc.prefilter(url), (None, reason), url)

    def test_tech_word_is_a_whole_token(self):
        self.assertFalse(cc.has_tech_word("https://finaid.example.edu/scholarships"))  # "aid" is not "ai"
        self.assertTrue(cc.has_tech_word("https://www.example.edu/machine-learning-scholarship"))
        self.assertTrue(cc.has_tech_word("https://ai.example.org/fellowship"))


class DedupeAndCacheTests(unittest.TestCase):
    def test_best_per_host_keeps_one_per_page(self):
        picked = cc.best_per_host([
            ("http://cs.x.edu/reu/", "research"), ("https://cs.x.edu/reu", "research"),
            ("https://cs.x.edu/a/b/c/summer-research", "research"), ("https://cs.x.edu/summer-research", "research"),
        ], per_host=2)
        self.assertEqual(len(picked), 2)
        self.assertEqual(len({cc.url_key(u) for u, _c in picked}), 2)
        self.assertEqual(len(cc.best_per_host([("http://cs.x.edu/reu/", "research"),
                                               ("https://cs.x.edu/reu", "research")], 5)), 1)

    def test_add_pending_skips_known_judged_and_queued(self):
        cache = cc.empty_cache()
        cc.record(cache, "https://cs.x.edu/judged", "reject", "no_name", "research", TODAY)
        added = cc.add_pending(cache, [("https://www.cs.x.edu/seeded/", "research"),
                                       ("https://cs.x.edu/judged", "research"),
                                       ("https://cs.x.edu/new", "research"),
                                       ("http://cs.x.edu/new/", "research")],
                               known=[cc.url_key("https://cs.x.edu/seeded")], today=TODAY)
        self.assertEqual(added, 1)
        self.assertEqual([p["url"] for p in cache["pending"]], ["https://cs.x.edu/new"])
        # At most per_host queued pages per host, across reads.
        self.assertEqual(cc.add_pending(cache, [("https://cs.x.edu/n2", "research"), ("https://cs.x.edu/n3", "research")],
                                        known=[], today=TODAY, per_host=2), 1)

    def test_rejected_page_is_judged_again_after_a_while(self):
        cache = cc.empty_cache()
        cc.record(cache, "https://cs.x.edu/a", "reject", "no_name", "research", date(2026, 1, 1))
        cc.record(cache, "https://cs.x.edu/b", "admit", "admitted", "research", date(2020, 1, 1))
        self.assertTrue(cc.is_judged(cache, "https://cs.x.edu/a", date(2026, 3, 1)))
        self.assertFalse(cc.is_judged(cache, "https://cs.x.edu/a", TODAY))
        self.assertTrue(cc.is_judged(cache, "https://cs.x.edu/b/", TODAY))

    def test_tech_pages_queue_first(self):
        picked = cc.best_per_host([("https://x.edu/history/scholarships", "scholarships"),
                                   ("https://x.edu/cs/scholarships", "scholarships")], 1)
        self.assertEqual(picked, [("https://x.edu/cs/scholarships", "scholarships")])
        cache = {"pending": [{"url": "https://a.edu/art/fellowship", "c": "fellowships"},
                             {"url": "https://b.edu/history/fellowship", "c": "fellowships"},
                             {"url": "https://b.edu/computing/fellowship", "c": "fellowships"}]}
        self.assertEqual([p["url"] for p in cc.take_pending(cache, 2)],
                         ["https://b.edu/computing/fellowship", "https://a.edu/art/fellowship"])

    def test_progress_key_carries_the_prefilter_version(self):
        self.assertEqual(cc.progress_key("CC-MAIN-2026-47"), "CC-MAIN-2026-47#prefilter{}".format(cc.PREFILTER_VERSION))

    def test_take_pending_spreads_hosts(self):
        cache = {"pending": [{"url": "https://a.edu/{}".format(i), "c": "research"} for i in range(5)]
                 + [{"url": "https://b.edu/1", "c": "research"}]}
        hosts = [cc.host_of(p["url"]) for p in cc.take_pending(cache, 2)]
        self.assertEqual(sorted(hosts), ["a.edu", "b.edu"])

    def test_normalise_cache(self):
        self.assertEqual(cc.normalise_cache(None), cc.empty_cache())
        self.assertEqual(cc.normalise_cache({"pending": "x", "crawl": "C"})["crawl"], "C")


class SeedTests(unittest.TestCase):
    def test_seed_shape(self):
        seed = cc.seed_for("https://cs.x.edu/reu", "REU Site in Robotics", "research", "X University", "US",
                           "CC-MAIN-2026-47", "2026-12-16")
        self.assertEqual(seed["seed_origin"], "common_crawl")
        self.assertEqual(seed["source_kind"], "official")
        self.assertEqual(seed["check_cadence"], "monthly")
        self.assertTrue(seed["programme_id"].startswith("research-cc-cs-x-edu-"))
        self.assertIsNone(cc.seed_for("https://cs.x.edu/reu", "Announcing the 2023 REU", "research", "", "US",
                                      "C", "2026-12-16"))

    def test_known_programme(self):
        known = {cc.name_words("DAAD RISE Germany (Research Internships in Science and Engineering)")}
        self.assertTrue(cc.known_programme("DAAD-Research Internships in Science and Engineering", known))
        self.assertFalse(cc.known_programme("Research Internships", known))  # too few words to tell
        self.assertFalse(cc.known_programme("Robotics Research Internships in Engineering", known))

    def test_organiser(self):
        self.assertEqual(cc.organiser_name("REU | Dept of CS | Purdue University", "", "https://cs.purdue.edu/r"),
                         "Purdue University")
        self.assertEqual(cc.organiser_name("REU", "MIT CSAIL", "https://x.mit.edu/"), "MIT CSAIL")
        self.assertEqual(cc.organiser_name("REU", "", "https://cs.purdue.edu/r"), "purdue.edu")

    def test_tech_reason(self):
        self.assertEqual(cc.tech_reason("Summer Research in Computer Science", "", "https://x.edu/a", ""), "")
        self.assertEqual(cc.tech_reason("Summer Research", "", "https://x.edu/a", "history and art"),
                         "no_tech_subject")
        self.assertEqual(cc.tech_reason("Summer Research", "", "https://x.edu/a",
                                        "physics, mathematics and software projects"), "")

    def test_loader_reads_cc_prefix(self):
        from categories import programme_core as core
        seed = cc.seed_for("https://cs.x.edu/reu", "REU Site in Robotics", "research", "X University", "US",
                           "CC-MAIN-2026-47", "2026-12-16")
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "cc_research.json"), "w") as fh:
                json.dump([seed, dict(seed, official_url="https://unstop.com/o/x", source_id="b", programme_id="b")],
                          fh)
            with patch.dict(os.environ, {core.GENERATED_SEEDS_ENV: td}):
                loaded = core.load_generated_seeds("research")
        self.assertEqual([s["official_url"] for s in loaded], ["https://cs.x.edu/reu"])  # aggregator filtered
        self.assertEqual(loaded[0]["region_hint"], "US")


class PipelineTests(unittest.TestCase):
    """scan -> queue -> verify -> seeds with fake index reads and a fake page fetch."""

    def test_end_to_end(self):
        from pipeline import cc_discovery as p
        block = gzip.compress((CDX_FIXTURE + "\n" + cdx("https://cs.example.edu/seeded/scholarship") + "\n").encode())
        cluster = "\n".join(["edu,a)/ 1\tcdx-00000.gz\t0\t{}\t1".format(len(block)),
                             "edu,z)/ 1\tcdx-00000.gz\t{}\t10\t2".format(len(block))])

        def get(url, offset, length):
            if url.endswith("cluster.idx"):
                return cluster.encode()
            self.assertEqual((offset, length), (0, len(block)))
            return block

        page = ("<html><head><title>Summer Research Program | Computer Science | Example University</title></head>"
                "<body><h1>Summer Research Program in Computer Science</h1><p>Undergraduate students from any "
                "university may apply. The application deadline is February 1. Eligibility: students in computer "
                "science, engineering or mathematics.</p></body></html>")

        def fetch(url):
            return 200, url, page, None

        with tempfile.TemporaryDirectory() as td:
            seeds_dir = os.path.join(td, "seeds")
            os.makedirs(seeds_dir)
            with open(os.path.join(seeds_dir, "research.json"), "w") as fh:
                json.dump([{"official_url": "https://cs.example.edu/seeded/scholarship"}], fh)
            cache_path = os.path.join(td, "cache.json")
            with patch.dict(os.environ, {"CC_CRAWL_ID": "CC-TEST"}), \
                    patch.object(p, "CLUSTER_DIR", os.path.join(td, "cluster")), \
                    patch.object(p, "load_cluster", lambda crawl, g: p.cc.parse_cluster(cluster)), \
                    patch.object(p, "known_seeds",
                                 lambda d: [("https://cs.example.edu/seeded/scholarship", "Seeded Scholarship")]):
                result = p.run(targets=["example.edu"], cache_path=cache_path, seeds_dir=seeds_dir, today=TODAY,
                               get=get, fetch=fetch, sleep=lambda s: None, out=lambda s: None)
                self.assertEqual(result["scan"]["passed"], 1)  # news, pdf, 301 and the seeded page dropped
                self.assertEqual(result["reasons"]["admitted"], 1)
                with open(os.path.join(seeds_dir, "cc_research.json")) as fh:
                    seeds = json.load(fh)
                self.assertEqual(seeds[0]["official_url"], "https://www.cs.example.edu/summer-research-program/")
                with open(cache_path) as fh:
                    cache = json.load(fh)
                self.assertEqual(cache["pending"], [])
                self.assertEqual(cache["progress"][cc.progress_key("CC-TEST")]["example.edu"], "done")
                # A second run judges nothing new and adds no seed.
                again = p.run(targets=["example.edu"], cache_path=cache_path, seeds_dir=seeds_dir, today=TODAY,
                              get=get, fetch=fetch, sleep=lambda s: None, out=lambda s: None)
                self.assertEqual(sum(again["reasons"].values()), 0)

    def test_failed_read_stays_queued(self):
        from pipeline import cc_discovery as p
        cache = cc.empty_cache()
        cache["pending"] = [{"url": "https://cs.x.edu/reu", "c": "research"}]

        class Reader:
            def read(self, url):
                return "failed", "", url

        seeds, reasons, _audit = p.verify(cache, "C", Reader(), 10, TODAY)
        self.assertEqual((seeds, reasons["fetch_failed"]), ([], 1))
        self.assertEqual(cache["pending"][0]["tries"], 1)
        self.assertEqual(cache["judged"], {})


if __name__ == "__main__":
    unittest.main()


def _uni_page(title, body):
    return ("<html><head><title>{} | Example University</title></head><body><main><h1>{}</h1><p>{}</p></main>"
            "</body></html>").format(title, title, body)


class QueueOrderTests(unittest.TestCase):
    def test_internship_and_research_first_then_us_then_shape(self):
        pending = [{"url": "https://a.edu/x/scholarship", "c": "scholarships"},
                   {"url": "https://b.ac.uk/summer-research", "c": "research"},
                   {"url": "https://c.edu/undergraduate-research", "c": "research"},
                   {"url": "https://d.edu/summer-research", "c": "research"},
                   {"url": "https://e.edu/internship-program", "c": "internship_programmes"},
                   {"url": "https://f.edu/fellowship", "c": "fellowships"}]
        order = [p["url"] for p in cc.take_pending({"pending": pending}, 6)]
        self.assertEqual(order, ["https://e.edu/internship-program", "https://d.edu/summer-research",
                                 "https://c.edu/undergraduate-research", "https://b.ac.uk/summer-research",
                                 "https://a.edu/x/scholarship", "https://f.edu/fellowship"])

    def test_paused_category_is_never_taken(self):
        pending = [{"url": "https://a.edu/student-ambassadors", "c": "community"}]
        self.assertEqual(cc.take_pending({"pending": pending}, 5), [])


class ScopeSeedTests(unittest.TestCase):
    def test_seed_carries_scope(self):
        seed = cc.seed_for("https://x.edu/s", "Brenneman Math Scholarship", "scholarships", "X University", "US",
                           "C", "2026-12-19", scope="institution_entrants")
        self.assertEqual(seed["scope"], "institution_entrants")
        seed = cc.seed_for("https://cs.x.edu/reu", "REU Site in Robotics", "research", "X University", "US",
                           "C", "2026-12-19", scope="anything")
        self.assertEqual(seed["scope"], "open")

    def test_judge_on_university_pages(self):
        from pipeline import cc_discovery as p
        entrants = _uni_page("Brenneman Math Scholarship", "Prospective students with an interest in math are "
                             "encouraged to apply. One incoming math major receives $1,500. Applications are due "
                             "April 1, 2027. Apply for this scholarship now.")
        ok, why, _name, _org, scope = p.judge(entrants, "https://www.x.edu/math/scholarship", "", "scholarships",
                                              TODAY)
        self.assertEqual((ok, why, scope), (True, "admitted", "institution_entrants"))
        own = _uni_page("Summer Undergraduate Research Program", "The program provides summer research training "
                        "for Example undergraduates. Students apply by the deadline of March 1, 2027.")
        ok, why, *_ = p.judge(own, "https://www.example.edu/summer-research-program", "", "research", TODAY)
        self.assertEqual((ok, why), (False, "audience_members"))
        silent = _uni_page("Summer Undergraduate Research Program", "Undergraduate students work with faculty. "
                           "The application deadline is March 1, 2027.")
        ok, why, *_ = p.judge(silent, "https://www.x.edu/summer-research-program", "", "research", TODAY)
        self.assertEqual((ok, why), (False, "audience_unknown"))
        listing = _uni_page("Mathematics Department Scholarships", "Prospective students apply by March 1, 2027 "
                            "for these scholarships. Eligibility applies.")
        ok, why, *_ = p.judge(listing, "https://www.x.edu/math/scholarships", "", "scholarships", TODAY)
        self.assertEqual((ok, why), (False, "list_page"))
