"""Organiser names from the organiser's own site (core/org_names, pipeline/org_names): offline."""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone

from categories import programme_enrich as enrich
from core import cc_discovery as cc
from core import org_names as on
from pipeline import org_names as pon
from pipeline import publish_supabase as ps
from pipeline import rowshape
from pipeline.polite_reader import PoliteReader
from pipeline import find_programmes as fp

TODAY = date(2026, 12, 16)
LOGO_NONE = {"state": "none", "checked_at": "2026-12-16"}
NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


def html(head="", title="", body="<p>x</p>"):
    return "<html><head><title>%s</title>%s</head><body>%s</body></html>" % (title, head, body)


def og(name):
    return '<meta property="og:site_name" content="%s">' % name


def ld(obj):
    return '<script type="application/ld+json">%s</script>' % json.dumps(obj)


class HostnameRuleTest(unittest.TestCase):
    def test_one_rule_shared(self):
        self.assertIs(ps._looks_like_hostname, on.is_hostname)
        for v in ("krellinst.org", "www.cis.mpg.de", "https://aauw.org/x"):
            self.assertTrue(on.is_hostname(v), v)
        for v in ("Krell Institute", "", None, "AAUW"):
            self.assertFalse(on.is_hostname(v), v)

    def test_host_of_name(self):
        self.assertEqual(on.host_of_name("https://www.krellinst.org/csgf"), "krellinst.org")
        self.assertEqual(on.host_of_name("Krell Institute"), "")


class AcceptTest(unittest.TestCase):
    def test_names_that_name_the_host(self):
        cases = [("Krell Institute", "krellinst.org"), ("AAUW", "aauw.org"), ("8VC", "8vc.com"),
                 ("Amazon Science", "amazon.science"), ("University Grants Commission", "ugc.ac.in"),
                 ("Hugging Face", "huggingface.co"), ("ACM", "awards.acm.org"),
                 ("Scholarship America", "scholarshipamerica.org")]
        for raw, host in cases:
            self.assertEqual(on.accept(raw, host), raw, raw)

    def test_segments_and_tidying(self):
        self.assertEqual(on.accept("Home | Krell Institute", "krellinst.org"), "Krell Institute")
        self.assertEqual(on.accept("AAUW : Empowering Women Since 1881", "aauw.org"), "AAUW")
        self.assertEqual(on.accept("Welcome to the Krell Institute", "krellinst.org"), "Krell Institute")

    def test_generic_rejected(self):
        for raw in ("Home", "Welcome", "Apply now", "WordPress", "Page not found", "Just a moment..."):
            self.assertIsNone(on.accept(raw, "krellinst.org"), raw)

    def test_aggregator_rejected(self):
        self.assertIsNone(on.accept("Unstop", "unstop.com"))
        self.assertIsNone(on.accept("Devpost", "devpost.com"))
        self.assertIsNone(on.accept("Major League Hacking", "mlh.io"))  # MLH's listing site

    def test_owner_named_on_its_organiser_run_host(self):
        self.assertEqual(on.accept("Major League Hacking", "fellowship.mlh.com"), "Major League Hacking")

    def test_hostname_and_sentence_rejected(self):
        self.assertIsNone(on.accept("krellinst.org", "krellinst.org"))
        self.assertIsNone(on.accept("Krell Institute is hiring.", "krellinst.org"))

    def test_page_title_rejected(self):
        # a programme's name, not the organisation's
        self.assertIsNone(on.accept("NSF Graduate Research Fellowship Program", "nsfgrfp.org"))
        self.assertIsNone(on.accept("Krell Fellowship", "krellinst.org", programme="Krell Fellowship"))

    def test_other_organisation_rejected(self):
        # a microsite's own name, a sponsor, a slogan: none names the host
        self.assertIsNone(on.accept("Build Your Future", "buildyourfuture.withgoogle.com"))
        self.assertEqual(on.accept("Google", "buildyourfuture.withgoogle.com"), "Google")
        self.assertIsNone(on.accept("Department of Energy", "krellinst.org"))

    def test_measured_false_names_rejected(self):
        # names a first homepage trial accepted wrongly (2026-12-16)
        cases = [("Offre de formation de l'École polytechnique", "programmes.polytechnique.edu"),
                 ("HSBC Candidate Portal", "apply.careers.hsbc.com"),
                 ("Select an NFMC Form To Submit", "forms.nfmc-music.org"),
                 ("We're Bethnal Green Ventures", "bethnalgreenventures.com"),
                 ("Life Science Incubator", "creagenincubator.com"),
                 ("Buyers Agent Accelerator", "elmspringaccelerator.com"),
                 ("pickeringfellowship", "pickeringfellowship.org"),
                 ("Chateaubriand Fellowship", "chateaubriand-fellowship.org"),
                 ("Amgen Scholars", "amgenscholars.com")]
        for raw, host in cases:
            self.assertIsNone(on.accept(raw, host), raw)

    def test_colon_segment(self):
        self.assertEqual(on.accept("College Preparation: College for North Carolina (CFNC)", "cfnc.org"),
                         "College for North Carolina (CFNC)")

    def test_shared_word_needs_exact_label(self):
        self.assertEqual(on.accept("Google Research", "research.google"), "Google Research")
        self.assertEqual(on.accept("Digital Health Accelerator", "digitalhealthaccelerator.com"),
                         "Digital Health Accelerator")

    def test_need_host_off_keeps_other_rules(self):
        self.assertEqual(on.accept("Graduate School", "mit.edu", need_host=False), "Graduate School")
        self.assertIsNone(on.accept("Home", "mit.edu", need_host=False))


class SectionLabelTest(unittest.TestCase):
    def test_section_label_is_not_the_organisation(self):
        self.assertIsNone(on.accept("Corporate NTU", "ntu.edu.sg"))
        self.assertEqual(on.accept("Nanyang Technological University", "ntu.edu.sg"),
                         "Nanyang Technological University")


class PageSourcesTest(unittest.TestCase):
    def test_og_site_name_first(self):
        page = html(og("Krell Institute") + ld({"@type": "Organization", "name": "Krell"}))
        self.assertEqual(on.home_name(page, "krellinst.org"), ("Krell Institute", "og_site_name"))

    def test_ld_organization(self):
        page = html(ld({"@context": "https://schema.org", "@graph": [
            {"@type": "WebPage", "name": "CSGF"}, {"@type": "EducationalOrganization", "name": "Krell Institute"}]}))
        self.assertEqual(on.home_name(page, "krellinst.org"), ("Krell Institute", "ld_org"))

    def test_ld_publisher(self):
        page = html(ld({"@type": "WebPage", "publisher": {"@type": "Organization", "name": "AAUW"}}))
        self.assertEqual(on.page_name(page, "https://www.aauw.org/x"), ("AAUW", "ld_org"))

    def test_ld_website(self):
        page = html(ld({"@type": "WebSite", "name": "Jane Street"}))
        self.assertEqual(on.home_name(page, "janestreet.com"), ("Jane Street", "ld_website"))

    def test_title_only_for_homepages(self):
        page = html(title="Home | Krell Institute")
        self.assertEqual(on.home_name(page, "krellinst.org"), ("Krell Institute", "title"))
        self.assertIsNone(on.page_name(page, "https://krellinst.org/csgf"))

    def test_sponsor_node_skipped_for_own_name(self):
        page = html(og("Home") + ld([{"@type": "Organization", "name": "Department of Energy"},
                                    {"@type": "Organization", "name": "Krell Institute"}]))
        self.assertEqual(on.home_name(page, "krellinst.org"), ("Krell Institute", "ld_org"))

    def test_no_name(self):
        self.assertIsNone(on.home_name(html(title="Welcome"), "krellinst.org"))
        self.assertIsNone(on.home_name("", "krellinst.org"))


class RecordTransitionsTest(unittest.TestCase):
    def test_none_is_due(self):
        self.assertTrue(on.due(None, TODAY))

    def test_ok_named(self):
        rec = on.next_record(None, "ok", TODAY, "https://k/", ("Krell Institute", "og_site_name"), LOGO_NONE)
        self.assertEqual((rec["state"], rec["name"], rec["source"]), ("named", "Krell Institute", "home_og_site_name"))
        self.assertFalse(on.due(rec, TODAY))
        self.assertTrue(on.due(rec, date(2027, 6, 15)))

    def test_ok_no_name(self):
        rec = on.next_record(None, "ok", TODAY, "https://k/")
        self.assertEqual(rec["state"], "no_name")
        self.assertIsNone(on.stated_name(rec))
        self.assertTrue(on.due(rec, date(2027, 2, 14)))

    def test_failed_backoff(self):
        rec = on.next_record(None, "failed", TODAY, "https://k/")
        self.assertEqual((rec["state"], rec["fail_count"], rec["retry_after"]), ("fetch_failed", 1, "2026-12-17"))
        rec = on.next_record(rec, "failed", date(2026, 12, 17), "https://k/")
        self.assertEqual((rec["fail_count"], rec["retry_after"]), (2, "2026-12-19"))

    def test_robots_blocked(self):
        rec = on.next_record(None, "robots", TODAY, "https://k/")
        self.assertEqual((rec["state"], rec["retry_after"]), ("robots_blocked", "2027-01-15"))

    def test_failed_read_keeps_name(self):
        named = on.next_record(None, "ok", TODAY, "https://k/", ("Krell Institute", "title"))
        rec = on.next_record(named, "failed", date(2027, 6, 20), "https://k/")
        self.assertEqual((rec["state"], rec["name"]), ("named", "Krell Institute"))
        self.assertEqual(on.stated_name(rec)["name"], "Krell Institute")

    def test_named_after_failures_resets(self):
        failed = on.next_record(None, "failed", TODAY, "https://k/")
        rec = on.next_record(failed, "ok", TODAY, "https://k/", ("Krell Institute", "title"))
        self.assertNotIn("fail_count", rec)

    def test_ok_without_name_drops_old_name(self):
        named = on.next_record(None, "ok", TODAY, "https://k/", ("Krell Institute", "title"))
        self.assertEqual(on.next_record(named, "ok", date(2027, 7, 1), "https://k/")["state"], "no_name")


def row(org="krellinst.org", **kw):
    return dict({"record_type": "programme", "programme_name": "DOE Computational Science Graduate Fellowship",
                 "organizer": org, "official_url": "https://www.krellinst.org/csgf/"}, **kw)


class ServedOrgTest(unittest.TestCase):
    def test_stated_name_beats_host(self):
        self.assertIsNone(rowshape.programme_org(row()))  # a bare host is never served as the organiser
        self.assertEqual(rowshape.programme_org_or_host(row()), "krellinst.org")  # the host org_names reads
        r = row(organizer_name={"name": "Krell Institute", "source": "home_title", "url": "https://k/"})
        self.assertEqual(rowshape.programme_org(r), "Krell Institute")
        self.assertEqual(rowshape.map_programme(r)["org"], "Krell Institute")

    def test_real_organiser_kept(self):
        r = row(org="Krell Institute", organizer_name={"name": "Other", "source": "home_title"})
        self.assertEqual(rowshape.programme_org(r), "Krell Institute")

    def test_summary_uses_stated_name(self):
        r = row(organizer_name={"name": "Krell Institute"})
        self.assertIn("offered by Krell Institute", enrich.build_summary(r))
        self.assertIn("offered by krellinst.org", enrich.build_summary(row()))


class ParentAndSiteNameTest(unittest.TestCase):
    def test_parent_host(self):
        self.assertEqual(on.parent_host("connect.wooster.edu"), "wooster.edu")
        self.assertEqual(on.parent_host("tigpsip.apps.sinica.edu.tw"), "sinica.edu.tw")
        self.assertEqual(on.parent_host("www.mcb.berkeley.edu"), "berkeley.edu")
        for host in ("wooster.edu", "www.wooster.edu", "foo.github.io", "x.wixsite.com", "a.netlify.app",
                     "sites.google.com", "fellowship.mlh.com", "acme.wd5.myworkdayjobs.com", ""):
            self.assertEqual(on.parent_host(host), "", host)

    def test_segmented_site_name_needs_a_segment_naming_the_host(self):
        # research-hub-graduate-dartmouth-edu-diversity-asure: og:site_name "GuariniGRAD | Guarini School of ..."
        self.assertIsNone(on.site_name("GuariniGRAD | Guarini School of Graduate and Advanced Studies",
                                       "graduate.dartmouth.edu"))
        self.assertIsNone(on.site_name("SPTHB THESIS Program | Step into a career that matters.", "spthb.org"))
        self.assertEqual(on.site_name("Home | Krell Institute", "krellinst.org"), "Krell Institute")
        self.assertEqual(on.site_name("Texas State University - San Marcos", "txst.edu"),
                         "Texas State University - San Marcos")  # a dash joins a real name
        self.assertEqual(on.site_name("Amazon Science", "amazon.science"), "Amazon Science")
        r = row(org="graduate.dartmouth.edu", official_url="https://graduate.dartmouth.edu/diversity/asure",
                site_name="GuariniGRAD | Guarini School of Graduate and Advanced Studies")
        self.assertIsNone(rowshape.programme_org(r))


class EnrichTest(unittest.TestCase):
    def test_read_captures_page_name(self):
        page = html(og("Krell Institute"), "CSGF | Krell")
        out = enrich.enrich_fields(page, "x", "https://www.krellinst.org/csgf/")
        self.assertEqual(out["_organizer_name"],
                         {"name": "Krell Institute", "source": "page_og_site_name", "url": "https://www.krellinst.org/csgf/"})

    def test_read_without_name(self):
        out = enrich.enrich_fields(html(og("Home")), "x", "https://www.krellinst.org/csgf/")
        self.assertNotIn("_organizer_name", out)


class CcOrganiserTest(unittest.TestCase):
    def test_generic_site_name_falls_through(self):
        self.assertEqual(cc.organiser_name("Fellowship | Krell Institute", "Home", "https://www.krellinst.org/x"),
                         "Krell Institute")
        self.assertEqual(cc.organiser_name("", "Graduate School", "https://mit.edu/x"), "Graduate School")


def fake_fetch(pages):
    calls = []

    def fetch(url):
        calls.append(url)
        if url not in pages:
            return 404, url, "", "http_404"
        value = pages[url]
        if value == "robots":
            return None, url, "", "robots"
        return 200, url, value, None
    fetch.calls = calls
    return fetch


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def run_(self, rows, pages, category="fellowships", **kw):
        fetch = fake_fetch(pages)
        out = pon.run(rows, category, now=NOW, fetch=fetch, state_dir=self.dir, sleep=lambda s: None,
                      allowed=lambda u: True, **kw)
        return out, fetch

    def test_reads_once_per_host_and_applies(self):
        rows = [row(), row(programme_name="Other"), row(org="aauw.org")]
        out, fetch = self.run_(rows, {"https://krellinst.org/": html(og("Krell Institute"))})
        self.assertEqual(sorted(fetch.calls), ["https://aauw.org/", "https://krellinst.org/"])
        self.assertEqual([r.get("organizer_name", {}).get("name") for r in rows], ["Krell Institute"] * 2 + [None])
        self.assertEqual((out["named"], out["failed"], out["named_rows"], out["changed"]), (1, 1, 2, 2))
        with open(os.path.join(self.dir, "fellowships.json")) as fh:
            saved = json.load(fh)["hosts"]
        self.assertEqual(saved["krellinst.org"]["state"], "named")
        self.assertEqual(saved["aauw.org"]["state"], "fetch_failed")

    def test_second_run_no_fetch(self):
        self.run_([row()], {"https://krellinst.org/": html(og("Krell Institute"))})
        rows = [row()]
        out, fetch = self.run_(rows, {}, category="scholarships")  # another category: reads all files
        self.assertEqual(fetch.calls, [])
        self.assertEqual(rows[0]["organizer_name"]["name"], "Krell Institute")

    def test_cap(self):
        rows = [row(org="a%d.org" % i, official_url="https://a%d.org/p" % i) for i in range(5)]
        out, fetch = self.run_(rows, {}, cap=2)
        self.assertEqual((len(fetch.calls), out["deferred"]), (2, 3))

    def test_robots(self):
        out, _ = self.run_([row()], {"https://krellinst.org/": "robots"})
        self.assertEqual(out["blocked"], 1)

    def test_bot_challenge_is_failed_read(self):
        challenge = "<html><script>window._cf_chl_opt={}</script><title>Krell Institute</title></html>"
        out, _ = self.run_([row()], {"https://krellinst.org/": challenge})
        self.assertEqual((out["failed"], out["named"]), (1, 0))

    def test_page_name_untouched_and_not_read(self):
        r = row(organizer_name={"name": "Krell Institute", "source": "page_og_site_name", "url": "u"})
        out, fetch = self.run_([r], {"https://krellinst.org/": html(og("Other Krell Institute"))})
        self.assertEqual((out.get("hostname_rows", 0), r["organizer_name"]["source"]), (0, "page_og_site_name"))

    def test_aggregator_and_shared_hosts_never_read(self):
        out, fetch = self.run_([row(org="devpost.com", official_url="https://devpost.com/x"),
                                row(org="sites.google.com", official_url="https://sites.google.com/view/x")], {})
        self.assertEqual(fetch.calls, [])

    def test_name_removed_when_host_loses_it(self):
        r = row(organizer_name={"name": "Krell Institute", "source": "home_title", "url": "u"})
        rec = on.next_record(None, "ok", TODAY, "https://krellinst.org/", None, LOGO_NONE)
        pon.save("fellowships", {"krellinst.org": rec}, self.dir)
        out, fetch = self.run_([r], {})
        self.assertNotIn("organizer_name", r)
        self.assertEqual(fetch.calls, [])

    def test_non_programme_and_named_rows_skipped(self):
        rows = [dict(row(org="Krell Institute"), record_type="hackathon"), row(org="Krell Institute"),
                dict(row(), record_type="job")]
        out, fetch = self.run_(rows, {"https://krellinst.org/": html(og("Krell Institute"))})
        self.assertEqual(fetch.calls, ["https://krellinst.org/"])  # read once, for the logo only
        self.assertEqual((out.get("named_rows", 0), out.get("hostname_rows", 0)), (0, 0))
        self.assertTrue(all("organizer_name" not in r for r in rows))

    def test_hackathon_without_organiser_named_by_its_own_site(self):
        # hackathon:https://almadenhacks.com, beaconhacks.com, earthhacks.dev, Devfolio events on their own
        # domain (Innerve 11.0 on innerve.tech): no organiser from the source, the event's own site names it.
        rows = [{"record_type": "hackathon", "title": "Almaden Hacks", "official_url": "https://almadenhacks.com"},
                {"record_type": "hackathon", "title": "Innerve 11.0", "organizer": "innerve.tech",
                 "official_url": "https://www.innerve.tech/"},
                {"record_type": "hackathon", "title": "Some Hack", "official_url": "https://somehack.devpost.com/"}]
        pages = {"https://almadenhacks.com/": html(title="Almaden Hacks | Silicon Valley's high school hackathon"),
                 "https://innerve.tech/": html(og("Innerve"))}
        out, fetch = self.run_(rows, pages, category="hackathons")
        self.assertEqual([r.get("organizer_name", {}).get("name") for r in rows], ["Almaden Hacks", "Innerve", None])
        self.assertEqual(pon.needs_name(rows[2]), "")  # an aggregator's host never names an organiser
        self.assertEqual([rowshape.map_hackathon(r)["org"] for r in rows], ["Almaden Hacks", "Innerve", None])

    def test_hackathon_stated_organiser_wins(self):
        r = {"record_type": "hackathon", "organizer": "Purdue University student organisers",
             "official_url": "https://boilermake.org/"}
        self.assertEqual(pon.needs_name(r), "")
        self.assertEqual(rowshape.hackathon_org(dict(r, organizer_name={"name": "BoilerMake"})),
                         "Purdue University student organisers")
        self.assertIsNone(rowshape.hackathon_org({"organizer": "innerve.tech"}))  # never a bare host

    def test_subdomain_takes_parent_domain_name(self):
        # connect.wooster.edu (homepage fails), summerprogram.unl.edu, tigpsip.apps.sinica.edu.tw: the subdomain's
        # own homepage states no name; the domain it belongs to does.
        rows = [row(org="connect.wooster.edu", official_url="https://connect.wooster.edu/register?id=1"),
                row(org="tigpsip.apps.sinica.edu.tw", official_url="https://tigpsip.apps.sinica.edu.tw/index.php")]
        pages = {"https://tigpsip.apps.sinica.edu.tw/": html(title="TIGP Summer Internship Program"),
                 "https://wooster.edu/": html(title="Home | The College of Wooster"),
                 "https://sinica.edu.tw/": html(og("Academia Sinica"))}
        out, fetch = self.run_(rows, pages)
        self.assertEqual(sorted(fetch.calls), ["https://connect.wooster.edu/", "https://sinica.edu.tw/",
                                               "https://tigpsip.apps.sinica.edu.tw/", "https://wooster.edu/"])
        self.assertEqual([r["organizer_name"]["name"] for r in rows], ["The College of Wooster", "Academia Sinica"])
        self.assertEqual(rows[0]["organizer_name"]["source"], "parent_home_title")
        self.assertEqual(rowshape.map_programme(rows[0])["org"], "The College of Wooster")

    def test_subdomain_own_name_beats_parent(self):
        records = {"datahacks.ds3ucsd.com": on.next_record(None, "ok", TODAY, "u", ("DS3 DataHacks", "title")),
                   "ds3ucsd.com": on.next_record(None, "ok", TODAY, "u", ("DS3 UCSD", "title"))}
        self.assertEqual(pon.host_name("datahacks.ds3ucsd.com", records)["name"], "DS3 DataHacks")
        self.assertIsNone(pon.host_name("foo.github.io", {"github.io": records["ds3ucsd.com"]}))

    def test_dry_run_writes_nothing(self):
        self.run_([row()], {"https://krellinst.org/": html(og("Krell Institute"))}, dry_run=True)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "fellowships.json")))

    def test_newest_record_wins_across_files(self):
        old = on.next_record(None, "ok", date(2026, 1, 1), "u", ("Old Krell Institute", "title"))
        new = on.next_record(None, "ok", TODAY, "u", ("Krell Institute", "title"))
        pon.save("grants", {"krellinst.org": old}, self.dir)
        pon.save("research", {"krellinst.org": new}, self.dir)
        self.assertEqual(pon.load_all(self.dir)["krellinst.org"]["name"], "Krell Institute")


class PoliteReaderHomepageTest(unittest.TestCase):
    def test_homepage_read_once(self):
        fetch = fake_fetch({"https://krellinst.org/": "<html>k</html>"})
        reader = PoliteReader(fetch, fp.Budget(10, sleep=lambda s: None), allowed=lambda u: True)
        self.assertEqual(reader.homepage("krellinst.org")[0], "ok")
        self.assertEqual(reader.homepage("https://krellinst.org/csgf/x")[0], "ok")
        self.assertEqual(fetch.calls, ["https://krellinst.org/"])


if __name__ == "__main__":
    unittest.main()
