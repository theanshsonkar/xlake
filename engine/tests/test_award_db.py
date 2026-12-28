import json
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import award_db as ad  # noqa: E402
from pipeline import list_leads as run_mod  # noqa: E402

TODAY = date(2026, 12, 16)
LISTING = "https://awards.example.edu/awards/search?page={page}"

ENTRY = {
    "id": "exampleu", "institution": "Example University", "country": "CA", "region": "Canada",
    "listing": {"urls": [LISTING], "first_page": 0, "max_pages": 5},
    "link": r'<tr><td><a href="(?P<url>/awards/[^"]+)">(?P<name>[^<]*)</a>(?P<row>.*?)</tr>',
    "row_skip": r"^\s*Prizes\b",
}


def _row(slug, name, kind="Scholarships"):
    return '<tr><td><a href="/awards/{}">{}</a></td><td>{}</td></tr>'.format(slug, name, kind)


def _award(name, body, title=None, h1=True):
    return ("<html><head><title>{} | Example University</title></head><body><nav>Engineering menu</nav>"
            "<main>{}<div>{}</div></main><footer>Faculty of Engineering</footer></body></html>").format(
        title if title is not None else name, "<h1>{}</h1>".format(name) if h1 else "", body)


def verdict(body, name="Example Scholarship"):
    return ad.incoming_verdict(name, body)


class ScopeTests(unittest.TestCase):
    def test_award_seed_is_for_institution_entrants(self):
        seed = ad.award_seed(ENTRY, "https://awards.example.edu/awards/entrance-award", "Entrance Award")
        self.assertEqual(seed["scope"], "institution_entrants")


class RegistryTests(unittest.TestCase):
    def test_the_shipped_registry_is_valid(self):
        with open(run_mod.AWARD_REGISTRY_PATH, encoding="utf-8") as handle:
            entries = ad.validate_registry(json.load(handle))
        self.assertTrue(entries)
        for entry in entries:
            self.assertRegex(entry["country"], r"^[A-Z]{2}$")

    def test_an_entry_without_a_url_group_or_with_a_duplicate_id_is_refused(self):
        bad = dict(ENTRY, link=r'<a href="([^"]+)">')
        with self.assertRaises(ValueError):
            ad.validate_registry({"databases": [bad]})
        with self.assertRaises(ValueError):
            ad.validate_registry({"databases": [ENTRY, ENTRY]})
        with self.assertRaises(ValueError):
            ad.validate_registry({"databases": [dict(ENTRY, listing={"urls": ["http://plain.example.edu/"]})]})

    def test_listing_pages_fill_the_page_number_and_a_plain_url_is_read_once(self):
        pages = ad.listing_pages(dict(ENTRY, listing={"urls": [LISTING, "https://x.edu/all"], "max_pages": 2}))
        self.assertEqual(pages, [[LISTING.format(page=0), LISTING.format(page=1)], ["https://x.edu/all"]])


class IndexTests(unittest.TestCase):
    def test_index_links_keep_own_host_links_once_and_in_order(self):
        entry = dict(ENTRY, listing={"urls": ["https://x.edu/i"], "index": r'href="(?P<url>/c/[a-z]+)"',
                                     "max_listings": 2})
        html = '<a href="/c/b">b</a><a href="/c/a">a</a><a href="/c/b">b</a><a href="/c/z">z</a>'
        self.assertEqual(ad.index_links(html, entry, "https://x.edu/i"), ["https://x.edu/c/b", "https://x.edu/c/a"])

    def test_an_index_without_a_url_group_is_refused(self):
        with self.assertRaises(ValueError):
            ad.validate_registry({"databases": [dict(ENTRY, listing={"urls": [LISTING], "index": "/c/"})]})


class YearTests(unittest.TestCase):
    def test_url_year_reads_academic_years_not_ids(self):
        self.assertEqual(ad.url_year("https://x.ac.uk/s/a-scholarship-20272028.php"), 2028)
        self.assertEqual(ad.url_year("https://x.ac.uk/s/a-scholarship-2027.html"), 2027)
        self.assertEqual(ad.url_year("https://x.edu.au/scholarships/id/2010/7353"), 0)
        self.assertEqual(ad.url_year("https://x.edu/awards/plain"), 0)

    def test_of_two_pages_with_one_name_the_latest_year_is_the_seed(self):
        entry = dict(ENTRY)
        verdict = {"name": "Smith Scholarship", "incoming": True, "rule": "prospective", "snippet": "", "rules": 3}
        leads = [{"id": "0", "db": "exampleu", "url": "https://awards.example.edu/s/smith-scholarship-20262027.php",
                  "verdict": verdict},
                 {"id": "1", "db": "exampleu", "url": "https://awards.example.edu/s/smith-scholarship-20272028.php",
                  "verdict": verdict}]
        seeds, skipped = ad.seeds_for(leads, {"exampleu": entry})
        self.assertEqual([s["official_url"] for s in seeds["scholarships"]], [leads[1]["url"]])
        self.assertEqual(skipped.get("same_name"), 1)


class ListingTests(unittest.TestCase):
    def test_links_rows_hosts_and_duplicates(self):
        html = (_row("a-scholarship.html", "A Scholarship [E1088]") + _row("a-scholarship.html", "Again")
                + _row("medal.html", "Gold Medal", "Prizes")
                + '<tr><td><a href="https://other.example.com/awards/x">Elsewhere</a></td></tr>')
        leads = ad.parse_listing(html, ENTRY, LISTING.format(page=0))
        self.assertEqual(leads, [{"url": "https://awards.example.edu/awards/a-scholarship.html",
                                  "name": "A Scholarship"}])

    def test_url_must_filters_links(self):
        entry = dict(ENTRY, url_must=r"/awards/keep-")
        html = _row("keep-1.html", "Keep One") + _row("drop-1.html", "Drop One")
        self.assertEqual([l["name"] for l in ad.parse_listing(html, entry, LISTING.format(page=0))], ["Keep One"])


class NameTests(unittest.TestCase):
    def test_a_lead_in_is_not_part_of_the_name(self):
        for text in ("Funding competition Smart Grants: Round 2", "Learn more about the Smart Grants: Round 2"):
            self.assertEqual(ad.clean_name(text), "Smart Grants: Round 2")

    def test_h1_first_then_title_then_listing_link(self):
        self.assertEqual(ad.award_name(_award("Smith Engineering Award", ""), ENTRY, "Listing"),
                         "Smith Engineering Award")
        self.assertEqual(ad.award_name(_award("x", "", title="Jones Award", h1=False), ENTRY, "Listing"),
                         "Jones Award")

    def test_a_generic_page_name_falls_back_to_the_listing_name(self):
        html = _award("Undergraduate Award Search", "", title="Undergraduate Award Search")
        self.assertEqual(ad.award_name(html, ENTRY, "Ada Lovelace Scholarship"), "Ada Lovelace Scholarship")

    def test_an_inverted_catalogue_name_falls_back_to_the_listing_name(self):
        html = _award("Grant, Alastair, Jennifer, Scholarship", "", title="Grant, Alastair, Jennifer, Scholarship")
        self.assertEqual(ad.award_name(html, ENTRY, "Alastair and Jennifer Grant Scholarship"),
                         "Alastair and Jennifer Grant Scholarship")

    def test_the_title_drops_a_dash_suffix_naming_the_institution_only(self):
        entry = dict(ENTRY, name=["title"])
        html = _award("x", "", title="Kate Edger - Bellamy Award – Example University", h1=False)
        self.assertEqual(ad.award_name(html.replace(" | Example University", ""), entry, ""), "Kate Edger - Bellamy Award")

    def test_no_usable_name_gives_none(self):
        self.assertEqual(ad.award_name(_award("Scholarships", "", title="Scholarships"), ENTRY, ""), "")

    def test_a_soft_404_is_a_missing_page(self):
        html = _award("Page not found", "", title="404 - Page Not Found")
        result = ad.judge(html, ENTRY, "A Scholarship")
        self.assertEqual((result["name"], result["rule"]), ("", "page_missing"))


class TextTests(unittest.TestCase):
    def test_the_award_text_is_the_main_element_without_navigation_or_footer(self):
        text = ad.award_text(_award("A Scholarship", "<p>Awarded to an entering student.</p>"), ENTRY)
        self.assertIn("Awarded to an entering student.", text)
        self.assertNotIn("Engineering", text)

    def test_registry_content_markers_scope_the_text(self):
        entry = dict(ENTRY, content={"start": r'<div class="desc"', "end": r"<h2>Donor"})
        html = ('<html><main><p>Engineering news</p><div class="desc">For entering students.</div>'
                '<h2>Donor</h2><p>Jane Doe</p></main></html>')
        self.assertEqual(ad.award_text(html, entry), "For entering students.")


class TechTests(unittest.TestCase):
    def test_a_tech_word_in_the_name(self):
        self.assertEqual(ad.tech_evidence("Smith Scholarship in Computer Science", ""), (True, "computer science"))

    def test_a_tech_word_in_the_text(self):
        self.assertEqual(ad.tech_evidence("Smith Scholarship", "In the Faculty of Engineering.")[0], True)

    def test_a_tech_word_outside_a_study_sentence_is_no_evidence(self):
        self.assertFalse(ad.tech_evidence("Rural Scholarship", "Areas as classified by the Bureau of Statistics. "
                                          "For nursing degrees.")[0])

    def test_a_statistics_bureau_is_no_evidence(self):
        self.assertFalse(ad.tech_evidence("Nursing Scholarship", "Students from areas classified by the Australian "
                                          "Bureau of Statistics.")[0])

    def test_science_alone_is_not_tech(self):
        self.assertEqual(ad.tech_evidence("Smith Scholarship", "Faculty of Science."), (False, "not_tech"))

    def test_science_with_physics_is_tech(self):
        self.assertTrue(ad.tech_evidence("Smith Scholarship", "Faculty of Science, majoring in Physics.")[0])

    def test_upper_case_acronyms_only(self):
        self.assertTrue(ad.tech_evidence("Women in STEM Award", "")[0])
        self.assertTrue(ad.tech_evidence("Award", "For women studying STEM.")[0])
        self.assertFalse(ad.tech_evidence("Stem cell award", "he aha ai")[0])

    def test_ai_counts_in_the_name_only(self):
        self.assertTrue(ad.tech_evidence("Women in AI Scholarship", "")[0])
        self.assertFalse(ad.tech_evidence("Community Scholarship", "Read our AI policy.")[0])

    def test_a_text_naming_many_other_fields_is_a_general_award(self):
        self.assertEqual(ad.tech_evidence("Accommodation Scholarship", "For students of Arts, Business, Design, Law "
                                          "or Engineering."), (False, "any_field"))
        self.assertTrue(ad.tech_evidence("Day Scholarship", "For students of Business or Computer Science.")[0])

    def test_the_institution_name_is_not_evidence(self):
        self.assertFalse(ad.tech_evidence("Merit Scholarship", "At Example University of Technology.",
                                          "Example University of Technology")[0])

    def test_registry_ignore_text_is_no_evidence(self):
        entry = dict(ENTRY, ignore=r"Faculty of Engineering and Design")
        html = _award("Design Scholarship", "<p>For entering students in the Faculty of Engineering and Design.</p>")
        self.assertFalse(ad.judge(html, entry, "")["tech"])
        self.assertTrue(ad.judge(html, ENTRY, "")["tech"])

    def test_any_field_text_is_not_tech_specific(self):
        self.assertEqual(ad.tech_evidence("Merit Scholarship", "Open to students in any faculty, including "
                                          "Engineering."), (False, "any_field"))
        self.assertTrue(ad.tech_evidence("Engineering Merit Scholarship", "Any faculty.")[0])


class IncomingTests(unittest.TestCase):
    # one test per strong rule
    def test_entering(self):
        self.assertEqual(verdict("Awarded to a student entering the Faculty of Engineering.")[:2], (True, "entering"))

    def test_re_entering_is_not_entering(self):
        self.assertFalse(verdict("For mature students re-entering education.")[0])

    def test_entrance(self):
        self.assertEqual(verdict("", "Smith Entrance Scholarship")[:2], (True, "entrance"))

    def test_commencing(self):
        self.assertEqual(verdict("For students commencing a Bachelor of Engineering.")[:2], (True, "commencing"))

    def test_incoming(self):
        self.assertEqual(verdict("For incoming undergraduate students.")[:2], (True, "incoming"))

    def test_prospective(self):
        self.assertEqual(verdict("Prospective students may apply.")[:2], (True, "prospective"))

    def test_beginning(self):
        self.assertEqual(verdict("For a student beginning an undergraduate degree.")[:2], (True, "beginning"))

    def test_starting(self):
        self.assertEqual(verdict("For students starting their first year.")[:2], (True, "starting"))

    def test_new_students(self):
        self.assertEqual(verdict("Eligible new international Master's students may apply.")[:2],
                         (True, "new_students"))

    def test_school_leaver(self):
        self.assertEqual(verdict("Open to school leavers.")[:2], (True, "school_leaver"))

    def test_from_high_school(self):
        self.assertEqual(verdict("Awarded to a student coming directly from high school.")[:2],
                         (True, "from_high_school"))

    def test_final_school_year(self):
        self.assertEqual(verdict("Students in Year 12 may apply.")[:2], (True, "final_school_year"))

    def test_first_time(self):
        self.assertEqual(verdict("For a first-time undergraduate.")[:2], (True, "first_time"))

    def test_year_entering_first(self):
        self.assertEqual(verdict("Year entering: 1st")[:2], (True, "entering"))
        self.assertEqual(ad._first([r for r in ad.STRONG_INCOMING if r[0] == "year_entering_first"], "Year entering: 1st")[0], "year_entering_first")

    def test_strong_incoming_wins_over_continuing(self):
        self.assertEqual(verdict("Awarded to an entering or continuing student.")[:2], (True, "entering"))

    def test_first_year_enrolment(self):
        self.assertEqual(verdict("For students enrolling in the first year of a BE(Hons).")[:2],
                         (True, "first_year_enrolment"))
        self.assertEqual(verdict("", "Engineering Entry Level Scholarship")[:2], (True, "first_year_enrolment"))

    def test_completed_requirements_of_first_year_is_not_incoming(self):
        self.assertFalse(verdict("For a student who has completed at least the minimum requirements for the first "
                                 "year of their program.")[0])

    def test_currently_enrolled_in_first_year_is_in_course(self):
        self.assertEqual(verdict("Currently enrolled in first year of a coursework degree.")[:2],
                         (False, "currently_enrolled"))

    def test_commencing_a_full_time_honours_program_is_not_incoming(self):
        self.assertFalse(verdict("Be commencing a full-time honours program in mathematics.")[0])

    def test_unless_commencing_is_not_incoming(self):
        self.assertFalse(verdict("Attend in person unless commencing in the program later.")[0])

    def test_recipients_commencing_is_not_incoming(self):
        self.assertFalse(verdict("Scholarship recipients commencing in Australia may not travel.")[0])

    def test_new_brunswick_is_a_place_not_new_students(self):
        self.assertFalse(verdict("Open to any New Brunswick student.")[0])

    def test_entry_level_needs_a_study_noun(self):
        self.assertFalse(verdict("Students undertaking an entry-level child placement.")[0])

    def test_since_beginning_is_not_incoming(self):
        self.assertFalse(verdict("Has improved since beginning their degree.")[0])

    def test_part_two_is_a_later_year(self):
        self.assertEqual(verdict("For students enrolling in Part II of a BE(Hons).")[:2], (False, "later_year"))

    # weak rule
    def test_first_year_students_without_a_continuing_signal(self):
        self.assertEqual(verdict("Awarded to a first-year student in Engineering.")[:2], (True, "first_year"))

    def test_first_year_students_with_a_ranking_is_in_course(self):
        self.assertEqual(verdict("Awarded to the first-year student with the highest average.")[:2],
                         (False, "ranking"))

    # neutralised phrases
    def test_entering_part_five_is_a_later_year(self):
        self.assertEqual(verdict("An award to recognise the student entering Part V of the Bachelor of Optometry.")[:2],
                         (False, "later_year"))

    def test_a_name_ending_in_honours_is_an_honours_year_award(self):
        self.assertEqual(verdict("For commencing students.", "Smith Scholarship in Geosciences Honours")[:2],
                         (False, "honours_year"))
        self.assertTrue(verdict("For commencing students.", "Smith Scholarship (Honours)")[0])

    def test_entering_a_later_year_is_not_incoming(self):
        self.assertEqual(verdict("For a student entering third year of Engineering.")[:2], (False, "later_year"))

    def test_entering_year_three_is_not_incoming(self):
        self.assertEqual(verdict("For current students entering Year 3 or 4 of Engineering.")[:2],
                         (False, "later_year"))
        self.assertTrue(verdict("Students in Year 12 entering Engineering.")[0])

    def test_commencing_honours_is_not_incoming(self):
        self.assertEqual(verdict("Applicants must be commencing their final honours year studies.")[:2],
                         (False, "later_year"))
        self.assertEqual(verdict("Applicants must be commencing their honours studies in Science.")[:2],
                         (False, "later_year"))

    def test_year_entering_a_later_year_is_not_incoming(self):
        self.assertEqual(verdict("Year entering: 2nd")[:2], (False, "later_year"))

    def test_beginning_of_the_term_is_not_incoming(self):
        self.assertEqual(verdict("Paid at the beginning of the term.")[:2], (False, "no_incoming_signal"))

    def test_commencing_in_a_month_is_not_incoming(self):
        self.assertEqual(verdict("Tenure commencing in September.")[:2], (False, "no_incoming_signal"))

    def test_payments_commencing_is_not_incoming(self):
        self.assertEqual(verdict("Ends within six months of the scholarship's payments commencing.")[:2],
                         (False, "no_incoming_signal"))

    def test_completing_first_year_is_not_incoming(self):
        self.assertEqual(verdict("Awarded on completion of first year students' studies.")[:1], (False,))

    # one test per continuing rule
    def test_continuing(self):
        self.assertEqual(verdict("For continuing students.")[:2], (False, "continuing"))

    def test_in_course(self):
        self.assertEqual(verdict("An in-course scholarship.")[:2], (False, "in_course"))

    def test_returning(self):
        self.assertEqual(verdict("For returning students.")[:2], (False, "returning"))

    def test_later_year(self):
        self.assertEqual(verdict("For a fourth-year student.")[:2], (False, "later_year"))

    def test_currently_enrolled(self):
        self.assertEqual(verdict("Applicants must be currently enrolled.")[:2], (False, "currently_enrolled"))

    def test_graduating(self):
        self.assertEqual(verdict("Awarded to a graduating student.")[:2], (False, "graduating"))

    def test_graduating_from_high_school_is_incoming(self):
        self.assertTrue(verdict("For a student graduating from high school.")[0])

    def test_convocation(self):
        self.assertEqual(verdict("Presented at convocation.")[:2], (False, "convocation"))

    def test_ranking(self):
        self.assertEqual(verdict("To the student with the highest standing.")[:2], (False, "ranking"))

    def test_prize_or_medal(self):
        self.assertEqual(verdict("For an entering student.", "Gold Medal in Engineering")[:2], (False, "prize"))
        self.assertEqual(verdict("For an entering student.", "Smith Prize")[:2], (False, "prize"))

    def test_honours_year_award(self):
        self.assertEqual(verdict("Be commencing full-time study.", "Faculty of Engineering Honours Awards")[:2],
                         (False, "honours_year"))
        self.assertTrue(verdict("For entering students.", "Bachelor of Engineering (Honours) Scholarship")[0])

    def test_no_signal(self):
        self.assertEqual(verdict("Awarded on academic merit.")[:2], (False, "no_incoming_signal"))

    def test_the_snippet_skips_a_neutralised_sentence(self):
        quote = verdict("Recipients commencing overseas need approval. Commencing PhD in Engineering.")[2]
        self.assertEqual(quote, "Commencing PhD in Engineering.")

    def test_the_snippet_is_the_official_sentence_without_contacts(self):
        ok, _rule, quote = verdict("Intro. Awarded to an entering student; contact awards@example.edu or "
                                   "+1 506 555 0100. Donor: X.")
        self.assertTrue(ok)
        self.assertNotIn("@", quote)
        self.assertNotIn("555", quote)
        self.assertTrue(quote.startswith("Awarded to an entering student"))
        self.assertLessEqual(len(verdict("Awarded to an entering student " + "x " * 300)[2]), ad.SNIPPET_MAX)


class ApplicantCueTests(unittest.TestCase):
    """Neutral wording that names someone not yet enrolled (2026-12-19): weak, so a continuing phrase keeps the
    award out."""

    def test_a_programme_starting_on_a_date(self):
        self.assertEqual(verdict("Entry: Applicants for programmes commencing in October 2027.")[:2],
                         (True, "programme_starting"))
        self.assertEqual(verdict("Apply for the MSc Economics program starting in September 2027.")[:2],
                         (True, "programme_starting"))
        self.assertEqual(verdict("For study starting in Semester 1, 2027.")[:2], (True, "programme_starting"))

    def test_the_quote_is_the_sentence_as_written(self):
        self.assertEqual(verdict("Applicants for programmes commencing in 2027.")[2],
                         "Applicants for programmes commencing in 2027.")

    def test_offer_holders(self):
        self.assertEqual(verdict("For outstanding postgraduate taught offer holders joining us in 2027.")[:2],
                         (True, "offer_holder"))
        self.assertEqual(verdict("Firmly accepts an unconditional offer to join a Masters programme.")[:2],
                         (True, "offer_holder"))
        self.assertEqual(verdict("You must hold an offer of a place on an undergraduate programme.")[:2],
                         (True, "offer_holder"))

    def test_enrolling_in_their_first_year_of_study(self):
        self.assertEqual(verdict("To support students enrolling in their first year of undergraduate study.")[:2],
                         (True, "first_year_enrolment"))

    def test_intending_to_enrol(self):
        self.assertEqual(verdict("Be enrolled or intending to enrol in an undergraduate course.")[:2],
                         (True, "intending_to_enrol"))

    def test_having_applied_to_a_programme(self):
        self.assertEqual(verdict("You must already have applied to study the LLM in Comparative Private Law.")[:2],
                         (True, "applied_to_programme"))
        self.assertEqual(verdict("Awarded to new applicants who have applied for admission to a Masters degree.")[:2],
                         (True, "applied_to_programme"))
        self.assertEqual(verdict("You must have applied for the MA Antiquity: Classics and Ancient History "
                                 "programme.")[:2], (True, "applied_to_programme"))

    # near misses
    def test_tenure_or_payments_starting_on_a_date_is_no_cue(self):
        self.assertEqual(verdict("Tenure commencing in September 2027.")[:2], (False, "no_incoming_signal"))
        self.assertEqual(verdict("Payments starting in January 2027 each term.")[:2], (False, "no_incoming_signal"))

    def test_intending_to_apply_learning_is_no_cue(self):
        self.assertEqual(verdict("How applicants intend to apply their learning will be considered.")[:2],
                         (False, "no_incoming_signal"))

    def test_applied_for_asylum_is_no_cue(self):
        self.assertEqual(verdict("You or your parent have applied for asylum in the UK.")[:2],
                         (False, "no_incoming_signal"))

    def test_an_offer_that_is_not_a_place_is_no_cue(self):
        self.assertEqual(verdict("We offer ten scholarships. Students who hold a job offer may apply.")[:2],
                         (False, "no_incoming_signal"))

    def test_a_continuing_phrase_keeps_the_award_out(self):
        self.assertEqual(verdict("Open to offer holders and currently enrolled students.")[:2],
                         (False, "currently_enrolled"))
        self.assertEqual(verdict("For students in the second year of study commencing in 2027.")[:2],
                         (False, "later_year"))

    def test_a_prize_stays_a_prize(self):
        self.assertEqual(verdict("For offer holders.", "Smith Prize")[:2], (False, "prize"))

    def test_only_an_older_no_incoming_verdict_is_read_again(self):
        self.assertTrue(ad.still_fresh({"rules": 3, "rule": "later_year"}))
        self.assertTrue(ad.still_fresh({"rules": 3, "rule": "commencing", "incoming": True}))
        self.assertFalse(ad.still_fresh({"rules": 3, "rule": "no_incoming_signal"}))
        self.assertFalse(ad.still_fresh({"rules": 2, "rule": "later_year"}))
        record = {"rules": 3, "rule": "later_year", "read_at": "2026-12-10"}
        self.assertTrue(run_mod._verdict_fresh(record, TODAY, ad.RULES_VERSION, ad.still_fresh))
        self.assertFalse(run_mod._verdict_fresh(record, TODAY, ad.RULES_VERSION))
        self.assertFalse(run_mod._verdict_fresh(dict(record, rule="no_incoming_signal"), TODAY, ad.RULES_VERSION,
                                                ad.still_fresh))


class SeedTests(unittest.TestCase):
    def _lead(self, i, url, name, tech=True, incoming=True, rule="entering", db="exampleu"):
        return {"id": str(i), "db": db, "url": url, "verdict": {
            "name": name, "tech": tech, "tech_word": "engineering" if tech else "not_tech", "incoming": incoming,
            "rule": rule}}

    def test_incoming_awards_in_every_field_become_seeds_through_the_shared_gate(self):
        leads = [
            self._lead(0, "https://awards.example.edu/awards/a", "Smith Engineering Entrance Scholarship"),
            self._lead(1, "https://awards.example.edu/awards/b", "Arts Award", tech=False),
            self._lead(2, "https://awards.example.edu/awards/c", "Jones Engineering Award", incoming=False,
                       rule="continuing"),
            self._lead(3, "https://awards.example.edu/awards/d", "Smith Engineering Entrance Scholarship"),
            self._lead(4, "https://awards.example.edu/awards/e", "International and EU students"),
            self._lead(5, "https://awards.example.edu/awards/f", "Engineering Entrance Scholarship 2019-20"),
            {"id": "6", "db": "exampleu", "url": "https://awards.example.edu/awards/g", "verdict": None},
            self._lead(7, "https://awards.example.edu/awards/h", "Assistant Professor Entrance Award"),
        ]
        seeds, skipped = ad.seeds_for(leads, {"exampleu": ENTRY})
        self.assertEqual([s["programme_name"] for s in seeds["scholarships"]],
                         ["Smith Engineering Entrance Scholarship", "Arts Award"])  # every field (2026-12-19)
        seed = seeds["scholarships"][0]
        self.assertEqual((seed["organizer"], seed["region_hint"], seed["seed_origin"], seed["source_kind"]),
                         ("Example University", "Canada", "award_database", "official"))
        self.assertTrue(seed["source_id"].startswith("scholarships-list-award-exampleu-smith-engineering"))
        self.assertEqual(skipped, {"audience_faculty": 1, "not_incoming:continuing": 1, "same_name": 1,
                                   "not_an_award": 1, "stale_year": 1, "page_unread": 1})


class ReaderTests(unittest.TestCase):
    def _pages(self):
        listing0 = (_row("a.html", "Smith Engineering Entrance Scholarship") + _row("b.html", "Arts Scholarship")
                    + _row("c.html", "Gold Medal", "Prizes"))
        listing1 = _row("d.html", "Jones Computer Science Award") + _row("a.html", "dup")
        return {
            LISTING.format(page=0): listing0, LISTING.format(page=1): listing1, LISTING.format(page=2): listing1,
            "https://awards.example.edu/awards/a.html": _award(
                "Smith Engineering Entrance Scholarship", "<p>For a student entering Engineering.</p>"),
            "https://awards.example.edu/awards/b.html": _award("Arts Scholarship", "<p>Entering Arts.</p>"),
            "https://awards.example.edu/awards/d.html": _award(
                "Jones Computer Science Award", "<p>For a continuing student in Computer Science.</p>"),
        }

    def _fetch(self, pages, calls=None):
        def fetch(url):
            if calls is not None:
                calls.append(url)
            return (200, url, pages[url], None) if url in pages else (404, url, "", "http_404")
        return fetch

    def _run(self, tmp, fetch, max_requests=50, today=TODAY, known_names=()):
        state, seeds_dir = os.path.join(tmp, "state.json"), os.path.join(tmp, "seeds")
        reader = lambda req, st, td: run_mod.read_award_db(req, st, td, registry=[ENTRY])  # noqa: E731
        return run_mod.run("award_db", state, seeds_dir, today, fetch, max_requests, sleep=lambda s: None,
                           known=[], known_names=list(known_names), readers={"award_db": reader}), state, seeds_dir

    def test_listing_pages_stop_when_nothing_new_and_seeds_are_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            result, state, seeds_dir = self._run(tmp, self._fetch(self._pages(), calls))
            self.assertNotIn(LISTING.format(page=3), calls)
            self.assertNotIn("https://awards.example.edu/awards/c.html", calls)  # row_skip: a prize row
            names = [s["programme_name"] for s in result["seeds"]["scholarships"]]
            self.assertEqual(names, ["Arts Scholarship", "Smith Engineering Entrance Scholarship"])
            with open(state) as handle:
                saved = json.load(handle)
            self.assertEqual(saved["sources"]["award_db"]["dbs"]["exampleu"], 3)
            self.assertEqual(len(saved["award_pages"]), 3)
            self.assertTrue(os.path.isfile(os.path.join(seeds_dir, "list_scholarships.json")))

    def test_an_award_a_seed_already_names_is_covered(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, _state, _dir = self._run(tmp, self._fetch(self._pages()),
                                             known_names=["Smith engineering entrance scholarship."])
            self.assertEqual([s["programme_name"] for s in result["seeds"]["scholarships"]], ["Arts Scholarship"])
            self.assertEqual(result["report"]["covered_scholarships"], 1)

    def test_a_failed_listing_keeps_the_cached_awards(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._run(tmp, self._fetch(self._pages()))
            result, _state, _dir = self._run(tmp, self._fetch({}))
            self.assertEqual(result["report"]["award_db"]["outcome"], "ok")
            self.assertEqual(len(result["seeds"]["scholarships"]), 2)

    def test_a_missing_later_listing_page_is_a_failed_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            pages = self._pages()
            del pages[LISTING.format(page=1)]
            req = run_mod.Requests(self._fetch(pages), 10, sleep=lambda s: None)
            self.assertIsNone(run_mod.read_award_listing(req, ENTRY))

    def test_an_index_names_the_listing_pages(self):
        index = "https://awards.example.edu/regions/europe"
        entry = dict(ENTRY, listing={"urls": [index], "index": r'href="(?P<url>/countries/[a-z]+)"'},
                     link=r'href="(?P<url>/countries/[a-z]+/\d+)"')
        pages = {index: '<a href="/countries/germany">G</a><a href="/countries/germany">again</a>'
                        '<a href="https://elsewhere.example.com/countries/spain">off host</a>'
                        '<a href="/countries/france">F</a>',
                 "https://awards.example.edu/countries/germany": '<a href="/countries/germany/1">x</a>',
                 "https://awards.example.edu/countries/france": '<a href="/countries/france/7">y</a>'}
        req = run_mod.Requests(self._fetch(pages), 10, sleep=lambda s: None)
        leads = run_mod.read_award_listing(req, entry)
        self.assertEqual([l["url"] for l in leads], ["https://awards.example.edu/countries/germany/1",
                                                     "https://awards.example.edu/countries/france/7"])
        self.assertIsNone(run_mod.read_award_listing(run_mod.Requests(self._fetch({}), 10, sleep=lambda s: None),
                                                     entry))  # an unread index is a failed listing

    def test_a_listing_at_the_size_cap_is_a_failed_read(self):
        pages = {LISTING.format(page=0): "x" * run_mod.LISTING_MAX_BYTES}
        req = run_mod.Requests(self._fetch(pages), 10, sleep=lambda s: None)
        self.assertIsNone(run_mod.read_award_listing(req, ENTRY))

    def test_cached_verdicts_are_not_read_again_until_they_age(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._run(tmp, self._fetch(self._pages()))
            calls = []
            self._run(tmp, self._fetch(self._pages(), calls))
            self.assertFalse([c for c in calls if "/awards/" in c and "search" not in c])
            calls = []
            self._run(tmp, self._fetch(self._pages(), calls), today=date(2027, 6, 1))
            self.assertIn("https://awards.example.edu/awards/a.html", calls)

    def test_pages_are_read_within_the_budget_and_the_rest_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, state, _dir = self._run(tmp, self._fetch(self._pages()), max_requests=4)
            self.assertEqual(result["requests"], 4)
            with open(state) as handle:
                self.assertEqual(len(json.load(handle)["award_pages"]), 1)
            self.assertEqual(result["report"]["award_db"]["skipped"].get("page_unread"), 2)


if __name__ == "__main__":
    unittest.main()
