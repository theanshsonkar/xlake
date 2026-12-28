"""core.main_content: a page without its site chrome, with its own fact box."""
import unittest

from core import main_content

TEXT = "<h1>Example Award</h1><p>" + "The award helps students of the region. " * 15 + "</p>"
BOX = '<div class="at-a-glance widget"><ul><li>Closing Date: February 26, 2027</li></ul></div>'


class FactBoxTest(unittest.TestCase):
    def kept(self, html):
        return main_content.of("<body>" + TEXT + html + "<p>Last words.</p></body>")

    def test_the_fact_box_of_a_sidebar_is_kept_and_the_rest_is_not(self):
        for side in ('<div class="sidebar">{}</div>', "<aside>{}</aside>", '<div role="complementary">{}</div>'):
            page = self.kept(side.format("<p>Other award: March 1</p>" + BOX + "<p>Another award: May 1</p>"))
            self.assertIn("February 26, 2027", page)
            self.assertNotIn("March 1", page)
            self.assertNotIn("May 1", page)
            self.assertIn("Last words.", page)

    def test_no_fact_box_inside_menus_footers_or_news_cards(self):
        for chrome in ("<nav>{}</nav>", "<footer>{}</footer>", '<div class="sidebar-menu">{}</div>',
                       '<div class="related-posts">{}</div>', '<nav><div class="sidebar">{}</div></nav>',
                       '<aside><nav>{}</nav></aside>'):
            self.assertNotIn("February 26", self.kept(chrome.format(BOX)), chrome)

    def test_cards_of_other_programmes_are_not_this_page(self):
        for name in ("grant-teases__grid grant-tease", "teaser", "related-programmes", "more-opportunities"):
            page = self.kept('<div class="{}"><h3>Other award</h3><p>Apply by January 13, 2027</p></div>'.format(name))
            self.assertNotIn("January 13", page, name)
            self.assertIn("Last words.", page)
        self.assertIn("January 13", self.kept('<div class="programme-details">Apply by January 13, 2027</div>'))


if __name__ == "__main__":
    unittest.main()
