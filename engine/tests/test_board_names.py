import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import jobmeta
from pipeline import admit_boards as admit
from pipeline import board_names, rowshape


def _page(title):
    def request(url, **kwargs):
        return 200, "<html><head><title>{}</title></head></html>".format(title), None
    return request


def _gem(team, title):
    def request(url, **kwargs):
        assert url == board_names.GEM_GRAPHQL and kwargs["body"]
        return 200, [{"data": {"jobBoardExternal": {"teamDisplayName": team, "pageTitle": title}}}], None
    return request


def _resolve(platform, token, request):
    return admit.resolve_display_name(platform, token, request_fn=request)


class AshbyNames(unittest.TestCase):
    def test_title_states_the_name(self):
        for token, title, name in [("pear-vc", "Pear VC Jobs", "Pear VC"),
                                   ("odys-aviation", "Odys Jobs", "Odys"),
                                   ("silnahealth.com", "Silna Health Jobs", "Silna Health"),
                                   ("barnes", "Barnes &amp; Thornburg LLP Jobs", "Barnes & Thornburg LLP"),
                                   ("metaview", "Metaview Jobs", "Metaview")]:
            self.assertEqual(_resolve("ashby", token, _page(title)), (name, "ashby-board-title"))

    def test_no_name_changes_nothing(self):
        for title in ("Jobs", "", "404 page not found"):
            self.assertEqual(_resolve("ashby", "x", _page(title)), (None, "unresolved"))
        self.assertEqual(_resolve("ashby", "x", lambda url, **kw: (404, None, "http_404")), (None, "unresolved"))


class LeverNames(unittest.TestCase):
    def test_title_is_the_name(self):
        self.assertEqual(_resolve("lever", "woven-by-toyota", _page("Woven by Toyota")),
                         ("Woven by Toyota", "lever-board-title"))

    def test_error_page(self):
        self.assertEqual(_resolve("lever", "x", _page("Not found - 404 error")), (None, "unresolved"))


class GemNames(unittest.TestCase):
    def test_stated_names(self):
        for token, team, title, name in [
                ("astroforge-io", "AstroForge", "Careers | AstroForge", "AstroForge"),
                ("eastenergyllc-com", "East Energy Renewables", "Careers", "East Energy Renewables"),
                ("dropbox-ats", "Dropbox (Ats)", "Dropbox (Ats) Careers", "Dropbox"),
                ("the-swift-group", "Swift", "The Swift Group Careers", "The Swift Group"),
                ("hacktron", "hacktron.ai", "Hacktron AI Careers", "Hacktron AI"),
                ("alinia-ai", "alinia.ai", "Join Our Mission", "Alinia"),
                ("getcedar-ai-ats", "getcedar.ai (Ats)", "getcedar.ai (Ats) Careers", "Getcedar"),
                ("yext-ats", "yext_preview", "Yext (Ats) Careers", "Yext")]:
            self.assertEqual(_resolve("gem", token, _gem(team, title))[0], name, token)

    def test_a_domain_that_is_not_the_token_changes_nothing(self):
        self.assertEqual(_resolve("gem", "beem", _gem("beemdata.com", "BEEM Page Careers")), (None, "unresolved"))

    def test_unreadable_board(self):
        for reply in ((500, None, "http_500"), (200, [{"data": {"jobBoardExternal": None}}], None),
                      (200, {}, None)):
            self.assertEqual(_resolve("gem", "x", lambda url, **kw: reply), (None, "unresolved"))


class CleanedToken(unittest.TestCase):
    def test_words_capitals_and_domain_endings(self):
        for token, name in [("strategic-growth-partners", "Strategic Growth Partners"),
                            ("silnahealth.com", "Silnahealth"), ("eastenergyllc-com", "Eastenergyllc"),
                            ("barnes", "Barnes"), ("OpenAI", "OpenAI")]:
            self.assertEqual(jobmeta.token_name(token), name)

    def test_only_a_bare_token_is_rewritten(self):
        self.assertEqual(jobmeta.shown_name("prompt", "prompt"), "Prompt")
        self.assertEqual(jobmeta.shown_name("xAI", "xai"), "xAI")
        self.assertEqual(jobmeta.shown_name("nference labs", "nference"), "nference labs")

    def test_served_org(self):
        row = {"url": "https://jobs.ashbyhq.com/pear-vc/1", "title": "Software Engineer",
               "token": "strategic-growth-partners", "company_display_name": "strategic-growth-partners"}
        self.assertEqual(rowshape.map_job(row)["org"], "Strategic Growth Partners")


class Registry(unittest.TestCase):
    def test_refresh_reads_these_platforms(self):
        for platform in ("ashby", "lever", "gem"):
            self.assertIn(platform, admit.NAME_PLATFORMS)
        self.assertLessEqual(set(board_names.NAME_KINDS), admit.AUTHORITATIVE_NAME_KINDS)
