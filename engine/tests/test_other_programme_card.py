"""A deadline printed only on a card of another programme is not this page's deadline."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import page_sections

URL = "https://agency.example/program/amplify"
QUOTE = "Application Deadline: March 25, 2027 11:59pm EST"


def card(path, title, day):
    return ('<div class="row"><h3><a href="/program/%s">%s</a></h3><p>Application Deadline: %s 11:59pm EST</p></div>'
            % (path, title, day))


CARDS = "<section>%s%s</section>" % (card("empower", "Empower Communities", "March 25, 2027"),
                                     card("innovate", "Innovate Now", "May 3, 2027"))


class OtherProgrammeCard(unittest.TestCase):
    def other(self, html, name="Amplify Interns", quote=QUOTE):
        return page_sections.other_programme_card(html, quote, name, URL)

    def test_date_only_on_another_programmes_card(self):
        self.assertTrue(self.other("<h1>Amplify Interns</h1><p>Rolling.</p>" + CARDS))

    def test_the_page_says_it_too(self):
        self.assertFalse(self.other("<h1>Amplify Interns</h1><p>%s</p>%s" % (QUOTE, CARDS)))

    def test_card_of_this_programme(self):
        self.assertFalse(self.other("<h1>Programmes</h1>" + CARDS, name="Empower Grant"))

    def test_one_linked_block_is_not_a_list_of_cards(self):
        self.assertFalse(self.other("<h1>Amplify Interns</h1>" + card("empower", "Empower Communities", "March 25, 2027")))

    def test_links_to_this_page_are_not_other_programmes(self):
        self.assertFalse(self.other(CARDS.replace("/program/empower", "/program/amplify").replace("/program/innovate", "#apply")))

    def test_sub_pages_of_this_programme(self):
        self.assertFalse(self.other(CARDS.replace("/program/empower", "/program/amplify/how-to-apply")
                                    .replace("/program/innovate", "/program/amplify/dates")))

    def test_outside_application_portal(self):
        self.assertFalse(self.other(CARDS.replace('href="/program', 'href="https://portal.example/award')))

    def test_broken_html_and_missing_name(self):
        self.assertFalse(self.other("<div><a href=", QUOTE))
        self.assertFalse(self.other(CARDS, name=""))


if __name__ == "__main__":
    unittest.main()
