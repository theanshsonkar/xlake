"""core.applicant_countries: who may apply by citizenship/residence, from official quotes."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import applicant_countries as ac  # noqa: E402
from core.applicant_countries import applicant_countries, classify_quote  # noqa: E402

URL = "https://example.org/eligibility"


def row(quote=None, key="eligibility", **kw):
    r = {"record_type": "programme", "programme_name": "Test Programme", "official_url": "https://example.org/",
         "official_evidence": {key: {"quote": quote, "url": URL}} if quote else {}}
    r.update(kw)
    return r


class OnlyTests(unittest.TestCase):
    def assertOnly(self, quote, countries, groups=()):
        v = classify_quote(quote)
        self.assertIsNotNone(v, quote)
        self.assertEqual((v["mode"], v["countries"], v["groups"]), ("only", list(countries), list(groups)), quote)

    def test_us_citizens_or_permanent_residents(self):
        self.assertOnly("Applicants must be U.S. citizens or permanent residents (green card holders).", ["US"])
        self.assertOnly("Only U.S. Citizens and Permanent Residents are eligible to apply.", ["US"])
        self.assertOnly("Students must be a citizen or a permanent resident of the United States to be eligible.", ["US"])
        self.assertOnly("Must be United States (US) citizens or residents.", ["US"])

    def test_indian_nationals(self):
        self.assertOnly("Applicant must be an Indian national, residing in India", ["IN"])
        self.assertOnly("The fellowship is open to Indian citizens only.", ["IN"])
        self.assertOnly("The applicant must be an Indian passport holder who is resident in India.", ["IN"])
        self.assertOnly("The program is open to Indians who have completed their undergraduate studies.", ["IN"])

    def test_list_of_countries(self):
        self.assertOnly("Candidates must be citizens of the United States, the United Kingdom, France, Germany, Canada, or Sweden.",
                        ["US", "GB", "FR", "DE", "CA", "SE"])
        self.assertOnly("The candidate must be an Indian citizen, a citizen of Nepal/Bhutan, an Overseas Citizen of India (OCI) or NRI.",
                        ["IN", "NP", "BT"])

    def test_list_item_without_verb(self):
        self.assertOnly("U.S. citizen or U.S. permanent resident (includes DACA participants).", ["US"])
        self.assertOnly("Be citizens or permanent residents of the United States or Canada.", ["US", "CA"])

    def test_state_residence_is_its_country(self):
        self.assertOnly("Awarded to undergraduate students who are legal residents of Washington state.", ["US"])
        self.assertOnly("Students must hold a domicile of Karnataka to be eligible.", ["IN"])

    def test_named_groups_are_not_expanded(self):
        self.assertOnly("Open to citizens of Commonwealth countries.", [], ["COMMONWEALTH"])
        self.assertOnly("Applicants must be EU citizens.", [], ["EU"])
        self.assertOnly("Students who are citizens of an African country, no matter where they live, are eligible.", [], ["AFRICA"])
        self.assertOnly("The programme is open to citizens of certain developing countries.", [], ["LMIC"])

    def test_refusing_outsiders_is_a_restriction(self):
        self.assertOnly("Non-U.S. citizens are not eligible.", ["US"])
        self.assertOnly("International students are not eligible; applicants must be US citizens.", ["US"])


class OpenTests(unittest.TestCase):
    def assertOpen(self, quote, excepted=()):
        v = classify_quote(quote)
        self.assertIsNotNone(v, quote)
        self.assertEqual((v["mode"], v["except"], v["countries"]), ("open", list(excepted), []), quote)

    def test_open_to_all_nationalities(self):
        self.assertOpen("The fellowship is open to applicants of all nationalities.")
        self.assertOpen("Individuals of all ages irrespective of nationality are eligible to apply.")
        self.assertOpen("Students from all over the world are welcome.")

    def test_international_students_are_eligible(self):
        self.assertOpen("International students are eligible to apply.")
        self.assertOpen("The Robertson Scholars Leadership Program welcomes applications from international students.")
        self.assertOpen("The scholarship is open to U.S. citizens and international students.")
        self.assertOpen("Both U.S. citizens and non-U.S. citizens are eligible to apply.")

    def test_any_country_except(self):
        self.assertOpen("You can apply if you are: a citizen of any country outside the United Kingdom", ["GB"])
        self.assertOpen("Students from any country except India and Pakistan may apply.", ["IN", "PK"])
        self.assertOpen("Students from any country except those under sanctions may apply.")
        self.assertOpen("Applicants must be a non-US citizen.", ["US"])


class NeitherTests(unittest.TestCase):
    def test_location_is_not_eligibility(self):
        self.assertIsNone(classify_quote("This is a US-based programme for early-career researchers."))
        self.assertIsNone(classify_quote("The fellowship takes place in Berlin, Germany."))

    def test_enrolment_is_not_citizenship(self):
        self.assertIsNone(classify_quote("Students must be enrolled full-time at a U.S. college to be eligible."))
        self.assertIsNone(classify_quote("Open to students enrolled at UK or European universities."))

    def test_rules_for_mentors_and_hosts(self):
        self.assertIsNone(classify_quote("Mentors must be U.S. citizens."))
        self.assertIsNone(classify_quote("The faculty supervisor must be a Canadian citizen or permanent resident."))

    def test_non_citizens_discussed_without_refusal(self):
        self.assertIsNone(classify_quote("Applicants who are not US citizens or permanent residents must work remotely."))

    def test_second_door_is_not_the_rule(self):
        self.assertIsNone(classify_quote("Non-NYU students who are U.S. citizens or permanent residents are also eligible to apply."))

    def test_an_invitation_is_not_a_restriction(self):
        self.assertIsNone(classify_quote(
            "We also expressly invite applications from residents and nationals of the United States of any "
            "gender who are Black/African American, Hispanic/Latinx, Native American/American Indian, Alaska "
            "Native, Native Hawaiian, or Pacific Islander."))
        self.assertIsNone(classify_quote("Students who are Indian nationals are encouraged to apply."))
        # ... unless the sentence also restricts.
        self.assertEqual(classify_quote("We welcome applications from U.S. citizens only.")["countries"], ["US"])

    def test_questions_and_vague_world_words(self):
        self.assertIsNone(classify_quote("Are international students eligible for funding?"))
        self.assertIsNone(classify_quote("We've earned a worldwide reputation for innovation."))
        self.assertIsNone(classify_quote("Join outstanding people from around the world to study at Oxford."))
        self.assertIsNone(classify_quote("At some of our partner schools, international students are eligible."))
        self.assertIsNone(classify_quote("Not open to international students."))

    def test_tribal_citizenship_and_us_commonwealth(self):
        self.assertIsNone(classify_quote(
            "Applicants must be an enrolled citizen of a federally-recognized American Indian tribe."))
        self.assertEqual(classify_quote("Applicants must be residents of the Commonwealth of Massachusetts.")["countries"], ["US"])

    def test_no_frame_no_verdict(self):
        self.assertIsNone(classify_quote("Our goal is to increase the number of American citizens with graduate degrees."))
        self.assertIsNone(classify_quote(""))
        self.assertIsNone(classify_quote(None))


class RowVerdictTests(unittest.TestCase):
    def test_only_carries_its_quote(self):
        v = applicant_countries(row("Applicants must be U.S. citizens or permanent residents."))
        self.assertEqual((v["mode"], v["countries"]), ("only", ["US"]))
        self.assertEqual(v["evidence"], {"quote": "Applicants must be U.S. citizens or permanent residents.",
                                         "url": URL, "kind": "official_quote"})

    def test_open_from_international_eligibility_quote(self):
        v = applicant_countries(row("International students are eligible to apply.", key="international_eligibility"))
        self.assertEqual((v["mode"], v["countries"]), ("open", []))

    def test_flags_without_a_quote_decide_nothing(self):
        for flags in ({"intl_eligible": True, "international_eligibility": "confirmed"},
                      {"intl_eligible": False}, {"region": "US", "location": "Boston, USA"}):
            self.assertEqual(applicant_countries(row(**flags)), ac.UNKNOWN, flags)

    def test_confirmed_flag_with_a_vague_quote_is_unknown(self):
        v = applicant_countries(row("administered by the Institute of International Education since 2001.",
                                    key="international_eligibility", international_eligibility="confirmed"))
        self.assertEqual(v["mode"], "unknown")

    def test_contradicting_quotes_are_unknown(self):
        r = row("Applicants must be US citizens.")
        r["official_evidence"]["international_eligibility"] = {
            "quote": "The fellowship is open to international students.", "url": URL}
        self.assertEqual(applicant_countries(r), ac.UNKNOWN)

    def test_aggregator_quotes_are_not_evidence(self):
        r = row("Applicants must be US citizens.")
        r["official_evidence"]["eligibility"]["url"] = "https://unstop.com/p/x"
        self.assertEqual(applicant_countries(r)["mode"], "unknown")

    def test_quotes_over_the_limit_are_not_evidence(self):
        self.assertEqual(applicant_countries(row("Applicants must be US citizens. " + "x" * 300))["mode"], "unknown")

    def test_only_quotes_union(self):
        r = row("Applicants must be Indian nationals.")
        r["official_evidence"]["requirements"] = {"quote": "Citizens of Nepal must also be residents of Nepal.", "url": URL}
        self.assertEqual(applicant_countries(r)["countries"], ["IN", "NP"])

    def test_official_title_counts_when_no_quote_decides(self):
        r = row(programme_name="Fulbright-Nehru Fellowships for Indian Citizens")
        r["official_evidence"]["programme_name"] = {"quote": "Fulbright-Nehru Fellowships for Indian Citizens", "url": URL}
        v = applicant_countries(r)
        self.assertEqual((v["mode"], v["countries"], v["evidence"]["kind"]), ("only", ["IN"], "official_title"))

    def test_seed_title_of_official_source_row(self):
        v = applicant_countries(row(programme_name="DAAD Study Scholarships for US Applicants",
                                    source_confirmation="official_source"))
        self.assertEqual((v["mode"], v["countries"], v["evidence"]["kind"]), ("only", ["US"], "programme_name"))
        self.assertEqual(applicant_countries(row(programme_name="DAAD Study Scholarships for US Applicants"))["mode"],
                         "unknown")

    def test_quote_beats_title(self):
        r = row("The scholarship is open to applicants of all nationalities.",
                programme_name="Scholarships for Indian Students", source_confirmation="official_source")
        self.assertEqual(applicant_countries(r)["mode"], "open")

    def test_title_naming_a_place_only_is_not_a_restriction(self):
        v = applicant_countries(row(programme_name="Research Fellowships in Germany", source_confirmation="official_source"))
        self.assertEqual(v["mode"], "unknown")


class MatchesTests(unittest.TestCase):
    def test_semantics(self):
        only_us = {"mode": "only", "countries": ["US"], "groups": [], "except": []}
        only_group = {"mode": "only", "countries": ["IN"], "groups": ["COMMONWEALTH"], "except": []}
        open_but_gb = {"mode": "open", "countries": [], "groups": [], "except": ["GB"]}
        self.assertTrue(ac.matches(only_us, "us"))
        self.assertFalse(ac.matches(only_us, "IN"))
        self.assertTrue(ac.matches(only_group, "IN"))
        self.assertIsNone(ac.matches(only_group, "KE"))
        self.assertTrue(ac.matches(open_but_gb, "IN"))
        self.assertFalse(ac.matches(open_but_gb, "GB"))
        self.assertIsNone(ac.matches(ac.UNKNOWN, "IN"))


if __name__ == "__main__":
    unittest.main()
