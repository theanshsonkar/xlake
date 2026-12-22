"""Recruitee offers: every place, the workplace flags, the stated salary and the offer's text."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402

OFFER = {"id": 7, "title": "Network Engineer", "careers_url": "https://acme.recruitee.com/o/x",
         "city": "Athens", "country": "Greece", "published_at": "2026-03-05 14:32:45 UTC",
         "locations": [{"city": "Athens", "country": "Greece"}, {"city": "Paris", "country": "France"}],
         "remote": False, "hybrid": True, "on_site": False, "employment_type_code": "fulltime_permanent",
         "salary": {"min": "1500", "max": "2700", "period": "month", "currency": "EUR"},
         "description": "<p>Run the network.</p>", "requirements": "<ul><li>3 years of experience</li></ul>"}


def read(*offers):
    with mock.patch.object(boards, "_request", return_value=(200, {"offers": list(offers)}, None)):
        return boards._recruitee("acme").postings


class RecruiteeTest(unittest.TestCase):
    def test_structured_fields(self):
        p = read(OFFER)[0]
        self.assertEqual(p.location, "Athens, Greece; Paris, France")
        self.assertEqual((p.meta["workplace"], p.meta["employment_type"]), ("hybrid", "full-time"))
        self.assertEqual((p.meta["salary_min"], p.meta["salary_max"], p.meta["salary_text"]),
                         (1500.0, 2700.0, "EUR 1,500-2,700 per month"))
        self.assertEqual(p.description, "Run the network. 3 years of experience")

    def test_unstated_stays_unstated(self):
        p = read(dict(OFFER, hybrid=False, remote=True, on_site=True, locations=[],
                      salary={"min": None, "max": None, "period": "year", "currency": "CAD"}))[0]
        self.assertEqual(p.location, "Athens, Greece")
        self.assertNotIn("workplace", p.meta)
        self.assertNotIn("salary_text", p.meta)

    def test_on_site_only(self):
        self.assertEqual(read(dict(OFFER, hybrid=False, on_site=True))[0].meta["workplace"], "onsite")


if __name__ == "__main__":
    unittest.main()
