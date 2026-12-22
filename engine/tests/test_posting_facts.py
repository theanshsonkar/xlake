"""Posting date and stated pay of job and internship rows (core.jobmeta, pipeline.export_d1)."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import jobmeta  # noqa: E402
from pipeline import export_d1 as ex, sync_d1  # noqa: E402

TODAY = "2026-12-22"


def row(**kw):
    base = {"platform": "lever", "token": "acme", "job_id": "1", "title": "Software Engineer",
            "url": "https://jobs.lever.co/acme/1", "company_name": "Acme", "location": "Austin, TX",
            "first_seen": "2026-12-01T00:00:00+00:00", "location_bucket": "us_located"}
    base.update(kw)
    return base


def paid(lo, hi, cur="USD", period="year", **kw):
    return row(salary_min=lo, salary_max=hi, salary_currency=cur, salary_interval=period, **kw)


class PostedDateTest(unittest.TestCase):
    def posted(self, **kw):
        return jobmeta.posted_date(row(**kw), TODAY)

    def test_platform_publishing_date(self):
        self.assertEqual(self.posted(posted_at="2026-12-03T10:00:00Z"), "2026-12-03")
        self.assertEqual(self.posted(posted_on="2026-12-04T10:00:00Z"), "2026-12-04")
        self.assertIsNone(self.posted())

    def test_greenhouse_update_date_is_not_a_posting_date(self):
        same = "2026-12-10T10:00:00-05:00"
        self.assertIsNone(self.posted(platform="greenhouse", posted_at=same, posted_on=same))
        self.assertIsNone(self.posted(platform="greenhouse", posted_on=same))
        self.assertEqual(self.posted(platform="greenhouse", posted_at="2026-12-02T09:00:00-05:00",
                                     posted_on=same), "2026-12-02")

    def test_future_and_stale_dates_are_dropped(self):
        self.assertEqual(self.posted(posted_at="2026-12-23"), "2026-12-23")  # time zones
        self.assertIsNone(self.posted(posted_at="2027-01-15"))
        self.assertIsNone(self.posted(posted_at="2019-01-01"))
        self.assertEqual(self.posted(posted_at="2025-01-01"), "2025-01-01")
        self.assertIsNone(self.posted(posted_at="2026-13-40"))
        self.assertIsNone(self.posted(posted_at="Posted 30+ Days Ago"))


class PayTest(unittest.TestCase):
    def pay(self, r, country="US"):
        return jobmeta.served_pay(r, country)

    def test_stated_pay(self):
        self.assertEqual(self.pay(paid(120000.0, 150000.0)),
                         {"min": 120000, "max": 150000, "currency": "USD", "period": "year"})
        self.assertEqual(self.pay(paid(25.5, 40, period="hour"))["min"], 25.5)
        self.assertEqual(self.pay(paid(25000, 40000, "INR", "month"), "IN")["currency"], "INR")

    def test_dropped_not_repaired(self):
        for r in (paid(150000, 120000), paid(100000, 120000, "XYZ"), paid(100000, 120000, None),
                  paid(100000, 120000, period=None), paid(10, 20), paid(50, 100, period="month"),
                  paid(100000, 120000, period="hour"), paid(20000, 200000), paid(0, 0),
                  paid(15000, 20000, "INR", "year")):
            self.assertIsNone(self.pay(r, None), r)
        self.assertIsNone(self.pay(row()))
        self.assertIsNone(self.pay(row(salary_min=90000, salary_currency="USD", salary_interval="year")))

    def test_dollar_outside_the_us_is_not_assumed(self):
        r = paid(100000, 120000)
        self.assertIsNone(self.pay(r, "CA"))
        self.assertIsNotNone(self.pay(r, None))

    def test_only_the_employers_own_posting(self):
        for platform in ("unstop", "internship_list", None):
            self.assertIsNone(self.pay(paid(100000, 120000, platform=platform)))


class ProjectionTest(unittest.TestCase):
    def test_record_columns(self):
        rec = ex.to_record(paid(100000, 120000, posted_at="2026-12-03"))
        self.assertEqual(rec["posted_at"], "2026-12-03")
        self.assertEqual(json.loads(rec["pay"]),
                         {"min": 100000, "max": 120000, "currency": "USD", "period": "year"})

    def test_a_row_without_stated_pay_keeps_its_hash(self):
        self.assertIn("pay", ex.ADDED_COLUMNS)
        self.assertIn("pay TEXT", ex.TABLE_SCHEMA)
        rec = ex.to_record(row())
        self.assertIsNone(rec["pay"])
        self.assertEqual(sync_d1.rec_hash(rec), sync_d1.rec_hash({k: v for k, v in rec.items() if k != "pay"}))


if __name__ == "__main__":
    unittest.main()
