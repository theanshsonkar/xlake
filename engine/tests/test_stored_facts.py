"""Stored programme facts re-judged at finalize, and the rules behind them (offline)."""
import unittest

from categories import programme_enrich as enrich
from categories import stored_facts
from core import audience, levels
from core.applicant_countries import classify_quote

URL = "https://example.org/award"
BEIT = "Applicants should hold an Honours degree (First or Upper Second Class or equivalent) at undergraduate level."


def row(eligibility, level_quote=None, name="Example Award", **extra):
    evidence = {"eligibility": {"quote": eligibility, "url": URL}}
    if level_quote:
        evidence["level"] = {"quote": level_quote, "url": URL}
    return dict({"programme_id": "p", "programme_name": name, "organizer": "Example Trust", "eligibility": eligibility,
                 "official_evidence": evidence}, **extra)


def changed(counts):
    return {k: v for k, v in counts.items() if v}


class ShutOut(unittest.TestCase):
    def check(self, quote, mode, countries=(), excepted=()):
        got = classify_quote(quote)
        self.assertEqual(got and (got["mode"], got["countries"], got["except"]),
                         mode and (mode, list(countries), list(excepted)), quote)

    def test_named_people_who_may_not_apply_are_not_the_only_ones_who_may(self):
        self.check("Please note that Japanese citizens are not eligible to apply.", "open", excepted=["JP"])
        self.check("Australian citizens and permanent residents and New Zealand citizens are not eligible.", "open",
                   excepted=["AU", "NZ"])
        self.check("A student who is a citizen or permanent resident of the United States or Canada is not eligible.",
                   "open", excepted=["US", "CA"])

    def test_part_of_a_group_or_another_benefit_states_nothing(self):
        self.check("Canadian citizens with dual citizenship (Canada and another country) are not eligible.", None)
        self.check("Australian permanent residents and New Zealand citizens are not eligible to defer their fees.", None)

    def test_a_restriction_stays_one(self):
        self.check("Non-US citizens are not eligible.", "only", ["US"])
        self.check("US citizen or Permanent resident (F1 visa students are not eligible).", "only", ["US"])
        self.check("You are ineligible to apply because you must be a US citizen or permanent resident.", "only", ["US"])

    def test_either_side_of_a_citizenship_is_open(self):
        self.check("Both US and non-US citizens are eligible to apply.", "open")
        self.check("You don't need to be a U.S. citizen.", "open")


class Levels(unittest.TestCase):
    def test_a_degree_already_held_is_not_the_applicants_level(self):
        self.assertEqual(levels.named(BEIT), [])
        self.assertTrue(levels.needs_first_degree(BEIT))
        self.assertEqual(levels.named("Preference is given to applicants with a Distinction or Merit (Upper Second Class) in their undergraduate Honours degree."), [])
        self.assertFalse(levels.needs_first_degree("Applicants must not have received their bachelor's degree."))
        self.assertEqual(levels.named("Open to undergraduate students."), ["undergraduate"])

    def test_stored_level(self):
        r = row(BEIT, levels=["undergraduate"], summary="Old for undergraduates.")
        self.assertEqual(changed(stored_facts.rejudge([r])), {"levels_dropped": 1, "summaries": 1})
        self.assertNotIn("levels", r)
        self.assertNotIn("undergraduates", r["summary"])

    def test_a_page_or_name_that_speaks_to_undergraduates_keeps_the_level(self):
        held = "Applicants must have completed a Bachelor degree."
        for r in (row(held, "For students commencing their first year of undergraduate study.", levels=["undergraduate"]),
                  row(held, name="Undergraduate Research Award", levels=["undergraduate"])):
            stored_facts.rejudge([r])
            self.assertEqual(r["levels"], ["undergraduate"])


class SummaryAccess(unittest.TestCase):
    def test_the_claim_follows_the_official_sentence_not_the_flag(self):
        r = row("Both US and non-US citizens are eligible to apply.", intl_eligible=False,
                summary="Example Award. Open to citizens/residents only.")
        stored_facts.rejudge([r])
        self.assertIn(enrich.INTERNATIONAL, r["summary"].lower())
        self.assertIsNone(enrich.stated_access(row("All majors may apply.", intl_eligible=False)))
        self.assertEqual(enrich.stated_access(row("Applicants must be U.S. citizens.")), enrich.CITIZENS_ONLY)

    def test_a_supported_claim_is_left_alone(self):
        r = row("Applicants must be U.S. citizens.", summary="Hand text. Open to citizens/residents only.")
        self.assertEqual(changed(stored_facts.rejudge([r])), {})


class Guideline(unittest.TestCase):
    def test_experience_that_only_helps_is_not_required(self):
        self.assertIsNone(audience.experience_requirement(
            ["As a guideline, at least three years of professional experience can significantly strengthen your application."]))


class Dropped(unittest.TestCase):
    def test_facts_of_another_programmes_page_are_no_longer_stated(self):
        r = row("Researchers with a proof of concept.", name="ERC Plus Grant", funding="EUR 150,000", funding_amount=150000,
                funding_currency="EUR", source_mechanism="official_html", official_url="https://erc.europa.eu/apply-grant/erc-plus-grant")
        for key in ("eligibility", "funding"):
            r["official_evidence"][key] = {"quote": "Up to EUR 150,000.", "url": "https://erc.europa.eu/apply-grant/proof-concept"}
        self.assertEqual(changed(stored_facts.rejudge([r]))["other_programme"], 2)
        self.assertEqual((r["eligibility"], r["funding"]), ("needs_confirmation", "not_stated"))
        self.assertNotIn("funding_amount", r)

    def test_women_only_needs_the_name_or_a_sentence(self):
        menu = row("Open to all students.", gender="women")
        named = row("Open to students.", name="Puttick Scholarship for Women in IT", gender="women")
        stated = row("The award is open only to women enrolled in engineering.", gender="women")
        stored_facts.rejudge([menu, named, stated])
        self.assertEqual([r.get("gender") for r in (menu, named, stated)], [None, "women", "women"])

    def test_a_bare_dollar_is_the_countrys_own(self):
        r = row("Students.", funding="$10,000 per year", funding_amount=10000, funding_currency="USD",
                official_url="https://www.flinders.edu.au/scholarships/x")
        us = dict(r, funding="US$10,000 per year")
        stored_facts.rejudge([r, us])
        self.assertEqual((r["funding_currency"], us["funding_currency"]), ("AUD", "USD"))


class Gender(unittest.TestCase):
    def test_a_limit_is_read_and_a_mention_is_not(self):
        for text in ("This scholarship is open only to women.", "Applicants must be female.", "A scholarship for women in computing."):
            self.assertTrue(enrich.gender_quote(text), text)
        for text in ("Women in Science", "We encourage women scientists to apply.", "Open to men and women."):
            self.assertIsNone(enrich.gender_quote(text), text)


class Domestic(unittest.TestCase):
    def test_domestic_students_of_a_national_university(self):
        for text in ("Applicants must be domestic students.", "Student type. Domestic students."):
            self.assertEqual(classify_quote(text, "https://www.sydney.edu.au/x")["countries"], ["AU", "NZ"])
            self.assertIsNone(classify_quote(text, "https://example.org/x"))
        self.assertNotEqual((classify_quote("Open to domestic and international students.", "https://www.sydney.edu.au/x")
                             or {}).get("mode"), "only")
        self.assertIsNone(classify_quote("Open to all nationalities but must be living in Thailand."))


if __name__ == "__main__":
    unittest.main()
