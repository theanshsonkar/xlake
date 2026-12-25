import unittest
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

    def test_level_from_the_title_or_a_labelled_field(self):
        self.assertEqual(read("", name="Example Undergraduate Scholarship")["levels"], ["undergraduate"])
        row = read("<p>Educational Status: Graduate student.</p>")
        self.assertEqual(row["levels"], ["graduate"])
        self.assertEqual(rowshape.to_standard(row)["level"], ["grad"])
        self.assertNotIn("levels", read("<p>Our educational status reports mention graduate students.</p>"))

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

    def test_the_pages_list_of_conditions_states_eligibility_and_level(self):
        row = read("<h3>Eligibility</h3><ul><li>Be a resident of Ohio</li>"
                   "<li>Be enrolled as an undergraduate student</li></ul>" + LOOSE)
        self.assertEqual(row["eligibility"], "Be a resident of Ohio; Be enrolled as an undergraduate student")
        self.assertEqual(row["levels"], ["undergraduate"])
        self.assertEqual(rowshape.to_standard(row)["level"], ["undergrad"])

    def test_an_unknown_policy_is_an_error(self):
        with self.assertRaises(ValueError):
            strong_facts.apply({"fact_policy": "loose"})


if __name__ == "__main__":
    unittest.main()
