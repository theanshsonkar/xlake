import json
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_core as core
from categories import programme_enrich as enrich
from categories.fellowships import fellowships
from pipeline import publish_supabase as pub
from tests.liveness import lake, live, pending  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "programme_enrich")
TODAY = date(2026, 10, 18)
CHECKED = datetime(2026, 10, 18, tzinfo=timezone.utc)


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


def windows(text):
    return core.detect_applicant_windows(text, TODAY)


class TestDeadlineParsing(unittest.TestCase):
    def check(self, text, expected):
        found = windows(text)
        self.assertTrue(found, text)
        self.assertEqual(found[0]["end"], expected, text)
        self.assertTrue(found[0]["quote"])

    def test_month_name_variants(self):
        self.check("Application deadline: January 15, 2027.", date(2027, 1, 15))
        self.check("Applications close on 15 January 2027.", date(2027, 1, 15))
        self.check("Apply by Jan 15, 2027 to be considered.", date(2027, 1, 15))
        self.check("Submission deadline: Sept. 3rd, 2027", date(2027, 9, 3))
        self.check("The last date to apply is 3rd March 2027.", date(2027, 3, 3))
        self.check("Applications are due 1/15/2027 at noon.", date(2027, 1, 15))
        self.check("Deadline 15.01.2027", date(2027, 1, 15))
        self.check("Open until December 1, 2026.", date(2026, 12, 1))

    def test_is_due_and_malformed_titles(self):
        self.check("The statement of purpose is due Monday, March 29, 2027.", date(2027, 3, 29))
        ok, reason = core.programme_title_ok("Oct 13, 2026 | | \u2705 [OPEN] | Durham | Laidlaw Research Programme", "https://x.org/p", "fellowship")
        self.assertEqual((ok, reason), (False, "malformed_title"))

    def test_table_cells_split_cue_and_date(self):
        self.check("Application deadline. January 15, 2027. Notification in March.", date(2027, 1, 15))

    def test_year_inference_next_occurrence(self):
        self.check("Application deadline: January 15.", date(2027, 1, 15))
        self.check("Application deadline: December 1.", date(2026, 12, 1))
        # past tense text resolves to the most recent occurrence
        self.check("Applications closed on March 3.", date(2026, 3, 3))
        self.assertEqual(core.parse_dates("March 3", None), [])

    def test_exclusions_still_hold(self):
        self.assertEqual(windows("Recommendation letters are due December 1, 2026."), [])
        self.assertEqual(windows("Applicants will be notified by March 1, 2027."), [])

    def test_status_cues(self):
        seed = fellowships.SEEDS[0]
        cases = {
            "<p>Our fellowship applications are now open. Apply by January 15, 2027.</p>": "open",
            "<p>Fellowship applications are accepted on a rolling basis.</p><a href='/apply'>Apply now</a>": "rolling",
            "<p>Fellowship applications closed on March 3, 2024.</p>": "closed",
            "<p>Fellowship applications open in November 2026.</p>": "opening_soon",
        }
        for body, status in cases.items():
            html = "<html><body><h1>Fellowship program</h1>{}</body></html>".format(body)
            record, observation = fellowships.parse_programme(seed, html, CHECKED)
            if status == "closed":
                self.assertEqual(record["programme_status"], "closed")
                self.assertFalse(live(record))
                self.assertEqual(observation["state"], "closed")
            else:
                self.assertEqual(record["programme_status"], status, body)

    def test_bare_open_has_no_date_and_needs_confirmation(self):
        html = "<html><body><h1>Fellowship program</h1><p>Fellowship applications are now open to all.</p></body></html>"
        record, _ = fellowships.parse_programme(fellowships.SEEDS[0], html, CHECKED)
        self.assertEqual(record["programme_status"], "open")
        self.assertIs(record["status_dated"], False)  # parse confidence: an undated open status
        self.assertTrue(core.uncertain_record(record))
        self.assertIsNone(record["deadline"])


class TestStructuredData(unittest.TestCase):
    def test_jsonld_fields_beat_regex(self):
        html = fixture("jsonld_fellowship.html")
        structured = enrich.parse_structured(html, "https://example.edu/fellowship")
        self.assertEqual(structured["deadline"], "2027-01-15")
        self.assertEqual(structured["start_date"], "2027-09-01")
        self.assertEqual(structured["funding"], "$30,000")
        self.assertEqual(structured["organizer"], "Example University")
        record, observation = fellowships.parse_programme(
            fellowships.SEEDS[0], html, CHECKED, "https://example.edu/fellowship")
        self.assertEqual(record["deadline"], "2027-01-15")
        self.assertEqual(record["deadline_basis"], "structured_data")
        self.assertEqual(record["programme_status"], "open")
        self.assertIn("structured data", record["official_evidence"]["deadline"]["quote"])
        self.assertEqual(record["funding_amount_usd"], 30000)
        self.assertIs(record["intl_eligible"], True)
        self.assertIn("phd", record["levels"])
        self.assertEqual(record["region"], "US")
        self.assertEqual(record["organizer_domain"], "example.edu")
        self.assertEqual(record["application_url"], "https://example.edu/apply-now")
        self.assertTrue(record["description"].startswith("A year-long fellowship"))
        self.assertLessEqual(len(record["description"]), 300)

    def test_microdata_deadline(self):
        html = '<div itemscope><meta itemprop="applicationDeadline" content="2027-02-01"></div>'
        self.assertEqual(enrich.parse_structured(html)["deadline"], "2027-02-01")

    def test_bad_json_is_ignored(self):
        html = '<script type="application/ld+json">{not json</script><title>x</title>'
        self.assertNotIn("deadline", enrich.parse_structured(html))


class TestDescription(unittest.TestCase):
    def test_meta_then_paragraph_skipping_nav_and_cookies(self):
        html = ("<html><body><nav><p>Home About Contact us today for much more</p></nav>"
                "<div class='cookie-banner'><p>We use cookies to improve your experience on this website today.</p></div>"
                "<main><p>Short.</p><p>The Example Fellowship funds early-career researchers to spend a year "
                "working on open problems in climate science at partner labs.</p></main></body></html>")
        description = enrich.extract_description(html)
        self.assertTrue(description.startswith("The Example Fellowship funds"))
        long = "<meta name='description' content='%s'>" % ("word " * 120)
        self.assertLessEqual(len(enrich.extract_description(long)), 300)


class TestFunding(unittest.TestCase):
    def test_amounts(self):
        self.assertEqual(enrich.extract_funding("Fellows receive a stipend of $8,110 per month.")[:2], ("$8,110 stipend per month", 8110))
        self.assertEqual(enrich.extract_funding("The grant provides up to EUR 50,000 for projects.")[:2], ("Up to €50,000 grant", None))
        self.assertEqual(enrich.extract_funding("Awards of £1,500 are made each year.")[0], "£1,500 award per year")
        self.assertEqual(enrich.extract_funding("A scholarship of ₹50,000 is awarded.")[0], "₹50,000 scholarship")
        self.assertEqual(enrich.extract_funding("The grant is worth $2.5 million.")[:2], ("$2.5M grant", 2500000))

    def test_qualitative(self):
        self.assertEqual(enrich.extract_funding("This is a fully funded programme.")[0], "Fully funded")
        self.assertEqual(enrich.extract_funding("Tuition is covered for all scholars.")[0], "Tuition covered")
        self.assertEqual(enrich.extract_funding("Scholars get a monthly allowance for living costs.")[0], "Monthly allowance")

    def test_fees_are_not_funding(self):
        self.assertEqual(enrich.extract_funding("The application fee of $75 applies to this grant."), (None, None, None))
        self.assertEqual(enrich.extract_funding("We raised $5 million in funding from investors."), (None, None, None))


class TestEligibility(unittest.TestCase):
    def test_sentence_and_heading(self):
        text = "Menu. Eligibility. Applicants must be enrolled in a PhD program at an accredited university. Apply now."
        sentence, _ = enrich.extract_eligibility(text)
        self.assertEqual(sentence, "Applicants must be enrolled in a PhD program at an accredited university.")
        self.assertLessEqual(len(enrich.extract_eligibility("You must be a student " + "x " * 200 + ".")[0] or ""), 200)

    def test_flags(self):
        self.assertEqual(enrich.eligibility_flags("Open to U.S. citizens or permanent residents only."), (False, []))
        self.assertEqual(enrich.eligibility_flags("International students are welcome to apply. Undergraduate and master's students.")[0], True)
        self.assertEqual(enrich.eligibility_flags("International students are not eligible.")[0], False)

    def test_citizens_only_text_is_not_international(self):
        flags = lambda t: enrich.eligibility_flags(t)[0]
        # Critical Language Scholarship homepage: "worldwide" is not an eligibility statement
        self.assertIsNone(flags("advance U.S. interests worldwide"))
        self.assertFalse(flags("Applicants must be U.S. citizens or permanent residents."))
        self.assertFalse(flags("You must be a Canadian citizen, a permanent resident of Canada or a protected person."))
        self.assertFalse(flags("Open to citizens and permanent residents of Canada, even with international applicants mentioned."))
        self.assertFalse(flags("Up to 15% of awards available to international applicants. Canadian citizens or permanent residents may apply."))
        self.assertIsNone(flags("Up to 15% of awards will be available to international applicants"))
        self.assertTrue(flags("Open to students from any country"))
        self.assertTrue(flags("International students are welcome to apply"))
        self.assertTrue(flags("Applications open worldwide"))
        self.assertIsNone(flags("Not open to citizens of X"))
        self.assertIsNone(enrich.eligibility_flags("Applicants must be 18.")[0])
        _, levels = enrich.eligibility_flags("For high school seniors, undergraduates, graduate students, PhD candidates, postdocs and early-career researchers")
        self.assertEqual(levels, ["high school", "undergraduate", "graduate", "phd", "postdoc", "early-career"])


class TestExperiencedOnlyQuote(unittest.TestCase):
    """The page's experienced-only sentence (core.audience owner rule 2026-12-20), kept as official evidence."""

    KSJ = ("Who is Eligible?\nTo be eligible for a KSJ Fellowship, applicants must meet the following criteria:\n"
           "Be full-time journalists, whether on staff or freelance. Part-time journalists are not eligible.\n"
           "Have at least three consecutive years of experience covering science, health, technology, or the environment.\n")

    def test_page_sentence_found(self):
        self.assertEqual(enrich.experience_quote(self.KSJ, "", "Knight Science Journalism Fellowship"),
                         "Have at least three consecutive years of experience covering science, health, technology, "
                         "or the environment.")

    def test_menu_items_and_stories_are_not_statements(self):
        text = "Programs for Working Professionals\nI was a mid-career journalist when I applied to the programme.\n"
        self.assertIsNone(enrich.experience_quote(text, "", "X Fellowship"))

    def test_enrich_and_apply_store_the_quote_with_its_url(self):
        out = enrich.enrich_fields("<html><body><p>x</p></body></html>", self.KSJ, "https://ksj.mit.edu/fellowship/applying/",
                                   name="Knight Science Journalism Fellowship")
        self.assertTrue(out.get("_experience_quote", "").startswith("Have at least three consecutive years"))
        record, evidence = {}, {}
        core._apply_enrichment(record, evidence, out, {"official_url": "https://ksj.mit.edu/fellowship/applying/"},
                               None, None, None)
        self.assertEqual(evidence["experience"], {"quote": out["_experience_quote"],
                                                  "url": "https://ksj.mit.edu/fellowship/applying/"})
        # a sub-page fills it only when the main page had none
        hop = core._merge_hop_facts({"official_evidence": {}}, {"_experience_quote": "Applicants must hold a PhD."},
                                    "https://x.org/eligibility")
        self.assertEqual(hop["official_evidence"]["experience"]["url"], "https://x.org/eligibility")
        kept = core._merge_hop_facts({"official_evidence": dict(evidence)}, {"_experience_quote": "Applicants must hold a PhD."},
                                     "https://x.org/eligibility")
        self.assertEqual(kept["official_evidence"]["experience"], evidence["experience"])

    def test_no_statement_no_evidence(self):
        out = enrich.enrich_fields("<html></html>", "Applicants must be enrolled undergraduate students in India.",
                                   "https://x.org/a")
        self.assertNotIn("_experience_quote", out)


class TestRegionLocationLogo(unittest.TestCase):
    def test_region_by_tld(self):
        cases = {
            "https://www.mit.edu/x": "US", "https://nasa.gov/x": "US", "https://ox.ac.uk/x": "UK",
            "https://www.tum.de/x": "Europe", "https://epfl.ch/x": "Europe", "https://uva.nl/x": "Europe",
            "https://iisc.ac.in/x": "India", "https://mitacs.ca/x": "Canada",
        }
        for url, region in cases.items():
            self.assertEqual(enrich.infer_region(url, ""), region, url)
        self.assertIsNone(enrich.infer_region("https://example.com/x", "A programme."))
        self.assertEqual(enrich.infer_region("https://example.com/x", "Open to applicants from any country."), "Global")
        self.assertEqual(enrich.infer_region("https://example.com", "Open to U.S. citizens only.", None, False), "US")

    def test_region_basis_says_how_the_region_was_found(self):
        self.assertEqual(enrich.infer_region_basis("https://www.isb.edu/x", ""), ("US", enrich.REGION_FROM_HOST))
        self.assertEqual(enrich.infer_region_basis("https://example.com", "Open to U.S. citizens only.", None, False),
                         ("US", "restricted"))
        self.assertEqual(enrich.infer_region_basis("https://example.com/x", "Open to applicants from any country."),
                         ("Global", "global"))
        self.assertEqual(enrich.infer_region_basis("https://example.com/x", "A programme."), (None, ""))

    def test_region_is_not_read_from_site_chrome(self):
        menu = ("<nav><ul><li>SWE Around the World</li><li>Africa</li><li>Brasil</li><li>Europe</li>"
                "<li>India</li><li>Member Resources</li></ul></nav>")
        body = ("<main><h1>Connecticut Section Scholarship</h1><p>" + "This scholarship supports women studying "
                "engineering at an accredited college in the section area. " * 4 + "</p></main>")
        html = "<html><body>" + menu + body + "<footer>India | Europe | around the world</footer></body></html>"
        text = "SWE Around the World Africa Brasil Europe India Member Resources " + body
        out = enrich.enrich_fields(html, text, "https://swe.org/scholarships/connecticut/")
        self.assertNotIn("region", out)
        self.assertNotIn("India", enrich.content_text(html))

    def test_region_still_read_from_the_page_content(self):
        body = "<main><p>" + "Applicants must be residents of India. " * 8 + "</p></main>"
        html = "<html><body><nav>Home</nav>" + body + "</body></html>"
        out = enrich.enrich_fields(html, enrich.content_text(html), "https://example.org/x")
        self.assertEqual(out.get("region"), "India")

    def test_a_script_built_page_falls_back_to_its_text(self):
        self.assertEqual(enrich.content_text("<html><body><div id=app></div></body></html>"), "")

    def _applied(self, enriched, hint):
        seed = {"official_url": "https://www.isb.edu/x", "region_hint": hint} if hint else {"official_url": "https://www.isb.edu/x"}
        record = {}
        core._apply_enrichment(record, {}, enriched, seed, None, None, None)
        return record.get("region")

    def test_seed_region_hint_beats_a_domain_guess(self):
        # isb.edu is the Indian School of Business: the .edu guess says US, the seed says India.
        self.assertEqual(self._applied({"region": "US", "_region_basis": enrich.REGION_FROM_HOST}, "India"), "India")

    def test_seed_region_hint_does_not_beat_page_evidence(self):
        self.assertEqual(self._applied({"region": "US", "_region_basis": "restricted"}, "India"), "US")
        self.assertEqual(self._applied({"region": "Global", "_region_basis": "global"}, "India"), "Global")

    def test_seed_region_hint_beats_a_page_text_guess(self):
        # programme:scholarship-jabil-cares-foundation-women-in-engineering-scholarship (swe.org, seed US) was
        # served IN: country words counted on a page are a guess, the seed declares the programme's country.
        for basis in ("text", "eligibility"):
            self.assertEqual(self._applied({"region": "India", "_region_basis": basis}, "US"), "US", basis)
        for basis in enrich.STATED_REGION_BASES:
            self.assertEqual(self._applied({"region": "India", "_region_basis": basis}, "US"), "India", basis)

    def test_global_hint_never_replaces_a_country(self):
        self.assertEqual(self._applied({"region": "US", "_region_basis": enrich.REGION_FROM_HOST}, "Global"), "US")

    def test_hint_fills_a_missing_region_and_no_hint_keeps_the_guess(self):
        self.assertEqual(self._applied({}, "India"), "India")
        self.assertEqual(self._applied({"region": "US", "_region_basis": enrich.REGION_FROM_HOST}, None), "US")

    def test_junk_location_rejected(self):
        for junk in ("our program was designed to be", "Our program was designed to be remote from the beginning.",
                     "x" * 41, "Learn from wherever you are", "not_stated", "Applications are open now"):
            self.assertIsNone(enrich.clean_location(junk), junk)
        for good in ("Remote", "Washington, DC", "United States of America", "Zürich, Switzerland"):
            self.assertEqual(enrich.clean_location(good), good)

    def test_logo_prefers_square_icons_and_https(self):
        html = fixture("jsonld_fellowship.html")
        structured = enrich.parse_structured(html, "https://example.edu/f")
        self.assertEqual(enrich.pick_logo(structured, "https://example.edu/f"), "https://example.edu/logo.svg")
        plain = ('<head><meta property="og:image" content="//cdn.x.org/banner.jpg">'
                 '<link rel="icon" href="/f.ico"><link rel="apple-touch-icon" sizes="152x152" href="/a.png"></head>')
        self.assertEqual(enrich.pick_logo(enrich.parse_structured(plain), "http://x.org/p"), "https://x.org/a.png")
        og_only = '<meta property="og:image" content="http://x.org/banner.jpg">'
        self.assertIsNone(enrich.pick_logo(enrich.parse_structured(og_only), "https://x.org"))
        og_logo = '<meta property="og:image" content="https://x.org/img/site-logo.png">'
        self.assertEqual(enrich.pick_logo(enrich.parse_structured(og_logo), "https://x.org"), "https://x.org/img/site-logo.png")
        og_social_logo = '<meta property="og:image" content="https://x.org/Social-logo.jpg">'
        self.assertIsNone(enrich.pick_logo(enrich.parse_structured(og_social_logo), "https://x.org"))
        banner_icon = '<link rel="icon" sizes="256x256" href="/og-image.png">'
        self.assertIsNone(enrich.pick_logo(enrich.parse_structured(banner_icon), "https://x.org"))
        self.assertIsNone(enrich.pick_logo(enrich.parse_structured('<link rel="icon" href="data:image/png;base64,xx">'), "https://x.org"))

    def test_registrable_domain(self):
        self.assertEqual(enrich.registrable_domain("https://www.cs.ox.ac.uk/x"), "ox.ac.uk")
        self.assertEqual(enrich.registrable_domain("https://sub.example.org/x"), "example.org")

    def test_apply_link_detection(self):
        links = [("How to apply tips", "/tips"), ("Apply Now", "https://apply.smapply.io/x"),
                 ("Apply", "/apply"), ("Apply", "https://evil.example.net/apply")]
        label, url = enrich.find_application_link(links, "https://example.org/prog")
        self.assertEqual(url, "https://example.org/apply")
        self.assertIsNone(enrich.find_application_link([("Apply", "https://evil.example.net/a")], "https://example.org/p"))


class TestPublishMapping(unittest.TestCase):
    def programme(self, **kw):
        row = {"record_type": "programme", "category": "fellowship", "programme_id": "p1",
               "programme_name": "X Fellowship", "organizer": "X", "official_url": "https://x.org/f",
               "is_live": True, "location": "not_stated", "funding": "not_stated",
               "eligibility": "needs_confirmation", "international_eligibility": "needs_confirmation",
               "programme_status": None, "needs_confirmation": True}
        row.update(kw)
        return lake(row)

    def test_placeholders_become_null_and_defaults_set(self):
        mapped = pub.map_row(self.programme())
        self.assertIsNone(mapped["eligibility"])
        self.assertIsNone(mapped["funding"])
        self.assertIsNone(mapped["location"])
        self.assertEqual(mapped["extra"]["programme_status"], "unknown")
        self.assertEqual(mapped["extra"]["deadline_basis"], "unknown")
        self.assertNotIn("international_eligibility", mapped["extra"])

    def test_real_values_and_new_extra_keys(self):
        mapped = pub.map_row(self.programme(
            description="d" * 500, funding="$8,110 stipend", eligibility="Applicants must be PhD students.",
            location="Remote", region="US", logo_url="https://x.org/l.png", organizer_domain="x.org",
            funding_amount_usd=8110, intl_eligible=False, levels=["phd"], deadline_basis="structured_data",
            programme_status="open", location_junk="x"))
        self.assertEqual(len(mapped["description"]), 300)
        self.assertEqual(mapped["funding"], "$8,110 stipend")
        extra = mapped["extra"]
        for key, value in (("region", "US"), ("logo_url", "https://x.org/l.png"), ("organizer_domain", "x.org"),
                           ("funding_amount_usd", 8110), ("intl_eligible", False), ("levels", ["phd"]),
                           ("deadline_basis", "structured_data"), ("programme_status", "open")):
            self.assertEqual(extra[key], value)

    def test_junk_location_nulled_and_jobs_unchanged(self):
        self.assertIsNone(pub.map_row(self.programme(location="Our program was designed to be remote"))["location"])
        job = {"url": "https://j.example/1", "title": "Eng", "company": "Co", "is_live": True,
               "region": "US", "logo_url": "https://x/l.png", "levels": ["phd"], "description": "d" * 250}
        mapped = pub.map_row(job)
        self.assertEqual(mapped["extra"]["region"], "US")
        self.assertNotIn("levels", mapped["extra"])
        self.assertEqual(len(mapped["description"]), 250)

    def test_closed_past_deadline_not_serving(self):
        self.assertFalse(pub.is_serving(self.programme(programme_status="closed", deadline="2020-01-01")))
        self.assertTrue(pub.is_serving(self.programme(programme_status="closed", deadline="2999-01-01")))


class TestRetirement(unittest.TestCase):
    def test_retire_closed(self):
        rows = [
            {"record_type": "programme", "category": "fellowship", "programme_status": "closed",
             "deadline": "2026-01-01", "is_live": True, "needs_confirmation": True},
            {"record_type": "programme", "category": "fellowship", "programme_status": "closed",
             "deadline": "2027-01-01", "is_live": True},
            {"record_type": "programme", "category": "grant", "programme_status": "closed",
             "deadline": "2026-01-01", "is_live": True},
        ]
        rows = [lake(r) for r in rows]
        self.assertEqual(core.retire_closed("fellowship", rows, TODAY, "now"), 1)
        self.assertFalse(live(rows[0]))
        self.assertFalse(pending(rows[0]))
        self.assertTrue(live(rows[1]))
        self.assertTrue(live(rows[2]))


class ApplicationCostTests(unittest.TestCase):
    def test_colon_amount_is_fee(self):
        self.assertEqual(enrich.application_cost("Registration fee: INR 500 per team.")[0], "fee")

    def test_free(self):
        for text in ("There is no application fee.", "It is free to apply.", "Applying is free."):
            self.assertEqual(enrich.application_cost(text)[0], "free", text)

    def test_fee(self):
        for text in ("The application fee is $50.", "A \u20b9500 registration fee applies.",
                     "An application fee is required."):
            self.assertEqual(enrich.application_cost(text)[0], "fee", text)
        self.assertLessEqual(len(enrich.application_cost("The application fee is $50.")[1]), 200)

    def test_none_traps(self):
        for text in ("Tuition fees are covered by the scholarship.", "Free accommodation is provided.",
                     "Tuition fee waiver for admitted students.", "Apply now."):
            self.assertEqual(enrich.application_cost(text), (None, None), text)

    def test_rowshape_mapping(self):
        from pipeline import rowshape
        self.assertEqual(rowshape.map_programme({"official_url": "https://x.org", "application_cost": "free"})["cost_to_apply"], "free")
        self.assertIsNone(rowshape.map_programme({"official_url": "https://x.org"})["cost_to_apply"])


if __name__ == "__main__":
    unittest.main()


class TestVacancyNotProgramme(unittest.TestCase):
    def test_hiring_timelines_is_not_a_vacancy(self):
        from categories.stem import is_vacancy_text
        self.assertFalse(is_vacancy_text("reviewed based on our partners' individual hiring timelines"))
        self.assertTrue(is_vacancy_text("We are hiring: Executive Assistant"))

    SEED = {"source_id": "t", "programme_id": "t", "programme_name": "DAAD India", "organizer": "DAAD India",
            "official_url": "https://www.daad.in/en/", "source_kind": "official"}

    def _run(self, body):
        html = "<html><body><h1>DAAD India</h1><p>Scholarships for study in Germany.</p>%s</body></html>" % body
        return core.parse_programme(self.SEED, html, CHECKED, config=fellowships.CONFIG) if hasattr(fellowships, "CONFIG") else fellowships.parse_programme(self.SEED, html, CHECKED)

    VACANCY = ('<p><a href="/en/2026/10/21/applications-invited-executive-assistant-to-the-director/">'
               'Applications invited: Executive Assistant to the Director</a></p>'
               '<p>Applications invited for the position of Executive Assistant. Deadline: 30 October 2026.</p>')

    def test_vacancy_only_window_is_not_open(self):
        record, _ = self._run(self.VACANCY)
        self.assertFalse(record and record.get("programme_status") in ("open", "opening_soon", "rolling"))
        if record:
            self.assertNotIn("executive-assistant", record.get("application_url") or "")

    def test_real_link_beats_vacancy_link(self):
        links = [("Applications invited: Executive Assistant", "/en/2026/10/21/applications-invited-executive-assistant/"),
                 ("Apply now", "/en/apply/")]
        self.assertEqual(enrich.find_application_link(links, "https://www.daad.in/en/")[1], "https://www.daad.in/en/apply/")
        self.assertIsNone(enrich.find_application_link(links[:1], "https://www.daad.in/en/"))

    def test_internship_link_kept(self):
        links = [("Apply for the summer internship programme", "/en/internship/apply/")]
        self.assertIsNotNone(enrich.find_application_link(links, "https://www.daad.in/en/"))
