import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import audience as audience_rules  # noqa: E402
from pipeline import rowshape  # noqa: E402
from pipeline.rowshape import FIELDS, to_standard  # noqa: E402
from tests.liveness import lake  # noqa: E402


def job(**kw):
    r = {"platform": "greenhouse", "token": "acme", "job_id": "1", "title": "Software Engineer",
         "company_name": "Acme", "url": "https://boards.greenhouse.io/acme/jobs/1",
         "is_live": True, "last_seen": "2026-11-12T08:00:00+00:00", "location": "Bengaluru",
         "location_bucket": "india_located", "workplace": "hybrid", "posted_at": "2026-11-01T10:00:00Z",
         "salary_min": 1000, "salary_max": 2000, "salary_currency": "USD", "salary_text": "USD 1,000-2,000",
         "description": "x" * 5000}
    r.update(kw)
    return lake(r)


def prog(**kw):
    r = {"record_type": "programme", "category": "fellowship", "programme_id": "f1",
         "programme_name": "Test Fellowship", "organizer": "Test Foundation",
         "official_url": "https://test.org/f", "application_url": "https://test.org/apply",
         "deadline": "2027-03-12", "is_live": True, "programme_status": "open",
         "last_checked_at": "2026-11-12T10:00:00+00:00", "levels": ["undergraduate"],
         "funding": "$100,000 stipend", "funding_amount": 100000, "funding_currency": "USD",
         "duration": "12 months", "location": "Berlin, Germany",
         "official_evidence": {"status": {"quote": "Applications open", "url": "https://test.org/s"},
                               "level": {"quote": "Open to undergraduate students.", "url": "https://test.org/f"}}}
    r.update(kw)
    return lake(r)


class RowShapeTest(unittest.TestCase):
    def test_every_output_has_exactly_fields(self):
        rows = [job(), prog(), {"record_type": "hackathon", "hackathon_id": "h"},
                {"record_type": "contribution", "contribution_id": "c"}, {}]
        for r in rows:
            self.assertEqual(tuple(to_standard(r)), FIELDS)
        self.assertEqual(len(FIELDS), 32)

    def test_job(self):
        s = to_standard(job())
        self.assertEqual(s["type"], "job")
        self.assertTrue(s["id"].startswith("job:"))
        self.assertEqual(s["org"], "Acme")
        self.assertEqual(s["status"], "open")
        self.assertEqual(s["posted_at"], "2026-11-01")
        self.assertEqual(s["workplace"], "hybrid")
        self.assertEqual(s["country"], "IN")
        self.assertEqual((s["funding_amount"], s["currency"]), (1000, "USD"))
        self.assertEqual(s["proof"], {"quote": "Software Engineer", "url": job()["url"]})
        self.assertEqual(s["last_checked"], "2026-11-12T08:00:00+00:00")
        self.assertNotIn("x" * 400, repr(s))

    def test_internship(self):
        s = to_standard(job(is_internship=True, enrolled_required=True, level="intern"))
        self.assertEqual((s["type"], s["level"]), ("internship", ["intern", "undergrad"]))

    def test_job_role_facts(self):
        s = to_standard(job(title="Backend Engineer (SDE-1)", location="Bangalore, Karnataka", workplace=None,
                            level="entry"))
        self.assertEqual((s["family"], s["city"], s["workplace"]), ("sde_backend", "Bengaluru", None))
        self.assertEqual(s["level"], ["entry", "early_career"])
        self.assertEqual(s["eligibility"]["level"], ["entry", "early_career"])
        s = to_standard(job(title="Data Analyst", location="Gurgaon, Haryana (Hybrid)", workplace=None))
        self.assertEqual((s["family"], s["city"], s["workplace"]), ("data_analytics", "Gurugram", "hybrid"))
        self.assertEqual(s["level"], [])  # no level word, no board level: unknown

    def test_job_country_from_location_when_bucket_names_none(self):
        # the sweep's bucket names only US / India; any other bucket reads the location (core.roles.country_of)
        s = to_standard(job(location="Plano, TX", location_bucket="global_hiring"))
        self.assertEqual((s["country"], s["city"]), ("US", "Plano"))
        self.assertEqual(to_standard(job(location="Taichung, Taiwan", location_bucket="global_hiring"))["country"], "TW")
        self.assertIsNone(to_standard(job(location="2 Locations", location_bucket="global_hiring"))["country"])
        # the bucket still wins when it names a country
        self.assertEqual(to_standard(job(location="Remote", location_bucket="india_remote"))["country"], "IN")

    def test_job_country_reads_the_location_rule_now_not_a_stale_bucket(self):
        # bucketed US before the Phoenix Aquila fix; the board was not re-read since
        s = to_standard(job(location="Hyderabad - Phoenix Aquila, India", location_bucket="us_located"))
        self.assertEqual((s["country"], s["city"]), ("IN", "Hyderabad"))
        self.assertEqual(to_standard(job(location="Austin, TX", location_bucket="us_located"))["country"], "US")

    def test_workday_multi_location_country_from_its_posting_url(self):
        wd = "https://cisco.wd5.myworkdayjobs.com/Cisco_Careers/job/Bangalore-India/Software-Engineer_R123"
        s = to_standard(job(location="2 Locations", location_bucket="global_hiring", url=wd, platform="workday"))
        self.assertEqual(s["country"], "IN")
        self.assertEqual(s["location"], "2 Locations")  # the stated location is kept as the board wrote it
        us = "https://x.wd1.myworkdayjobs.com/Ext/job/Indiana---Indianapolis/Engineer_R1"
        self.assertNotEqual(to_standard(job(location="3 Locations", location_bucket="global_hiring",
                                            url=us, platform="workday"))["country"], "IN")
        # only a Workday posting URL is read, and only for an "N Locations" location
        gh = "https://boards.greenhouse.io/acme/jobs/Bangalore-India/1"
        self.assertIsNone(to_standard(job(location="2 Locations", location_bucket="global_hiring", url=gh))["country"])

    def test_early_career_never_looser(self):
        # entry from the title alone ("Associate") is a level, not the old early_career tag
        s = to_standard(job(title="Associate Analyst"))
        self.assertEqual(s["level"], ["entry"])
        # the old tag holds only when the seniority agrees: a grade II title is mid
        s = to_standard(job(title="Field Service Technician II", level="entry"))
        self.assertEqual(s["level"], ["mid"])

    def test_programme_has_no_role_facts(self):
        s = to_standard(prog())
        self.assertEqual((s["family"], s["city"]), (None, None))
        self.assertEqual(s["level"], ["undergrad"])

    def test_programme_statuses(self):
        self.assertEqual(to_standard(prog())["status"], "open")
        self.assertEqual(to_standard(prog(programme_status="upcoming"))["status"], "upcoming")
        self.assertEqual(to_standard(prog(is_live=False))["status"], "closed")
        self.assertEqual(to_standard(prog(is_live=False, needs_confirmation=True))["status"], "recheck_due")
        self.assertEqual(to_standard(prog(is_live=False, lifecycle="closed"))["status"], "closed")
        # The stored lifecycle wins when the flags agree (open vs upcoming never disagree) ...
        self.assertEqual(to_standard(prog(lifecycle="upcoming"))["status"], "upcoming")
        # ... and the flags win when they contradict it (no writer produces such a row).
        self.assertEqual(to_standard(prog(lifecycle="closed"))["status"], "open")

    def test_programme_multiple_levels_kept(self):
        s = to_standard(prog(levels=["undergraduate", "graduate", "phd"],
                             eligibility="Open to undergraduate, master's and PhD students."))
        self.assertEqual(s["level"], ["undergrad", "grad"])

    def test_audience_and_experience_columns(self):
        student = to_standard(prog(eligibility="Open to undergraduate students."))
        self.assertEqual((student["audience"], student["experience_required"]), ("student", None))
        quote = "Applicants must have at least five years of professional experience in journalism."
        exp = to_standard(prog(programme_name="Journalism Fellowship", eligibility=quote, levels=[]))
        self.assertEqual(exp["audience"], "experienced")
        self.assertEqual(exp["experience_required"], quote)
        self.assertLessEqual(len(exp["experience_required"]), 300)
        # jobs and open-source contributions are not classified
        for r in (job(), {"record_type": "contribution", "contribution_id": "c"}):
            out = to_standard(r)
            self.assertEqual((out["audience"], out["experience_required"]), (None, None))

    def test_doctorate_statement_keeps_postdoc_level_and_is_ranked_last(self):
        # owner rule 2026-12-20: "must hold a PhD" ranks after student programmes; level=postdoc searches keep it
        quote = "Applicants must hold a PhD in a relevant field."
        s = to_standard(prog(programme_name="Marine Science Fellowship", eligibility=quote, levels=["phd"],
                             official_evidence={}))
        self.assertEqual((s["audience"], s["level"], s["experience_required"]), ("postdoc", ["postdoc"], quote))
        self.assertTrue(audience_rules.ranked_last(s["audience"], s["experience_required"]))
        t = to_standard(prog(programme_name="Postdoctoral Research Fellowship", levels=["postdoctoral"],
                             official_evidence={"experience": {"quote": quote, "url": "https://x.org/e"}}))
        self.assertEqual((t["audience"], t["level"], t["experience_required"]), ("postdoc", ["postdoc"], quote))

    def test_hackathon_is_classified(self):
        h = to_standard({"record_type": "hackathon", "hackathon_id": "h", "title": "Teen Hack",
                         "eligibility": "Open to high school students in grades 9-12."})
        self.assertEqual(h["audience"], "school")
        self.assertIn("high_school", h["level"])

    def test_school_programme_level_is_the_api_school_level(self):
        s = to_standard(prog(programme_name="Pre-Matric Scholarship for Classes 1-10", category="scholarship",
                             levels=[], eligibility="Students of classes 1 to 10."))
        self.assertEqual(s["audience"], "school")
        self.assertEqual(s["level"], ["high_school"])
        self.assertEqual(s["eligibility"]["level"], ["high_school"])

    def test_postdoc_is_its_own_level_not_grad(self):
        self.assertEqual(rowshape._one_level("postdoctoral"), "postdoc")
        self.assertEqual(rowshape._one_level("phd"), "grad")
        s = to_standard(prog(programme_name="Postdoctoral Research Fellowship", levels=["postdoctoral"]))
        self.assertEqual((s["audience"], s["level"]), ("postdoc", ["postdoc"]))
        # a postdoc scheme named only by its title, with a grad level from another source, is not shown as grad
        t = to_standard(prog(programme_name="Postdoctoral Fellowships", levels=["graduate"]))
        self.assertEqual(t["level"], ["postdoc"])
        u = to_standard(prog(programme_name="NSF Ocean Sciences Postdoctoral Research Fellowships",
                             levels=["undergraduate", "postdoc"]))
        self.assertEqual((u["audience"], u["level"]), ("postdoc", ["postdoc"]))
        # a programme for students and postdocs keeps its student levels
        v = to_standard(prog(programme_name="Q-FARM Postdoc and Student Fellowships", levels=["undergraduate", "postdoc"],
                             eligibility="Open to undergraduate students and postdocs."))
        self.assertEqual(v["audience"], "student")
        self.assertIn("undergrad", v["level"])
        # job levels are untouched
        self.assertNotIn("postdoc", to_standard(job())["level"])

    def test_programme_fields(self):
        s = to_standard(prog(last_deadline="2026-03-01", next_cycle_hint="Next cycle expected March"))
        self.assertEqual(s["type"], "fellowship")
        self.assertEqual(s["level"], ["undergrad"])
        self.assertEqual(s["country"], "DE")
        self.assertEqual(s["apply_url"], "https://test.org/apply")
        self.assertEqual(s["proof"], {"quote": "Applications open", "url": "https://test.org/s"})
        self.assertEqual(s["last_deadline"], "2026-03-01")
        self.assertEqual(s["next_cycle"], "Next cycle expected March")
        self.assertEqual(to_standard(prog(category="startup-founder"))["type"], "startup")
        self.assertEqual(to_standard(prog(category="open-source-programmes"))["type"], "open_source")

    def test_hackathon(self):
        s = to_standard({
            "record_type": "hackathon", "hackathon_id": "h1", "title": "Hack It", "organizer": "nill",
            "official_url": "https://hack.example/", "registration_deadline": "2027-01-15T00:00:00Z",
            "is_online": True, "prize_pool_usd": 5000, "status": "open", "is_live": True,
            "official_evidence": {"source": "devpost", "submission_period_dates": "Jul 16 - Jan 15"},
            "last_checked_at": "2026-11-12T15:00:00+00:00"})
        self.assertEqual((s["type"], s["id"]), ("hackathon", "hackathon:h1"))
        self.assertIsNone(s["org"])
        self.assertEqual(s["deadline"], "2027-01-15")
        self.assertEqual(s["workplace"], "remote")
        self.assertEqual((s["funding_amount"], s["currency"]), (5000, "USD"))
        self.assertEqual(s["proof"]["quote"], "Submission period: Jul 16 - Jan 15")

    def test_contribution(self):
        s = to_standard({
            "record_type": "contribution", "contribution_id": "c1", "title": "Fix bug", "repo": "a/b",
            "organizer": "a/b", "official_url": "https://github.com/a/b/issues/1", "language": "Python",
            "created_at": "2022-11-29T10:03:48Z", "mode": "online", "is_live": True,
            "official_evidence": {"title": {"quote": "Fix bug", "url": "https://github.com/a/b/issues/1"}}})
        self.assertEqual((s["type"], s["id"]), ("open_source", "contribution:c1"))
        self.assertEqual(s["skills"], ["Python"])
        self.assertEqual(s["posted_at"], "2022-11-29")
        self.assertEqual(s["proof"]["quote"], "Fix bug")

    def test_aggregator_org_and_logo_null(self):
        s = to_standard(job(company_name="Unstop", logo_url="https://cdn.unstop.com/logo.png"))
        self.assertIsNone(s["org"])
        s = to_standard(prog(organizer="Devpost", logo_url="https://devpost.com/logo.png"))
        self.assertIsNone(s["org"])
        # the aggregator's logo is dropped; the organiser's own site icon stands in
        self.assertEqual(s["logo"], "https://www.google.com/s2/favicons?domain=test.org&sz=128")
        self.assertIsNone(to_standard(job(company_name="LinkedIn", company_display_name="LinkedIn"))["org"])
        self.assertEqual(to_standard(prog(logo_url="https://test.org/logo.png"))["logo"], "https://test.org/logo.png")

    def test_email_and_phone_scrub(self):
        s = to_standard(prog(eligibility="Contact jane.doe@example.com or +1 (415) 555-0100 for details",
                             funding="Email me@x.org"))
        self.assertNotIn("@", repr(s))
        self.assertNotIn("555", repr(s))
        self.assertEqual(s["eligibility"]["other"], "Contact or for details")
        self.assertEqual(s["funding"], "Email")
        self.assertEqual(rowshape.scrub("Deadline 2026-11-12"), "Deadline 2026-11-12")

    def test_dates_normalised(self):
        s = to_standard(prog(deadline="2027-03-12T23:59:00Z", opening_date="2027-01-01", opens_quote_dated=True, last_deadline="March 2026",
                             official_evidence={"deadline": {"quote": "Apply by March 12, 2027", "url": "https://test.org/s"}}))
        self.assertEqual((s["deadline"], s["opens"], s["last_deadline"]), ("2027-03-12", "2027-01-01", None))
        self.assertIsNone(to_standard(prog(deadline="rolling"))["deadline"])

    def test_unknown_is_null(self):
        s = to_standard({})
        self.assertIsNone(s["org"])
        self.assertEqual(s["skills"], [])
        self.assertEqual(s["eligibility"]["countries"], [])
        self.assertEqual(s["eligibility"]["countries_mode"], "unknown")
        self.assertIsNone(s["eligibility"]["countries_proof"])
        self.assertIsNone(s["cost_to_apply"])

    def test_applicant_countries_only(self):
        quote = "Applicants must be U.S. citizens or permanent residents."
        ev = {"eligibility": {"quote": quote, "url": "https://test.org/elig"}}
        e = to_standard(prog(official_evidence=ev))["eligibility"]
        self.assertEqual(list(e), ["countries", "countries_mode", "countries_except", "country_groups",
                                   "countries_proof", "age", "level", "other"])
        self.assertEqual((e["countries"], e["countries_mode"], e["countries_except"], e["country_groups"]),
                         (["US"], "only", [], []))
        self.assertEqual(e["countries_proof"], {"quote": quote, "url": "https://test.org/elig", "kind": "official_quote"})

    def test_applicant_countries_open_and_except(self):
        ev = {"eligibility": {"quote": "You are eligible if you are a citizen of any country outside the United Kingdom",
                              "url": "https://test.org/elig"}}
        e = to_standard(prog(official_evidence=ev))["eligibility"]
        self.assertEqual((e["countries"], e["countries_mode"], e["countries_except"]), ([], "open", ["GB"]))

    def test_applicant_countries_never_from_location(self):
        e = to_standard(prog(location="Boston, USA", region="US", intl_eligible=False))["eligibility"]
        self.assertEqual((e["countries"], e["countries_mode"]), ([], "unknown"))
        self.assertEqual(to_standard(prog(location="Boston, USA"))["country"], "US")

    def test_applicant_countries_programmes_only(self):
        e = to_standard(job(official_evidence={"eligibility": {"quote": "Applicants must be US citizens.",
                                                               "url": "https://acme.com/x"}}))["eligibility"]
        self.assertEqual(e["countries_mode"], "unknown")


def hack(**kw):
    r = {"record_type": "hackathon", "category": "hackathons", "hackathon_id": "h1", "title": "Hack",
         "official_url": "https://example.org/h", "source": "unstop", "organizer": "Some Univ"}
    r.update(kw)
    return r


class HackathonTrustTests(unittest.TestCase):
    def test_unstop_registration_quote(self):
        ev = {"start_regn_dt": "2026-03-04T00:00:00+05:30", "end_regn_dt": "2026-11-30T00:59:00+05:30"}
        p = to_standard(hack(official_evidence=ev))["proof"]
        self.assertEqual(p["quote"], "Registration: 2026-03-04T00:00:00+05:30 \u2013 2026-11-30T00:59:00+05:30")
        self.assertEqual((p["url"], p["kind"]), ("https://example.org/h", "source_fields"))

    def test_devfolio_and_mlh_quotes(self):
        d = to_standard(hack(official_evidence={"starts_at": "A", "reg_ends_at": "B"}))["proof"]
        self.assertEqual(d["quote"], "Starts: A; registration ends: B")
        m = to_standard(hack(official_evidence={"start": "A", "end": "B"}))["proof"]
        self.assertEqual(m["quote"], "Event: A \u2013 B")

    def test_dates_text_preferred_no_kind(self):
        p = to_standard(hack(official_evidence={"submission_period_dates": "Jul 16 - Aug 1, 2026"}))["proof"]
        self.assertEqual(p, {"quote": "Jul 16 - Aug 1, 2026", "url": "https://example.org/h"})

    def test_no_evidence_no_quote(self):
        self.assertIsNone(to_standard(hack())["proof"]["quote"])
        self.assertIsNone(to_standard(hack(official_evidence={"start_regn_dt": "x"}))["proof"]["quote"])

    def test_junk_and_aggregator_org(self):
        for junk in ("nill", "na", "n/a", "-", "Devpost", "MLH"):
            self.assertIsNone(to_standard(hack(organizer=junk))["org"], junk)
        self.assertEqual(to_standard(hack())["org"], "Some Univ")

    def test_organiser_run_host_owner_is_the_organiser(self):
        # MLH's own Global Hack Week page: MLH runs it
        self.assertEqual(to_standard(hack(official_url="https://ghw.mlh.io/", organizer="Major League Hacking"))["org"],
                         "Major League Hacking")
        # a third party's hackathon discovered on MLH's list never shows MLH as organiser
        self.assertIsNone(to_standard(hack(official_url="https://hackx.example.edu/", organizer="MLH"))["org"])
        self.assertIsNone(to_standard(hack(official_url="https://mlh.io/events/x", organizer="MLH"))["org"])


class OrgAndUrlShapeTest(unittest.TestCase):
    def test_programme_on_organiser_run_host_names_its_owner(self):
        r = prog(organizer="Major League Hacking", official_url="https://fellowship.mlh.com/programs/software-engineering",
                 application_url=None)
        self.assertEqual(to_standard(r)["org"], "Major League Hacking")
        r = prog(organizer="Major League Hacking", official_url="https://fellowship.mlh.io/apply", application_url=None)
        self.assertEqual(to_standard(r)["org"], "Major League Hacking")
        # the same seed name on a page that is not MLH's own: no organiser rather than the aggregator
        r = prog(organizer="Major League Hacking", official_url="https://test.org/f")
        self.assertIsNone(to_standard(r)["org"])

    def test_hostname_org_prefers_page_site_name(self):
        r = prog(organizer="soroptimist.org", organiser="Soroptimist International")
        self.assertEqual(to_standard(r)["org"], "Soroptimist International")
        self.assertIsNone(to_standard(prog(organizer="nccu.edu"))["org"])  # nothing better: no organiser, never a host

    def test_login_url_not_picked_when_other_evidence_exists(self):
        r = prog(official_url="https://www.fastlane.nsf.gov/grfp/Login.do", application_url=None)
        r["url"] = "https://www.nsf.gov/grfp"
        s = to_standard(r)
        self.assertEqual(s["url"], "https://www.nsf.gov/grfp")
        self.assertEqual(s["apply_url"], "https://www.nsf.gov/grfp")


class ProgrammeApplyUrlTests(unittest.TestCase):
    def test_pdf_application_url_falls_back_to_the_official_page(self):
        from pipeline import rowshape as rs
        page = "https://www.iisermohali.ac.in/"
        self.assertEqual(rs.programme_apply_url(page + "files/Notification_of_Holidays.pdf", page), page)
        self.assertEqual(rs.programme_apply_url("https://www.sf.gov/x/FCO%20poster.pdf?a=1", page), page)

    def test_pdf_official_page_and_real_apply_links_are_kept(self):
        from pipeline import rowshape as rs
        pdf = "https://www.ugc.ac.in/oldpdf/xplanpdf/JRFscience.pdf"
        self.assertEqual(rs.programme_apply_url(pdf, pdf), pdf)
        self.assertEqual(rs.programme_apply_url("https://x.smapply.io/apply", "https://x.org/p"), "https://x.smapply.io/apply")
        self.assertEqual(rs.programme_apply_url(None, "https://x.org/p"), "https://x.org/p")



if __name__ == "__main__":
    unittest.main()


class DatedOpensTest(unittest.TestCase):
    def test_opens_only_with_dated_quote(self):
        from pipeline.rowshape import _dated_opens
        base = {"opening_date": "2027-01-10"}
        self.assertEqual(_dated_opens(dict(base, opens_quote_dated=True)), "2027-01-10")
        self.assertIsNone(_dated_opens(dict(base, opens_quote_dated=False)))
        self.assertIsNone(_dated_opens(dict(base, official_evidence={"opening_date": {"quote": "General Application Period."}})))
        self.assertEqual(_dated_opens(dict(base, official_evidence={"opening_date": {"quote": "Opens 10 January 2027"}})), "2027-01-10")


class HackathonCountryTests(unittest.TestCase):
    def country(self, **kw):
        return to_standard(hack(**kw))["country"]

    def test_in_person_location_names_the_country(self):
        for loc, want in (("Pasadena, CA", "US"), ("Atlanta, GA", "US"), ("Toronto, Ontario", "CA"),
                          ("Vancouver, BC", "CA"), ("Rajpura, Punjab, India", "IN"), ("Thrissur, Kerala", "IN"),
                          ("Leeds, West Yorkshire", "GB"), ("University of Pennsylvania, Philadelphia", "US")):
            self.assertEqual(self.country(location=loc, is_online=False, mode="in-person"), want, loc)

    def test_stated_source_country_wins(self):
        self.assertEqual(self.country(location="Healey Family Student Center", country="US", mode="in-person"), "US")

    def test_online_event_has_no_country(self):
        self.assertIsNone(self.country(location="Online, India", is_online=True, mode="online"))
        self.assertIsNone(self.country(location="Bengaluru", country="IN", mode="online"))

    def test_unstated_or_ambiguous_place_stays_null(self):
        for loc in (None, "hybrid", "Featheringill Hall", "Columbia University", "Cambridge"):
            self.assertIsNone(self.country(location=loc, mode="in-person"), loc)

    def test_hybrid_event_keeps_its_stated_place(self):
        self.assertEqual(self.country(location="Pune, Maharashtra, India", mode="hybrid"), "IN")


class ProgrammeAmountTests(unittest.TestCase):
    def amount(self, **kw):
        s = to_standard(prog(**kw))
        return s["funding_amount"], s["currency"]

    def test_stated_award_served(self):
        self.assertEqual(self.amount(), (100000, "USD"))
        self.assertEqual(self.amount(category="scholarship", funding="\u20b954,00,000 award",
                                     funding_amount=5400000, funding_currency="INR"), (5400000, "INR"))

    def test_amount_without_funding_text_not_served(self):
        # An amount a later read no longer states (the text was dropped) is not served.
        self.assertEqual(self.amount(category="scholarship", funding=None, funding_amount=None,
                                     funding_currency=None, funding_amount_usd=246), (None, None))
        self.assertEqual(self.amount(funding="not_stated"), (None, None))

    def test_total_quote_not_served_but_text_kept(self):
        ev = {"funding": {"quote": "Amount awarded: $24,405,784", "url": "https://test.org/f"}}
        s = to_standard(prog(category="scholarship", funding="$24,405,784 award", funding_amount=24405784,
                             official_evidence=ev))
        self.assertEqual((s["funding_amount"], s["currency"]), (None, None))
        self.assertEqual(s["funding"], "$24,405,784 award")

    def test_per_person_cap_for_student_types(self):
        big = {"funding": "$30M award per year", "funding_amount": 30000000, "funding_currency": "USD"}
        for category in ("scholarship", "fellowship", "research", "internship"):
            self.assertEqual(self.amount(category=category, **big), (None, None), category)
        self.assertEqual(self.amount(category="fellowship", funding="$800,000 fellowship",
                                     funding_amount=800000), (800000, "USD"))

    def test_grants_and_startup_not_capped(self):
        eic = {"funding": "Up to \u20ac10M funding", "funding_amount": 10000000, "funding_currency": "EUR"}
        self.assertEqual(self.amount(category="grant", **eic), (10000000, "EUR"))
        self.assertEqual(self.amount(category="startup-founder", **eic), (10000000, "EUR"))
