"""A bare "$" outside the US names no currency; a code written after the range does."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import jobmeta  # noqa: E402
from pipeline import rowshape  # noqa: E402


def row(text, location, **kw):
    r = {"url": "https://x.test/j/1", "title": "Software Engineer", "location": location, "company_name": "Acme",
         "platform": "workable", "description": text}
    r.update(jobmeta.parse_salary_text(text))
    r.update(kw)
    return rowshape.map_job(r)


class BareDollarTest(unittest.TestCase):
    def test_bare_dollar_outside_the_us_has_no_currency(self):
        r = row("Annual base salary ranges from $105,000 to $155,000.", "Toronto, Canada")
        self.assertEqual((r["funding"], r["currency"]), ("$105,000-155,000 per year", None))

    def test_the_code_after_the_range_names_it(self):
        r = row("Salary Range: $50,000 - $60,000 CAD", "Toronto, Canada")
        self.assertEqual(r["currency"], "CAD")

    def test_us_jobs_stated_usd_and_board_fields_keep_usd(self):
        self.assertEqual(row("Pay $105,000 - $155,000 per year", "Austin, TX")["currency"], "USD")
        self.assertEqual(row("Pay USD 105,000 - 155,000 per year", "Toronto, Canada")["currency"], "USD")
        board = row("No amounts here.", "Toronto, Canada", salary_min=100000.0, salary_max=150000.0,
                    salary_currency="USD", salary_text="USD 100,000-150,000 per year")
        self.assertEqual(board["currency"], "USD")


if __name__ == "__main__":
    unittest.main()
