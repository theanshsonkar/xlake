import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import aggregators  # noqa: E402
from core import eu_cascade as ec  # noqa: E402
from pipeline import list_leads as run_mod  # noqa: E402

TODAY = date(2026, 12, 16)


def result(name="Acme Robotics Open Call", project="Acme - Robotics and AI for SMEs", acronym="ACME",
           status=ec.STATUS_OPEN, deadline="2027-02-01", opens="2026-11-01", description="", further="", cid="1"):
    meta = {"type": ["8"], "caName": [name], "projectName": [project], "projectAcronym": [acronym],
            "status": [status], "deadlineDate": [deadline + "T22:59:00.000+0000"],
            "startDate": [opens + "T00:00:00.000+0000"], "ccm2Id": [cid],
            "description": [description], "furtherInformation": [further]}
    return {"reference": cid, "metadata": meta}


def response(*results, total=None):
    return json.dumps({"totalResults": len(results) if total is None else total, "results": list(results)})


GOOD = dict(description="<p>SMEs and start-ups can receive up to 60,000 euro for robotics solutions.</p>",
            further='Apply at <a href="https://acme-robotics.eu/open-call/">the call page</a>. Contact: jo@acme.eu +49 123 456 7890')


def call(**kw):
    return ec.parse_search(response(result(**kw)))[1][0]


class ParseTests(unittest.TestCase):
    def test_parse_reads_the_call_fields(self):
        total, calls = ec.parse_search(response(result(**GOOD)))
        self.assertEqual(total, 1)
        self.assertEqual(calls[0]["name"], "Acme Robotics Open Call")
        self.assertEqual(calls[0]["deadline"], "2027-02-01")
        self.assertEqual(calls[0]["project"], "Acme - Robotics and AI for SMEs")

    def test_other_record_types_and_bad_responses(self):
        other = result()
        other["metadata"]["type"] = ["1"]
        self.assertEqual(ec.parse_search(response(other))[1], [])
        self.assertIsNone(ec.parse_search("not json"))
        self.assertIsNone(ec.parse_search('{"results": []}'))
        self.assertIsNone(ec.parse_search('{"totalResults": "x", "results": []}'))

    def test_plain_text_drops_tags_emails_and_phones(self):
        text = ec.plain_text("<p>Write to <b>jo@acme.eu</b> or +49 123 456 7890 &amp; apply</p>")
        self.assertEqual(text, "Write to or & apply")


class OpenTests(unittest.TestCase):
    def test_open_with_a_deadline_ahead(self):
        self.assertEqual(ec.is_open(call(), TODAY), (True, "open"))

    def test_each_way_a_call_is_not_open(self):
        self.assertEqual(ec.is_open(call(status=ec.STATUS_FORTHCOMING), TODAY)[1], "not_open_yet")
        self.assertEqual(ec.is_open(call(status="31094503"), TODAY)[1], "not_open")
        self.assertEqual(ec.is_open(call(deadline="2026-12-16"), TODAY)[1], "deadline_passed")
        self.assertEqual(ec.is_open(call(deadline="2026-06-01"), TODAY)[1], "deadline_passed")
        self.assertEqual(ec.is_open(call(deadline=""), TODAY)[1], "no_deadline")
        self.assertEqual(ec.is_open(call(opens="2027-01-05"), TODAY)[1], "not_open_yet")


class AudienceTests(unittest.TestCase):
    def test_startups_and_smes(self):
        self.assertEqual(ec.audience(call(**GOOD)), ("grants", "ok"))
        self.assertEqual(ec.audience(call(name="Cyber accelerator for start-ups", **GOOD))[0], "startup_founder")

    def test_people_programmes_and_partner_calls_are_left_out(self):
        self.assertEqual(ec.audience(call(name="Master Scholarship Call", **GOOD))[1], "people_programme")
        self.assertEqual(ec.audience(call(name="Summer Internship Open Call", **GOOD))[1], "people_programme")
        self.assertEqual(ec.audience(call(name="Call for local authorities", **GOOD))[1], "partner_call")
        self.assertEqual(ec.audience(call(project="European Partnership for AI research", **GOOD))[1], "partner_call")

    def test_institutions_only_text(self):
        only = call(project="Acme Robotics", description="Universities and research organisations may apply.")
        self.assertEqual(ec.audience(only)[1], "institutions_only")
        mixed = call(project="Acme Robotics", description="Universities, start-ups and SMEs may apply.")
        self.assertEqual(ec.audience(mixed)[1], "ok")


class TechTests(unittest.TestCase):
    def test_tech_by_name_project_or_text(self):
        self.assertTrue(ec.tech_verdict(call(**GOOD), "grants")[0])
        self.assertFalse(ec.tech_verdict(call(name="Open Call", project="Fashion hub", description="Tailors."), "grants")[0])

    def test_a_generic_technology_word_does_not_make_a_biotech_call_tech(self):
        biotech = call(name="Technology Validation Call", project="Food Business Plan",
                       further="Supports biotech start-ups with TRL 4-6 technologies.")
        self.assertEqual(ec.tech_verdict(biotech, "grants"), (False, "other_field"))


class LinkTests(unittest.TestCase):
    def link(self, further, **kw):
        return ec.call_link(call(further=further, **kw))

    def test_the_organisers_call_page(self):
        self.assertEqual(self.link("see https://acme-robotics.eu/open-call/ now"),
                         ("https://acme-robotics.eu/open-call/", "ok"))

    def test_tracking_parameters_and_redirectors_are_removed(self):
        url = "https://www.google.com/url?q=https://acme-robotics.eu/open-call-2/%26x&source=gmail"
        self.assertEqual(ec.unwrap(url), "https://acme-robotics.eu/open-call-2/&x")
        self.assertEqual(self.link("https://acme-robotics.eu/open-call/?utm_source=a&gclid=b")[0],
                         "https://acme-robotics.eu/open-call/")

    def test_eu_portal_files_forms_logins_and_front_pages_are_never_the_page(self):
        for bad in ("https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities/x",
                    "https://acme-robotics.eu/files/call.pdf", "https://docs.google.com/forms/d/1/edit",
                    "https://acme-robotics.eu/login", "https://acme-robotics.eu/", "https://www.youtube.com/watch?v=1"):
            self.assertEqual(self.link(bad), (None, "no_call_page"), bad)

    def test_a_link_that_names_neither_the_call_nor_the_project_is_another_page(self):
        self.assertEqual(self.link("https://university.example.org/department/physics"), (None, "no_call_page"))

    def test_the_project_name_in_the_address_is_enough(self):
        self.assertEqual(self.link("https://acme-robotics.eu/about-the-fund")[1], "ok")

    def test_a_platform_only_call_is_dropped_never_seeded_with_the_platform(self):
        for platform in ("https://www.f6s.com/acme/apply", "https://acme.fundingbox.com/x/apply",
                         "https://cascadefunding.sploro.eu/apply/program/acme", "https://opportunities.getonepass.eu/open-opportunities/acme/call",
                         "https://acme-call.evalato.com/", "https://acme.b2match.com/apply", "https://x.grantplatform.com/apply"):
            self.assertEqual(self.link(platform), (None, "platform_only"), platform)

    def test_an_official_link_beats_a_platform_link(self):
        got = self.link("https://www.f6s.com/acme/apply https://acme-robotics.eu/open-call/")
        self.assertEqual(got, ("https://acme-robotics.eu/open-call/", "ok"))

    def test_platform_hosts_are_in_the_shared_lists(self):
        for host in ("f6s.com", "fundingbox.com", "grantplatform.com", "sploro.eu", "getonepass.eu", "evalato.com",
                     "b2match.com"):
            self.assertTrue(aggregators.is_aggregator_host(host), host)
            self.assertTrue(aggregators.is_aggregator_host("www.x." + host), host)
            self.assertFalse(aggregators.is_official_url("https://x." + host + "/a"), host)


class RegionTests(unittest.TestCase):
    def test_region_from_the_call(self):
        self.assertEqual(ec.region_of(call(name="Support for start-ups registered in Estonia")), "Estonia")
        self.assertEqual(ec.region_of(call(description="Applicants must be established in Hungary.")), "Hungary")
        self.assertEqual(ec.region_of(call(description="Established in Hungary or based in Poland.")), "Europe")
        self.assertEqual(ec.region_of(call(**GOOD)), "Europe")


class JudgeTests(unittest.TestCase):
    def test_a_good_call_is_kept(self):
        v = ec.judge(call(**GOOD), TODAY)
        self.assertTrue(v["keep"])
        self.assertEqual((v["category"], v["url"], v["organizer"]),
                         ("grants", "https://acme-robotics.eu/open-call/", "Acme - Robotics and AI for SMEs"))

    def test_the_first_failing_rule_is_named(self):
        self.assertEqual(ec.judge(call(deadline="2026-01-01", **GOOD), TODAY)["rule"], "deadline_passed")
        self.assertEqual(ec.judge(call(name="Master Scholarship", **GOOD), TODAY)["rule"], "people_programme")
        # every field is kept (2026-12-19): a non-tech call is judged by the later rules (here: no page of its own)
        tailor = ec.judge(call(name="Tailor Call", project="Tailors", description="SMEs may apply."), TODAY)
        self.assertEqual((tailor["rule"], tailor["tech_why"]), ("no_call_page", "none"))
        self.assertEqual(ec.judge(call(description=GOOD["description"], further="https://www.f6s.com/acme/apply"),
                                  TODAY)["rule"], "platform_only")

    def test_no_contact_data_reaches_a_verdict_or_seed(self):
        verdict = ec.judge(call(**GOOD), TODAY)
        seeds, _ = ec.seeds_for([verdict])
        text = json.dumps([verdict, seeds])
        self.assertNotIn("@", text)
        self.assertNotIn("7890", text)


class SeedTests(unittest.TestCase):
    def test_seeds_per_category_and_skip_counts(self):
        verdicts = [ec.judge(call(**GOOD), TODAY),
                    ec.judge(call(name="Start-up accelerator", cid="2", **GOOD), TODAY),
                    ec.judge(call(deadline="2026-01-01", cid="3", **GOOD), TODAY)]
        seeds, skipped = ec.seeds_for(verdicts)
        self.assertEqual({k: len(v) for k, v in seeds.items()}, {"grants": 1})  # the second reads the same page
        self.assertEqual(skipped["same_page"], 1)
        self.assertEqual(skipped["deadline_passed"], 1)
        seed = seeds["grants"][0]
        self.assertEqual(seed["seed_origin"], ec.SEED_ORIGIN)
        self.assertEqual(seed["official_url"], "https://acme-robotics.eu/open-call/")
        self.assertEqual(seed["source_kind"], "official")
        self.assertEqual(seed["region_hint"], "Europe")


class PostTests(unittest.TestCase):
    def test_the_search_is_posted_as_json_parts_of_a_multipart_form(self):
        from core import webfetch
        seen = {}

        class Resp:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def getcode(self):
                return 200

            def read(self, n=-1):
                return b"{}"

        def opener(req, timeout):
            seen["req"] = req
            return Resp()
        status, _url, body, err = webfetch.post_json(ec.SEARCH_URL.format(size=5, page=1), ec.search_payload(),
                                                     opener=opener, polite=False)
        self.assertEqual((status, body, err), (200, "{}", None))
        req = seen["req"]
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.get_header("Content-type").startswith("multipart/form-data; boundary="))
        data = req.data.decode("utf-8")
        self.assertIn('name="query"', data)
        self.assertIn('"31094502"', data)
        self.assertIn('name="languages"', data)


class ReaderTests(unittest.TestCase):
    """The reader through ``pipeline.list_leads.run`` with a stubbed search service."""

    def post(self, pages):
        queue = list(pages)

        def post(url, payload):
            self.assertEqual(payload["query"], ec.SEARCH_QUERY)
            if not queue:
                return 503, url, "", "http 503"
            return 200, url, queue.pop(0), None
        return post

    def run_it(self, tmp, post, source="eu_cascade", **kw):
        return run_mod.run(source, os.path.join(tmp, "state.json"), os.path.join(tmp, "seeds"), TODAY,
                           fetch=lambda u: (503, u, "", "down"), max_requests=20, sleep=lambda s: None, post=post,
                           known=[], known_names=[], **kw)

    def seeds_path(self, tmp, stem="grants"):
        return os.path.join(tmp, "seeds", "list_{}.json".format(stem))

    def test_a_read_writes_grant_and_startup_seeds_and_state(self):
        page = response(result(**GOOD),
                        result(name="Start-up Cyber Accelerator", project="Cyber Hub", acronym="CHUB", cid="2",
                               description="Cybersecurity start-ups and founders.",
                               further="https://cyberhub.example.org/accelerator/"),
                        result(deadline="2026-01-01", cid="3", **GOOD))
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_it(tmp, self.post([page]))
            self.assertEqual(out["report"]["eu_cascade"]["outcome"], "ok")
            self.assertEqual(len(json.load(open(self.seeds_path(tmp)))), 1)
            self.assertEqual(len(json.load(open(self.seeds_path(tmp, "startup_founder")))), 1)
            self.assertEqual(json.load(open(os.path.join(tmp, "state.json")))["sources"]["eu_cascade"]["leads"], 3)

    def test_it_merges_with_hub_seeds_and_never_overwrites_them(self):
        hub = {"programme_id": "hub-1", "programme_name": "Hub programme", "official_url": "https://hub.example.com/p",
               "seed_origin": "programme_hub"}
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "seeds"))
            json.dump([hub], open(self.seeds_path(tmp), "w"))
            self.run_it(tmp, self.post([response(result(**GOOD))]))
            origins = sorted(s["seed_origin"] for s in json.load(open(self.seeds_path(tmp))))
            self.assertEqual(origins, ["eu_cascade", "programme_hub"])

    def test_a_failed_zero_or_partial_read_keeps_the_cached_seeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_it(tmp, self.post([response(result(**GOOD))]))
            before = open(self.seeds_path(tmp)).read()
            for bad in (["not json"], [], [response(total=0)], [response(result(**GOOD), total=5)],
                        [response(result(**GOOD), total=2), response(total=2)]):
                out = self.run_it(tmp, self.post(bad))
                self.assertEqual(out["report"]["eu_cascade"]["outcome"], "failed", bad)
                self.assertEqual(open(self.seeds_path(tmp)).read(), before, bad)

    def test_a_sharp_drop_in_the_number_of_calls_is_a_failed_read(self):
        many = [result(cid=str(i), **GOOD) for i in range(10)]
        with tempfile.TemporaryDirectory() as tmp:
            self.run_it(tmp, self.post([response(*many)]))
            before = open(self.seeds_path(tmp)).read()
            out = self.run_it(tmp, self.post([response(result(**GOOD))]))
            self.assertEqual(out["report"]["eu_cascade"]["outcome"], "failed")
            self.assertEqual(open(self.seeds_path(tmp)).read(), before)

    def test_a_second_page_is_read_when_the_total_says_so(self):
        first = response(result(cid="1", **GOOD), total=2)
        second = response(result(cid="2", name="Other Robotics Call", further="https://acme-robotics.eu/open-call-b/",
                                 description=GOOD["description"]), total=2)
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_it(tmp, self.post([first, second]))
            self.assertEqual(out["report"]["eu_cascade"]["leads"], 2)
            self.assertEqual(len(json.load(open(self.seeds_path(tmp)))), 2)

    def test_a_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_it(tmp, self.post([response(result(**GOOD))]), dry_run=True)
            self.assertFalse(os.path.exists(self.seeds_path(tmp)))

    def test_a_seed_whose_page_another_seed_already_reads_is_left_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = run_mod.run("eu_cascade", os.path.join(tmp, "s.json"), os.path.join(tmp, "d"), TODAY,
                              fetch=lambda u: (503, u, "", "down"), sleep=lambda s: None,
                              post=self.post([response(result(**GOOD))]), known=["https://acme-robotics.eu/open-call"],
                              known_names=[])
            self.assertEqual(out["report"]["covered_grants"], 1)
            self.assertEqual(out["seeds"]["grants"], [])


if __name__ == "__main__":
    unittest.main()
