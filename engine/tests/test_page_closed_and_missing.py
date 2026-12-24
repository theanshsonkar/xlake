"""Reading a programme page: a stated closing beats a date whose year was supplied, and a not-found page
served with status 200 is a failed read (offline)."""
import unittest
from datetime import datetime, timezone

from categories import programme_core as core
from categories.fellowships import fellowships
from core import opportunity_text

NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)
SEED = {"source_id": "s", "programme_id": "f", "programme_name": "Example Fellowship", "organizer": "Example Trust",
        "official_url": "https://example.org/fellowship"}


def read(body, title="Example Fellowship"):
    page = "<html><head><title>{}</title></head><body><main><h1>{}</h1>{}</main></body></html>".format(title, title, body)
    return core._read_programme(dict(SEED), page, NOW, None, config=fellowships.FELLOWSHIP_CONFIG)


class Closed(unittest.TestCase):
    BODY = "<p>Applications are now closed.</p><p>Application Deadline: March 17</p><p>The fellowship programme is open to students.</p>"

    def test_plain_closed_sentence_beats_a_yearless_date(self):
        record, observed = read(self.BODY)
        self.assertNotEqual((record or {}).get("programme_status"), "open")
        self.assertIsNone((record or {}).get("deadline"))

    def test_judges_are_not_applicants(self):
        self.assertIsNone(opportunity_text.stated_closed("Judge applications are closed."))
        self.assertTrue(opportunity_text.stated_closed("Applications are now closed."))


class Missing(unittest.TestCase):
    def test_not_found_page_is_a_failed_read(self):
        record, observed = read("<p>Apply by 1 March 2027.</p>", title="404 Page not Found")
        self.assertIsNone(record)
        self.assertIn("not found", str(observed))


if __name__ == "__main__":
    unittest.main()
