import unittest
from unittest import mock

from adapters import boards
from core import roles

JOB = {"id_icims": "1", "title": "Software Development Engineer", "job_path": "/en/jobs/1/sde",
       "location": "IN, PB, Virtual", "normalized_location": "Bengaluru, Karnataka, IND",
       "posted_date": "September  9, 2026", "description": "Build services.",
       "basic_qualifications": "- 7+ years of software development experience<br/>- A degree"}


def read(job):
    with mock.patch.object(boards, "_request", return_value=(200, {"hits": 1, "jobs": [job]}, None)):
        return boards._amazon("IND").postings[0]


class AmazonPostingTest(unittest.TestCase):
    def test_location_names_its_country(self):
        self.assertEqual(roles.country_of(read(JOB).location), "IN")

    def test_location_falls_back_to_the_short_form(self):
        self.assertEqual(read(dict(JOB, normalized_location=None)).location, "IN, PB, Virtual")

    def test_posting_date_is_read(self):
        self.assertEqual(read(JOB).meta["posted_at"], "2026-09-09")
        self.assertNotIn("posted_at", read(dict(JOB, posted_date="soon")).meta)

    def test_basic_qualifications_state_the_experience(self):
        self.assertIn("7+ years", read(JOB).description)


if __name__ == "__main__":
    unittest.main()
