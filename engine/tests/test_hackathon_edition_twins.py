"""One hackathon listed with and without its year is one row: the dated (current) edition serves
(hackathon rows served on 2026-12-20: "HackIllinois 2027" at hackillinois.org and "HackIllinois" at
www.hackillinois.org)."""
import io
import os
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories.hackathons import hackathons as h  # noqa: E402
from core import lifecycle  # noqa: E402

NOW = "2026-12-20T00:00:00+00:00"


def event(hid, title, url, org=None, **kw):
    r = {"record_type": "hackathon", "hackathon_id": hid, "title": title, "official_url": url, "organizer": org,
         "lifecycle": "open"}
    r.update(kw)
    return r


def hide(rows):
    with redirect_stdout(io.StringIO()):
        return h.hide_edition_twins(rows, NOW)


class EditionTwinTest(unittest.TestCase):
    def illinois(self):
        dated = event("hackathon:https://hackillinois.org/", "HackIllinois 2027", "https://hackillinois.org/",
                      "University of Illinois Urbana-Champaign student organisers", deadline="2027-01-29",
                      start_date="2027-02-26")
        undated = event("hackathon:https://www.hackillinois.org/", "HackIllinois", "https://www.hackillinois.org/",
                        "HackIllinois", lifecycle="upcoming")
        return dated, undated

    def test_hackillinois_with_and_without_its_year_is_one_row(self):
        dated, undated = self.illinois()
        self.assertTrue(h.same_event_editions(dated, undated))
        self.assertFalse(h.same_event_editions(undated, dated))  # the dated row is the one that serves
        rows = [undated, dated]
        self.assertEqual(hide(rows), 1)
        self.assertEqual(undated["hidden_reason"], "duplicate_same_category")
        self.assertEqual(undated["duplicate_of"], dated["hackathon_id"])
        self.assertTrue(lifecycle.withheld(undated))
        self.assertIsNone(dated.get("hidden_reason"))
        self.assertEqual(hide(rows), 0)  # idempotent

    def test_same_organiser_on_two_sites(self):
        a = event("a", "TreeHacks 2027", "https://treehacks.com/", "Stanford TreeHacks")
        b = event("b", "TreeHacks", "https://www.treehacks-event.org/", "Stanford TreeHacks")
        self.assertTrue(h.same_event_editions(a, b))

    def test_what_keeps_two_rows_apart(self):
        dated, undated = self.illinois()
        cases = {
            "both dated": dict(title="HackIllinois 2026"),
            "another name": dict(title="HackIllinois Junior"),
            "another site and organiser": dict(official_url="https://hackillinois-fan.org/", organizer="Fans"),
            "an aggregator page": dict(official_url="https://devpost.com/hackillinois", organizer="Fans"),
            "another start date": dict(start_date="2026-02-20"),
            "another deadline": dict(deadline="2026-01-30"),
        }
        for why, kw in cases.items():
            self.assertFalse(h.same_event_editions(dated, dict(undated, **kw)), why)

    def test_aggregator_host_is_no_shared_site(self):
        a = event("a", "Code Fest 2027", "https://devpost.com/codefest", "Org A")
        b = event("b", "Code Fest", "https://devpost.com/codefest-x", "Org B")
        self.assertFalse(h.same_event_editions(a, b))

    def test_closed_dated_edition_hides_nothing_and_releases(self):
        dated, undated = self.illinois()
        rows = [dated, undated]
        hide(rows)
        lifecycle.close(dated, NOW, "event_ended")  # the dated edition ended: the series row serves again
        self.assertEqual(hide(rows), 0)
        self.assertIsNone(undated.get("hidden_reason"))
        self.assertNotIn("duplicate_of", undated)


class SamePageTest(unittest.TestCase):
    def pair(self, second="INNERVE 11"):
        a = event("a", "Innerve 11.0", "https://www.innerve.tech/", source="devfolio", registration_deadline="2026-12-30")
        b = event("b", second, "https://unstop.com/x", source="unstop",
                  official_link={"outcome": "confirmed", "url": "https://innerve.tech"})
        return a, b

    def test_one_event_listed_twice_with_one_official_page_is_one_row(self):
        a, b = self.pair()
        self.assertEqual(hide([b, a]), 1)
        self.assertEqual((b["duplicate_of"], a.get("hidden_reason")), ("a", None))

    def test_two_events_on_one_site_stay_two(self):
        a, b = self.pair("Innerve Junior")
        self.assertEqual(hide([a, b]), 0)


if __name__ == "__main__":
    unittest.main()
