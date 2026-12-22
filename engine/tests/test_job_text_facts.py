"""Facts read from a posting's own text: pay, workplace, required years, and Oracle's detail read."""
import unittest
from unittest import mock

from adapters import boards
from core import jobmeta, roles


class PayTextTest(unittest.TestCase):
    def pay(self, text):
        f = jobmeta.parse_salary_text(text)
        return (f.get("salary_min"), f.get("salary_max"), f.get("salary_interval"))

    def test_one_k_after_the_range_is_both_amounts(self):
        self.assertEqual(self.pay("Salary £35-45k, depending on experience"), (35000, 45000, "year"))

    def test_amounts_the_text_gives_to_something_else_are_no_pay(self):
        self.assertEqual(self.pay("Costs are often $500K-$800K per patient"), (None, None, None))
        self.assertEqual(self.pay("You will own a budget of $100,000 - $300,000"), (None, None, None))

    def test_several_different_ranges_state_none(self):
        self.assertEqual(self.pay("California: $110,000 - $150,000. Washington: $100,000 - $140,000."),
                         (None, None, None))
        self.assertEqual(self.pay("NY $90,000 - $99,000; SF $90,000 - $99,000")[1], 99000)

    def test_a_second_range_without_a_currency_is_still_another_range(self):
        self.assertEqual(self.pay("Annual Salary USD 115,000 - 218,000 in Colorado // 109,000 - 251,500 in Texas"),
                         (None, None, None))

    def test_variable_pay_is_not_the_pay(self):
        for text in ("On target earnings: $156,000 - $222,000", "Annual target compensation: €65,000–€85,000",
                     "Annual bonus of $5,000 - $10,000",
                     "Equity: $100,000 - $200,000", "Salary range (US): $240,000 - $300,000 OTE",
                     "In Canada, the OTE (On-Target Earnings)/Base compensation range for this role is $192,891 - $231,469"):
            self.assertEqual(self.pay(text), (None, None, None), text)

    def test_a_monthly_amount_the_size_of_a_year_is_not_served(self):
        row = {"platform": "teamtailor", "salary_min": 41000, "salary_max": 50000,
               "salary_currency": "EUR", "salary_interval": "month"}
        self.assertIsNone(jobmeta.served_pay(row, "FR"))

    def test_the_period_named_first_counts(self):
        self.assertEqual(self.pay("Pay: €4,300 - 5,300 per month, 40 hour weeks")[2], "month")

    def test_a_bare_dollar_is_marked_from_the_whole_text(self):
        self.assertTrue(jobmeta.parse_salary_text("Range $90,000 - $120,000")["salary_bare_dollar"])
        for text in ("Range $90,000 - $120,000 USD", "All pay is in US dollars. $90,000 - $120,000"):
            self.assertNotIn("salary_bare_dollar", jobmeta.parse_salary_text(text))
        row = {"salary_currency": "USD", "salary_bare_dollar": True, "description": "cut copy"}
        self.assertTrue(jobmeta.bare_dollar(row, "CA"))

    def test_employer_boards_state_pay(self):
        for platform in ("teamtailor", "gem", "breezy"):
            row = {"platform": platform, "salary_min": 40000, "salary_max": 50000,
                   "salary_currency": "EUR", "salary_interval": "year"}
            self.assertIsNotNone(jobmeta.served_pay(row, "FR"))

    def test_pay_stated_after_the_lake_cut_is_read(self):
        text = "Intro. " * 1200 + "The salary range is $90,000 - $120,000 per year."
        data = {"jobs": [{"id": 1, "title": "Engineer", "content": text, "absolute_url": "https://x.example/1"}]}
        with mock.patch.object(boards, "_request", return_value=(200, data, None)):
            p = boards._greenhouse("x").postings[0]
        self.assertEqual(p.meta["salary_max"], 120000)
        self.assertEqual(len(p.description), boards.DESC_LAKE_MAX)


class StatedWorkplaceTest(unittest.TestCase):
    def test_statements(self):
        for text, want in (
                ("This role has been designed as 'Hybrid' with 2 days in the office", "hybrid"),
                ("Workplace type : Hybrid Working", "hybrid"),
                ("This is a full-time, hybrid role in Austin", "hybrid"),
                ("This role requires you to be onsite", "onsite"),
                ("This position is fully remote.", "remote")):
            self.assertEqual(jobmeta.stated_workplace(text), want, text)

    def test_no_statement(self):
        for text in ("This is not a remote or hybrid position", "We build hybrid cloud and remote sensing tools",
                     "We are a remote-first company", "This role is remote or hybrid",
                     "This role is on-site. Remote type: Remote", "Remote Type: No", "", None):
            self.assertIsNone(jobmeta.stated_workplace(text), text)

    def test_distributed_systems_is_not_remote(self):
        md = boards._finish_meta({}, "Engineer, Distributed Systems", None, "Atlanta, GA")
        self.assertNotIn("workplace", md)

    def test_workable_stored_onsite_was_assumed(self):
        row = {"title": "Engineer", "location": "Pune, India", "workplace": "onsite", "platform": "workable"}
        self.assertIsNone(roles.facts(row)["workplace"])
        self.assertEqual(roles.facts(dict(row, platform="lever"))["workplace"], "onsite")


class RequiredYearsTest(unittest.TestCase):
    def level(self, description, title="Data Engineer", **row):
        return roles.row_level(dict(row, title=title, description=description))

    def test_one_band(self):
        self.assertEqual(self.level("2+ years of experience. 3+ years of experience with SQL."), "mid")
        self.assertEqual(self.level("1+ years of experience."), "entry")

    def test_a_part_of_a_requirement_does_not_count_apart(self):
        self.assertEqual(self.level("10+ years of engineering experience, with 3+ years leading teams."), "senior")

    def test_degree_alternatives_are_no_parts(self):
        self.assertEqual(self.level("B.S. with a minimum of 5 years of experience or M.S. with 3 years of experience"),
                         "mid")

    def test_several_grades_say_nothing(self):
        self.assertIsNone(self.level("6+ years of experience, depending on level."))

    def test_wished_years_and_course_lengths_are_no_requirement(self):
        for text in ("Preferred: 8+ years of experience.", "8+ years of experience preferred.",
                     "Preferred qualifications 8+ years of experience.", "A 4 year college degree and relevant experience."):
            self.assertIsNone(self.level(text), text)

    def test_a_wish_beside_a_requirement_is_set_aside(self):
        self.assertEqual(self.level("Minimum 1 year of experience. 3+ years of experience is preferred."), "entry")
        self.assertEqual(self.level("3+ years of experience in analysis, ideally in government."), "mid")
        self.assertEqual(self.level("1+ years of experience in teams (2+ preferred)."), "entry")
        self.assertEqual(self.level("1+ years of experience in web work PREFERRED SKILLS Go"), "entry")
        self.assertIsNone(self.level("5+ years of experience with Go (preferred). 1+ years of experience with LLMs."))

    def test_a_ceiling_or_a_stand_in_for_a_degree_is_no_minimum(self):
        self.assertIsNone(self.level("Up to 5 years of relevant experience."))
        self.assertEqual(self.level("A bachelor's degree; or 4+ years of experience in lieu of a degree. "
                                    "1+ years of experience with web apps."), "entry")

    def test_requirements_that_all_apply_read_as_the_highest(self):
        for text in ("8+ years of experience in data engineering. 3+ years of experience in consulting.",
                     "5+ years of software experience and 2+ years of experience with Go.",
                     "2+ years of experience with React. 5+ years of experience in Java."):
            self.assertEqual(self.level(text), "senior", text)

    def test_alternatives_read_as_the_lowest(self):
        for text in ("Bachelor's degree and 5 years of experience, or Master's degree and 3 years of experience.",
                     "8+ years of experience with a Bachelor's degree; 4+ years of experience with a PhD.",
                     "3+ years of experience in medical service or 5+ years of experience in other industries."):
            self.assertEqual(self.level(text), "mid", text)

    def test_an_unshown_relation_or_a_ladder_says_nothing(self):
        for text in ("Experience: 7 years experience in cloud 3 years experience in federal environments",
                     "5 years of experience in Java or Scala, 2+ years of experience with AWS",
                     "2+ years of experience for level 2. 5+ years of experience for level 3."):
            self.assertIsNone(self.level(text), text)

    def test_a_list_of_skills_is_no_alternative(self):
        self.assertEqual(self.level("8+ years of experience in education, technology, or curriculum work - "
                                    "3+ years of experience working with schools."), "senior")

    def test_years_that_stand_in_for_a_degree_leave_the_relation_open(self):
        self.assertIsNone(self.level("A bachelor's degree or 7 years of experience. 3 years of experience in sales."))
        self.assertEqual(self.level("Degree or equivalent (high school + 8 yrs experience; Assoc.+ 4 yrs experience)"), "mid")

    def test_a_wish_in_brackets_and_levels_of_one_posting(self):
        self.assertEqual(self.level("3+ years of experience with SCADA. 5+ years of experience with Ignition (preferred), "
                                    "including tags."), "mid")
        self.assertIsNone(self.level("Qualifications as a Welder II: 2+ years of experience. "
                                     "Qualifications as a Welder III: 5+ years of experience."))
        self.assertIsNone(self.level("Mid-Level: 4+ years of experience. Senior/ P4: 6+ years of experience."))

    def test_degree_or_not_and_a_bare_list(self):
        self.assertEqual(self.level("Candidates with a degree: minimum 4 years of experience. "
                                    "Candidates without a degree: minimum 11 years of experience."), "mid")
        self.assertEqual(self.level("5-7 years of experience in Windows. Candidates with a bachelor's degree may qualify "
                                    "with 3-5 years of experience."), "mid")
        self.assertIsNone(self.level("9+ years of experience required. 7+ years of experience required. "
                                     "3+ years of experience required."))

    def test_a_degree_named_after_a_dash(self):
        self.assertEqual(self.level("Minimum 6 years' experience in maintenance \u2013 High School. "
                                    "Minimum 4 years' experience in maintenance \u2013 Diploma."), "mid")

    def test_no_degree_is_an_alternative_and_segments_are_a_ladder(self):
        self.assertEqual(self.level("Minimum of 4 years relevant experience. At the minimum 5 years of experience, "
                                    "if does not possess a degree."), "mid")
        self.assertIsNone(self.level("Mid-market typically looks for 2-4 years of experience - "
                                     "Enterprise typically looks for 7+ years of experience"))

    def test_a_long_degree_stand_in_is_no_minimum(self):
        self.assertEqual(self.level("A degree or 6+ years of advanced knowledge acquired through work experience and "
                                    "intellectual instruction in lieu of degree. 3+ years of experience in testing."), "mid")

    def test_entry_left_open_says_nothing(self):
        self.assertIsNone(self.level("5+ years of experience. 1+ years of experience with React."))

    def test_an_age_schooling_or_company_history_is_no_experience(self):
        for text in ("Must be at least 18 years old. Experience helpful.", "Experience welcome. Age: 18 years or older.",
                     "Experience with pallets. Be 16 years of age.", "Experience preferred. 15 years full time education is required.",
                     "Industry experience helps. Minimum of 18 years to apply.",
                     "We have over 60 years in the business and value experience.",
                     "For over 30 years our experience has set us apart.",
                     "With more than 60 years of experience, Acme is the most studied brand.",
                     "Building on more than 30 years of investing experience, Acme grows."):
            self.assertIsNone(self.level(text), text)
            self.assertIsNone(roles.row_level({"title": "Analyst", "description": text, "experience_min": 18,
                                               "stage_resolved": "senior"}), text)

    def test_long_experience_asked_of_the_applicant_still_counts(self):
        for text in ("10+ years of experience in sales.", "With 12 years of experience, you will lead.",
                     "We are looking for over 10 years of experience.", "Engineer with 15+ years of experience."):
            self.assertEqual(self.level(text), "senior", text)

    def test_without_text_the_stored_minimum_stands(self):
        self.assertEqual(self.level(None, experience_min=6), "senior")

    def test_the_title_still_decides_first(self):
        self.assertEqual(self.level("8+ years of experience.", title="Junior Data Engineer"), "entry")


class OracleDetailTest(unittest.TestCase):
    URL = "https://abc.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/42"
    ITEM = {"ExternalDescriptionStr": "<p>Build things.</p>",
            "ExternalQualificationsStr": "<p>3+ years of experience.</p>",
            "requisitionFlexFields": [{"Prompt": "Base Pay/Salary", "Value": "Tampa,FL $77,900.00-$115,000.00"},
                                      {"Prompt": "Division", "Value": "Payments"}]}

    def posting(self):
        return boards.Posting("oracle", "abc.fa.us2.oraclecloud.com|CX_1", "42", "Engineer", "Tampa, FL",
                              self.URL, description="Short summary.")

    def test_detail_reads_text_and_pay_fields(self):
        p = self.posting()
        self.assertTrue(boards.wants_detail(p))
        with mock.patch.object(boards, "_request", return_value=(200, {"items": [self.ITEM]}, None)):
            got = boards.posting_detail(p)
        self.assertEqual((got["salary_min"], got["salary_max"], got["detail_read"]), (77900, 115000, True))
        self.assertIn("3+ years", got["description"])
        self.assertNotIn("Payments", got["description"])

    def test_failed_read_states_nothing(self):
        for answer in ((500, None, "http_500"), (200, {"items": []}, None)):
            with mock.patch.object(boards, "_request", return_value=answer):
                self.assertEqual(boards.posting_detail(self.posting()), {})

    def test_a_stored_detail_replaces_the_listing_summary(self):
        from pipeline import sweep
        p = self.posting()
        sweep.restore_detail(p, {"description": "Full text.", "detail_read": True})
        self.assertEqual(p.description, "Full text.")
        self.assertFalse(boards.wants_detail(p))


if __name__ == "__main__":
    unittest.main()
