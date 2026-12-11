"""Event-domain guesses (core/event_domains) and their wiring as the official-link finder's
fallback candidate source (pipeline/official_links). Offline: fake DNS and fetch."""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators as A, event_domains as ed, official_link as ol  # noqa: E402
from pipeline import official_links as run  # noqa: E402
from tests.liveness import lake  # noqa: E402

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)
TODAY = NOW.date()
DATES = ["2027-01-16", "2027-01-17", "2027-01-17"]

EVENT_PAGE = """<html><head><title>nwHacks 2027</title></head><body>
<h1>nwHacks 2027</h1><p>Western Canada's largest hackathon, run by nwPlus at UBC.</p>
<p>January 16-17, 2027 at the Life Sciences Institute.</p></body></html>"""
PARKED_PAGE = """<html><head><title>nwhacks.com</title></head><body>
<h1>nwhacks.com</h1><p>This domain is for sale! Make an offer. nwHacks nwPlus 2027 January 16</p></body></html>"""
OLD_EDITION = """<html><head><title>nwHacks 2024</title></head><body>
<h1>nwHacks 2024</h1><p>Thanks to everyone at nwPlus for a great weekend.</p></body></html>"""
HOST_ONLY = """<html><head><title>nwhacks.dev - coming soon</title></head><body>
<p>Welcome to nwhacks.dev, a project by nwPlus. 2027.</p></body></html>"""
NAME_ONLY = """<html><head><title>nwHacks 2027</title></head><body><h1>nwHacks 2027</h1>
<p>Build something great in 2027.</p></body></html>"""


class Labels(unittest.TestCase):
    def test_years_editions_and_numerals_are_dropped(self):
        self.assertEqual(ed.event_labels("nwHacks 2027"), ["nwhacks"])
        self.assertEqual(ed.event_labels("HackTU 8.0"), ["hacktu"])
        self.assertEqual(ed.event_labels("SpartaHack 12"), ["spartahack"])
        self.assertEqual(ed.event_labels("VandyHacks XIII"), ["vandyhacks"])
        self.assertEqual(ed.event_labels("Minefesto 2K27"), ["minefesto"])
        self.assertEqual(ed.event_labels("Hackfinity27"), ["hackfinity"])
        self.assertEqual(ed.event_labels("DeFy'27"), ["defy"])

    def test_text_after_a_separator_is_dropped(self):
        self.assertEqual(ed.event_labels("DragonHacks 2027: Fire and Ice"), ["dragonhacks"])
        self.assertEqual(ed.event_labels("GenomeX: Decoding the Blueprint of Life"), ["genomex"])

    def test_listing_slug_and_event_named_organiser(self):
        # the slug "khe" is 3 letters: too short to be a label on its own
        self.assertEqual(ed.event_labels("Kent Hack Enough 2027", "HacKSU", "https://khe-2027.devpost.com/"),
                         ["kenthackenough"])
        self.assertEqual(ed.event_labels("Hoya Hacks 2027", "Hoya Hacks"), ["hoyahacks"])
        self.assertEqual(ed.event_labels("HackOut! 2027", "BranchOut!", "https://hackout-branchout.devpost.com/"),
                         ["hackout", "hackoutbranchout"])
        self.assertEqual(ed.event_labels("Forgehacks", "UBC BizTech"), ["forgehacks"])
        self.assertEqual(ed.event_labels("Meltdown Hacks", "Markham Hackers"), ["meltdownhacks"])

    def test_generic_or_unusable_names_give_no_label(self):
        self.assertEqual(ed.event_labels("Makeathon 9.0"), [])
        self.assertEqual(ed.event_labels("HACK 6.0"), [])
        self.assertEqual(ed.event_labels("Hackathon"), [])
        self.assertEqual(ed.event_labels(None), [])
        self.assertEqual(ed.event_labels("A Very Long Name For An Event With Many Words"), [])

    def test_unstop_paths_are_not_slugs(self):
        self.assertEqual(ed._slug_words("https://unstop.com/hackathons/hackaday-iit-jodhpur-1234"), [])

    def test_candidate_hosts(self):
        hosts = ed.candidate_hosts("nwHacks 2027", "nwPlus")
        self.assertEqual(hosts, ["nwhacks.%s" % t for t in ed.TLDS])
        hosts = ed.candidate_hosts("Hack'A'Day", "IIT Jodhpur", "iitj.ac.in")
        self.assertEqual(hosts[0], "hackaday.iitj.ac.in")
        self.assertLessEqual(len(ed.candidate_hosts("HackOut 2027", "Hack Out Hacks", None,
                                                    "https://hackout-branchout.devpost.com/")), ed.MAX_HOSTS)
        self.assertEqual(ed.candidate_hosts("Hackathon"), [])


class Guards(unittest.TestCase):
    def confirm(self, page, url="https://nwhacks.io/", title="nwHacks 2027", org="nwPlus", dates=DATES, **kw):
        return ed.confirm_guess(page, title, org, url, dates, today=TODAY, **kw)

    def test_event_page_confirms_with_quote(self):
        ev = self.confirm(EVENT_PAGE)
        self.assertEqual(ev["url"], "https://nwhacks.io/")
        self.assertIn("nwHacks 2027", ev["quote"])
        self.assertLessEqual(len(ev["quote"]), ol.QUOTE_MAX)
        self.assertEqual(ev["candidate_source"], "event_domain_guess")
        self.assertEqual(ev["guess_basis"], "organiser_named+row_date")

    def test_parked_page_never_confirms(self):
        self.assertTrue(ol.is_parked(PARKED_PAGE))
        self.assertIsNone(self.confirm(PARKED_PAGE, "https://nwhacks.com/"))
        # also on the listing path: confirm itself refuses a parked page
        self.assertIsNone(ol.confirm(PARKED_PAGE, "nwHacks 2027", "nwPlus", "https://nwhacks.com/"))
        self.assertFalse(ol.is_parked(EVENT_PAGE))

    def test_marketplace_redirect_never_confirms(self):
        self.assertIsNone(self.confirm(EVENT_PAGE, "https://www.hugedomains.com/domain_profile.cfm?d=nwhacks"))
        self.assertTrue(ol.is_excluded_host("domains.atom.com"))

    def test_past_edition_without_event_year_or_date_fails(self):
        self.assertIsNone(self.confirm(OLD_EDITION))

    def test_row_date_stands_in_for_the_year(self):
        page = "<title>Hackstead Winterfest</title><p>Hackstead Winterfest, Dec 6 to 20, online</p>"
        ev = ed.confirm_guess(page, "Hackstead: Winterfest", "Hackstead", "https://hackstead.org/",
                              ["2026-12-06", "2026-12-20", "2026-12-20"], today=TODAY)
        self.assertEqual(ev["guess_basis"], "row_date")

    def test_host_mentions_do_not_name_the_event(self):
        self.assertIsNone(self.confirm(HOST_ONLY, "https://nwhacks.dev/"))

    def test_domain_alone_is_not_the_organiser(self):
        # names the event and the year, but neither the organiser nor any of the row's dates
        self.assertIsNone(self.confirm(NAME_ONLY))
        # an event-named organiser is no independent evidence either
        self.assertIsNone(self.confirm(NAME_ONLY, org="nwHacks"))

    def test_organiser_homepage_is_not_the_event_page(self):
        page = ("<title>Conversational AI and APIs for SMS, Email, Voice | Twilio</title>"
                "<p>Twilio Voice APIs. Join our hackathon community. 2026 Twilio Inc.</p>")
        self.assertIsNone(ed.confirm_guess(page, "Twilio Voice AI Hackathon", "Twilio", "https://www.twilio.com/en-us",
                                           ["2026-12-01", "2027-01-25", "2027-01-25"], today=TODAY))

    def test_unrelated_site_with_the_same_name_fails(self):
        page = ("<title>Aethos | Luxury Boutique Hotels</title><p>Stay together, solve for rest. Aethos 2026."
                "</p><p>Day zero offers.</p>")
        self.assertIsNone(ed.confirm_guess(page, "AETHOS - Day Zero", "Together We Solve", "https://www.aethos.com/",
                                           ["2026-08-03", "2026-12-20", "2026-12-20"], today=TODAY))

    def test_heading_with_event_cue_and_organiser_needs_no_date(self):
        page = ("<title>UNIVION · CHRONOS De Novo | SIEEDS Foundation Hackathon</title>"
                "<p>UNIVION Chronos De Novo by SIEEDS, January 2027.</p>")
        ev = ed.confirm_guess(page, "UNIVION: CHRONOS DE NOVO", "SIEEDS", "https://www.univion.in/",
                              ["2026-11-25", "2027-01-16", "2027-01-10"], today=TODAY)
        self.assertEqual(ev["guess_basis"], "organiser_named")

    def test_2k_year_form_counts(self):
        page = "<title>DATAXSCAPE 2K27 Hackathon</title><p>DataXscape 2K27 by Panimalar Engineering College</p>"
        self.assertIsNotNone(ed.confirm_guess(page, "DATAXSCAPE 2.0", "Panimalar Engineering College",
                                              "https://www.dataxscape.com/", ["2027-01-10"], today=TODAY))

    def test_states_row_date_formats(self):
        for text in ("January 16, 2027", "Jan 16th", "16 Jan 2027", "16th of January", "jan. 17"):
            self.assertTrue(ed.states_row_date(text, DATES), text)
        for text in ("January 18", "June 16", "2027-01-16 only", ""):
            self.assertFalse(ed.states_row_date(text, DATES), text)


def devpost_row(slug, title, org, **kw):
    url = "https://%s.devpost.com/" % slug
    r = {"record_type": "hackathon", "category": "hackathons", "source": "devpost", "hackathon_id": url,
         "title": title, "organizer": org, "official_url": url, "application_url": url,
         "source_kind": "aggregator", "listed_on": [{"name": "devpost", "url": url}], "is_live": True,
         "status": "open", "start_date": "2027-01-16", "end_date": "2027-01-17", "deadline": "2027-01-17",
         "last_checked_at": "2026-12-11T00:00:00+00:00"}
    r.update(kw)
    return lake(r)


def recover(rows, pages, existing=(), calls=None, lookups=None, **kw):
    def fetch(url):
        if calls is not None:
            calls.append(url)
        page = pages.get(url)
        if isinstance(page, tuple):
            return page
        return (200, url, page, None) if page is not None else (None, url, "", "URLError: down")

    def resolve(host):
        if lookups is not None:
            lookups.append(host)
        return host in existing
    kw.setdefault("cap", 60)
    return run.recover(rows, "hackathons", fetch=fetch, resolve=resolve, delay=0, now=NOW, **kw)


BLOCKER_URL = "https://first.devpost.com/"
BLOCKED = {BLOCKER_URL: (429, BLOCKER_URL, "", "http_429")}  # devpost.com is blocked for the run at once


def blocked(row):
    """[a first row whose listing answers 429 (no event label to guess), row]: ``row``'s listing
    is then behind a domain blocked for the run, like Devpost's bot check."""
    return [devpost_row("first", "Hackathon", "Devpost"), row]


class Wiring(unittest.TestCase):
    def test_blocked_listing_falls_back_to_a_guessed_domain(self):
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus")
        calls, lookups = [], []
        counts = recover(blocked(row), {**BLOCKED, "https://nwhacks.io/": EVENT_PAGE}, {"nwhacks.io"}, calls,
                         lookups)
        self.assertEqual((counts["confirmed"], counts["fetch_failed"], counts["guess_no_label"]), (1, 1, 1))
        self.assertEqual((counts["guess_rows"], counts["guess_fetched"], counts["guess_confirmed"]), (1, 1, 1))
        self.assertEqual(lookups, ["nwhacks.com", "nwhacks.io"])  # stops at the first host that confirms
        self.assertEqual(calls, [BLOCKER_URL, "https://nwhacks.io/"])  # the blocked listing is not fetched
        rec = row["official_link"]
        self.assertEqual((rec["outcome"], rec["url"], rec["candidate_source"]),
                         ("confirmed", "https://nwhacks.io/", "event_domain_guess"))
        self.assertEqual((row["official_url"], row["source_kind"]), ("https://nwhacks.io/", "official"))
        self.assertFalse(A.aggregator_only(row))
        self.assertIn("devpost", [e.get("name") for e in row["listed_on"]])

    def test_no_request_for_a_name_that_does_not_resolve(self):
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus")
        calls = []
        counts = recover(blocked(row), BLOCKED, set(), calls)
        self.assertEqual(calls, [BLOCKER_URL])
        self.assertEqual((counts["guess_no_dns"], counts["guess_dns"], counts["no_candidate"]), (1, 8, 1))
        self.assertEqual((row["official_link"]["outcome"], row["official_link"]["reason"]),
                         ("no_candidate", "listing_host_blocked"))
        self.assertTrue(A.aggregator_only(row))

    def test_failed_listing_still_gets_guesses_and_keeps_its_backoff(self):
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus")
        listing = row["application_url"]
        counts = recover([row], {listing: (None, listing, "", "timeout"), "https://nwhacks.io/": OLD_EDITION},
                         {"nwhacks.io"})
        self.assertEqual((counts["fetch_failed"], counts["guess_not_confirmed"]), (1, 1))
        self.assertEqual(row["official_link"]["retry_after"], "2026-12-12")  # the listing read failed: 1 day

    def test_at_most_two_guessed_pages_per_row_and_parked_pages_fail(self):
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus")
        calls = []
        pages = {**BLOCKED, "https://nwhacks.com/": PARKED_PAGE, "https://nwhacks.io/": OLD_EDITION,
                 "https://nwhacks.org/": EVENT_PAGE}
        counts = recover(blocked(row), pages, {"nwhacks.com", "nwhacks.io", "nwhacks.org"}, calls)
        self.assertEqual(calls[1:], ["https://nwhacks.com/", "https://nwhacks.io/"])
        self.assertEqual((counts["not_confirmed"], counts["guess_not_confirmed"]), (1, 1))
        rec = row["official_link"]
        self.assertEqual((rec["outcome"], rec["reason"], rec["retry_after"]),
                         ("not_confirmed", "listing_host_blocked", "2027-01-10"))
        self.assertEqual(rec["tried"], ["https://nwhacks.com/", "https://nwhacks.io/"])
        self.assertTrue(A.aggregator_only(row))

    def test_redirect_final_url_is_confirmed_and_stored(self):
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus")
        pages = {**BLOCKED, "https://nwhacks.com/": (200, "https://www.nwplus.io/nwhacks", EVENT_PAGE, None)}
        recover(blocked(row), pages, {"nwhacks.com"})
        self.assertEqual(row["official_link"]["url"], "https://www.nwplus.io/nwhacks")
        # a redirect to a domain marketplace never confirms
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus")
        pages = {**BLOCKED, "https://nwhacks.com/": (200, "https://dan.com/buy/nwhacks.com", EVENT_PAGE, None)}
        recover(blocked(row), pages, {"nwhacks.com"})
        self.assertEqual(row["official_link"]["outcome"], "not_confirmed")

    def test_listing_candidates_come_first(self):
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus", official_site="https://nwhacks.ca/")
        calls = []
        recover([row], {"https://nwhacks.ca/": EVENT_PAGE}, {"nwhacks.io"}, calls)
        self.assertEqual(calls, ["https://nwhacks.ca/"])
        self.assertNotIn("candidate_source", row["official_link"])

    def test_guesses_share_the_run_cap(self):
        rows = [devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus"),
                devpost_row("hoyahacks-2027", "Hoya Hacks 2027", "Hoya Hacks")]
        refused = {r["application_url"]: (403, r["application_url"], "", "http_403") for r in rows}
        calls = []
        counts = recover(rows, refused, {"nwhacks.io", "hoyahacks.com"}, calls, cap=3)
        self.assertEqual(len(calls), 3)  # 2 refused listings + 1 guessed page, then the cap is spent
        self.assertEqual(counts["fetches"], 3)

    def test_dns_cap_leaves_a_blocked_row_unrecorded(self):
        first = devpost_row("otherhack", "OtherHack 2027", "Org")
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus")
        pages = {first["application_url"]: (429, first["application_url"], "", "http_429")}
        old = run.GUESS_DNS_CAP
        try:
            run.GUESS_DNS_CAP = 3
            counts = recover([first, row], pages, set())
        finally:
            run.GUESS_DNS_CAP = old
        self.assertEqual((counts["guess_dns"], counts["host_blocked"], counts["fetch_failed"]), (3, 1, 1))
        self.assertNotIn("official_link", row)  # guesses not finished: no outcome, next run tries again

    def test_only_hackathon_rows_are_guessed(self):
        row = devpost_row("nwhacks-2027", "nwHacks 2027", "nwPlus", record_type="programme", category="fellowship")
        lookups = []
        counts = recover(blocked(row), BLOCKED, {"nwhacks.io"}, lookups=lookups)
        self.assertEqual((lookups, counts["guess_rows"]), ([], 0))
        self.assertTrue(ed.applies({"record_type": "hackathon"}))
        self.assertFalse(ed.applies({"platform": "unstop", "is_internship": True}))

    def test_summary_line_has_guess_counts(self):
        line = run.summary_line("hackathons", {"guess_confirmed": 2, "guess_no_dns": 5})
        self.assertIn("guess_confirmed=2", line)
        self.assertIn("guess_no_dns=5", line)
        self.assertTrue(line.endswith(" fail_hosts=- blocked_hosts=-"))


if __name__ == "__main__":
    unittest.main()
