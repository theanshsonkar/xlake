import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from categories.hackathons.hackathons import MLH_MAX_PAGES, mlh_fetch, mlh_next_page  # noqa: E402

CHECKED = datetime(2026, 12, 16, tzinfo=timezone.utc)


def _page(number, next_page):
    nxt = "null" if next_page is None else str(next_page)
    return ('<script>{"scrollProps":{"upcomingEvents":{"pageName":"upcoming_page","previousPage":null,'
            '"nextPage":%s,"currentPage":%d,"reset":false},"pastEvents":{"nextPage":9}}}</script>' % (nxt, number))


class MlhPagingTests(unittest.TestCase):
    def test_next_page_reads_the_upcoming_list_only(self):
        self.assertEqual(mlh_next_page(_page(1, 2)), 2)
        self.assertIsNone(mlh_next_page(_page(3, None)))
        self.assertIsNone(mlh_next_page(""))
        self.assertIsNone(mlh_next_page(None))

    def test_follows_next_page_for_each_season(self):
        asked = []

        def fake(url):
            asked.append(url)
            if "2027" in url:
                number = int(url.split("=")[1]) if "=" in url else 1
                return _page(number, number + 1 if number < 3 else None)
            return _page(1, None)
        pages = mlh_fetch(CHECKED, fetch_text=fake, delay=0)
        self.assertEqual(asked, [
            "https://mlh.io/seasons/2026/events",
            "https://mlh.io/seasons/2027/events",
            "https://mlh.io/seasons/2027/events?upcoming_page=2",
            "https://mlh.io/seasons/2027/events?upcoming_page=3",
        ])
        self.assertEqual([url for _html, url in pages], asked)

    def test_failed_later_page_keeps_what_was_read(self):
        def fake(url):
            if "upcoming_page" in url:
                return None
            return _page(1, 2)
        pages = mlh_fetch(CHECKED, fetch_text=fake, delay=0)
        self.assertEqual(len(pages), 2)  # page 1 of both seasons

    def test_all_pages_failing_is_none(self):
        self.assertIsNone(mlh_fetch(CHECKED, fetch_text=lambda url: None, delay=0))

    def test_a_loop_in_the_paging_data_ends_and_is_capped(self):
        pages = mlh_fetch(CHECKED, fetch_text=lambda url: _page(1, 1), delay=0)
        self.assertEqual(len(pages), 2)
        counter = {"n": 0}

        def endless(url):
            counter["n"] += 1
            return _page(counter["n"], counter["n"] + 1)
        mlh_fetch(CHECKED, fetch_text=endless, delay=0)
        self.assertLessEqual(counter["n"], 2 * MLH_MAX_PAGES)


if __name__ == "__main__":
    unittest.main()
