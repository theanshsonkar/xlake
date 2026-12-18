"""core.fact_quotes: eligibility and funding statement quotes from official page text."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories import programme_enrich as enrich
from core import fact_quotes as fq


def page(*parts):
    """Page text as ``programme_core._text`` builds it: visible text nodes joined by ". "."""
    return ". ".join(parts)


class Sentences(unittest.TestCase):
    def test_abbreviations_do_not_split(self):
        text = fq.normalise("Applicants must be U.S. citizens and hold a Ph.D. degree. Apply now.")
        self.assertEqual(list(fq.sentences(text)),
                         ["Applicants must be U.S. citizens and hold a Ph.D. degree.", "Apply now."])

    def test_join_period_after_sentence_is_dropped(self):
        text = page("Each scholar receives a stipend of $2,000.", "Apply")
        self.assertEqual(list(fq.sentences(text))[0], "Each scholar receives a stipend of $2,000.")

    def test_sentence_cut_by_inline_markup_is_not_whole(self):
        # "...receive a <strong>$5,000</strong> stipend": three text nodes.
        text = page("Each participant will receive a", "$5,000", "research stipend.")
        self.assertIsNone(fq.funding_quote(text))
        text = page("Students must be enrolled at an", "accredited", "university in the United States.")
        self.assertIsNone(fq.eligibility_quote(text))


class Fragments(unittest.TestCase):
    def test_fragments(self):
        for quote in (
            "This program is open to ALL undergraduate students in all science and engineering majors*, including (but not limited to):.",
            "Applicants must be undergraduate students who are:.",
            "Who can apply?",
            "currently be enrolled in a bachelor's degree program at a university.",
            "Applicants must be enrolled in a degree program at the.",
            "x" * 301,
        ):
            self.assertTrue(fq.is_fragment(quote), quote)

    def test_complete(self):
        self.assertFalse(fq.is_fragment("Applicants must be citizens of India."))


class Eligibility(unittest.TestCase):
    def assertQuote(self, text, expected):
        quote = fq.eligibility_quote(text)
        self.assertEqual(quote, expected)
        if quote:
            self.assertIn(quote, fq.normalise(text))

    def test_scholarship(self):
        self.assertQuote(page(
            "About the scholarship", "The scholarship supports talented students.",
            "To be eligible, applicants must be Indian citizens enrolled in the first year of a full-time "
            "undergraduate course with a family income below Rs. 2.5 lakh per annum.", "Apply now"),
            "To be eligible, applicants must be Indian citizens enrolled in the first year of a full-time "
            "undergraduate course with a family income below Rs. 2.5 lakh per annum.")

    def test_fellowship(self):
        self.assertQuote(page(
            "The fellowship is open to early-career researchers who received their PhD within the last five years.",
            "Questions about eligibility?"),
            "The fellowship is open to early-career researchers who received their PhD within the last five years.")

    def test_reu(self):
        self.assertQuote(page(
            "Eligibility:", "Applicants must be U.S. citizens or permanent residents enrolled as undergraduates "
            "and must not have graduated before the program begins."),
            "Applicants must be U.S. citizens or permanent residents enrolled as undergraduates "
            "and must not have graduated before the program begins.")

    def test_indian_government_scheme(self):
        self.assertQuote(page(
            "Ministry of Social Justice and Empowerment",
            "The scholarship is awarded to SC students whose parents' annual income does not exceed Rs. 2.50 lakh.",
            "Guidelines (PDF)"),
            "The scholarship is awarded to SC students whose parents' annual income does not exceed Rs. 2.50 lakh.")

    def test_rule_before_a_list_intro(self):
        self.assertQuote(page(
            "Applicants must be U.S. citizens or permanent residents and meet one or more of the following criteria:",
            "First-generation college student"),
            "Applicants must be U.S. citizens or permanent residents")

    def test_item_under_heading(self):
        self.assertQuote(page("Who can apply", "Undergraduate students enrolled full-time at an Indian university.",
                              "How to apply"),
                         "Undergraduate students enrolled full-time at an Indian university.")

    def test_rejects(self):
        for text in (
            page("Eligibility:", "Applicants must be undergraduate students who are:", "U.S. citizens"),
            page("Questions about eligibility, required materials, or next steps?"),
            page("Applicants must meet all eligibility requirements."),
            page("We're open to solutions beyond the areas listed and to bold ideas."),
            page("Only primary research articles are eligible, and all articles must be publicly available."),
            page("Mentors must be faculty members at a partner university."),
            page("I was eligible as an undergraduate student and it changed my life."),
            page("That's why we meet 100 percent of demonstrated need for eligible students."),
            page("You may be eligible for other funding offered by the University of Cambridge."),
            page("Scholars are eligible to begin receiving their scholarship funds after they graduate."),
            page("The director will help the student decide whether graduate programs are eligible for funding."),
            page("Startups must meet specific criteria to be eligible for product credit offerings."),
            page("For startups: the maximum support that will be given to a deserving startup is up to INR 100 lakh."),
        ):
            self.assertIsNone(fq.eligibility_quote(text), text)


class Funding(unittest.TestCase):
    def assertQuote(self, text, expected):
        quote = fq.funding_quote(text)
        self.assertEqual(quote, expected)
        if quote:
            self.assertIn(quote, fq.normalise(text))

    def test_scholarship_per_month(self):
        self.assertQuote(page("Benefits", "Selected students receive a scholarship of Rs. 12,000 per month for up to five years."),
                         "Selected students receive a scholarship of Rs. 12,000 per month for up to five years.")

    def test_fellowship(self):
        self.assertQuote(page("Each fellow receives an annual stipend of $40,000 and a $12,000 cost-of-education allowance."),
                         "Each fellow receives an annual stipend of $40,000 and a $12,000 cost-of-education allowance.")

    def test_reu_stipend(self):
        self.assertQuote(page("Participants receive a $6,000 stipend, free housing and travel support."),
                         "Participants receive a $6,000 stipend, free housing and travel support.")

    def test_covers_tuition(self):
        self.assertQuote(page("The scholarship covers full tuition and provides a living allowance for two years."),
                         "The scholarship covers full tuition and provides a living allowance for two years.")

    def test_indian_scheme_lakh(self):
        self.assertQuote(page("Under the scheme, each selected student is given Rs. 1 lakh per year towards course fees."),
                         "Under the scheme, each selected student is given Rs. 1 lakh per year towards course fees.")

    def test_org_totals_rejected(self):
        for sentence in (
            "Each year we award scholarships and prizes worth over $92 million to thousands of students.",
            "The Foundation awards $30M in scholarships each year.",
            "We have awarded over 10,000 scholarships to students since 1995.",
            "In total, $4.5 million in fellowships was distributed this year.",
            "In a fiscal year, NEH will make about 500 grants in amounts ranging from $2,500 to $10 million.",
            "NSF invests $45M in bold computing research to shape the next generation.",
            "The Foundation makes grants year-round, though major grants (>$250K) are approved quarterly.",
            "Partner incubators receive grant-in-aid support of INR 500 lakhs per cycle for startups.",
        ):
            self.assertTrue(fq.is_org_total(sentence), sentence)
            self.assertIsNone(fq.funding_quote(page(sentence)), sentence)

    def test_per_recipient_millions_kept(self):
        self.assertFalse(fq.is_org_total("Each grantee receives up to $1 million per project."))

    def test_programme_pool_rejected(self):
        for sentence in (
            "Amount awarded: $24,405,784",
            "The total funding for the program is $24.4 million.",
            "The state has a budget of $2,000,000 for this scholarship.",
            "Up to $5 million is available for scholarships this year.",
            "The program has awarded $3,500 scholarships to 400 students.",
            "Scholarships are paid from a fund of $750,000 set up by alumni.",
            "Funds are available up to $400,000 for this round of awards.",
        ):
            self.assertTrue(fq.is_org_total(sentence), sentence)
            self.assertIsNone(fq.funding_quote(page(sentence)), sentence)

    def test_pool_words_with_per_recipient_unit_kept(self):
        self.assertFalse(fq.is_org_total("Funds are available up to $5,000 per student for travel."))
        self.assertFalse(fq.is_org_total("Each scholar receives $5,000 per year."))

    def test_implausible_award(self):
        self.assertTrue(fq.implausible_award(24405784, "USD", "scholarship"))
        self.assertTrue(fq.implausible_award(68000000, "USD", "fellowship"))
        self.assertTrue(fq.implausible_award(10000000, "USD", "research"))
        self.assertTrue(fq.implausible_award(100000000, "INR", "scholarship"))  # 10 crore
        self.assertFalse(fq.implausible_award(5400000, "INR", "scholarship"))  # 54 lakh
        self.assertFalse(fq.implausible_award(800000, "USD", "fellowship"))
        self.assertFalse(fq.implausible_award(1000000, "USD", "fellowship"))  # the cap itself
        self.assertFalse(fq.implausible_award(10000000, "EUR", "grant"))  # per-company grants
        self.assertFalse(fq.implausible_award(10000000, "XYZ", "scholarship"))  # unknown currency
        self.assertFalse(fq.implausible_award(None, "USD", "scholarship"))
        self.assertFalse(fq.implausible_award(True, "USD", "scholarship"))

    def test_counts_years_and_percentages_are_not_money(self):
        # extract_funding needs a currency on the number: counts, years and shares never parse.
        from categories.programme_enrich import extract_funding
        for sentence in ("The scholarship had 13,386 recipients in 2024-25.",
                         "The award covers 46% of tuition for each scholar.",
                         "Fellowship applications for 2027 open in January."):
            self.assertEqual(extract_funding(sentence)[1], None, sentence)

    def test_other_rejects(self):
        for sentence in (
            "The application fee is $75 for all students.",
            "Repayable loans of up to Rs. 4 lakh are available to students.",
            "Last year I received a $5,000 scholarship from the program.",
            "Students were awarded $2,000 scholarships at the ceremony last year.",
            "The Luce Scholars Program is a yearlong opportunity for emerging leaders.",
        ):
            self.assertIsNone(fq.funding_quote(page(sentence)), sentence)


class EnrichWiring(unittest.TestCase):
    def test_fills_missing_eligibility_and_funding(self):
        text = page("Applicants must be enrolled as full-time undergraduate students in India.",
                    "Each scholar receives a stipend of Rs. 5,000 per month.")
        out = {}
        enrich.quoted_facts(out, text)
        self.assertEqual(out["_eligibility_quote"], "Applicants must be enrolled as full-time undergraduate students in India.")
        self.assertEqual(out["_funding_quote"], "Each scholar receives a stipend of Rs. 5,000 per month.")
        self.assertIn("5,000", out["funding"])

    def test_keeps_a_good_extracted_quote(self):
        good = "Applicants must be citizens of Canada enrolled in a graduate program."
        out = {"eligibility": good, "_eligibility_quote": good}
        enrich.quoted_facts(out, page("Applicants must be undergraduate students in Canada.", good))
        self.assertEqual(out["_eligibility_quote"], good)

    def test_replaces_a_fragment_and_drops_a_total(self):
        out = {"eligibility": "x", "_eligibility_quote": "Applicants must be undergraduate students who are:.",
               "funding": "$30M award per year", "_funding_quote": "The Foundation awards $30M in scholarships each year.",
               "funding_amount_usd": 30000000}
        enrich.quoted_facts(out, page("Applicants must be undergraduate students who are:", "U.S. citizens",
                                      "The Foundation awards $30M in scholarships each year.",
                                      "Students must be enrolled full-time at a U.S. college to be eligible."))
        self.assertEqual(out["_eligibility_quote"], "Students must be enrolled full-time at a U.S. college to be eligible.")
        self.assertNotIn("funding", out)
        self.assertNotIn("funding_amount_usd", out)

    def test_programme_pool_line_is_dropped_at_extraction(self):
        text = "Nebraska Opportunity Grant: By the Numbers.\nAmount awarded: $24,405,784"
        value, usd, quote = enrich.extract_funding(text)
        self.assertEqual((usd, quote), (24405784, "Amount awarded: $24,405,784"))  # the raw cue
        out = {"funding": value, "_funding_quote": quote, "funding_amount_usd": usd}
        enrich.quoted_facts(out, text)
        self.assertNotIn("funding", out)
        self.assertNotIn("funding_amount_usd", out)
        self.assertEqual(enrich.normalise_funding(out.get("funding")), {})

    def test_fragment_with_no_replacement_is_dropped(self):
        out = {"eligibility": "Applicants must be undergraduate students who are:.",
               "_eligibility_quote": "Applicants must be undergraduate students who are:."}
        enrich.quoted_facts(out, page("Applicants must be undergraduate students who are:", "U.S. citizens"))
        self.assertNotIn("eligibility", out)


if __name__ == "__main__":
    unittest.main()
