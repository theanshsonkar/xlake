"""core.levels: applicant study levels an official page states, with their quote."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import levels as L

HS, UG, GR, PHD, PD, EC = L.HIGH_SCHOOL, L.UNDERGRAD, L.GRAD, L.PHD, L.POSTDOC, L.EARLY


class Wordings(unittest.TestCase):
    CASES = (
        ("Open to undergraduate and graduate students in any STEM field.", [UG, GR]),
        ("Current PhD candidates at any UK university are eligible to apply.", [PHD]),
        ("Students of Class 11 and 12 can apply for the scholarship.", [HS]),
        ("Students studying in Classes IX to XII are eligible.", [HS]),
        ("Final-year B.Tech students are eligible to apply.", [UG]),
        ("Recent graduates within 2 years of graduation may apply.", [EC]),
        ("High school juniors and seniors are invited to apply.", [HS]),
        ("Applicants must be master's students at a recognised university.", [GR]),
        ("Applicants must be enrolled in a Master’s programme in engineering.", [GR]),
        ("Open to UG and PG students of recognised institutions in India.", [UG, GR]),
        ("Open to M.Tech and B.Tech students from any AICTE-approved college.", [UG, GR]),
        ("The programme is open to students in grades 9-12 across the state.", [HS]),
        ("Internships are open to high school, undergraduate, and graduate students, during the summer.", [HS, UG, GR]),
        ("IMSc has a programme for highly motivated bachelors and masters students interested in research.", [UG, GR]),
        ("Open to bachelor’s, master’s, and—in exceptional cases—doctoral students worldwide.", [UG, GR, PHD]),
        ("The scholarship is open to students planning full-time study toward a doctoral degree.", [PHD]),
        ("Applicants must be within 5 years of receiving their PhD.", [EC]),
        ("Postdoctoral researchers in their first three years are eligible to apply.", [PD]),
        ("Freshers and early-career professionals can apply for the programme.", [EC]),
        ("Freshman and sophomore students at the College of Southern Maryland are eligible to apply.", [UG]),
        ("1st year student of a 2-year Post-Graduate program (final year students not eligible).", [GR]),
        ("All high school seniors, regardless of whether or not they work at the company, are eligible to apply.", [HS]),
        ("Applicants must be current undergraduate students who will not graduate before December 1, 2027.", [UG]),
        ("The scholarship is available to graduates of Canadian universities who pursue graduate study in Canada.", [GR]),
        ("Doctoral candidates and postdocs who completed their degree no longer than 12 years ago may apply.", [PHD, PD]),
        ("Undergraduate researchers are paid a stipend of $700 per week for the ten-week program.", [UG]),
    )

    def test_wordings(self):
        for sentence, want in self.CASES:
            with self.subTest(sentence=sentence):
                self.assertEqual(L.named(sentence), want)


class NotTheApplicant(unittest.TestCase):
    NONE = (
        "This programme is not open to undergraduates.",
        "Undergraduates are not eligible to apply.",
        "Current students enrolled in the MBA, and university employees are not eligible to apply.",
        "Open to all students except PhD students.",
        "Participants will be mentored by PhD researchers and faculty.",
        "Students will work alongside graduate students in the lab and apply their skills.",
        "Graduate student mentors will guide each team through the project.",
        "Applicants must hold a bachelor's degree in engineering.",
        "Students who passed Class 12 with 60% marks are eligible.",
        "Applicants should hold a Ph.D. degree in Science or Engineering.",
        "Applicants must be graduates of an Indian university.",
        "The Weill Cornell Graduate School of Medical Sciences will run the program for applicants.",
        "Our graduate programme welcomes applications from all backgrounds.",
        "Open to college students in any discipline.",
        "Applicants must have obtained their MSc in a relevant area, or they must obtain the MSc degree by December.",
    )

    def test_none(self):
        for sentence in self.NONE:
            with self.subTest(sentence=sentence):
                self.assertEqual(L.named(sentence), [])

    def test_negated_clause_keeps_the_rest(self):
        self.assertEqual(L.named("Open to undergraduate and graduate students, but not to PhD students."), [UG, GR])
        self.assertEqual(L.named("Both undergraduate and graduate students are eligible; high school students are not."),
                         [UG, GR])

    def test_high_school_graduate_is_not_a_graduate_student(self):
        self.assertEqual(L.named("Must be a high school senior or graduate who has been accepted to a college."), [HS])

    def test_with_no_level_word_unknown(self):
        self.assertEqual(L.named("Applicants must be U.S. citizens or permanent residents."), [])


class Statement(unittest.TestCase):
    def test_eligibility_sentence_is_the_quote(self):
        text = ("The Example Fellowship supports research. Fellows meet PhD researchers at the lab. "
                "Eligibility. Applicants must be enrolled full-time in an undergraduate degree. Apply by March 1.")
        self.assertEqual(L.statement(text), ([UG], "Applicants must be enrolled full-time in an undergraduate degree."))

    def test_quote_is_an_exact_substring(self):
        text = "Who can apply?\n Open to   current master’s students\n at any university."
        levels, quote = L.statement(text)
        self.assertEqual(levels, [GR])
        self.assertIn(quote, L.fact_quotes.normalise(text))

    def test_sentence_not_about_applying_is_not_a_quote(self):
        self.assertEqual(L.statement("Our alumni went on to PhD programmes at top universities worldwide."), ([], None))

    def test_unknown_stays_unknown(self):
        self.assertEqual(L.statement("Applications open in January. Awards of $5,000 are made each year."), ([], None))


class Name(unittest.TestCase):
    def test_names(self):
        for name, want in (("Caltech Summer Undergraduate Research Fellowships", [UG]),
                           ("Erasmus Mundus Joint Master in International Law", [GR]),
                           ("Ernst Dieter Gilles Postdoctoral Fellowship", [PD]),
                           ("NSF Graduate Research Fellowship Program", [GR]),
                           ("Early Careers Internship Program", [EC]),
                           ("Graduate Program at Example Corp", []),
                           ("Mastercard Foundation Scholars Program", [])):
            with self.subTest(name=name):
                self.assertEqual(L.of_name(name), want)

    def test_name_counts_only_where_the_page_writes_it(self):
        page = "Summer Undergraduate Research Fellowship. Applications open in January."
        self.assertEqual(L.page_levels(page, "summer undergraduate research fellowship"),
                         ([UG], "Summer Undergraduate Research Fellowship"))
        self.assertEqual(L.page_levels("Applications open in January.", "Summer Undergraduate Research Fellowship"),
                         ([], None))

    def test_sentence_beats_name(self):
        page = "Graduate Research Fellowship. Open to undergraduate seniors and graduate students who plan research."
        self.assertEqual(L.page_levels(page, "Graduate Research Fellowship")[0], [UG, GR])


class PhdTitlesAreNotPostdoc(unittest.TestCase):
    def test_a_phd_level_title_is_grad(self):
        from pipeline.rowshape import _audience_level
        for title in ("Microsoft Research India PhD Award", "ICAR Junior Research Fellowships (JRF)", "Doctoral Fellowship"):
            self.assertEqual(_audience_level(["grad", "postdoc"], "postdoc", title), ["grad"], title)

    def test_postdoc_titles_keep_their_level(self):
        from pipeline.rowshape import _audience_level
        for title in ("National Post-Doctoral Fellowship", "PhD and Postdoctoral Fellowship", "Post-PhD Grant", "Ramanujan Fellowship"):
            self.assertIn("postdoc", _audience_level(["grad"], "postdoc", title), title)


if __name__ == "__main__":
    unittest.main()


class Flow(unittest.TestCase):
    """The level and its quote travel from the page read to the served row and reference doc."""

    def test_enrich_keeps_the_level_quote(self):
        from categories import programme_enrich as enrich
        text = ("Example Fellowship. Fellows are mentored by PhD researchers. Eligibility. "
                "Applicants must be current undergraduate students at a US college.")
        out = enrich.enrich_fields("<html></html>", text, "https://example.org/f")
        self.assertEqual(out["levels"], [UG])
        self.assertEqual(out["_level_quote"], "Applicants must be current undergraduate students at a US college.")

    def test_enrich_reads_no_level_from_other_people(self):
        from categories import programme_enrich as enrich
        out = enrich.enrich_fields("<html></html>", "Fellows are mentored by PhD researchers and faculty.",
                                   "https://example.org/f")
        self.assertNotIn("levels", out)

    def test_hop_page_fills_a_missing_level(self):
        from categories import programme_core as pc
        record = {"official_evidence": {}}
        pc._merge_hop_facts(record, {"levels": [GR], "_level_quote": "Open to master's students in physics only."},
                            "https://example.org/eligibility")
        self.assertEqual(record["levels"], [GR])
        self.assertEqual(record["official_evidence"]["level"],
                         {"quote": "Open to master's students in physics only.", "url": "https://example.org/eligibility"})
        kept = {"levels": [UG], "official_evidence": {}}
        pc._merge_hop_facts(kept, {"levels": [GR], "_level_quote": "Open to master's students."}, "https://x.org/e")
        self.assertEqual(kept["levels"], [UG])

    def test_reference_doc_quotes_the_level_sentence(self):
        from tests.test_reference_doc import HOME, TODAY, prog
        from pipeline import reference_doc as rd
        r = prog(levels=["graduate"])
        r["official_evidence"]["eligibility"]["quote"] = "Applicants must be U.S. citizens or permanent residents."
        self.assertNotIn("level", rd.reference_doc(r, TODAY)["facts"])
        r["official_evidence"]["level"] = {"quote": "Open to current master's students in any field.", "url": HOME}
        self.assertEqual(rd.reference_doc(r, TODAY)["facts"]["level"],
                         {"value": ["grad"], "quote": "Open to current master's students in any field.", "url": HOME})

    def test_reference_doc_level_from_the_page_name(self):
        from tests.test_reference_doc import HOME, TODAY, prog
        from pipeline import reference_doc as rd
        r = prog(levels=["undergraduate"])
        r["official_evidence"]["eligibility"]["quote"] = "Open to all."
        r["official_evidence"]["level"] = {"quote": "Summer Undergraduate Research Fellowship", "url": HOME}
        self.assertEqual(rd.reference_doc(r, TODAY)["facts"]["level"]["value"], ["undergrad"])

    def test_high_school_graduate_quote_names_no_grad(self):
        from tests.test_reference_doc import HOME, TODAY, prog
        from pipeline import reference_doc as rd
        r = prog(levels=["high school", "graduate"])
        r["official_evidence"]["eligibility"]["quote"] = (
            "Must be a high school senior or graduate who has been accepted to an accredited college.")
        self.assertEqual(rd.reference_doc(r, TODAY)["facts"]["level"]["value"], ["high_school"])

    def test_hackathon_levels_from_official_quotes_only(self):
        from pipeline import official_facts as of
        from pipeline import rowshape
        site = "https://examplehacks.org/"
        row = {"record_type": "hackathon", "official_url": site, "levels": ["graduate"],
               of.KEY: {"url": site, "state": "read", "facts": {
                   "eligibility": {"quote": "High school students aged 14 to 18 are eligible to attend.", "url": site}}}}
        if not of.applies(row):
            self.skipTest("row shape not applicable")
        self.assertTrue(of.apply(row))
        self.assertEqual(row["levels"], [HS])
        self.assertEqual(row["official_evidence"]["level"]["quote"],
                         "High school students aged 14 to 18 are eligible to attend.")
        self.assertEqual(rowshape.map_hackathon(row)["level"], ["high_school"])
        row[of.KEY]["facts"]["eligibility"]["quote"] = "Anyone aged 18 or older is eligible to attend."
        of.apply(row)
        self.assertNotIn("levels", row)
