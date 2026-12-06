import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories.hackathons import hackathons as hk

PAGE = """
<a href="https://devpost.team">x</a><a href="https://discord.com/invite/abc">d</a>
<a href="https://www.youtube.com/watch?v=1">v</a><a href="https://github.com/someone">g</a>
<a href="https://developer.paypal.com?utm_source=Devpost&amp;utm_medium=LP">PayPal Developer</a>
"""


class FindOfficialSite(unittest.TestCase):
    def test_matches_organiser_name_and_strips_tracking(self):
        self.assertEqual(hk.find_official_site(PAGE, "PayPal"), "https://developer.paypal.com")

    def test_ignores_platforms_and_unrelated(self):
        self.assertIsNone(hk.find_official_site(PAGE, "Amazon"))
        self.assertIsNone(hk.find_official_site('<a href="https://luma.com/x">l</a>', "Luma"))
        self.assertIsNone(hk.find_official_site(None, "PayPal"))

    def test_declared_organiser_domain(self):
        html = '<a href="https://hack.iiitb.ac.in/2026">site</a>'
        self.assertEqual(hk.find_official_site(html, "Placement Cell", "iiitb.ac.in"), "https://hack.iiitb.ac.in/2026")
        self.assertIsNone(hk.find_official_site(html, "Placement Cell", "gmail.com"))

    def test_unstop_details_link_is_a_candidate_until_confirmed(self):
        item = {"seo_url": "https://unstop.com/hackathons/x-1", "title": "X Hack", "status": "open",
                "regnRequirements": {"end_regn_dt": "2099-01-01 00:00:00"}, "end_date": "2099-02-01",
                "details": '<p>Register at <a href="https://acme.dev/hack">our site</a></p>',
                "organisation": {"name": "Acme", "official_email_domains": "acme.dev"}}
        rows = hk.normalize_unstop([item], "2026-10-20T00:00:00+00:00")
        # Official-first: the site is stored as a candidate; pipeline/official_links confirms it.
        self.assertEqual(rows[0]["official_site"], "https://acme.dev/hack")
        self.assertEqual(rows[0]["official_url"], "https://unstop.com/hackathons/x-1")
        self.assertEqual(rows[0]["source_kind"], "aggregator")
        self.assertEqual(rows[0]["application_url"], "https://unstop.com/hackathons/x-1")


if __name__ == "__main__":
    unittest.main()
