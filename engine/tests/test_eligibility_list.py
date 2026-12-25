"""The page's own list of entry conditions (``core.eligibility_list``): markup copied from official pages."""

import unittest

from categories import programme_core as pc
from categories import programme_enrich as enrich
from core import eligibility_list as el
from core import level_proof


def _page(body, h1="Sample Scholarship Fund"):
    return "<html><body><main><h1>{}</h1>{}</main></body></html>".format(h1, body)


def _ul(*items):
    return "<ul>{}</ul>".format("".join("<li>{}</li>".format(i) for i in items))


def _read(body, name="Sample Scholarship Fund"):
    found = el.read(_page(body, name), name, "Sample Foundation")
    return found.text if found else None


class MarkupTests(unittest.TestCase):
    def test_a_programme_named_after_its_organiser_owns_its_list(self):
        self.assertEqual(_read("<h3>Eligibility</h3>" + _ul("Be a resident of Ohio", "Be enrolled full-time"),
                               "Sample Foundation Scholarships"), "Be a resident of Ohio; Be enrolled full-time")

    def test_a_bold_label_over_a_list_keeps_the_deciding_item(self):
        text = _read('<div><strong>Number of Awards:</strong> 1-3</div><strong>Selection Criteria:</strong>'
                     '<ul class="selection-criteria">'
                     '<li>Employees or children of employees of Seabury Retirement Community</li>'
                     '<li>Residents of the 29-town Greater Hartford region </li>'
                     '<li>Show merit in academics, athletics or community service</li></ul>')
        self.assertEqual(text, "Employees or children of employees of Seabury Retirement Community; "
                               "Residents of the 29-town Greater Hartford region")

    def test_each_sentence_of_an_item_and_no_invitation(self):
        text = _read("<h3>Eligibility</h3>" + _ul(
            "Active society member in good standing. Not a member? Join today!", "U.S.-based",
            "Must have secured a summer internship before applying. Grantees will be required to sign an agreement.",
            "The review committee may consider financial need in its evaluations"))
        self.assertEqual(text, "Active society member in good standing; U.S.-based; "
                               "Must have secured a summer internship before applying")

    def test_a_label_and_line_break_then_prose(self):
        text = _read("<p><strong>Requirements<br /> </strong>Applicant is someone who embodies a sense of humor "
                     "and strength of character through their writing. Two scholarships are awarded: one award is "
                     "given to a student graduating from Clinton High School and one award is given to a student "
                     "graduating from Madison High School.</p><p>To apply for this scholarship, click here.</p>")
        self.assertEqual(text, "Two scholarships are awarded: one award is given to a student graduating from "
                               "Clinton High School and one award is given to a student graduating from Madison "
                               "High School")

    def test_an_accordion_title_and_not_the_document_checklist_after_it(self):
        text = _read('<a class="elementor-accordion-title">ELIGIBILITY AND RULES</a><div>'
                     + _ul("Currently enrolled full-time at an accredited college or university",
                           "Must be an active AAJA member")
                     + '</div><a class="elementor-accordion-title">APPLICATION REQUIREMENTS</a><div>'
                     + _ul("Resume", "One letter of recommendation") + "</div>")
        self.assertEqual(text, "Currently enrolled full-time at an accredited college or university; "
                               "Must be an active AAJA member")

    def test_headings_definition_lists_and_lead_ins(self):
        want = "Be a resident of Ohio; Hold a GPA of 3.0 or higher"
        items = _ul("Be a resident of Ohio;", "Hold a GPA of 3.0 or higher.")
        for body in ("<h2>Eligibility</h2>" + items, "<h3>Who can apply?</h3>" + items,
                     "<h4>Scholarship Requirements</h4>" + items, "<p>Applicants must:</p>" + items,
                     "<dl><dt>Eligibility</dt><dd>" + items + "</dd></dl>",
                     "<h2>Eligibility</h2><p>Be a resident of Ohio<br>Must hold a GPA of 3.0 or higher</p>"):
            self.assertEqual(_read(body).replace("Must hold", "Hold"), want, body)

    def test_a_set_aside_sentence_above_the_list_stands_with_it(self):
        text = _read("<p>These scholarships are designated for international students.</p><h2>Eligibility</h2>"
                     + _ul("Be enrolled in an associate degree program.", "PTK member in good standing."))
        self.assertTrue(text.startswith("These scholarships are designated for international students; "), text)


class NotAListTests(unittest.TestCase):
    def test_menus_documents_and_selection_lists_are_not_conditions(self):
        for body in ('<nav><h3>Eligibility</h3>' + _ul("Students", "Teachers") + "</nav>",
                     "<h2>Application Requirements</h2>" + _ul("Resume", "Two letters of recommendation"),
                     "<h2>Program Requirements</h2>" + _ul("200 service hours", "Leadership training"),
                     "<h2>Requirements</h2>" + _ul("A current transcript", "Upload a personal essay"),
                     "<h2>Criteria for selection</h2>" + _ul("Academic achievement", "Employment history")):
            self.assertIsNone(_read(body), body)

    def test_alternatives_are_not_a_list_of_conditions(self):
        items = _ul("A member of the club for one year", "An employee of the company")
        for body in ("<h2>Eligibility</h2><p>Applicants must meet one of the following:</p>" + items,
                     "<h2>Eligibility</h2><p>Applicants must be enrolled in:</p>" + items,
                     "<h2>Eligibility</h2>" + items + "<h5>or</h5>" + items):
            self.assertIsNone(_read(body), body)

    def test_another_awards_list_on_a_page_of_several(self):
        body = ("<h2>Baker Nursing Scholarship</h2><h3>Eligibility</h3>"
                + _ul("Be a nursing student", "Live in Kent County")
                + "<h2>Carver Welding Scholarship</h2><h3>Eligibility</h3>"
                + _ul("Be a welding student", "Live in Essex County"))
        found = el.read(_page(body, "Carver Welding Scholarship"), "Carver Welding Scholarship", "Sample Foundation")
        self.assertEqual(found.items, ["Be a welding student", "Live in Essex County"])
        self.assertIsNone(el.read(_page(body, "Dunn Art Scholarship"), "Dunn Art Scholarship", "Sample Foundation"))


class LengthTests(unittest.TestCase):
    def test_narrowing_items_are_kept_whole_and_first(self):
        filler = "Be planning to continue studying with serious purpose through the whole of the coming year " * 2
        items = [filler.strip(), filler.strip() + " again", "Be a child of an employee of the Acme company"]
        text = _read("<h2>Eligibility</h2>" + _ul(*items))
        self.assertLessEqual(len(text), el.MAX_TEXT)
        self.assertEqual(text.split("; ")[-2], items[2])
        self.assertTrue(text.endswith(el.MORE), text)
        self.assertTrue(all(part in items for part in text.split("; ")[:-1]))


class CollectorTests(unittest.TestCase):
    HTML = _page("<h2>Eligibility</h2>" + _ul("Graduating high school seniors from Simsbury High School",
                                               "Residents of the town of Simsbury"))

    def test_the_list_is_the_eligibility_and_its_quote(self):
        text, links = pc._text(self.HTML)
        url = "https://example.org/scholarships/sample"
        facts = enrich.enrich_fields(self.HTML, text, url, url, links, name="Sample Scholarship Fund")
        self.assertEqual(facts["eligibility"], "Graduating high school seniors from Simsbury High School; "
                                               "Residents of the town of Simsbury")
        self.assertEqual(facts["levels"], ["high school"])
        self.assertIn(facts["_level_quote"], facts["eligibility"])
        record = {"official_evidence": {}, "eligibility": "needs_confirmation"}
        pc._merge_hop_facts(record, facts, url)
        self.assertEqual(record["official_evidence"]["eligibility"], {"quote": facts["eligibility"], "url": url, "basis": "list"})
        for part in facts["eligibility"].split("; "):
            self.assertIn(part, text)


class LevelTests(unittest.TestCase):
    def test_an_item_that_opens_the_award_to_anyone_leaves_no_level(self):
        self.assertEqual(level_proof.read_listed(
            ["Graduating high school seniors, current college students, or adult learners"]), ([], None))

    def test_no_level_word_leaves_the_page_to_be_read(self):
        self.assertIsNone(level_proof.read_listed(["Residents of Ohio", "Members of the club"]))

    def test_serving_reads_each_item_of_a_stored_list(self):
        row = {"eligibility": "Not have a criminal record; Must be a graduate student"}
        self.assertEqual(level_proof.judge(row, "Sample Fund", None).levels, ["grad"])


class BenefitTest(unittest.TestCase):
    def test_what_the_programme_gives_is_no_condition(self):
        for item in ("A $7,000 stipend", "On-campus housing", "Compensation for travel expenses to and from the site"):
            self.assertFalse(el._is_condition(item), item)
        self.assertTrue(el._is_condition("Be a U.S. citizen or permanent resident"))


class NoEntryConditionTests(unittest.TestCase):
    """What a page lists under "Eligibility" that says nothing about who may apply."""

    def read(self, *items, lead=""):
        html = "<h1>REU</h1><h2>Eligibility</h2>{}<ul>{}</ul>".format(lead, "".join("<li>%s</li>" % i for i in items))
        found = el.read(html, "REU", "Example University")
        return found.items if found else []

    def test_duties_video_form_notices_and_wishes_are_left_out(self):
        kept = ["You must be a US citizen or permanent resident", "Current undergraduate student"]
        for noise in ("Students must attend weekly lab meetings.", "The video MUST be 1 minute or shorter.",
                      "The University is an equal opportunity institution.",
                      "Students from underrepresented groups and women are highly recommended to apply",
                      "We prioritize diversity of majors and interests"):
            with self.subTest(noise=noise):
                self.assertEqual(self.read(*kept, noise), kept)

    def test_real_conditions_stay(self):
        items = ["Applicants must be able to attend the full ten week program",
                 "Only U.S. citizens are encouraged to apply"]
        self.assertEqual(self.read(*items), items)

    def test_a_wish_beside_a_rule_in_one_sentence_stays(self):
        self.assertFalse(el.fact_quotes.not_an_entry_rule("Open to undergraduates, and women are encouraged to apply."))

    def test_an_encouragement_alone_is_no_list(self):
        self.assertEqual(self.read("Students majoring in physics and math are encouraged to apply."), [])

    def test_a_lead_in_before_traits_names_who(self):
        self.assertEqual(self.read("Interested in networks", "Motivated to do research",
                                   lead="<p>We seek sophomore engineering students who are:</p>"),
                         ["sophomore engineering students"])


if __name__ == "__main__":
    unittest.main()
