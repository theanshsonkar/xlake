"""A row is served only when its page is about one programme, and a fact only from its own section (offline)."""
import unittest

from core import page_sections, page_subject, serving_quality as sq

LIST = """<h2>Country Scholarship 2027</h2><p>Apply for a scholarship (Deadline: 1 April 2027).</p>
<h2>Master Pathway Scholarship</h2><p>Rolling.</p>
<h2>Women in Engineering Scholarship</h2><p>Applications for women engineers close on 3 May 2027.</p>"""


class OtherAwardSection(unittest.TestCase):
    NAME = "Academy: Women in Engineering Scholarship"

    def test_a_date_in_another_awards_section(self):
        name = "Women in Engineering Scholarship"
        self.assertTrue(page_sections.other_award_section(LIST, "Apply for a scholarship (Deadline: 1 April 2027).", name))
        self.assertFalse(page_sections.other_award_section(LIST, "Applications for women engineers close on 3 May 2027.", name))

    def test_no_section_of_its_own_or_a_generic_heading_judges_nothing(self):
        quote = "Apply for a scholarship (Deadline: 1 April 2027)."
        self.assertFalse(page_sections.other_award_section(LIST, quote, "Sculpture Scholarship"))
        html = "<h1>Women in Engineering Scholarship</h1><h2>Key dates</h2><p>{}</p>".format(quote)
        self.assertFalse(page_sections.other_award_section(html, quote, "Women in Engineering Scholarship"))


class OneProgramme(unittest.TestCase):
    def test_guides_digests_and_indexes(self):
        for title in ("How to apply for scholarships", "Grants & Funding Briefing", "Current Funding Opportunties"):
            self.assertEqual(sq.title_gate(title), "index_title", title)
        self.assertIsNone(sq.title_gate("Acme Research Fellowship"))

    def test_the_organisations_full_name(self):
        self.assertTrue(sq.org_name_title("American Chemical Society", "acs.org", "https://www.acs.org/grants.html"))
        self.assertFalse(sq.org_name_title("IBM Blue Mix", "IBM", "https://researcher.ibm.com/x"))
        self.assertFalse(sq.org_name_title("Echoing Green", "Echoing Green", "https://echoinggreen.org/"))

    def test_an_error_page(self):
        row = {"official_url": "https://x.org/a/award", "page_subject": {"final_url": "https://x.org/404"}}
        self.assertEqual(page_subject.gone(row), page_subject.GONE)
        row["page_subject"]["final_url"] = "https://x.org/a/award-2027"
        self.assertIsNone(page_subject.gone(row))


if __name__ == "__main__":
    unittest.main()
