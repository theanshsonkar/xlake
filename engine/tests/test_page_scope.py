"""A programme's facts come from its own content and its own pages (offline)."""
import unittest
from datetime import date, datetime, timezone

from categories import programme_core, programme_enrich as enrich
from categories.scholarships.scholarships import SCHOLARSHIP_CONFIG
from core import evidence_page, fact_quotes, levels, main_content
from core.opportunity_text import _lexical_status, classify_status, detect_applicant_windows, ended_quote

TODAY = date(2026, 12, 22)
BODY = "<h1>Fellowship A</h1><p>" + "About this fellowship and its research. " * 15 + "</p>"


class MainContent(unittest.TestCase):
    def test_menus_sidebars_and_footers_are_left_out(self):
        for chrome in ("<nav>{}</nav>", "<aside>{}</aside>", "<footer>{}</footer>", '<div class="main-menu">{}</div>',
                       '<div role="navigation">{}</div>', '<div id="sidebar-right">{}</div>'):
            got = main_content.of("<html><body>" + chrome.format("28 February 2027 Other PhD") + BODY + "</body></html>")
            self.assertNotIn("28 February", got, chrome)
            self.assertIn("Fellowship A", got)

    def test_an_element_beside_the_sidebar_stays(self):
        page = '<html><body class="has-sidebar"><div class="content-with-sidebar">' + BODY + "</div></body></html>"
        self.assertIn("Fellowship A", main_content.of(page))

    def test_the_whole_page_when_the_rest_could_not_be_it(self):
        unclosed = "<html><body><nav>menu" + BODY + "</body></html>"
        self.assertEqual(main_content.of(unclosed), unclosed)
        self.assertEqual(main_content.of("<nav>x</nav><p>short</p>"), "<nav>x</nav><p>short</p>")


class ShortRules(unittest.TestCase):
    def test_a_short_citizenship_rule_is_kept(self):
        page = "<html><body>" + BODY + "<p>Applications are due 1 March 2027.</p><ul><li>Students must be U.S. citizens.</li></ul></body></html>"
        seed = {"source_id": "a", "programme_id": "a", "programme_name": "Fellowship A", "organizer": "Org",
                "official_url": "https://example.org/fellowship-a"}
        record, _ = programme_core.parse_programme(seed, page, datetime(2026, 12, 22, tzinfo=timezone.utc), seed["official_url"],
                                                   config=SCHOLARSHIP_CONFIG)
        self.assertEqual(record["official_evidence"]["applicants"]["quote"], "Students must be U.S. citizens.")


class OtherProgramme(unittest.TestCase):
    def other(self, url, official, name, organiser=""):
        return evidence_page.names_other(url, official, name, organiser)

    def test_a_page_named_after_something_else(self):
        self.assertTrue(self.other("https://erc.europa.eu/apply-grant/proof-concept",
                                   "https://erc.europa.eu/apply-grant/erc-plus-grant", "ERC Plus Grant", "ERC"))
        self.assertTrue(self.other("https://biology.uiowa.edu/graduate/admissions",
                                   "https://biology.uiowa.edu/evolution-reu", "REU Site: Evolutionary Sciences"))

    def test_the_programmes_own_information_pages(self):
        for url, official, name in (
                ("https://truman.gov/apply/applying/important-dates", "https://truman.gov/apply", "Truman Scholarship"),
                ("https://jccfund.org/eligibility/important-dates", "https://jccfund.org/", "Jane Coffin Childs Fund"),
                ("https://www.nsf.gov/funding/initiatives/grfp", "https://www.nsf.gov/funding/opportunities/grfp-program-grfp",
                 "Graduate Research Fellowship Program (GRFP)"),
                ("https://eso.org/sci/meetings/2027/SummerResearch2027/dates.html", "https://eso.org/summerresearch",
                 "ESO Summer Research Programme")):
            self.assertFalse(self.other(url, official, name), url)

    def test_a_quote_that_names_the_programme_stands(self):
        r = {"source_mechanism": "official_html", "programme_name": "Leeds Summer Research Programme",
             "official_url": "https://www.leeds.ac.uk/summer", "official_evidence": {"deadline": {
                 "quote": "Leeds Summer Research Programme deadline: 1 March 2027", "url": "https://www.leeds.ac.uk/liss/doc"}}}
        self.assertFalse(evidence_page.foreign(r, "deadline"))
        r["official_evidence"]["deadline"]["quote"] = "Deadline: 1 March 2027"
        self.assertTrue(evidence_page.foreign(r, "deadline"))
        self.assertFalse(evidence_page.foreign(dict(r, source_mechanism="university_portal"), "deadline"))


class FactBox(unittest.TestCase):
    def window(self, text, order="dmy"):
        from core.opportunity_text import numeric_date_order
        got = detect_applicant_windows(text, TODAY, order=numeric_date_order("https://www.x.edu.au/", text))
        return [(w["start"].isoformat(), w["end"].isoformat()) for w in got]

    def test_both_ends_labelled(self):
        self.assertEqual(self.window("Opening date: 01-12-2026. Closing date: 15-03-2027. Scholarship value. $10,000"),
                         [("2026-12-01", "2027-03-15")])
        self.assertEqual(self.window("Opening date of this fellowship: 8 May 2026. Closing date of this fellowship: 20 June 2026."),
                         [("2026-05-08", "2026-06-20")])

    def test_a_box_without_both_dates_states_none(self):
        self.assertEqual(self.window("Opening date:. Closing date: Next available for 2028. Tenure: three years."), [])


class AcceptedWording(unittest.TestCase):
    def test_windows_and_closes(self):
        for text, want in (
                ("Applications for the 2027 program are accepted via the portal starting November 1, 2026 to February 10, 2027.",
                 ("2026-11-01", "2027-02-10")),
                ("The online application is planned to open in early November and close February 1.", ("2027-02-01", "2027-02-01")),
                ("We are now accepting applications for the 2027 cycle until January 14, 2027.", ("2027-01-14", "2027-01-14"))):
            got = detect_applicant_windows(text, TODAY)
            self.assertEqual([(w["start"].isoformat(), w["end"].isoformat()) for w in got], [want], text)


class YearsAndOrder(unittest.TestCase):
    def test_an_opening_after_its_close_is_the_year_before(self):
        (w,) = detect_applicant_windows("Applications open November 16- January 13. 2027 Program Dates: June 7 - August 13.", TODAY)
        self.assertEqual((w["start"].isoformat(), w["end"].isoformat()), ("2026-11-16", "2027-01-13"))

    def test_the_same_day_with_a_stated_year_wins(self):
        got = detect_applicant_windows("2027 Cohort Deadline: November 6.\nNovember 6, 2026: Application deadline.", TODAY)
        self.assertEqual({w["end"].isoformat() for w in got}, {"2026-11-06"})

    def test_a_stated_opening_day_beats_an_apply_button(self):
        text = "Applications are now open. Applications open: 1 June 2027. Closing date: 1 September 2027."
        windows = [w for w in detect_applicant_windows(text, TODAY) if w["end"] == date(2027, 9, 1)]
        self.assertEqual(classify_status(text, windows, TODAY, True, None), "opening_soon")


class Amounts(unittest.TestCase):
    def test_a_percentage_is_no_amount(self):
        self.assertIsNone(enrich.extract_funding("The school offers 100% tuition coverage for our graduate students.")[0])
        self.assertEqual(enrich.extract_funding("A stipend of Rs 12,500 per month.")[0], "₹12,500 stipend per month")


class LevelOfTheName(unittest.TestCase):
    def test_the_name_wins_over_an_earlier_degree(self):
        text = "TWAS Postdoctoral Fellowship Programme. If your education was in English, please state which, e.g. BSc or MSc degrees."
        self.assertEqual(levels.page_levels(text, "TWAS Postdoctoral Fellowship Programme")[0], ["postdoc"])
        self.assertEqual(levels.of_name("REU Site: Physics"), ["undergraduate"])


class FactBoxes(unittest.TestCase):
    def test_award_value(self):
        for text, want in (("Award value. $30,400 (Renewable). Number of awards. 2", "Award value: $30,400 (Renewable)"),
                           ("Value: $10,000 per year for duration of degree. Eligibility.", "Value: $10,000 per year for duration of degree"),
                           ("Award value. Up to £6,500. Deadline.", "Award value: Up to £6,500"),
                           ("Value. $5,000. Value. $9,000.", None),
                           ("We create value of $5,000,000 for partners.", None)):
            self.assertEqual(fact_quotes.labelled_award(text), want, text)

    def test_level_of_study(self):
        for text, want in (("Level of Study. Postgrad Coursework. Selection basis.", ["graduate"]),
                           ("Program/s:. Undergraduate law degree. About.", ["undergraduate"]),
                           ("Study level. Postgraduate research (HDR). Study area.", ["graduate", "phd"]),
                           ("Level of study: Undergraduate. Level of study: PhD.", [])):
            self.assertEqual(levels.boxed(text)[0], want, text)

    def test_who_the_programme_serves(self):
        for text in ("The programme is designed to provide undergraduate students with in-depth research experiences.",
                     "The consortium awards fellowships to undergraduate students attending the University of Wyoming.",
                     "The programme at the centre offers undergraduates the chance to explore clinical science."):
            self.assertEqual(levels.statement(text)[0], ["undergraduate"], text)


class Closed(unittest.TestCase):
    def test_not_offered_any_more(self):
        for text in ("Not offered for 2027 commencing students.", "At this time, further programs will not be offered.",
                     "There will not be a call in 2023 - please look at our page."):
            self.assertTrue(ended_quote(text), text)
        self.assertIsNone(ended_quote("Refunds are not offered for late withdrawals."))

    def test_status_lines(self):
        for text in ("This scholarship is closed.", "The call is closed.", "Application status: Not currently open for applications."):
            self.assertEqual(_lexical_status(text, TODAY)[0], "closed", text)
        self.assertIsNone(_lexical_status("The programme office is closed on Fridays.", TODAY)[0])


if __name__ == "__main__":
    unittest.main()
