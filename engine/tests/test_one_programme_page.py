"""A row is served only when its page is about one programme, and a fact only from its own section (offline)."""
import unittest

from categories import programme_core as core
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

    def test_an_address_somebody_else_has_now(self):
        row = {"programme_name": "Hub Ventures", "page_subject": {"title": "SlimKing Online Casino UK | Official Site", "h1": "SlimKing"}}
        self.assertEqual(page_subject.taken_over(row), page_subject.TAKEN_OVER)
        row["page_subject"] = {"title": "hub.org domain is for sale"}
        self.assertEqual(page_subject.taken_over(row), page_subject.TAKEN_OVER)
        for name, title in (("Gambling Harm Research Grants", "Casino and betting harm: research grants"),
                            ("Hub Ventures", "Hub Ventures"), ("Casino Games Studies Prize", "Casino Games Studies Prize")):
            self.assertIsNone(page_subject.taken_over({"programme_name": name, "page_subject": {"title": title}}), name)
        self.assertIsNone(page_subject.taken_over({"programme_name": "Hub Ventures"}))

    def test_a_news_headline_as_the_name(self):
        self.assertEqual(sq.clean_title("ACC Bioscience Incubator now accepting applications – Austin Technology Incubator"),
                         "ACC Bioscience Incubator")
        self.assertEqual(sq.clean_title("Open Call: Now Hiring Artists"), "Open Call: Now Hiring Artists")

    def test_one_organiser_with_and_without_its_short_name(self):
        def row(org, url):
            return {"programme_name": "ACORE Accelerate", "organizer": org, "official_url": url}
        full, short = "American Council on Renewable Energy", "American Council on Renewable Energy (ACORE)"
        a, b = row(short, "https://acore.org/accelerate/"), row(full, "https://acore.org/initiatives/accelerate/")
        self.assertTrue(core.same_named_programme(a, b))
        self.assertFalse(core.same_named_programme(a, row(full, "https://other.org/accelerate/")))
        self.assertFalse(core.same_named_programme(a, row("Another Council", "https://acore.org/x/")))

    def test_two_calls_of_one_studio_on_one_form(self):
        form = "https://airtable.com/app1/form"
        a = {"programme_name": "CoFonderie", "official_url": "https://cofonderie.ca", "application_url": form, "deadline": "2027-01-13"}
        b = {"programme_name": "CESI", "official_url": "https://www.v1.studio/venture-program", "application_url": form, "deadline": "2027-02-05"}
        self.assertEqual(core._hide_homepage_twins([a, b], "2026-12-28T00:00:00+00:00"), 0)
        b["deadline"] = "2027-01-13"
        self.assertEqual(core._hide_homepage_twins([a, b], "2026-12-28T00:00:00+00:00"), 1)


if __name__ == "__main__":
    unittest.main()
