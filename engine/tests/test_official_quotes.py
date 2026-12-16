"""Official quotes for the facts the newer reference categories state.

Root causes covered (each: official page text -> evidence quotes -> doc facts -> indexable):
  1. startup / community dropped the parser's quoted facts unless a hand verification backed them
     (now the shared ``programme_core.overlay_verifications``, as scholarships and grants).
  2. A programme's location was never quoted (``programme_enrich`` -> ``_location_quote``).
  3. Hackathon rows (MLH event sites, confirmed organiser pages) never had their official page read
     for per-fact quotes (``core/page_facts`` + ``pipeline/official_facts``).
"""
import copy
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import programme_core as core  # noqa: E402
from categories import programme_enrich as enrich  # noqa: E402
from categories.community import programmes as community  # noqa: E402
from categories.startup_founder import programmes as startup  # noqa: E402
from core import lifecycle, page_facts  # noqa: E402
from pipeline import official_facts as of  # noqa: E402
from pipeline import reference_doc as rd  # noqa: E402
from tests.liveness import lake  # noqa: E402

NOW = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
TODAY = NOW.date()

ACCELERATOR_PAGE = """<html><head><title>Example Accelerator Program</title></head><body>
<h1>Example Accelerator Program</h1>
<p>The Example Accelerator Program supports early-stage founders building technology startups.</p>
<p>Applicants must be founders of an early-stage startup registered in India.</p>
<p>Each selected startup receives $50,000 in equity-free funding.</p>
<p>Learn about our programme, mentors and partners.</p>
</body></html>"""


def _seed(module):
    seed = dict(module.SOURCE_REGISTRY[0])
    return seed


def _indexable_doc(row):
    doc = rd.reference_doc(row, TODAY)
    return doc, doc["noindex_reason"]


class OverlayKeepsParserQuotesTest(unittest.TestCase):
    """Root cause 1: startup and community stripped every parser fact and its quote."""

    def _parsed(self, module, config):
        seed = _seed(module)
        record, _obs = core.parse_programme(seed, ACCELERATOR_PAGE, NOW, config=config)
        self.assertIsNotNone(record)
        ev = record["official_evidence"]
        self.assertIn("India", ev["eligibility"]["quote"])
        self.assertIn("$50,000", ev["funding"]["quote"])
        return seed, record

    def _check(self, module, config):
        seed, record = self._parsed(module, config)
        out = module._postprocess([record], [], TODAY)[0]
        self.assertEqual(out["official_evidence"]["eligibility"], record["official_evidence"]["eligibility"])
        self.assertEqual(out["official_evidence"]["funding"], record["official_evidence"]["funding"])
        self.assertEqual(out["eligibility"], record["eligibility"])
        self.assertEqual(out["funding"], record["funding"])
        self.assertTrue(lifecycle.has_verdict(out))
        doc, why = _indexable_doc(lake(out))
        self.assertEqual({"eligibility", "funding"} <= set(doc["facts"]), True, doc["facts"])
        self.assertNotEqual(why, "few_quoted_facts")

    def test_startup_keeps_parser_quotes(self):
        self._check(startup, startup.STARTUP_FOUNDER_CONFIG)

    def test_community_keeps_parser_quotes(self):
        self._check(community, community.COMMUNITY_CONFIG)

    def test_verification_overrides_only_the_field_it_quotes(self):
        seed, record = self._parsed(startup, startup.STARTUP_FOUNDER_CONFIG)
        url = seed["official_url"]
        ver = {"programme_id": seed["programme_id"], "official_url": url, "programme_status": "open",
               "funding": "$75,000",
               "official_evidence": {"funding": {"quote": "Startups receive $75,000.", "url": url},
                                     "status": {"quote": "Applications are open.", "url": url}},
               "verified_at": "2026-12-01T00:00:00+00:00", "recheck_after": "2027-03-01"}
        self.assertTrue(core.validate_verification(ver)[0], core.validate_verification(ver))
        out = startup._postprocess([record], [ver], TODAY)[0]
        self.assertEqual(out["funding"], "$75,000")
        self.assertEqual(out["official_evidence"]["funding"]["quote"], "Startups receive $75,000.")
        self.assertEqual(out["official_evidence"]["eligibility"], record["official_evidence"]["eligibility"])

    def test_one_shared_overlay(self):
        from categories.grants import grants
        from categories.scholarships import scholarships
        for module in (startup, community, grants, scholarships):
            self.assertFalse(hasattr(module, "_FACT_EVIDENCE_KEYS"), module.__name__)


LOCATED_PAGE = """<html><head><script type="application/ld+json">
{"@type": "EducationalOccupationalProgram", "name": "Example Internship",
 "location": {"@type": "Place", "address": {"addressLocality": "Geneva", "addressCountry": "Switzerland"}}}
</script></head><body><p>The internship takes place at our headquarters in Geneva, Switzerland for six months.</p>
</body></html>"""


class ProgrammeLocationQuoteTest(unittest.TestCase):
    """Root cause 2: a programme's location had no quote, so it was never a fact."""

    def test_location_named_on_the_page_is_quoted(self):
        text, links = core._text(LOCATED_PAGE)
        out = enrich.enrich_fields(LOCATED_PAGE, text, "https://example.org/intern", links=links)
        self.assertEqual(out["location"], "Geneva, Switzerland")
        self.assertIn("Geneva, Switzerland", out["_location_quote"])

    def test_parser_writes_location_evidence_and_doc_fact(self):
        seed = _seed(startup)
        html = ACCELERATOR_PAGE.replace("</head>", LOCATED_PAGE.split("<body>")[0].split("<html><head>")[1]).replace(
            "</body>", "<p>The programme runs in Geneva, Switzerland.</p></body>")
        record, _ = core.parse_programme(seed, html, NOW, config=startup.STARTUP_FOUNDER_CONFIG)
        self.assertEqual(record["official_evidence"]["location"]["quote"], "The programme runs in Geneva, Switzerland.")
        out = startup._postprocess([record], [], TODAY)[0]
        self.assertEqual(rd.reference_doc(lake(out), TODAY)["facts"]["location"]["value"], "Geneva, Switzerland")

    def test_location_only_in_structured_data_is_not_quoted(self):
        html = LOCATED_PAGE.replace("in Geneva, Switzerland ", "")
        text, links = core._text(html)
        out = enrich.enrich_fields(html, text, "https://example.org/intern", links=links)
        self.assertEqual(out["location"], "Geneva, Switzerland")
        self.assertNotIn("_location_quote", out)

    def test_remote_programme_quotes_its_remote_sentence(self):
        html = "<p>This is a fully remote program for university students worldwide.</p>"
        text, links = core._text(html)
        out = enrich.enrich_fields(html, text, "https://example.org/r", links=links)
        self.assertEqual(out["location"], "Remote")
        self.assertIn("fully remote program", out["_location_quote"])

    def test_doc_location_fact_needs_a_quote_naming_the_place(self):
        from tests.test_reference_doc import prog, HOME
        row = prog(location="Geneva", official_evidence=dict(
            prog()["official_evidence"], location={"quote": "Interns work in Geneva.", "url": HOME}))
        self.assertEqual(rd.reference_doc(row, TODAY)["facts"]["location"]["value"], "Geneva")
        row["official_evidence"]["location"] = {"quote": "Interns work at our headquarters.", "url": HOME}
        self.assertNotIn("location", rd.reference_doc(row, TODAY)["facts"])


SITE = "https://examplehacks.org/"
EVENT_PAGE = """<html><head><title>ExampleHacks 2027</title></head><body>
<h1>ExampleHacks 2027</h1>
<p>February 12 - 14, 2027</p>
<p>Join us at Boston, MA for 36 hours of building.</p>
<p>Registration closes January 20, 2027.</p>
<p>ExampleHacks is open to all undergraduate students enrolled at a university, aged 18 or older.</p>
<p>Over $5,000 in prizes for the best projects.</p>
</body></html>"""


def mlh_row(**kw):
    r = {"record_type": "hackathon", "category": "hackathons", "opportunity_type": "hackathon",
         "hackathon_id": SITE, "title": "ExampleHacks 2027", "organizer": None, "source": "mlh",
         "source_kind": "official", "official_url": SITE, "application_url": SITE,
         "listed_on": [{"name": "mlh", "url": SITE}], "location": "Boston, MA", "is_online": False,
         "start_date": "2027-02-12", "end_date": "2027-02-14", "deadline": None, "prize": None,
         "eligibility": None, "official_evidence": {"source": "mlh", "source_url": "https://mlh.io/seasons/events"},
         "last_checked_at": "2026-12-09T00:00:00+00:00", "first_seen": "2026-11-01T00:00:00+00:00",
         "lifecycle": "open", "lifecycle_at": "2026-11-01T00:00:00+00:00", "link_quality": "ok"}
    r.update(kw)
    return lake(r)


class PageFactsTest(unittest.TestCase):
    """Root cause 3 (pure half): the official page quotes what the row states."""

    def test_quotes_every_stated_fact(self):
        row = mlh_row(deadline="2027-01-20", prize="$5,000 in prizes")
        facts = page_facts.quote_facts(EVENT_PAGE, row, SITE, TODAY)
        self.assertEqual(facts["event_dates"]["quote"], "February 12 - 14, 2027")
        self.assertIn("Boston, MA", facts["location"]["quote"])
        self.assertEqual(facts["deadline"]["quote"], "Registration closes January 20, 2027.")
        self.assertIn("$5,000", facts["prizes"]["quote"])
        self.assertIn("undergraduate students", facts["eligibility"]["quote"])
        self.assertTrue(all(item["url"] == SITE for item in facts.values()))

    def test_a_value_the_page_does_not_state_is_not_quoted(self):
        row = mlh_row(start_date="2027-03-01", end_date="2027-03-02", location="Denver, CO",
                      deadline="2027-02-01", prize="$9,000")
        facts = page_facts.quote_facts(EVENT_PAGE, row, SITE, TODAY)
        self.assertEqual(set(facts), {"eligibility", "level"})  # level and eligibility: page words, not row values

    def test_a_deadline_date_is_not_the_event_date(self):
        row = mlh_row(start_date="2027-01-20", end_date=None)
        self.assertNotIn("event_dates", page_facts.quote_facts(EVENT_PAGE, row, SITE, TODAY))

    def test_online_event_has_no_place(self):
        row = mlh_row(is_online=True, location="Online")
        self.assertNotIn("location", page_facts.quote_facts(EVENT_PAGE + "<p>Online</p>", row, SITE, TODAY))

    def test_long_line_is_clipped_to_the_sentence(self):
        line = "Welcome to the event. " * 20 + "The hackathon runs February 12 - 14, 2027 in Boston. " + "More text. " * 20
        quote = page_facts.quote_facts("<p>%s</p>" % line, mlh_row(), SITE, TODAY)["event_dates"]["quote"]
        self.assertLessEqual(len(quote), page_facts.QUOTE_MAX)
        self.assertIn("February 12 - 14, 2027", quote)


class EventFaqEligibilityTest(unittest.TestCase):
    """Hackathon pages state eligibility as an FAQ answer ("Who can attend X?")."""

    def test_faq_answer_under_who_can_attend(self):
        from core import fact_quotes
        page = ("Who can attend HackBI?\nHackBI is open to all high schoolers, who will do a full 24 hours "
                "of hacking, and middle schoolers, who hack for a day.")
        self.assertTrue(fact_quotes.eligibility_quote(page).startswith("HackBI is open to all high schoolers"))

    def test_only_the_answer_right_under_the_question_counts(self):
        from core import fact_quotes
        self.assertIsNone(fact_quotes.eligibility_quote(
            "Who can attend?\nCollege students.\nHackBU brings students together from Binghamton to build and compete."))

    def test_faq_heading_without_a_rule_gives_nothing(self):
        from core import fact_quotes
        self.assertIsNone(fact_quotes.eligibility_quote(
            "Who can participate?\nThe event runs all weekend and food is provided for everyone."))


def fetch_ok(page=EVENT_PAGE):
    calls = []

    def fetch(url):
        calls.append(url)
        return 200, url, page, None
    fetch.calls = calls
    return fetch


def fetch_status(status, err=None):
    def fetch(url):
        return status, url, "", err
    return fetch


class OfficialFactsRunTest(unittest.TestCase):
    """Root cause 3 (I/O half): the read, its state transitions, and the apply."""

    def run_(self, rows, fetch, now=NOW, **kw):
        kw.setdefault("cap", 10)
        return of.run(rows, "hackathons", fetch=fetch, delay=0, now=now, sleep=lambda s: None, seconds=60, **kw)

    def test_read_then_doc_is_indexable(self):
        row = mlh_row()
        before = rd.reference_doc(copy.deepcopy(row), TODAY)
        self.assertEqual(before["noindex_reason"], "few_quoted_facts")
        counts = self.run_([row], fetch_ok())
        self.assertEqual((counts["read"], counts["with_facts"]), (1, 1))
        rec = row["official_facts"]
        self.assertEqual((rec["state"], rec["url"]), ("read", SITE))
        self.assertIn("undergraduate", row["eligibility"])
        doc = rd.reference_doc(row, TODAY)
        self.assertEqual(set(doc["facts"]), {"event_dates", "eligibility", "location", "level"}, doc["facts"])
        self.assertEqual(row["levels"], ["undergraduate"])
        self.assertEqual(doc["facts"]["level"]["value"], ["undergrad"])
        self.assertTrue(doc["indexable"], doc["noindex_reason"])

    def test_read_record_is_not_due_until_the_recheck_window(self):
        row = mlh_row()
        self.run_([row], fetch_ok())
        self.assertFalse(of.due(row, TODAY))
        self.assertTrue(of.due(row, date(2026, 12, 10 + of.RECHECK_DAYS)))

    def test_closed_event_page_is_read_once(self):
        row = mlh_row(lifecycle="closed")
        self.assertTrue(of.due(row, TODAY))
        self.run_([row], fetch_ok())
        self.assertFalse(of.due(row, date(2027, 6, 1)))

    def test_new_official_url_is_due_and_old_facts_are_not_applied(self):
        row = mlh_row()
        self.run_([row], fetch_ok())
        row["official_url"] = "https://other.example.org/"
        row["official_evidence"] = {"source": "mlh"}
        self.assertTrue(of.due(row, TODAY))
        self.assertFalse(of.apply(row))
        self.assertNotIn("event_dates", row["official_evidence"])

    def test_failed_read_keeps_facts_and_backs_off(self):
        row = mlh_row()
        self.run_([row], fetch_ok())
        later = datetime(2027, 1, 5, tzinfo=timezone.utc)
        counts = self.run_([row], fetch_status(500), now=later)
        rec = row["official_facts"]
        self.assertEqual((counts["fetch_failed"], rec["state"], rec["fail_count"]), (1, "fetch_failed", 1))
        self.assertEqual(rec["retry_after"], "2027-01-06")
        self.assertIn("event_dates", rec["facts"])
        self.assertIn("event_dates", row["official_evidence"])
        self.assertEqual(row["lifecycle"], "open")  # a failed read never changes liveness
        self.run_([row], fetch_status(500), now=datetime(2027, 1, 6, tzinfo=timezone.utc))
        self.assertEqual((row["official_facts"]["fail_count"], row["official_facts"]["retry_after"]), (2, "2027-01-08"))

    def test_robots_blocked_waits_thirty_days(self):
        row = mlh_row()
        counts = self.run_([row], fetch_status(None, "robots_disallow"))
        self.assertEqual((counts["robots_blocked"], row["official_facts"]["state"]), (1, "robots_blocked"))
        self.assertEqual(row["official_facts"]["retry_after"], "2027-01-09")
        self.assertFalse(of.due(row, TODAY))

    def test_successful_read_after_failure(self):
        row = mlh_row()
        self.run_([row], fetch_status(500))
        self.run_([row], fetch_ok(), now=datetime(2026, 12, 12, tzinfo=timezone.utc))
        self.assertEqual(row["official_facts"]["state"], "read")
        self.assertNotIn("fail_count", row["official_facts"])

    def test_cap_and_time_budget_defer(self):
        rows = [mlh_row(official_url="https://e%d.example.org/" % i, hackathon_id=str(i)) for i in range(3)]
        counts = self.run_(rows, fetch_ok(), cap=2)
        self.assertEqual((counts["read"], counts["deferred"]), (2, 1))
        rows = [mlh_row(official_url="https://f%d.example.org/" % i, hackathon_id=str(i)) for i in range(3)]
        counts = of.run(rows, "hackathons", fetch=fetch_ok(), cap=10, delay=0, now=NOW,
                        sleep=lambda s: None, seconds=0)
        self.assertEqual((counts["read"], counts["deferred"]), (0, 3))

    def test_active_rows_first(self):
        closed = mlh_row(lifecycle="closed", official_url="https://closed.example.org/", hackathon_id="c")
        active = mlh_row(official_url="https://active.example.org/", hackathon_id="a")
        fetch = fetch_ok()
        self.run_([closed, active], fetch, cap=1)
        self.assertEqual(fetch.calls, ["https://active.example.org/"])

    def test_only_hackathons_on_official_pages(self):
        self.assertFalse(of.applies(mlh_row(official_url="https://examplehacks.devpost.com/")))
        self.assertFalse(of.applies({"record_type": "programme", "official_url": SITE}))
        self.assertTrue(of.applies(mlh_row()))

    def test_apply_is_repeated_every_run_without_a_fetch(self):
        row = mlh_row()
        self.run_([row], fetch_ok())
        row["official_evidence"] = {"source": "mlh"}  # the collector rebuilt the row from MLH
        row["eligibility"] = None
        fetch = fetch_ok()
        self.run_([row], fetch)
        self.assertEqual(fetch.calls, [])
        self.assertIn("event_dates", row["official_evidence"])
        self.assertIn("undergraduate", row["eligibility"])

    def test_summary_line(self):
        line = of.summary_line("hackathons", {"read": 3})
        self.assertTrue(line.startswith("official_facts category=hackathons rows=0 due=0 read=3"))


if __name__ == "__main__":
    unittest.main()
