"""Official-link finder: candidate extraction, ranking, confirmation (core/official_link) and the
runner's outcomes, retry dates and serving effect (pipeline/official_links). Offline."""
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import aggregators as A, official_link as ol  # noqa: E402
from pipeline import export_d1 as ex, official_links as run, publish_supabase as ps, rowshape  # noqa: E402
from tests.liveness import lake  # noqa: E402

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
TODAY = NOW.date()

LISTING = """
<html><head>
<meta property="og:url" content="https://unstop.com/hackathons/codestorm-2027-acme-1">
<meta property="og:see_also" content="https://acme.dev/codestorm">
<script type="application/ld+json">{"@type": "Event", "name": "CodeStorm 2027",
  "url": "https://unstop.com/hackathons/codestorm-2027-acme-1",
  "organizer": {"@type": "Organization", "name": "Acme Labs", "url": "https://www.acmelabs.io/"}}</script>
</head><body>
<a href="https://www.linkedin.com/company/acme">in</a>
<a href="https://forms.gle/abc">form</a><a href="https://bit.ly/xyz">short</a>
<a href="https://www.youtube.com/watch?v=1">video</a><a href="https://devpost.com/x">dp</a>
<a href="https://sponsor.example.com/">Sponsor</a>
<a href="https://acme.dev/codestorm?utm_source=unstop&amp;ref=x">Official site</a>
<a href="/hackathons/other">relative</a>
</body></html>
"""

OFFICIAL_PAGE = """
<html><head><title>CodeStorm 2027 | Acme</title></head><body>
<h1>CodeStorm 2027</h1>
<p>CodeStorm is Acme's annual 36-hour hackathon for students.</p>
<p>Registration deadline: January 15, 2027.</p>
</body></html>
"""


class Candidates(unittest.TestCase):
    def test_anchors_jsonld_meta_and_filtered_hosts(self):
        urls = [c["url"] for c in ol.extract_candidates(LISTING)]
        self.assertIn("https://acme.dev/codestorm", urls)  # tracking stripped, meta + anchor deduped
        self.assertIn("https://www.acmelabs.io/", urls)
        self.assertIn("https://sponsor.example.com/", urls)
        for bad in ("unstop.com", "linkedin.com", "forms.gle", "bit.ly", "youtube.com", "devpost.com"):
            self.assertFalse(any(bad in u for u in urls), bad)
        self.assertFalse(any(u.startswith("/") for u in urls))
        via = {c["url"]: c["via"] for c in ol.extract_candidates(LISTING)}
        self.assertEqual(via["https://www.acmelabs.io/"], "jsonld_organizer")

    def test_excluded_hosts_are_data_not_code(self):
        rules = ol._load_rules()
        self.assertIn("youtube.com", rules["excluded_hosts"]["video"])
        self.assertTrue(ol.is_excluded_host("m.youtube.com"))
        self.assertTrue(ol.is_excluded_host("unstop.com"))  # aggregators from core/aggregators
        self.assertFalse(any(A.is_aggregator_host(h) for g in rules["excluded_hosts"].values() for h in g
                             if h != "linkedin.com"), "aggregators belong in core/aggregators only")

    def test_ranking(self):
        ranked = ol.rank_candidates(ol.extract_candidates(LISTING), "Acme", None, "CodeStorm 2027")
        self.assertEqual([c["url"] for c in ranked][:2], ["https://www.acmelabs.io/", "https://acme.dev/codestorm"])
        self.assertNotIn("https://sponsor.example.com/", [c["url"] for c in ranked])
        declared = ol.rank_candidates(ol.extract_candidates(LISTING), "Someone", "acme.dev", "x")
        self.assertEqual(declared[0]["url"], "https://acme.dev/codestorm")
        event = ol.rank_candidates(["https://codestorm.org/"], None, None, "CodeStorm 2027")
        self.assertEqual([c["url"] for c in event], ["https://codestorm.org/"])
        self.assertEqual(ol.rank_candidates(["https://gmail.com/"], "Bob", "gmail.com", "x"), [])

    def test_find_official_site(self):
        self.assertEqual(ol.find_official_site(LISTING, "Acme"), "https://www.acmelabs.io/")
        # the listing's JSON-LD organiser link is a candidate whatever the name (confirm still decides)
        self.assertEqual(ol.find_official_site(LISTING, "Zeta Corp"), "https://www.acmelabs.io/")
        no_ld = LISTING.split("<script")[0] + LISTING.split("</script>")[1]
        self.assertIsNone(ol.find_official_site(no_ld, "Zeta Corp"))
        self.assertIsNone(ol.find_official_site(None, "Acme"))


class Confirm(unittest.TestCase):
    def test_positive_with_quote_and_deadline(self):
        ev = ol.confirm(OFFICIAL_PAGE, "CodeStorm 2027", "Acme", "https://acme.dev/codestorm", today=TODAY)
        self.assertEqual(ev["url"], "https://acme.dev/codestorm")
        self.assertIn("CodeStorm", ev["quote"])
        self.assertLessEqual(len(ev["quote"]), 300)
        self.assertEqual(ev["organiser_basis"], "organiser_in_domain")
        self.assertEqual(ev["deadline"]["date"], "2027-01-15")

    def test_title_mismatch(self):
        self.assertIsNone(ol.confirm(OFFICIAL_PAGE, "Quantum Quest", "Acme", "https://acme.dev/q"))

    def test_organiser_mismatch(self):
        self.assertIsNone(ol.confirm(OFFICIAL_PAGE, "CodeStorm 2027", "Zeta Corp", "https://other.example/x"))
        # organiser named on the page is enough when the domain does not carry it
        page = OFFICIAL_PAGE.replace("Acme", "Zeta Corp")
        ev = ol.confirm(page, "CodeStorm 2027", "Zeta Corp", "https://other.example/x")
        self.assertEqual(ev["organiser_basis"], "organiser_on_page")

    def test_aggregator_or_excluded_candidate_never_confirmed(self):
        self.assertIsNone(ol.confirm(OFFICIAL_PAGE, "CodeStorm 2027", "Acme", "https://unstop.com/hackathons/x"))
        self.assertIsNone(ol.confirm(OFFICIAL_PAGE, "CodeStorm 2027", "Acme", "https://forms.gle/acme"))

    def test_threshold_is_deterministic(self):
        self.assertEqual([ol._title_needed(n) for n in (1, 2, 3, 4, 5)], [1, 2, 2, 3, 3])
        long_title = "Acme Green Energy Robotics Design Sprint"
        page = "<p>Acme Green Energy Robotics sprint</p>"
        self.assertIsNotNone(ol.confirm(page, long_title, "Acme", "https://acme.dev/"))  # 4 of 5 tokens
        self.assertIsNone(ol.confirm("<p>Acme Green news</p>", long_title, "Acme", "https://acme.dev/"))

    def test_event_domain_when_no_organiser(self):
        ev = ol.confirm(OFFICIAL_PAGE, "CodeStorm 2027", None, "https://codestorm.org/")
        self.assertEqual(ev["organiser_basis"], "event_domain")
        self.assertIsNone(ol.confirm(OFFICIAL_PAGE, "CodeStorm 2027", None, "https://other.example/"))


def hack_row(**kw):
    r = {"record_type": "hackathon", "category": "hackathons", "source": "unstop",
         "hackathon_id": "https://unstop.com/hackathons/codestorm-2027-acme-1", "title": "CodeStorm 2027",
         "organizer": "Acme", "official_url": "https://unstop.com/hackathons/codestorm-2027-acme-1",
         "application_url": "https://unstop.com/hackathons/codestorm-2027-acme-1", "source_kind": "aggregator",
         "listed_on": [{"name": "unstop", "url": "https://unstop.com/hackathons/codestorm-2027-acme-1"}],
         "is_live": True, "status": "open", "deadline": "2027-01-15",
         "last_checked_at": "2026-12-06T00:00:00+00:00"}
    r.update(kw)
    return lake(r)


def intern_row(**kw):
    r = {"platform": "unstop", "is_internship": True, "is_live": True, "title": "CodeStorm Data Analyst Internship",
         "company_name": "Acme", "url": "https://unstop.com/internships/codestorm-data-analyst-acme-9",
         "source_kind": "aggregator", "listed_on": ["unstop"], "last_checked_at": "2026-12-06T00:00:00+00:00"}
    r.update(kw)
    return lake(r)


def fetcher(pages, calls=None):
    def fetch(url):
        if calls is not None:
            calls.append(url)
        page = pages.get(url)
        if isinstance(page, tuple):
            return page
        return (200, url, page, None) if page is not None else (None, url, "", "URLError: down")
    return fetch


def recover(rows, pages, calls=None, **kw):
    kw.setdefault("cap", 60)
    kw.setdefault("now", NOW)
    kw.setdefault("resolve", lambda host: False)  # offline: no guessed event domain exists
    return run.recover(rows, "hackathons", fetch=fetcher(pages, calls), delay=0, **kw)


class Runner(unittest.TestCase):
    def test_confirms_from_listing_and_serves_official_link(self):
        row = hack_row()
        self.assertTrue(A.aggregator_only(row))
        counts = recover([row], {row["application_url"]: LISTING, "https://acme.dev/codestorm": OFFICIAL_PAGE,
                                 "https://www.acmelabs.io/": "<p>Acme Labs home</p>"})
        self.assertEqual(counts["confirmed"], 1)
        self.assertEqual(row["official_url"], "https://acme.dev/codestorm")
        self.assertEqual(row["source_kind"], "official")
        rec = row["official_link"]
        self.assertEqual((rec["outcome"], rec["url"], rec["checked_at"]),
                         ("confirmed", "https://acme.dev/codestorm", "2026-12-06T00:00:00+00:00"))
        self.assertEqual(rec["deadline"]["date"], "2027-01-15")
        self.assertNotIn("retry_after", rec)
        # serving: aggregator url -> official url, aggregator kept in listed_on, no longer aggregator_only
        self.assertFalse(A.aggregator_only(row))
        self.assertIsNone(ps.quality_reason(row))
        s = rowshape.to_standard(row)
        self.assertEqual((s["url"], s["apply_url"]), ("https://acme.dev/codestorm", "https://acme.dev/codestorm"))
        self.assertIn("unstop", [e["name"] for e in row["listed_on"]])
        served = ex.route([row])
        self.assertEqual(sum(len(v) for v in served.values()), 1)

    def test_internship_row_recovered(self):
        row = intern_row()
        page = "<p>Acme careers: CodeStorm Data Analyst Internship, apply now</p>"
        listing = '<a href="https://careers.acme.com/codestorm-analyst">Apply on Acme</a>'
        counts = recover([row], {row["url"]: listing, "https://careers.acme.com/codestorm-analyst": page})
        self.assertEqual(counts["confirmed"], 1)
        self.assertEqual(rowshape.to_standard(row)["url"], "https://careers.acme.com/codestorm-analyst")
        self.assertEqual(row["url"], "https://unstop.com/internships/codestorm-data-analyst-acme-9")  # identity kept
        self.assertEqual(row["listed_on"], ["unstop"])
        self.assertEqual(rowshape.to_standard(row)["proof"]["url"], "https://careers.acme.com/codestorm-analyst")

    def test_stored_candidate_tried_first(self):
        row = hack_row(official_site="https://acme.dev/codestorm")
        calls = []
        recover([row], {"https://acme.dev/codestorm": OFFICIAL_PAGE}, calls)
        self.assertEqual(calls, ["https://acme.dev/codestorm"])
        self.assertEqual(row["official_link"]["outcome"], "confirmed")

    def test_outcomes_and_retry_dates(self):
        cases = {
            "no_candidate": {hack_row()["application_url"]: "<p>no links</p>"},
            "not_confirmed": {hack_row()["application_url"]: LISTING, "https://acme.dev/codestorm": "<p>Acme</p>",
                              "https://www.acmelabs.io/": "<p>Acme Labs</p>"},
            "fetch_failed": {},
            "robots_blocked": {hack_row()["application_url"]: (None, "", "", "robots_disallow")},
        }
        retry = {"no_candidate": "2027-01-05", "not_confirmed": "2027-01-05", "robots_blocked": "2027-01-05",
                 "fetch_failed": "2026-12-07"}
        for outcome, pages in cases.items():
            row = hack_row()
            counts = recover([row], pages)
            self.assertEqual(counts[outcome], 1, outcome)
            self.assertEqual(row["official_link"]["outcome"], outcome)
            self.assertEqual(row["official_link"]["retry_after"], retry[outcome], outcome)
            self.assertTrue(A.aggregator_only(row))
            self.assertEqual(row["lifecycle"], "open")  # liveness untouched

    def test_not_refetched_until_retry_date(self):
        row = hack_row(official_link={"outcome": "not_confirmed", "listing": hack_row()["application_url"],
                                      "rules": run.EVENT_RULES, "retry_after": "2027-01-05"})
        calls = []
        counts = recover([row], {}, calls)
        self.assertEqual((calls, counts["skipped_until"]), ([], 1))
        failed = hack_row(official_link={"outcome": "fetch_failed", "retry_after": "2026-12-06"})
        recover([failed], {}, calls)
        self.assertEqual(len(calls), 1)  # fetch_failed: looked at again once its backoff date is reached

    def test_failure_never_removes_official_link_or_liveness(self):
        confirmed = hack_row(official_link={"outcome": "confirmed", "url": "https://acme.dev/codestorm",
                                            "listing": hack_row()["application_url"], "quote": "CodeStorm"})
        programme = lake({"record_type": "programme", "category": "fellowships", "title": "X Fellowship",
                          "official_url": "https://x.org/fellowship", "is_live": True})
        calls = []
        counts = recover([confirmed, programme], {}, calls)
        self.assertEqual(calls, [])
        self.assertEqual(counts["reapplied"], 1)
        self.assertEqual(confirmed["official_url"], "https://acme.dev/codestorm")
        self.assertEqual(programme["official_url"], "https://x.org/fellowship")
        self.assertNotIn("official_link", programme)

    def test_unconfirmed_promoted_site_is_demoted_until_confirmed(self):
        """One rule: an official_url lifted from a listing is served only once confirmed."""
        row = hack_row(official_site="https://acme.dev/codestorm", official_url="https://acme.dev/codestorm",
                       source_kind="official")
        counts = recover([row], {}, cap=0)
        self.assertEqual((counts["demoted"], counts["deferred"]), (1, 1))
        self.assertEqual(row["official_url"], row["application_url"])
        self.assertEqual(ps.quality_reason(row), "aggregator_only")
        self.assertEqual(row["official_site"], "https://acme.dev/codestorm")  # candidate kept
        recover([row], {"https://acme.dev/codestorm": OFFICIAL_PAGE})
        self.assertEqual(row["official_url"], "https://acme.dev/codestorm")
        self.assertIsNone(ps.quality_reason(row))

    def test_cap_and_per_row_limit(self):
        rows = [hack_row(application_url="https://unstop.com/h/%d" % i, official_url="https://unstop.com/h/%d" % i)
                for i in range(3)]
        calls = []
        counts = recover(rows, {}, calls, cap=2)
        self.assertEqual((len(calls), counts["fetch_failed"], counts["deferred"]), (2, 2, 1))
        self.assertNotIn("official_link", rows[2])
        listing = "".join('<a href="https://acme%d.dev/">x</a>' % i for i in range(5))
        calls = []
        row = hack_row()
        recover([row], {row["application_url"]: listing}, calls)
        self.assertEqual(len(calls), 1 + run.PER_ROW)

    def test_closed_rows_are_skipped(self):
        row = hack_row(is_live=False, went_dead_at="2026-11-01T00:00:00+00:00")
        calls = []
        recover([row], {}, calls)
        self.assertEqual(calls, [])

    def test_carry_forward_by_listing(self):
        old = hack_row(official_link={"outcome": "confirmed", "url": "https://acme.dev/codestorm",
                                      "listing": hack_row()["application_url"], "quote": "CodeStorm"})
        new = hack_row()
        calls = []
        counts = recover([new], {}, calls, previous=[old])
        self.assertEqual((counts["carried"], counts["reapplied"], calls), (1, 1, []))
        self.assertEqual(new["official_url"], "https://acme.dev/codestorm")

    def test_summary_line(self):
        line = run.summary_line("hackathons", {"confirmed": 2, "candidates": 5})
        self.assertTrue(line.startswith("official_link category=hackathons candidates=5 confirmed=2 "))
        for key in ("not_confirmed=", "no_candidate=", "fetch_failed=", "skipped_until="):
            self.assertIn(key, line)
        self.assertTrue(line.endswith(" fail_hosts=- blocked_hosts=-"))

    def test_summary_line_reports_backoff_and_failing_hosts(self):
        rows = [devpost_row(i) for i in range(3)]
        refused = {r["application_url"]: (403, r["application_url"], "Just a moment...", "http_403") for r in rows}
        line = run.summary_line("hackathons", recover(rows, refused))
        for key in ("retry_backoff=0", "no_candidate=1", "guess_no_dns=3", "fetch_failed=2",
                    "fail_hosts=devpost.com:2(http_403)", "blocked_hosts=devpost.com"):
            self.assertIn(key, line)


def devpost_row(i, **kw):
    url = "https://event%d.devpost.com/" % i
    return hack_row(hackathon_id=url, official_url=url, application_url=url, title="Event%d Hack" % i,
                    listed_on=[{"name": "devpost", "url": url}], **kw)


class Backoff(unittest.TestCase):
    """fetch_failed is retried after 1 day, doubling per consecutive failure up to 30 days."""

    def test_backoff_days(self):
        self.assertEqual([run.backoff_days(n) for n in (1, 2, 3, 4, 5, 6, 9)], [1, 2, 4, 8, 16, 30, 30])

    def test_first_failure_waits_one_day_with_reason(self):
        row = hack_row()
        recover([row], {})
        rec = row["official_link"]
        self.assertEqual((rec["outcome"], rec["fail_count"], rec["retry_after"], rec["reason"]),
                         ("fetch_failed", 1, "2026-12-07", "URLError: down"))

    def test_consecutive_failures_double(self):
        row = hack_row(official_link={"outcome": "fetch_failed", "fail_count": 3, "retry_after": "2026-12-06",
                                      "listing": hack_row()["application_url"]})
        recover([row], {})
        self.assertEqual((row["official_link"]["fail_count"], row["official_link"]["retry_after"]),
                         (4, "2026-12-14"))
        row["official_link"].update(fail_count=8, retry_after="2026-12-06")
        recover([row], {})
        self.assertEqual(row["official_link"]["retry_after"], "2027-01-05")  # capped at 30 days

    def test_other_outcome_resets_the_count(self):
        row = hack_row(official_link={"outcome": "fetch_failed", "fail_count": 4, "retry_after": "2026-12-06"})
        recover([row], {row["application_url"]: "<p>no links</p>"})
        self.assertEqual(row["official_link"]["outcome"], "no_candidate")
        self.assertNotIn("fail_count", row["official_link"])
        recover([row], {}, now=datetime(2027, 1, 6, tzinfo=timezone.utc))
        self.assertEqual(row["official_link"]["fail_count"], 1)

    def test_not_due_failures_are_counted_as_backoff_not_fetched(self):
        row = hack_row(official_link={"outcome": "fetch_failed", "fail_count": 2, "retry_after": "2026-12-08"})
        calls = []
        counts = recover([row], {}, calls)
        self.assertEqual((calls, counts["retry_backoff"], counts["skipped_until"]), ([], 1, 0))

    def test_never_checked_rows_go_before_retries(self):
        retry = hack_row(application_url="https://unstop.com/h/retry", official_url="https://unstop.com/h/retry",
                         deadline="2026-12-10", official_site="https://acme.dev/codestorm",
                         official_link={"outcome": "fetch_failed", "fail_count": 1, "retry_after": "2026-12-06"})
        fresh = hack_row(application_url="https://unstop.com/h/fresh", official_url="https://unstop.com/h/fresh",
                         deadline="2027-03-01")
        calls = []
        counts = recover([retry, fresh], {}, calls, cap=1)
        self.assertEqual((calls, counts["deferred"]), (["https://unstop.com/h/fresh"], 1))


class HostRefusal(unittest.TestCase):
    """A domain that refuses us (429, or 403 twice with no good read) is blocked for the run, like robots."""

    def test_403_twice_blocks_the_domain_for_the_run(self):
        rows = [devpost_row(i) for i in range(5)]
        refused = {r["application_url"]: (403, r["application_url"], "Just a moment...", "http_403") for r in rows}
        calls = []
        counts = recover(rows, refused, calls)
        self.assertEqual(len(calls), 2)
        self.assertEqual((counts["fetch_failed"], counts["host_blocked"], counts["fetches"]), (2, 0, 2))
        self.assertEqual(counts["blocked_hosts"], ["devpost.com"])
        self.assertEqual(counts["fail_hosts"], [("devpost.com", 2, "http_403")])
        self.assertEqual(rows[0]["official_link"]["reason"], "http_403")
        # Listing not read, but every guessed event domain was looked up and none exists.
        self.assertEqual((counts["no_candidate"], counts["guess_no_dns"]), (3, 5))
        for row in rows[2:]:
            rec = row["official_link"]
            self.assertEqual((rec["outcome"], rec["reason"], rec["retry_after"]),
                             ("no_candidate", "listing_host_blocked", "2027-01-05"))
            self.assertTrue(A.aggregator_only(row))
            self.assertEqual(row["lifecycle"], "open")

    def test_blocked_listing_with_guesses_unchecked_keeps_no_record(self):
        rows = [devpost_row(i) for i in range(3)]
        refused = {r["application_url"]: (403, r["application_url"], "", "http_403") for r in rows}
        old = run.GUESS_DNS_CAP
        try:
            run.GUESS_DNS_CAP = 0
            counts = recover(rows, refused)
        finally:
            run.GUESS_DNS_CAP = old
        self.assertEqual((counts["fetch_failed"], counts["host_blocked"]), (2, 1))
        self.assertNotIn("official_link", rows[2])  # not read: no outcome, next run tries again

    def test_other_domains_still_get_the_budget(self):
        rows = [devpost_row(i) for i in range(4)] + [hack_row()]
        pages = {r["application_url"]: (403, r["application_url"], "", "http_403") for r in rows[:4]}
        pages.update({rows[4]["application_url"]: LISTING, "https://acme.dev/codestorm": OFFICIAL_PAGE,
                      "https://www.acmelabs.io/": "<p>Acme Labs home</p>"})
        counts = recover(rows, pages, cap=5)  # 2 refused + listing + 2 candidates
        self.assertEqual((counts["confirmed"], counts["no_candidate"], counts["deferred"]), (1, 2, 0))

    def test_429_blocks_at_once(self):
        rows = [devpost_row(i) for i in range(3)]
        pages = {r["application_url"]: (429, r["application_url"], "", "http_429") for r in rows}
        calls = []
        counts = recover(rows, pages, calls)
        self.assertEqual((len(calls), counts["fetch_failed"], counts["no_candidate"]), (1, 1, 2))

    def test_403_on_a_domain_that_also_served_a_page_is_not_blocked(self):
        rows = [devpost_row(i) for i in range(4)]
        pages = {r["application_url"]: (403, r["application_url"], "", "http_403") for r in rows}
        pages[rows[0]["application_url"]] = "<p>no links</p>"
        calls = []
        counts = recover(rows, pages, calls)
        self.assertEqual((len(calls), counts["host_blocked"], counts["blocked_hosts"]), (4, 0, []))

    def test_cap_from_env(self):
        old = os.environ.get("XLAKE_OFFICIAL_LINK_FETCHES")
        try:
            os.environ["XLAKE_OFFICIAL_LINK_FETCHES"] = "7"
            self.assertEqual(run.fetch_cap(), 7)
            os.environ["XLAKE_OFFICIAL_LINK_FETCHES"] = "bad"
            self.assertEqual(run.fetch_cap(), run.DEFAULT_CAP)
        finally:
            if old is None:
                os.environ.pop("XLAKE_OFFICIAL_LINK_FETCHES", None)
            else:
                os.environ["XLAKE_OFFICIAL_LINK_FETCHES"] = old


if __name__ == "__main__":
    unittest.main()
