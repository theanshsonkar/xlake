import unittest
from unittest import mock
from datetime import datetime, timezone

from categories.scholarships import scholarships
from core import strong_facts
from pipeline import rowshape

WHEN = datetime(2026, 12, 25, tzinfo=timezone.utc)


def read(body, policy="strong", name="Example Scholarship"):
    seed = {"source_id": "s", "programme_id": "s", "programme_name": name, "organizer": "Example Foundation",
            "official_url": "https://example.org/scholarship", "allowed_path_hints": ["scholarship"],
            "check_cadence": "monthly"}
    if policy:
        seed["fact_policy"] = policy
    html = ("<html><head><title>{0}</title></head><body><h1>{0}</h1>{1}<p>Application deadline: March 1, 2027.</p>"
            "<a href='/scholarship/apply'>Apply now</a></body></html>").format(name, body)
    return scholarships.parse_programme(seed, html, WHEN)[0]


LOOSE = ("<p>Applicants must be graduate students.</p><p>Winners receive a $500 scholarship.</p>"
         "<p>Past winners received a $900 award.</p>")


class StrongPolicyTest(unittest.TestCase):
    def test_loose_sentences_state_nothing(self):
        row = read(LOOSE)
        self.assertNotIn("levels", row)
        self.assertEqual((row["funding"], row["eligibility"]), ("not_stated", "needs_confirmation"))
        self.assertEqual((row["deadline"], row["programme_status"]), ("2027-03-01", "open"))

    def test_full_policy_is_the_default_and_keeps_them(self):
        row = read(LOOSE, policy=None)
        self.assertNotIn("fact_policy", row)
        self.assertEqual(row["levels"], ["graduate"])
        self.assertIs(strong_facts.apply(row), row)

    def test_no_level_is_stated(self):
        for name, body in (("Example Undergraduate Scholarship", ""),
                           ("Example Scholarship", "<p>Educational Status: Graduate student.</p>")):
            row = read(body, name=name)
            self.assertNotIn("levels", row)
            self.assertFalse(rowshape.to_standard(row)["level"])

    def test_an_amount_keeps_its_period(self):
        row = read("<p>A stipend for up to three months of €190 per week is paid.</p>")
        self.assertIn(row["funding"], ("not_stated", "€190 stipend per week"))

    def test_amount_from_a_box_or_the_only_amount(self):
        box = read("<p>Award Amount: $2,000.</p><p>Past winners received a $900 award.</p>")
        self.assertEqual(box["official_evidence"]["funding"]["basis"], "box")
        only = read("<p>Winners receive a $500 scholarship.</p>")
        self.assertEqual(only["official_evidence"]["funding"]["basis"], "only")
        self.assertEqual(rowshape.to_standard(only)["funding_amount"], 500)

    def test_a_stored_fact_without_a_basis_is_dropped(self):
        row = {"fact_policy": "strong", "levels": ["graduate"], "funding": "$5 award", "funding_amount": 5,
               "eligibility": "x", "official_evidence": {"level": {"quote": "q"}}}
        out = strong_facts.apply(row)
        self.assertNotIn("levels", out)
        self.assertNotIn("funding_amount", out)
        self.assertEqual(out["eligibility"], "needs_confirmation")

    def test_eligibility_from_a_list_is_kept(self):
        row = {"fact_policy": "strong", "eligibility": "Be 18.",
               "official_evidence": {"eligibility": {"quote": "Be 18.", "basis": "list"}}}
        self.assertEqual(strong_facts.apply(row)["eligibility"], "Be 18.")

    def test_the_pages_list_of_conditions_states_eligibility(self):
        row = read("<h3>Eligibility</h3><ul><li>Be a resident of Ohio</li>"
                   "<li>Be enrolled as an undergraduate student</li></ul>" + LOOSE)
        self.assertEqual(row["eligibility"], "Be a resident of Ohio; Be enrolled as an undergraduate student")

    def test_prizes_by_place_are_not_one_amount(self):
        row = read("<p>First place receives $25,000, second gets $22,500.</p>"
                   "<p>Each state winner receives a $2,000 scholarship.</p>")
        self.assertEqual(row["funding"], "not_stated")

    def test_a_linked_page_and_a_teams_sum_state_nothing(self):
        row = {"fact_policy": "strong", "official_url": "https://example.org/a", "eligibility": "Be 18.",
               "official_evidence": {"eligibility": {"quote": "Be 18.", "basis": "list", "url": "https://example.org/b"}}}
        self.assertEqual(strong_facts.apply(row)["eligibility"], "needs_confirmation")
        team = read("<p>The first place receives a $30,000 scholarship.</p>"
                    "<p>$30,000 in tuition scholarships divided amongst team members.</p>")
        self.assertEqual(team["funding"], "not_stated")

    def test_a_checked_records_quoted_facts_are_served(self):
        page = "https://example.org/scholarship"
        record = {"programme_id": "s", "programme_name": "Example Scholarship", "organizer": "Example Foundation",
                  "official_url": page, "region": "India", "verified_at": "2026-12-25T00:00:00Z",
                  "recheck_after": "2027-02-01", "funding": "Up to £1,500 per award",
                  "eligibility": "Citizens of India who are studying",
                  "official_evidence": {
                      "funding": {"quote": "The awards are of a maximum of £1,500", "url": "https://example.org/terms"},
                      "eligibility": {"quote": "Candidates must be citizens of India who are studying", "url": page}}}
        for registry in ({}, {"s": {"programme_id": "s"}}):  # a registry's own programme is overlaid once more
            with self.subTest(registry=registry), mock.patch.object(scholarships, "SOURCE_BY_ID", registry):
                row = scholarships.apply_verifications([read(LOOSE)], [record], WHEN)[0]
                served = rowshape.to_standard(row)
                self.assertEqual((served["funding"], served["country"]), ("Up to £1,500 per award", "IN"))
                self.assertIn("Citizens of India", served["eligibility"]["other"])
                self.assertNotIn("levels", strong_facts.apply(row))
        self.assertNotIn("basis", record["official_evidence"]["funding"])

    def test_a_record_fact_without_its_quote_is_dropped(self):
        row = {"fact_policy": "strong", "funding": "$5", "official_evidence": {"funding": {"basis": "record"}}}
        self.assertEqual(strong_facts.apply(row)["funding"], "not_stated")

    def test_an_unknown_policy_is_an_error(self):
        with self.assertRaises(ValueError):
            strong_facts.apply({"fact_policy": "loose"})


if __name__ == "__main__":
    unittest.main()
