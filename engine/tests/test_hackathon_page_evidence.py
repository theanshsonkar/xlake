"""The evidence rule for a hackathon's own page, and the candidates it is tried on."""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories.hackathons import hackathons as hk
from core import event_domains as ed
from core import official_link as ol
from pipeline import official_links as run

TODAY = date(2026, 12, 22)
DATES = ["2026-11-01", "2027-02-21", "2027-02-10"]


def page(body, head="Electrothon 9.0"):
    return "<html><head><title>%s</title></head><body>%s</body></html>" % (head, body)


def confirm(body, url="https://electrothon.nith.ac.in/", title="Electrothon 9.0", org=None, dates=DATES):
    return ed.confirm_event(page(body), title, org, url, dates, today=TODAY)


class Evidence(unittest.TestCase):
    def test_name_edition_and_event_subdomain(self):
        ev = confirm("<p>Electrothon is our hackathon. 2027 edition.</p>")
        self.assertEqual(ev["organiser_basis"], "event_subdomain")

    def test_academic_path(self):
        ev = confirm("<p>Electrothon hackathon 2027</p>", url="https://gdg.nith.ac.in/electrothon/")
        self.assertEqual(ev["organiser_basis"], "event_path")

    def test_path_on_an_ordinary_domain_is_not_enough(self):
        self.assertIsNone(confirm("<p>Electrothon hackathon 2027</p>", url="https://example.com/electrothon"))

    def test_past_edition_fails(self):
        self.assertIsNone(confirm("<p>Electrothon hackathon 2025</p>"))

    def test_copyright_year_is_not_an_edition(self):
        self.assertIsNone(confirm("<p>Electrothon hackathon</p><footer>&copy; 2027 NITH</footer>"))

    def test_row_date_stands_for_the_year(self):
        self.assertIsNotNone(confirm("<p>Electrothon hackathon, apply by February 10</p>"))

    def test_year_in_the_title_wins_over_row_dates(self):
        self.assertFalse(ed.states_edition("Electrothon 2027", "Electrothon 2026", DATES[:1] + [None, None]))
        self.assertTrue(ed.states_edition("Electrothon 2k27", "Electrothon 2K27", [None, None, None]))

    def test_registration_start_year_is_not_the_edition(self):
        self.assertFalse(ed.states_edition("Electrothon 2026", "Electrothon", DATES))

    def test_product_page_without_a_hackathon_is_not_the_event(self):
        home = page("<p>Moss inference for agents, 2027.</p>", head="Moss")
        self.assertIsNone(ed.confirm_event(home, "Moss Inference Hackathon", "HiDevs", "https://moss.dev/", DATES))

    def test_college_home_page_without_the_event(self):
        home = page("<p>NIT Hamirpur news 2027, hackathon week</p>", head="NIT Hamirpur")
        self.assertIsNone(ed.confirm_event(home, "Electrothon 9.0", "NIT Hamirpur", "https://nith.ac.in/", DATES))

    def test_heading_of_another_year_fails_despite_a_matching_day(self):
        body = "<p>Electrothon hackathon, February 21. See you in 2027.</p>"
        self.assertIsNone(ed.confirm_event(page(body, head="Electrothon Hackathon 2026"), "Electrothon 9.0", None,
                                           "https://electrothon.nith.ac.in/", DATES))

    def test_referral_link_is_never_the_page(self):
        self.assertIsNone(confirm("<p>Electrothon hackathon 2027</p>", url="https://electrothon.org/r/DEV-F34121"))

    def test_platforms_and_forms_never_confirm(self):
        for url in ("https://hack2skill.com/event/electrothon", "https://docs.google.com/forms/d/x",
                    "https://unstop.com/hackathons/electrothon-1"):
            self.assertIsNone(confirm("<p>Electrothon hackathon 2027</p>", url=url), url)


class Candidates(unittest.TestCase):
    def test_plain_text_urls_are_candidates(self):
        found = ol.extract_candidates("<p>Details: https://electrothon.nith.ac.in/register.</p>")
        self.assertEqual([(c["url"], c["via"]) for c in found],
                         [("https://electrothon.nith.ac.in/register", "text")])

    def test_malformed_link_is_no_link(self):
        self.assertIsNone(ol.clean_url("http://[broken"))

    def test_event_name_in_subdomain_or_path_ranks(self):
        urls = ["https://sponsor.com/", "https://electrothon.nith.ac.in/", "https://siif.co.in/electrothon"]
        ranked = [c["url"] for c in ol.rank_candidates(urls, None, None, "Electrothon 9.0")]
        self.assertEqual(ranked, urls[1:])

    def test_unstop_keeps_further_candidates(self):
        item = {"seo_url": "https://unstop.com/hackathons/x-1", "title": "Electrothon 9.0", "status": "open",
                "regnRequirements": {"end_regn_dt": "2099-01-01 00:00:00"}, "end_date": "2099-02-01",
                "details": "<p>https://electrothon.nith.ac.in/ and https://nith.ac.in/electrothon</p>",
                "organisation": {"name": "NITH"}}
        row = hk.normalize_unstop([item], "2026-12-22T00:00:00+00:00")[0]
        self.assertEqual(row["official_site"], "https://electrothon.nith.ac.in/")
        self.assertEqual(row["official_candidates"], ["https://nith.ac.in/electrothon"])


class Recheck(unittest.TestCase):
    def test_miss_under_old_rules_is_due_again(self):
        row = {"record_type": "hackathon",
               "official_link": {"outcome": "not_confirmed", "retry_after": "2027-01-15"}}
        self.assertTrue(run.due(row, TODAY))
        row["official_link"]["rules"] = run.EVENT_RULES
        self.assertFalse(run.due(row, TODAY))

    def test_refused_reads_keep_their_backoff(self):
        row = {"record_type": "hackathon",
               "official_link": {"outcome": "fetch_failed", "retry_after": "2027-01-15"}}
        self.assertFalse(run.due(row, TODAY))


if __name__ == "__main__":
    unittest.main()
