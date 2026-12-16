import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import list_leads as ll  # noqa: E402
from pipeline import list_leads as run_mod  # noqa: E402

TODAY = date(2026, 12, 16)


def _card(url, title, acronym, project):
    return ('<article class="ecl-card"><div class="ecl-card__body"><div class="ecl-content-block__title"><a\n'
            ' href="%s"\n class="ecl-link"><span\n class="ecl-link__label">%s</span><span class="icon"></span></a></div>'
            '<div class="ecl-content-block__description"><p>%s - Project overview<br />'
            '<a href="https://erasmus-plus.ec.europa.eu/projects/search/details/%s">x</a></p></div></div></article>'
            % (url, title, acronym, project))


EMJM_PAGE0 = (_card("https://maiamaster.org/", "EMJMD in Medical Image Analysis", "MAIA", "101325441")
              + _card("http://www.cyber-t.eu/?utm_source=x", "Cyberspace &amp; e-Therapy", "CYBER", "101324944")
              + _card("https://erasmus-plus.ec.europa.eu/projects/search/details/1", "On the EC page", "EC", "1")
              + _card("https://www.naukri.com/somemaster", "Job board only", "FB", "2")
              + '<a href="?page=0">1</a><a href="?page=1">2</a>')
EMJM_PAGE1 = _card("https://example-master.eu/programme/", "Another Master", "ANO", "101")

DAAD_JS = ('var scholarships = TAFFY([{"id":1,"sapProgid":10000092,"nameEn":"Gerda Henkel Foundation: PhD Scholarships",'
           '"isDaad":0,"status":[4],"intentions":[2],"origin":[1,2],"qEn":"long text","introduction":{"en":"long"}},'
           '{"id":2,"sapProgid":50026200,"nameEn":"Study Scholarships - Master Studies","isDaad":1,"status":[3],'
           '"intentions":[1],"origin":[1]},'
           '{"id":3,"sapProgid":10000381,"nameEn":"Important Information","isDaad":1,"status":[1],"intentions":[1]},'
           '{"id":4,"sapProgid":50015446,"nameEn":"DAAD-K.C.Wong Postdoc Fellowships","isDaad":1,"status":[2],"intentions":[2]},'
           '{"id":5,"sapProgid":57000001,"nameEn":"Other Org: Master Grant","isDaad":0,"status":[3],"intentions":[1]},'
           '{"id":6,"sapProgid":57000002,"nameEn":"Other Org: Master Grant Twin","isDaad":0,"status":[3],"intentions":[1]},'
           '{"id":7,"sapProgid":57000003,"nameEn":"Home Org: Grant","isDaad":0,"status":[3],"intentions":[1]},'
           '{"id":8,"sapProgid":57000004,"nameEn":"Language Org: Course","isDaad":0,"status":[1],"intentions":[3]}]);\n')


def _detail(link, org="Gerda Henkel Foundation"):
    return ('<div id="ifa-stipendien-detail"><h3>Contact</h3><p>\n %s<br>\n Street 1<br>\n'
            '<a href="mailto:a@b.de">a@b.de</a><br><a href="%s" target="_blank">Weblink</a></p></div>' % (org, link))


class EmjmTests(unittest.TestCase):
    def test_parse_cards_cleans_links_and_names(self):
        leads = ll.parse_emjm_catalogue(EMJM_PAGE0)
        self.assertEqual([l["key"] for l in leads], ["emjm-101325441", "emjm-101324944", "emjm-1", "emjm-2"])
        self.assertEqual(leads[1]["url"], "http://www.cyber-t.eu/")
        self.assertEqual(leads[1]["name"], "Cyberspace & e-Therapy")
        self.assertEqual(leads[1]["acronym"], "CYBER")
        self.assertEqual(ll.emjm_last_page(EMJM_PAGE0), 1)
        self.assertEqual(ll.emjm_last_page(""), 0)

    def test_seed_is_the_programme_site(self):
        seed = ll.emjm_seed(ll.parse_emjm_catalogue(EMJM_PAGE1)[0])
        self.assertEqual(seed["official_url"], "https://example-master.eu/programme/")
        self.assertEqual(seed["programme_name"], "Erasmus Mundus scholarships: Another Master (ANO)")
        self.assertEqual(seed["seed_origin"], ll.SEED_ORIGIN_EMJM)
        self.assertEqual(seed["allowed_path_hints"], ["programme"])
        self.assertNotIn("deadline", seed)

    def test_read_drops_ec_pages_aggregators_and_pages_missing(self):
        pages = {ll.EMJM_CATALOGUE_URL: EMJM_PAGE0, ll.EMJM_CATALOGUE_URL + "?page=1": EMJM_PAGE1}
        req = run_mod.Requests(lambda u: (200, u, pages.get(u, ""), None), 10, lambda s: None)
        leads, seeds, skipped = run_mod.read_emjm(req)
        self.assertEqual(leads, 5)
        urls = {s["official_url"] for s in seeds["scholarships"]}
        self.assertEqual(urls, {"https://maiamaster.org/", "http://www.cyber-t.eu/", "https://example-master.eu/programme/"})
        self.assertEqual(skipped, {"aggregator": 1, "list_host": 1})

    def test_a_missing_page_is_a_failed_read(self):
        pages = {ll.EMJM_CATALOGUE_URL: EMJM_PAGE0}
        req = run_mod.Requests(lambda u: (200, u, pages.get(u, ""), None) if u in pages else (500, u, "", "http 500"),
                               10, lambda s: None)
        self.assertIsNone(run_mod.read_emjm(req))


class DaadTests(unittest.TestCase):
    def test_entries_keep_only_the_short_fields(self):
        entries = ll.daad_entries(DAAD_JS)
        self.assertEqual(len(entries), 8)
        self.assertEqual(set(entries[0]), {"id", "name", "daad", "status", "intentions", "origin"})
        self.assertEqual(ll.daad_entries("not a data file"), [])
        self.assertEqual(ll.daad_entries(""), [])

    def test_detail_reads_weblink_and_org_but_never_contact_data(self):
        detail = ll.parse_daad_detail(_detail("https://www.gerda-henkel-stiftung.de/promotion?utm_x=1&a=2#top"))
        self.assertEqual(detail, {"weblink": "https://www.gerda-henkel-stiftung.de/promotion?a=2",
                                  "contact_org": "Gerda Henkel Foundation"})
        self.assertNotIn("@", json.dumps(detail))
        self.assertEqual(ll.parse_daad_detail("<html></html>"), {"weblink": None, "contact_org": None})

    def test_route(self):
        by_id = {e["id"]: e for e in ll.daad_entries(DAAD_JS)}
        self.assertEqual(ll.daad_route(by_id["10000092"]), ("fellowships", "ok"))
        self.assertEqual(ll.daad_route(by_id["50026200"]), ("scholarships", "ok"))
        self.assertEqual(ll.daad_route(by_id["10000381"]), (None, "not_a_programme"))
        self.assertEqual(ll.daad_route(by_id["50015446"]), (None, "not_for_students"))
        self.assertEqual(ll.daad_route(by_id["57000004"]), (None, "other_purpose"))

    def test_seeds_link_the_funder_and_skip_what_is_not_a_page(self):
        details = {
            "10000092": ll.parse_daad_detail(_detail("https://www.gerda-henkel-stiftung.de/promotionsfoerderung")),
            "57000001": ll.parse_daad_detail(_detail("https://www.other.org/grants/master", "Other Org")),
            "57000002": ll.parse_daad_detail(_detail("https://www.other.org/grants/master", "Other Org")),
            "57000003": ll.parse_daad_detail(_detail("https://home.org/", "Home Org")),
        }
        seeds, skipped = ll.daad_seeds(ll.daad_entries(DAAD_JS), details)
        fellow = seeds["fellowships"][0]
        self.assertEqual(fellow["official_url"], "https://www.gerda-henkel-stiftung.de/promotionsfoerderung")
        self.assertEqual(fellow["organizer"], "Gerda Henkel Foundation")
        self.assertEqual(fellow["programme_id"], "fellowships-list-daad-10000092")
        own = next(s for s in seeds["scholarships"] if "50026200" in s["programme_id"])
        self.assertTrue(own["official_url"].endswith("?detail=50026200"))
        self.assertEqual(own["organizer"], ll.DAAD_ORGANISER)
        self.assertEqual(sum(1 for s in seeds["scholarships"] if "other.org" in s["official_url"]), 1)
        self.assertEqual(skipped, {"not_a_programme": 1, "not_for_students": 1, "same_page": 1,
                                   "bare_homepage": 1, "other_purpose": 1})
        for seed in [s for v in seeds.values() for s in v]:
            self.assertEqual(seed["source_kind"], "official")

    def test_unread_detail_is_skipped_and_a_list_host_link_is_not_a_funder_page(self):
        entries = ll.daad_entries(DAAD_JS)
        seeds, skipped = ll.daad_seeds(entries, {})
        self.assertEqual(skipped["detail_unread"], 4)
        details = {"10000092": {"weblink": "https://www.daad.de/en/x/y", "contact_org": None}}
        seeds, skipped = ll.daad_seeds(entries[:1], details)
        self.assertEqual(seeds, {})
        self.assertEqual(skipped, {"no_link": 1})


class CoverageTests(unittest.TestCase):
    def test_same_host_and_path_is_covered_and_daad_pages_differ_by_query(self):
        seeds = [{"official_url": "https://www.x.org/a/"}, {"official_url": "https://y.org/b"},
                 {"official_url": ll.DAAD_OWN_PAGE.format("1")}, {"official_url": ll.DAAD_OWN_PAGE.format("2")}]
        known = ["http://x.org/a?utm=1", ll.DAAD_OWN_PAGE.format("1")]
        fresh, covered = ll.uncovered(seeds, known)
        self.assertEqual([s["official_url"] for s in fresh], ["https://y.org/b", ll.DAAD_OWN_PAGE.format("2")])
        self.assertEqual(covered, 2)

    def test_drop_is_sharp(self):
        self.assertTrue(ll.drop_is_sharp(100, 0))
        self.assertTrue(ll.drop_is_sharp(100, 40))
        self.assertFalse(ll.drop_is_sharp(100, 60))
        self.assertFalse(ll.drop_is_sharp(0, 5))


class RunTests(unittest.TestCase):
    def _fetch(self, pages):
        return lambda url: (200, url, pages[url], None) if url in pages else (404, url, "", "http 404")

    def _pages(self):
        return {
            ll.EMJM_CATALOGUE_URL: EMJM_PAGE0, ll.EMJM_CATALOGUE_URL + "?page=1": EMJM_PAGE1,
            ll.DAAD_DATA_URL.format("scholarships"): DAAD_JS,
            ll.DAAD_DETAIL_URL.format("10000092"): _detail("https://www.gerda-henkel-stiftung.de/promotionsfoerderung"),
            ll.DAAD_DETAIL_URL.format("57000001"): _detail("https://www.other.org/grants/master", "Other Org"),
            ll.DAAD_DETAIL_URL.format("57000002"): _detail("https://www.other.org/grants/master", "Other Org"),
            ll.DAAD_DETAIL_URL.format("57000003"): _detail("https://home.org/"),
        }

    def test_run_writes_seeds_and_state_and_leaves_covered_pages_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, seeds_dir = os.path.join(tmp, "state.json"), os.path.join(tmp, "seeds")
            result = run_mod.run("all", state, seeds_dir, TODAY, self._fetch(self._pages()), 50,
                                 sleep=lambda s: None, known=["https://maiamaster.org/"])
            with open(os.path.join(seeds_dir, "list_scholarships.json")) as handle:
                scholarships = json.load(handle)
            with open(os.path.join(seeds_dir, "list_fellowships.json")) as handle:
                fellowships = json.load(handle)
            self.assertEqual(len(fellowships), 1)
            self.assertNotIn("https://maiamaster.org/", [s["official_url"] for s in scholarships])
            self.assertEqual(result["report"]["covered_scholarships"], 1)
            saved = json.load(open(state))
            self.assertEqual(saved["sources"]["emjm"]["leads"], 5)
            self.assertNotIn("@", json.dumps(saved))
            self.assertEqual(saved["daad_pages"]["10000092"]["weblink"],
                             "https://www.gerda-henkel-stiftung.de/promotionsfoerderung")

    def test_a_failed_read_keeps_the_seeds_and_a_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, seeds_dir = os.path.join(tmp, "state.json"), os.path.join(tmp, "seeds")
            args = ("all", state, seeds_dir, TODAY)
            run_mod.run(*args, fetch=self._fetch(self._pages()), max_requests=50, sleep=lambda s: None, known=[])
            path = os.path.join(seeds_dir, "list_scholarships.json")
            before = open(path).read()
            dead = lambda url: (503, url, "", "http 503")  # noqa: E731
            result = run_mod.run(*args, fetch=dead, max_requests=50, sleep=lambda s: None, known=[])
            self.assertEqual(result["report"]["emjm"]["outcome"], "failed")
            self.assertEqual(result["report"]["daad"]["outcome"], "failed")
            self.assertEqual(open(path).read(), before)
            run_mod.run(*args, fetch=dead, max_requests=50, sleep=lambda s: None, known=[], dry_run=True)
            self.assertEqual(open(path).read(), before)

    def test_a_sharp_drop_is_a_failed_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, seeds_dir = os.path.join(tmp, "state.json"), os.path.join(tmp, "seeds")
            run_mod.run("emjm", state, seeds_dir, TODAY, self._fetch(self._pages()), 50, sleep=lambda s: None, known=[])
            small = {ll.EMJM_CATALOGUE_URL: EMJM_PAGE1}
            result = run_mod.run("emjm", state, seeds_dir, TODAY, self._fetch(small), 50, sleep=lambda s: None, known=[])
            self.assertEqual(result["report"]["emjm"]["outcome"], "failed")
            self.assertEqual(len(json.load(open(os.path.join(seeds_dir, "list_scholarships.json")))), 3)

    def test_request_budget_is_never_exceeded(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return self._fetch(self._pages())(url)
        with tempfile.TemporaryDirectory() as tmp:
            run_mod.run("all", os.path.join(tmp, "s.json"), os.path.join(tmp, "d"), TODAY, fetch, 3,
                        sleep=lambda s: None, known=[])
        self.assertLessEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
