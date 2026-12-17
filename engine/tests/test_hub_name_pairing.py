"""A hub row's name must be its own link's text, and its page must name it.

Regression: a state-by-state aid list whose links wrap a logo ``<img>`` paired each link
with the NEXT item's title ("Hawaii Promise Scholarship" -> gsfc.georgia.gov, "TEXAS
Grant" -> ourdakotadreams.com), and the read then recorded the South Dakota page's
funding, eligibility and logo under "TEXAS Grant".
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories.programme_core import (  # noqa: E402
    PAGE_NAME_NOT_ON_PAGE, ProgrammeConfig, collect as core_collect,
)
from categories.research import harvest as research_harvest  # noqa: E402
from categories.startup_founder import harvest as startup_harvest  # noqa: E402
from core import anchors, page_subject, read_state  # noqa: E402

STATE_LIST = (
    "<ul>"
    "<li><h3>Georgia HOPE</h3><a href='https://gsfc.georgia.gov/'><img src='ga.png' alt='Georgia'></a></li>"
    "<li><h3>Hawaii Promise Scholarship</h3><a href='https://hawaii.example/promise'><img src='hi.png'></a></li>"
    "<li><a href='https://sd.example/opportunity'>South Dakota<br>Opportunity Scholarship</a></li>"
    "<li><h3>TEXAS Grant</h3><a href='https://tx.example/grant'><picture><source srcset='a'><img src='b'></picture>"
    "TEXAS Grant</a></li>"
    "</ul>"
)


class TestAnchorText(unittest.TestCase):
    def test_void_element_inside_link_does_not_take_next_items_title(self):
        links = dict((href, text) for href, text in anchors.parse_html_links(STATE_LIST))
        self.assertEqual(links["https://gsfc.georgia.gov/"], "")
        self.assertEqual(links["https://hawaii.example/promise"], "")
        self.assertEqual(links["https://sd.example/opportunity"], "South Dakota Opportunity Scholarship")
        self.assertEqual(links["https://tx.example/grant"], "TEXAS Grant")

    def test_unclosed_link_ends_at_next_link(self):
        self.assertEqual(anchors.parse_html_links("<a href='/a'>Alpha <a href='/b'>Beta</a> tail"),
                         [("/a", "Alpha"), ("/b", "Beta")])

    def test_text_outside_links_is_never_link_text(self):
        html = "<p><a href='/a'>Alpha</a></p><p>Beta Fellowship</p><p><a href='/b'><img src=x></a></p>"
        self.assertEqual(anchors.parse_html_links(html), [("/a", "Alpha"), ("/b", "")])

    def test_both_harvesters_use_the_one_parser(self):
        self.assertIs(research_harvest.parse_html_links, anchors.parse_html_links)
        self.assertIs(startup_harvest.parse_html_links, anchors.parse_html_links)
        links = research_harvest.parse_document_links(STATE_LIST, "https://hub.example/state-aid")
        self.assertIn(("https://hawaii.example/promise", ""), links)


SD_PAGE = (
    "<title>Opportunity Scholarship - Our Dakota Dreams</title><h1>South Dakota Opportunity Scholarship</h1>"
    "<p>The South Dakota Opportunity Scholarship (SDOS) awards up to $7,500 to eligible students.</p>"
)


class TestPageNames(unittest.TestCase):
    def names(self, name, html, official_url="https://sd.example/k12/opportunity-scholarship", final_url=None):
        title, h1 = page_subject.headings(html)
        return page_subject.page_names(name, title, h1, html, final_url, official_url)

    def test_another_programmes_page_does_not_name_it(self):
        self.assertFalse(self.names("TEXAS Grant", SD_PAGE))
        self.assertFalse(self.names("AWS re/Start", "<h1>Jane Street Bridge</h1><p>A daylong program.</p>",
                                    "https://janestreet.example/programs-and-events/bridge"))

    def test_own_page_names_it_in_heading_body_or_acronym(self):
        self.assertTrue(self.names("South Dakota Opportunity Scholarship", SD_PAGE))
        self.assertTrue(self.names("SDOS", SD_PAGE))
        self.assertTrue(self.names("Dakota Award", "<h1>Welcome</h1><p>Apply for the Dakota award.</p>"))

    def test_url_path_or_final_url_naming_it_counts(self):
        self.assertTrue(self.names("Prairie Grant", "<h1>Welcome</h1>", "https://aid.example/state/prairie-grant"))
        self.assertTrue(self.names("Holland Scholarship", "<h1>NL Scholarship</h1>",
                                   "https://study.example/finances/holland-scholarship"))
        self.assertTrue(self.names("Atlas Corps", "<h1>Leadership Lab</h1>", "https://x.example/",
                                   "https://atlascorps.example/"))

    def test_name_of_generic_words_cannot_be_judged(self):
        self.assertTrue(self.names("Summer Research Program", SD_PAGE))


def _seed(name, source_id="hub-fellowships-sd-test"):
    return {
        "source_id": source_id, "programme_id": source_id.replace("hub-", "", 1),
        "programme_name": name, "organizer": "sd.example",
        "official_url": "https://sd.example/k12/opportunity",
        "allowed_path_hints": ["k12/opportunity"], "check_cadence": "monthly",
    }


class TestGeneratedSeedNameOnPage(unittest.TestCase):
    def run_seed(self, seed):
        config = ProgrammeConfig(
            category="fellowship", opportunity_type="fellowship", source_registry=(seed,),
            observations_path="", verifications_path="", needs_confirmation_floor=True,
        )
        html = SD_PAGE + "<p>Scholarship applications are open from August 1 to December 1, 2026.</p>" \
                         "<a href='/apply'>Apply</a>"
        with tempfile.TemporaryDirectory() as td:
            return core_collect(
                config, fetch=lambda _url: (html, seed["official_url"]),
                checked_at=datetime(2026, 8, 16, tzinfo=timezone.utc),
                lake_path=os.path.join(td, "lake.json"),
                observations_path=os.path.join(td, "observations.json"),
            )

    def test_generated_seed_named_for_another_programme_gets_no_record(self):
        result = self.run_seed(_seed("TEXAS Grant Scholarship"))
        self.assertEqual(result["records"], [])
        self.assertEqual(result["observations"][0]["reason"], PAGE_NAME_NOT_ON_PAGE)
        self.assertEqual(result["stats"]["name_not_on_page"], 1)

    def test_generated_seed_named_on_its_page_is_parsed(self):
        result = self.run_seed(_seed("South Dakota Opportunity Scholarship"))
        self.assertEqual(len(result["records"]), 1)
        self.assertEqual(result["stats"]["name_not_on_page"], 0)

    def test_curated_seed_is_not_judged_by_this_rule(self):
        result = self.run_seed(_seed("TEXAS Grant Scholarship", source_id="fellowship-curated-test"))
        self.assertEqual(len(result["records"]), 1)

    def test_rejection_is_not_a_failed_read(self):
        self.assertIsNone(read_state.classify_reason(PAGE_NAME_NOT_ON_PAGE))


if __name__ == "__main__":
    unittest.main()
