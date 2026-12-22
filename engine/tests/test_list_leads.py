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


CB_LIST = json.dumps({"count": 6, "op": 1, "errmsg": "", "programs": [
    {"bourseId": 321, "title": "French Government grants - French Embassy in Gabon", "typeListId": "1",
     "levelListId": "2,3", "updatedAt": "2026-05-12", "synthese": "long text", "endAt": "2026-12-31"},
    {"bourseId": 400, "title": "Doctoral mobility grant", "typeListId": "2", "levelListId": "3", "updatedAt": "2026-01-02"},
    {"bourseId": 401, "title": "Postdoc fellowship", "typeListId": "2", "levelListId": "4", "updatedAt": "2026-01-02"},
    {"bourseId": 402, "title": "Fee waiver", "typeListId": "5", "levelListId": "2", "updatedAt": "2026-01-02"},
    {"bourseId": 403, "title": "Listed only in the DAAD database", "typeListId": "1", "levelListId": "2",
     "updatedAt": "2026-01-02"},
    {"bourseId": 404, "title": "Same page twice", "typeListId": "1", "levelListId": "1", "updatedAt": "2026-01-02"},
    {"title": "no id"}]})


def _cb_detail(*links, apply=""):
    record = {"op": 1, "errmsg": "", "contact": "Jane Doe, jane@x.org, +33 1 23 45 67 89",
              "contactHasEmail": "1", "inscriptionUrl": apply}
    for i, (label, url) in enumerate(links, 1):
        record["web%d" % i], record["url%d" % i] = label, url
    return json.dumps(record)


CB_DETAILS = {
    "321": _cb_detail(("French Embassy in Gabon", "https://www.ambafrance-ga.org"),
                      ("ANBG", "https://www.anbg-ga.com/bourses/concorde?utm_source=x")),
    "400": _cb_detail(("Portal", "https://apply.uni.fr/login"), apply="https://www.uni.fr/research/doctoral-mobility"),
    "403": _cb_detail(("DAAD", "https://www2.daad.de/ausland/stipendium/?detail=1"),
                      ("Directory", "https://campusbourses.campusfrance.org/fria/bourse/#/program/403")),
    "404": _cb_detail(("Ecole X", "https://www.ecolex.fr/bourses/")),
}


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
        self.assertEqual(ll.daad_route(by_id["50015446"]), ("fellowships", "ok"))  # postdocs kept (2026-12-19)
        faculty = dict(by_id["50015446"], status=[ll.STATUS_FACULTY])
        self.assertEqual(ll.daad_route(faculty), (None, "audience_faculty"))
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
        self.assertEqual(skipped, {"not_a_programme": 1, "same_page": 1, "bare_homepage": 1, "other_purpose": 1})
        self.assertIn("fellowships-list-daad-50015446", [s["programme_id"] for s in seeds["fellowships"]])  # postdoc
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


class CampusBoursesTests(unittest.TestCase):
    def _details(self, ids=None):
        return {k: ll.parse_campusbourses_detail(v) for k, v in CB_DETAILS.items() if ids is None or k in ids}

    def test_entries_keep_only_the_short_fields(self):
        entries = ll.campusbourses_entries(CB_LIST)
        self.assertEqual([e["id"] for e in entries], ["321", "400", "401", "402", "403", "404"])
        self.assertEqual(entries[0], {"id": "321", "name": "French Government grants - French Embassy in Gabon",
                                      "types": [1], "levels": [2, 3], "updated": "2026-05-12"})
        self.assertEqual(ll.campusbourses_entries("<html>"), [])
        self.assertEqual(ll.campusbourses_entries('{"programs": "x"}'), [])

    def test_detail_reads_links_but_never_the_contact_block(self):
        detail = ll.parse_campusbourses_detail(CB_DETAILS["321"])
        self.assertEqual(detail, {"links": [["French Embassy in Gabon", "https://www.ambafrance-ga.org"],
                                            ["ANBG", "https://www.anbg-ga.com/bourses/concorde"]]})
        self.assertNotIn("@", json.dumps(detail))
        self.assertNotIn("Jane", json.dumps(detail))
        mailed = ll.parse_campusbourses_detail(_cb_detail(("write to info@uni.fr", "https://uni.fr/grant")))
        self.assertEqual(mailed, {"links": [["", "https://uni.fr/grant"]]})
        self.assertIsNone(ll.parse_campusbourses_detail('{"op": 0, "errmsg": "Not a program reference"}'))
        self.assertIsNone(ll.parse_campusbourses_detail("not json"))

    def test_links_lose_tracking_and_trailing_punctuation(self):
        self.assertEqual(ll.clean_link("https://x.org/call.pdf?_gl=1*abc*_ga*MTA..&id=2"), "https://x.org/call.pdf?id=2")
        self.assertEqual(ll.clean_link("https://x.org/grant."), "https://x.org/grant")
        self.assertIsNone(ll.clean_link("mailto:a@x.org"))
        self.assertEqual(ll.clean_link("https://stage-carlsbergfondet.euwest01.umbraco.io/en/applicant/a/"),
                         "https://www.carlsbergfondet.dk/en/applicant/a/")

    def test_route(self):
        by_id = {e["id"]: e for e in ll.campusbourses_entries(CB_LIST)}
        self.assertEqual(ll.campusbourses_route(by_id["321"]), ("scholarships", "ok"))
        self.assertEqual(ll.campusbourses_route(by_id["400"]), ("fellowships", "ok"))
        self.assertEqual(ll.campusbourses_route(by_id["401"]), ("fellowships", "ok"))  # postdocs kept (2026-12-19)
        self.assertEqual(ll.campusbourses_route(dict(by_id["401"], levels=[9])), (None, "no_served_level"))
        self.assertEqual(ll.campusbourses_route(by_id["402"]), (None, "other_purpose"))

    def test_link_is_the_organisers_programme_page(self):
        details = self._details()
        # a bare embassy homepage is passed over for the agency's programme page
        self.assertEqual(ll.campusbourses_link(details["321"])[:2], ("https://www.anbg-ga.com/bourses/concorde", "ANBG"))
        # a login portal is passed over for the application link that is a page
        self.assertEqual(ll.campusbourses_link(details["400"])[0], "https://www.uni.fr/research/doctoral-mobility")
        # links to other lists (the DAAD database, the directory itself) are never a programme page
        self.assertEqual(ll.campusbourses_link(details["403"]), (None, "", "list_host"))
        self.assertEqual(ll.campusbourses_link({"links": []}), (None, "", "no_link"))
        self.assertEqual(ll.campusbourses_link({"links": [["", "https://forms.office.com/r/abc"]]})[2], "form_or_login")

    def test_organiser(self):
        entries = {e["id"]: e for e in ll.campusbourses_entries(CB_LIST)}
        details = self._details()
        self.assertEqual(ll.campusbourses_organiser(entries["321"], "ANBG", details["321"]), "French Embassy in Gabon")
        self.assertEqual(ll.campusbourses_organiser(entries["404"], "Ecole X", details["404"]), "Ecole X")
        self.assertEqual(ll.campusbourses_organiser(entries["400"], "", {"links": []}), "")

    def test_seeds(self):
        entries = ll.campusbourses_entries(CB_LIST)
        details = self._details()
        details["999"] = details["404"]
        entries.append({"id": "999", "name": "Same page twice (copy)", "types": [1], "levels": [2], "updated": ""})
        seeds, skipped = ll.campusbourses_seeds(entries, details)
        self.assertEqual([s["programme_id"] for s in seeds["scholarships"]],
                         ["scholarships-list-cb-321", "scholarships-list-cb-404"])
        fellow = seeds["fellowships"][0]
        self.assertEqual(fellow["official_url"], "https://www.uni.fr/research/doctoral-mobility")
        self.assertEqual(fellow["organizer"], "uni.fr")  # no name on the record: the page's host, never the directory
        self.assertEqual(fellow["seed_origin"], ll.SEED_ORIGIN_CAMPUSBOURSES)
        self.assertEqual(fellow["discovered_from"], "campusbourses:400")
        self.assertEqual(skipped, {"detail_unread": 1, "other_purpose": 1, "list_host": 1, "same_page": 1})
        seeds, skipped = ll.campusbourses_seeds(entries[:1], {})
        self.assertEqual((seeds, skipped), ({}, {"detail_unread": 1}))
        for seed in [s for v in seeds.values() for s in v]:
            self.assertNotIn("campusfrance", seed["official_url"])

    def test_read_caches_records_and_rereads_only_changed_entries(self):
        pages = {ll.CAMPUSBOURSES_LIST_URL: CB_LIST}
        pages.update({ll.CAMPUSBOURSES_DETAIL_URL.format(k): v for k, v in CB_DETAILS.items()})
        calls = []

        def fetch(url):
            calls.append(url)
            return (200, url, pages[url], None) if url in pages else (404, url, "", "http 404")
        state = run_mod.load_state("/nonexistent/state.json")
        req = run_mod.Requests(fetch, 50, lambda s: None)
        leads, seeds, skipped = run_mod.read_campusbourses(req, state, TODAY)
        self.assertEqual(leads, 6)
        self.assertEqual(len(calls), 1 + 5)  # the list and the five student or postdoc study/research entries
        self.assertEqual(state["campusbourses_pages"]["321"]["updated"], "2026-05-12")
        self.assertNotIn("@", json.dumps(state))
        calls.clear()
        changed = json.loads(CB_LIST)
        changed["programs"][0]["updatedAt"] = "2026-12-01"
        pages[ll.CAMPUSBOURSES_LIST_URL] = json.dumps(changed)
        run_mod.read_campusbourses(run_mod.Requests(fetch, 50, lambda s: None), state, TODAY)
        # 401 (a postdoc entry, kept since 2026-12-19) has no detail record in the fixture: an unread detail is read again
        self.assertEqual(calls, [ll.CAMPUSBOURSES_LIST_URL, ll.CAMPUSBOURSES_DETAIL_URL.format("321"),
                                 ll.CAMPUSBOURSES_DETAIL_URL.format("401")])

    def test_an_empty_list_is_a_failed_read(self):
        req = run_mod.Requests(lambda u: (200, u, '{"programs": []}', None), 5, lambda s: None)
        self.assertIsNone(run_mod.read_campusbourses(req, run_mod.load_state("/nonexistent"), TODAY))

    def test_every_source_has_a_reader(self):
        self.assertEqual(set(run_mod.READERS), set(run_mod.ORIGINS))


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


def NO_POST(url, payload):  # the EU portal's search service is never called by an offline test
    return 503, url, "", "http 503"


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
                                 sleep=lambda s: None, post=NO_POST, known=["https://maiamaster.org/"])
            with open(os.path.join(seeds_dir, "list_scholarships.json")) as handle:
                scholarships = json.load(handle)
            with open(os.path.join(seeds_dir, "list_fellowships.json")) as handle:
                fellowships = json.load(handle)
            self.assertEqual(len(fellowships), 2)  # the DAAD postdoc fellowship too (2026-12-19)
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
            run_mod.run(*args, fetch=self._fetch(self._pages()), max_requests=50, sleep=lambda s: None, post=NO_POST, known=[])
            path = os.path.join(seeds_dir, "list_scholarships.json")
            before = open(path).read()
            dead = lambda url: (503, url, "", "http 503")  # noqa: E731
            result = run_mod.run(*args, fetch=dead, max_requests=50, sleep=lambda s: None, post=NO_POST, known=[])
            self.assertEqual(result["report"]["emjm"]["outcome"], "failed")
            self.assertEqual(result["report"]["daad"]["outcome"], "failed")
            self.assertEqual(open(path).read(), before)
            run_mod.run(*args, fetch=dead, max_requests=50, sleep=lambda s: None, post=NO_POST, known=[], dry_run=True)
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
                        sleep=lambda s: None, post=NO_POST, known=[])
        self.assertLessEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()


class BuildSeedsGateTest(unittest.TestCase):
    def test_a_past_cycle_name_never_becomes_a_seed(self):
        from core import list_leads as ll
        entries = [{"id": "1", "name": "Bourse France Excellence 2023-2024"}, {"id": "2", "name": "Example Scholarship"}]

        def resolve(entry, category):
            return {"programme_name": entry["name"], "official_url": "https://uni.example.org/s{}".format(entry["id"])}, ""
        seeds, skipped = ll.build_seeds(entries, lambda e: ("scholarships", ""), resolve)
        self.assertEqual([s["programme_name"] for s in seeds["scholarships"]], ["Example Scholarship"])
        self.assertEqual(skipped, {"stale_year": 1})
