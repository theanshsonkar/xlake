import json
import os
import tempfile
import unittest
from collections import Counter
from datetime import date

from core import ror
from core import university_programmes as up
from pipeline import find_programmes as fp
from pipeline import university_programmes as pu
from pipeline.polite_reader import PoliteReader

TODAY = date(2026, 12, 16)


def ror_item(name="Example University", host="https://www.example.edu", cc="US", types=("education",),
             status="active", ext=("wikidata",), rels=()):
    return {"id": "https://ror.org/0abc", "status": status, "types": list(types),
            "names": [{"types": ["ror_display", "label"], "value": name}],
            "links": [{"type": "wikipedia", "value": "https://en.wikipedia.org/wiki/X"},
                      {"type": "website", "value": host}],
            "domains": [], "external_ids": [{"type": t} for t in ext],
            "locations": [{"geonames_details": {"country_code": cc}}],
            "relationships": [{"type": t} for t in rels]}


def page(title, main, h1="", nav="Current Students Prospective Students Alumni Giving"):
    return ("<html><head><title>{}</title></head><body><nav>{}</nav><header>Apply now</header>"
            "<main><h1>{}</h1><p>{}</p></main><footer>Staff are eligible for parking</footer></body></html>"
            ).format(title, nav, h1, main)


EXTERNAL = ("The scholarship is open to international students who apply for admission to an undergraduate degree. "
            "Eligibility: applicants must hold an offer. The deadline is 15 March. " * 3)


class RorTests(unittest.TestCase):
    def test_website_host_not_wikipedia(self):
        o = ror.parse_org(ror_item())
        self.assertEqual((o["host"], o["url"], o["cc"], o["kind"]),
                         ("example.edu", "https://www.example.edu/", "US", "education"))

    def test_inactive_and_other_types_dropped(self):
        self.assertIsNone(ror.parse_org(ror_item(status="withdrawn")))
        self.assertIsNone(ror.parse_org(ror_item(types=("company",))))

    def test_facility_needs_wikidata_and_institute_name(self):
        self.assertIsNotNone(ror.parse_org(ror_item("Raman Research Institute", types=("facility",))))
        self.assertIsNone(ror.parse_org(ror_item("Raman Research Institute", types=("facility",), ext=())))
        self.assertIsNone(ror.parse_org(ror_item("City Hospital", types=("facility",))))

    def test_generic_website_dropped(self):
        self.assertIsNone(ror.parse_org(ror_item(host="https://sites.google.com/x")))

    def test_score_prefers_universities_with_children(self):
        big = ror.parse_org(ror_item(rels=("child",) * 4))
        small = ror.parse_org(ror_item("Example College", ext=(), rels=("parent",)))
        self.assertGreater(big["score"], small["score"])

    def test_complete_read_replaces_country_only(self):
        reg = {"fetched": {}, "orgs": [{"host": "old.edu", "cc": "US", "score": 1, "name": "Old"},
                                       {"host": "x.ac.in", "cc": "IN", "score": 1, "name": "X"}]}
        new = ror.merge_country(reg, "US", [{"host": "new.edu", "cc": "US", "score": 2, "name": "New"},
                                            {"host": "new.edu", "cc": "US", "score": 5, "name": "New U"}], TODAY)
        self.assertEqual(sorted(o["host"] for o in new["orgs"]), ["new.edu", "x.ac.in"])
        self.assertEqual(next(o for o in new["orgs"] if o["host"] == "new.edu")["score"], 5)
        self.assertEqual(new["fetched"]["US"], "2026-12-16")
        other = ror.merge_country(reg, "US", [{"host": "abroad.org", "cc": "EE", "score": 1, "name": "A"}], TODAY)
        self.assertNotIn("abroad.org", [o["host"] for o in other["orgs"]])

    def test_is_complete(self):
        self.assertTrue(ror.is_complete(97, 100))
        self.assertFalse(ror.is_complete(40, 100))
        self.assertFalse(ror.is_complete(0, 0))

    def test_countries_due(self):
        reg = {"fetched": {"US": "2026-12-01", "IN": "2026-10-01"}}
        self.assertEqual(ror.countries_due(reg, ["US", "IN", "GB"], TODAY), ["GB", "IN"])

    def test_pick_round_robin_new_first(self):
        reg = {"orgs": [{"host": "a.edu", "cc": "US", "score": 9}, {"host": "b.edu", "cc": "US", "score": 1},
                        {"host": "c.ac.in", "cc": "IN", "score": 3}, {"host": "d.edu", "cc": "US", "score": 20}]}
        state = {"d.edu": ror.scan_record("ok", 2, date(2026, 1, 1))}
        picked = [o["host"] for o in ror.pick_hosts(reg, state, TODAY, ["US", "IN"], 4)]
        self.assertEqual(picked, ["a.edu", "c.ac.in", "b.edu", "d.edu"])
        state["d.edu"] = ror.scan_record("ok", 2, TODAY)
        self.assertNotIn("d.edu", [o["host"] for o in ror.pick_hosts(reg, state, TODAY, ["US", "IN"], 4)])


class ScanStateTests(unittest.TestCase):
    def test_ok_with_seeds(self):
        r = ror.scan_record("ok", 2, TODAY)
        self.assertEqual((r["outcome"], r["next"], r["total"]), ("ok", "2027-04-15", 2))

    def test_ok_without_seeds_is_empty(self):
        self.assertEqual(ror.scan_record("ok", 0, TODAY)["outcome"], "empty")

    def test_blocked_retries_in_30_days(self):
        self.assertEqual(ror.scan_record("blocked", 0, TODAY)["days"], 30)

    def test_failed_doubles(self):
        first = ror.scan_record("failed", 0, TODAY)
        second = ror.scan_record("failed", 0, TODAY, first)
        self.assertEqual((first["days"], second["days"]), (7, 14))
        self.assertEqual(ror.scan_record("ok", 1, TODAY, second)["days"], 120)

    def test_due(self):
        self.assertTrue(ror.due(None, TODAY))
        self.assertFalse(ror.due(ror.scan_record("ok", 1, TODAY), TODAY))


class UrlGateTests(unittest.TestCase):
    H = "example.edu"

    def ok(self, url, anchor=""):
        return up.url_reason(url, self.H, anchor)

    def test_programme_pages_pass(self):
        for u in ("https://www.example.edu/admissions/international-scholarships",
                  "https://finaid.example.edu/scholarships/entrance-scholarship",
                  "https://www.example.edu/summer-research-program"):
            self.assertEqual(self.ok(u), "", u)

    def test_front_pages(self):
        self.assertEqual(self.ok("https://www.example.edu/", "Scholarships"), "home")
        self.assertEqual(self.ok("https://surf.example.edu/"), "")
        self.assertEqual(self.ok("https://knight.example.edu/", "Knight Fellowship"), "")
        self.assertEqual(self.ok("https://chemistry.example.edu/", "Chemistry"), "home")

    def test_anchor_word_counts(self):
        self.assertEqual(self.ok("https://www.example.edu/srp", "Summer Research Programme"), "")
        self.assertEqual(self.ok("https://www.example.edu/srp-info"), "no_programme_word")

    def test_off_site_and_campus_hosts(self):
        self.assertEqual(self.ok("https://other.edu/scholarships"), "off_site")
        self.assertEqual(self.ok("https://digitalcommons.example.edu/scholarship/x"), "campus_host")
        self.assertEqual(self.ok("https://catalog.example.edu/scholarships"), "campus_host")
        self.assertEqual(self.ok("https://giving.example.edu/scholarships"), "campus_host")

    def test_campus_segments_and_words(self):
        self.assertEqual(self.ok("https://www.example.edu/current-students/scholarships"), "campus_segment")
        self.assertEqual(self.ok("https://www.example.edu/alumni/fellowship"), "campus_segment")
        self.assertEqual(self.ok("https://www.example.edu/postdoc/fellowships"), "campus_segment")
        self.assertEqual(self.ok("https://www.example.edu/aid/endowed-scholarships"), "campus_word")
        self.assertEqual(self.ok("https://www.example.edu/aid/external-scholarships"), "campus_segment")
        self.assertEqual(self.ok("https://www.example.edu/news/scholarship-winners"), "campus_segment")

    def test_news_press_and_tax_paths(self):
        self.assertEqual(self.ok("https://www.example.edu/press-room/scholarships-awarded"), "campus_word")
        self.assertEqual(self.ok("https://grad.example.edu/the_wire/daad-scholarship.html"), "campus_word")
        self.assertEqual(self.ok("https://www.example.edu/news-events/summer-student-scholarship"), "campus_word")
        self.assertEqual(self.ok("https://www.example.edu/finance/taxinformation/scholarships.html"), "campus_word")

    def test_files_dates_and_past_years(self):
        self.assertEqual(self.ok("https://www.example.edu/scholarship.pdf"), "file_or_dated")
        self.assertEqual(self.ok("https://www.example.edu/2024/05/fellowship"), "file_or_dated")
        self.assertEqual(self.ok("https://www.example.edu/surf-2019"), "past_year")
        self.assertEqual(self.ok("https://www.example.edu/surf-2027"), "")

    def test_research_institute_domain(self):
        self.assertEqual(up.site_domain("www.tifr.res.in"), "tifr.res.in")
        self.assertEqual(up.url_reason("https://www.ncbs.res.in/summer-research", "tifr.res.in"), "off_site")
        self.assertEqual(up.site_domain("surf.caltech.edu"), "caltech.edu")

    def test_hub_links_skip_news(self):
        links = {"https://news.example.edu/story/scholarship-gift": "Scholarship gift",
                 "https://finaid.example.edu/": "Financial Aid", "https://www.example.edu/admissions": "Admissions"}
        self.assertEqual(up.hub_links(links, "example.edu"),
                         ["https://finaid.example.edu/", "https://www.example.edu/admissions"])


class NameGateTests(unittest.TestCase):
    def test_name_from_title_part(self):
        self.assertEqual(up.programme_name("International Merit Scholarship | Example University", "", "Example"),
                         "International Merit Scholarship")

    def test_generic_and_bad_names(self):
        org = "Example University"
        self.assertEqual(up.name_reason("Scholarships", org), "generic_name")
        self.assertEqual(up.name_reason("Example University Scholarships and Financial Aid", org), "bad_name")
        self.assertEqual(up.name_reason("Scholarships for Current Students", org), "bad_name")
        self.assertEqual(up.name_reason("Postdoctoral Fellowships", org), "bad_name")
        self.assertEqual(up.name_reason("External Scholarships", org), "bad_name")
        self.assertEqual(up.name_reason("Fellowship Recipients", org), "bad_name")
        self.assertEqual(up.name_reason("Endowed Scholarships", org), "bad_name")
        self.assertEqual(up.name_reason("Summer Undergraduate Research Fellowships", org), "")
        self.assertEqual(up.name_reason("", org), "no_programme_name")

    def test_name_is_h1_or_first_title_part(self):
        self.assertEqual(up.programme_name("Medicine MBBS | UCL Scholarships and funding", "Medicine MBBS", "UCL"), "")
        self.assertEqual(up.programme_name("Medicine MBBS | UCL Scholarships and funding", "", "UCL"), "")
        self.assertEqual(up.programme_name("Global Scholarship | X", "", "X"), "Global Scholarship")

    def test_acronym_is_not_distinctive(self):
        self.assertEqual(up.name_reason("UCL Scholarships and funding", "University College London"), "generic_name")

    def test_guides_and_clinical_fellowships(self):
        self.assertEqual(up.name_reason("Tips for writing a scholarship reference", "X"), "guide_name")
        self.assertEqual(up.name_reason("How to apply for an advertised PhD studentship", "X"), "guide_name")
        self.assertEqual(up.name_reason("Fellowship in Glaucoma", "X"), "clinical_name")
        self.assertEqual(up.name_reason("Fellowship in Spine Surgery", "X"), "clinical_name")

    def test_info_pages_are_not_programmes(self):
        for name in ("Applying for scholarships and awards", "Understanding international scholarships",
                     "Scholarship glossary of terms", "Nonresident Alien Taxation: Scholarships",
                     "All other Postgraduate Scholarships", "Scholarships and Prizes"):
            self.assertNotEqual(up.name_reason(name, "Example University"), "", name)
        for name in ("Scholarship Deadlines", "Masters scholarships guidelines", "Apply for the NL Scholarship",
                     "Find your scholarship", "Costs, Scholarships, and Visas for International Students",
                     "Memorial Entrance Scholarship Application"):
            self.assertEqual(up.name_reason(name, "Example University"), "guide_name", name)

    def test_hub_pages_are_not_one_programme(self):
        for name in ("Scholarships for international students", "Merit scholarships",
                     "General international research scholarships", "Scholarships Incoming Freshmen",
                     "International Student Scholarship Information", "Scholarship Universe"):
            self.assertNotEqual(up.name_reason(name, "Example University"), "", name)
        for name in ("Global Excellence Scholarships", "Khodorkovsky Scholarships", "Summer Research Scholarship",
                     "Visiting Students Programme"):
            self.assertEqual(up.name_reason(name, "Example University"), "", name)

    def test_category_routing(self):
        self.assertEqual(up.category_for("Summer Research Fellowship Programme"), "research")
        self.assertEqual(up.category_for("SURF"), "research")
        self.assertEqual(up.category_for("Visiting Students Research Programme"), "research")
        self.assertEqual(up.category_for("Knight Graduate Fellowship"), "fellowships")
        self.assertEqual(up.category_for("Vice-Chancellor's International Scholarship"), "scholarships")


class ReviewRuleTests(unittest.TestCase):
    """Shared rules drawn from the 2026-12-16 review of Common Crawl seeds (short neutral fixtures)."""

    def test_own_students_are_internal_without_an_external_cue(self):
        cases = {
            "https://engineering.uic.edu/internship-program": "One of many avenues UIC students can take to paid work.",
            "https://kicnano.cornell.edu/fellowships": "Two fellowships for graduate students at Cornell University.",
            "https://cyber.uq.edu.au/internship": "Master of Cyber Security students have the opportunity to apply.",
        }
        for url, text in cases.items():
            self.assertEqual(up.audience(text, "", url)[0], "internal", url)
        # Without the page's URL the rule cannot name the site, as before.
        self.assertEqual(up.audience(cases["https://engineering.uic.edu/internship-program"], "")[0], "unknown")
        # An external cue on the same page wins ("incoming ... students", then "as Example students").
        both = "The programme welcomes incoming first-year students, who later continue as Bucknell students."
        self.assertEqual(up.audience(both, "", "https://www.bucknell.edu/stem-scholars")[0], "external")
        # "and" never joins the site's name to a student word ("Cranfield and Alumni").
        self.assertEqual(up.own_students("Contact Cranfield and alumni services.", "https://cranfield.ac.uk/a"), "")

    def test_already_enrolled_is_internal(self):
        text = "To be eligible, students must be already enrolled or admitted to the doctoral program."
        self.assertEqual(up.audience(text, "")[0], "internal")

    def test_any_field_within_the_college_is_not_external(self):
        text = "The fellowship is open to graduate students in any field within the College of Engineering."
        self.assertEqual(up.audience(text, "")[0], "unknown")
        text = "The fellowship is open to graduate students from any accredited university in the country."
        self.assertEqual(up.audience(text, "")[0], "external")

    def test_cycle_over(self):
        today = date(2026, 12, 18)
        self.assertTrue(up.cycle_over("Five interns took part in summer 2026; the final session was on "
                                      "August 3, 2026.", today))
        self.assertTrue(up.cycle_over("Deadline: June 1, 2024. Program dates: Summer 2025.", today))
        self.assertTrue(up.cycle_over("Awards for students starting in September 2025.", today))
        self.assertEqual(up.cycle_over("Apply by February 15, 2027 for the summer programme.", today), "")
        self.assertEqual(up.cycle_over("Summer 2026 dates were June 1 - July 30. The 2027 call opens in April.",
                                       today), "")  # a later year named: the next cycle is coming
        self.assertEqual(up.cycle_over("Applications open each January.", today), "")  # no dated mention
        self.assertEqual(up.cycle_over("Last updated Mar 24, 2025. Apply each spring. © 2025 Example", today), "")
        self.assertEqual(up.cycle_over("Winter 2026 school", today), "")  # winter 2026 runs into 2027

    def test_past_cycle_page_is_refused(self):
        main = "Undergraduate students may apply. The application deadline was 31 May 2026."
        self.assertEqual(up.content_verdict(main, date(2026, 12, 18))["reason"], "past_cycle")
        self.assertEqual(up.content_verdict(main, date(2026, 5, 1))["reason"], "")

    def test_plural_hub_names_are_generic(self):
        for name in ("Summer Research Programmes", "Internship Programs", "Summer Internships"):
            self.assertEqual(up.name_reason(name, "Example University"), "generic_name", name)
        for name in ("Summer Research Scholarship", "Cyber Security Internship Program",
                     "High School Summer Internship"):
            self.assertEqual(up.name_reason(name, "Example University"), "", name)
        self.assertEqual(up.name_reason("MS in Data Science Scholarships and Financial Aid", "X"), "bad_name")

    def test_guides_assistantships_and_people_pages(self):
        self.assertEqual(up.name_reason("Scholarship Help Guides", "Example University"), "guide_name")
        self.assertEqual(up.name_reason("Research Assistantships and Fellowships", "Example University"), "bad_name")
        people = ("Meet our student ambassadors, who can tell you about the degree and how to apply. "
                  "A (a1@x.edu), B (b2@x.edu) and C (c3@x.edu).")
        self.assertEqual(up.content_verdict(people, date(2026, 12, 18))["reason"], "people_page")
        one = "Students may apply by the deadline. Questions: office@x.edu"
        self.assertEqual(up.content_verdict(one, date(2026, 12, 18))["reason"], "")

    def test_old_dates_are_history_not_a_cycle(self):
        main = "Established in memory of a professor who died in January 1995. Incoming students may apply."
        self.assertEqual(up.cycle_over(main, date(2026, 12, 18)), "")
        self.assertTrue(up.cycle_over("Deadline: June 1, 2024.", date(2026, 12, 18)))

    def test_ai_residency_is_not_a_medical_residency(self):
        self.assertEqual(up.name_reason("AI Residency Program", "Example Labs"), "")
        self.assertEqual(up.name_reason("Surgery Residency", "Example University"), "bad_name")
        self.assertNotEqual(up.url_reason("https://x.edu/eecs/ai-residency", "x.edu"), "campus_word")
        self.assertEqual(up.url_reason("https://x.edu/med/family-residency", "x.edu"), "campus_word")


class AudienceTests(unittest.TestCase):
    def test_nav_words_never_count(self):
        html = page("Global Excellence Scholarship", "Apply by the deadline. Eligibility: students.")
        self.assertEqual(up.page_verdict(html, "https://x.edu/s", "", "x.edu", "X")["reason"], "audience_unknown")

    def test_external_passes(self):
        html = page("Global Excellence Scholarship | X University", EXTERNAL)
        v = up.page_verdict(html, "https://x.edu/s", "", "x.edu", "X University")
        self.assertEqual((v["reason"], v["name"], v["category"]), ("", "Global Excellence Scholarship", "scholarships"))

    def test_internal_vetoes(self):
        for internal in ("This award is only open to current students.",
                         "Applicants must be currently enrolled full-time at the University.",
                         "Candidates are nominated by their department.",
                         "Log in to the scholarship portal with your student ID.",
                         "Applicants must be in PGY-4 of an ACGME residency program."):
            html = page("Global Excellence Scholarship", EXTERNAL + " " + internal)
            self.assertEqual(up.page_verdict(html, "https://x.edu/s", "", "x.edu", "X")["reason"],
                             "audience_internal", internal)

    def test_external_cues(self):
        for cue in ("Open to undergraduate students from any recognised university in India.",
                    "Students enrolled at other institutions may apply.",
                    "The programme is open to citizens of developing countries.",
                    "Visiting students programme for undergraduates.",
                    "Incoming first-year students are considered."):
            self.assertEqual(up.audience(cue)[0], "external", cue)

    def test_own_institution_is_not_external(self):
        self.assertEqual(up.audience("Open to students from other Harvard schools who apply.", "Harvard University")[0],
                         "unknown")
        self.assertEqual(up.audience("Open to students from other universities.", "Harvard University")[0],
                         "external")

    def test_main_falls_back_to_body_without_chrome(self):
        html = ("<html><body><div class='site-nav'>International students</div><div class='content'>"
                + "Apply by the deadline. " * 20 + "</div></body></html>")
        self.assertNotIn("International students", up.parse_page(html)["main"])

    def test_redirect_to_news_rejected(self):
        html = page("Global Excellence Scholarship", EXTERNAL)
        v = up.page_verdict(html, "https://x.edu/s", "https://x.edu/news/s", "x.edu", "X")
        self.assertEqual(v["reason"], "redirect_campus_segment")

    def test_news_story_rejected(self):
        html = page("Summer Student Scholarship", "We are very pleased to extend our congratulations to Ms X. " + EXTERNAL)
        self.assertEqual(up.page_verdict(html, "https://x.edu/s", "", "x.edu", "X")["reason"], "news_text")

    def test_international_students_need_future_context(self):
        own = "Bursaries for international students attending mandatory placements in their program."
        self.assertEqual(up.audience(own)[0], "unknown")
        self.assertEqual(up.audience(own + " Students commencing in 2027 are eligible.")[0], "external")

    def test_portal_pages_veto(self):
        self.assertEqual(up.audience("National Scholarships Portal is a one-stop solution for students across "
                                     "the country.")[0], "internal")

    def test_own_students_and_alumni_veto(self):
        self.assertEqual(up.audience("Who can apply? Final year National College students. Alumni who have "
                                     "completed a degree. International students commencing in 2027.")[0], "internal")

    def test_internal_application_vetoes(self):
        self.assertEqual(up.audience("Prospective students complete the internal bursary application.")[0],
                         "internal")

    def test_residency_tables_are_not_external(self):
        self.assertEqual(up.audience("Australian citizens, Permanent Residents of Australia.")[0], "unknown")
        self.assertEqual(up.audience("Applicants must be citizens of the United States.")[0], "external")

    def test_continuing_and_enrolled_students_veto(self):
        self.assertEqual(up.audience("Available to continuing undergraduate and postgraduate coursework students "
                                     "who wish to undertake a project.")[0], "internal")
        self.assertEqual(up.audience("Be enrolled on a full time or part time basis. Prospective students apply.")[0],
                         "internal")

    def test_past_programme_and_dated_story(self):
        stale = page("Creative Bursary", "The college previously partnered with IAPI. " + EXTERNAL)
        self.assertEqual(up.page_verdict(stale, "https://x.edu/s", "", "x.edu", "X")["reason"], "stale")
        story = page("Elite Scholarship", "News 7 Dec 2020 " + EXTERNAL)
        self.assertEqual(up.page_verdict(story, "https://x.edu/s", "", "x.edu", "X", TODAY)["reason"], "dated_story")
        fresh = page("Elite Scholarship", "Updated 7 Dec 2026 " + EXTERNAL)
        self.assertEqual(up.page_verdict(fresh, "https://x.edu/s", "", "x.edu", "X", TODAY)["reason"], "")

    def test_first_year_alone_is_not_external(self):
        self.assertEqual(up.audience("Open to undergrads and first-year master's students.")[0], "unknown")

    def test_requires_applicant_cue(self):
        html = page("Global Excellence Scholarship", "A history of international students at X. " * 10)
        self.assertEqual(up.page_verdict(html, "https://x.edu/s", "", "x.edu", "X")["reason"], "no_applicant_cue")


class SharedPathRulesTests(unittest.TestCase):
    """The finder's path rules live in core.seed_filters; find_programmes re-exports the same objects."""

    def test_same_objects(self):
        from core import seed_filters as sf
        for name in ("EXCLUDED_SEGMENTS", "EXCLUDED_EXT", "DATE_PATH", "NOISE_SUBSTR", "LAST_SEGMENT_NOISE",
                     "HACKATHON"):
            self.assertIs(getattr(fp, name), getattr(sf, name), name)
            self.assertIs(getattr(up, name), getattr(sf, name), name)

    def test_behaviour(self):
        from core import seed_filters as sf
        self.assertIn("newsroom", sf.EXCLUDED_SEGMENTS)
        self.assertTrue(sf.EXCLUDED_EXT.search("/x/handbook.pdf"))
        self.assertTrue(sf.DATE_PATH.search("/2024/05/fellowship"))
        self.assertTrue(sf.NOISE_SUBSTR.search("/meet-the-fellows"))
        self.assertTrue(sf.LAST_SEGMENT_NOISE.search("winners"))
        self.assertTrue(sf.HACKATHON.search("/hackathon-fellowship"))
        self.assertIsNone(fp.classify_path("https://a.org/news/2026/fellowship-winners"))
        self.assertEqual(fp.classify_path("https://a.org/programs/summer-research-fellowship"), "")


class ScanTests(unittest.TestCase):
    def test_scan_host_end_to_end(self):
        front = ("<html><body><main><a href='/admissions/international-scholarships'>International scholarships</a>"
                 "<a href='/current-students/scholarships'>Scholarships</a><a href='/news/fellowship-winners'>x</a>"
                 "</main></body></html>")
        pages = {"https://example.edu/": front,
                 "https://example.edu/admissions/international-scholarships":
                     page("Global Excellence Scholarship | Example University", EXTERNAL)}

        def fetch(url):
            return (200, url, pages[url], None) if url in pages else (404, url, "", "http_404")
        reader = PoliteReader(fetch, fp.Budget(50, sleep=lambda s: None), lambda u: b"", lambda u: True)
        org = {"host": "example.edu", "name": "Example University", "cc": "IN", "ror": "0abc"}
        outcome, seeds, audit = pu.scan_host(org, reader, set(), 4, 8, "2026-12-16T00:00:00Z", Counter())
        self.assertEqual(outcome, "ok")
        self.assertEqual([s["official_url"] for s in seeds],
                         ["https://example.edu/admissions/international-scholarships"])
        s = seeds[0]
        self.assertEqual((s["region_hint"], s["seed_origin"], s["discovered_from"]), ("India", "ror_university", "ror:0abc"))
        self.assertTrue(s["programme_id"].startswith("scholarships-uni-"))

    def test_same_name_twice_is_one_seed(self):
        front = ("<html><body><main><a href='/international-scholarships'>International scholarships</a>"
                 "<a href='/international-scholarships-funding'>International scholarships</a></main></body></html>")
        same = page("Global Excellence Scholarship | Example University", EXTERNAL)
        pages = {"https://example.edu/": front, "https://example.edu/international-scholarships": same,
                 "https://example.edu/international-scholarships-funding": same}
        reader = PoliteReader(lambda u: (200, u, pages[u], None) if u in pages else (404, u, "", "http_404"),
                              fp.Budget(50, sleep=lambda s: None), lambda u: b"", lambda u: True)
        org = {"host": "example.edu", "name": "Example University", "cc": "GB", "ror": "1"}
        rejects = Counter()
        _, seeds, _ = pu.scan_host(org, reader, set(), 4, 8, "t", rejects)
        self.assertEqual(len(seeds), 1)
        self.assertEqual(rejects["same_name"], 1)

    def test_robots_blocked_host(self):
        reader = PoliteReader(lambda u: (None, u, "", "robots_disallow"), fp.Budget(50, sleep=lambda s: None),
                              lambda u: b"", lambda u: False)
        org = {"host": "example.edu", "name": "E", "cc": "US", "ror": ""}
        self.assertEqual(pu.scan_host(org, reader, set(), 4, 8, "t", Counter())[0], "blocked")

    def test_failed_reads_are_not_empty(self):
        def fetch(url):
            raise_ = (None, url, "", "timeout")
            return raise_
        reader = PoliteReader(fetch, fp.Budget(50, sleep=lambda s: None), lambda u: b"", lambda u: True)
        org = {"host": "example.edu", "name": "E", "cc": "US", "ror": ""}
        self.assertEqual(pu.scan_host(org, reader, set(), 4, 8, "t", Counter())[0], "failed")

    def test_seeds_load_with_finder_filters(self):
        from categories import programme_core
        seed = pu.seed_for({"host": "x.edu", "name": "X University", "cc": "US", "ror": "1"},
                           "https://x.edu/summer-research", "Summer Research Program", "research", "t")
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "uni_research.json"), "w") as h:
                json.dump([seed], h)
            os.environ[programme_core.GENERATED_SEEDS_ENV] = td
            try:
                loaded = programme_core.load_generated_seeds("research")
            finally:
                del os.environ[programme_core.GENERATED_SEEDS_ENV]
        self.assertEqual([s["official_url"] for s in loaded], ["https://x.edu/summer-research"])
        self.assertEqual(loaded[0]["seed_origin"], "ror_university")

    def test_registry_refresh_partial_keeps_stored(self):
        stored = {"fetched": {}, "orgs": [{"host": "old.edu", "cc": "US", "score": 1, "name": "Old"}]}
        reg = pu.refresh_registry(stored, ["US"], ["education"], TODAY, 10, get=lambda u: (500, None),
                                  sleep=lambda s: None, out=lambda *a: None)
        self.assertEqual(reg, stored)

    def test_registry_refresh_complete(self):
        payload = {"number_of_results": 1, "items": [ror_item()]}
        reg = pu.refresh_registry({"fetched": {}, "orgs": []}, ["US"], ["education"], TODAY, 10,
                                  get=lambda u: (200, payload), sleep=lambda s: None, out=lambda *a: None)
        self.assertEqual([o["host"] for o in reg["orgs"]], ["example.edu"])


if __name__ == "__main__":
    unittest.main()
