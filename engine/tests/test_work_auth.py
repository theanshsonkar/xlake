"""What a posting states on the right to work: read from its text, served in our words (offline)."""
import unittest

from core import filters, work_auth
from core.work_auth import NO_SPONSORSHIP, SPONSORSHIP, US_PERSONS, stated
from pipeline import rowshape


class Stated(unittest.TestCase):
    def test_states(self):
        for text, want in (
                ("U.S. citizenship is required.", US_PERSONS),
                ("- Must be a US citizen.", US_PERSONS),
                ("This position is limited to US Persons.", US_PERSONS),
                ("Must have an active Secret clearance.", US_PERSONS),
                ("We will not sponsor applicants for work visas for this position.", NO_SPONSORSHIP),
                ("Authorized to work in the United States without current or future visa sponsorship.", NO_SPONSORSHIP),
                ("Visa sponsorship is available.", SPONSORSHIP),
                ("We sponsor visas.", SPONSORSHIP)):
            self.assertEqual(stated(text), want, text)

    def test_nothing_stated(self):
        for text in (None, "", "Will you now or in the future require visa sponsorship?",
                     "We hire without regard to citizenship or national origin.",
                     "U.S. citizenship preferred.",
                     "Must be a U.S. citizen, permanent resident, or otherwise authorized to work in the U.S.",
                     "You will work with the conference sponsorship team.",
                     "We may sponsor visas for certain roles."):
            self.assertIsNone(stated(text), text)

    def test_together(self):
        self.assertEqual(stated("Must be a US citizen.\nWe do not offer visa sponsorship."), US_PERSONS)
        self.assertIsNone(stated("Visa sponsorship is available.\nWe do not sponsor visas for interns."))

    def test_the_bare_fact_kept_for_unstored_texts_reads_back(self):
        for state, fact in work_auth.FACT.items():
            self.assertEqual(stated(fact), state)
        self.assertEqual(filters.experience_facts("Great team. We sponsor visas."), "Visa sponsorship is available.")


class Served(unittest.TestCase):
    def served(self, text, kind="job"):
        return rowshape._eligibility({"description": text}, ["entry"], kind)

    def test_us_persons_is_a_country_rule_and_the_text_is_never_copied(self):
        got = self.served("Acme needs you. Must be a US citizen.")
        self.assertEqual((got["countries_mode"], got["countries"]), ("only", ["US"]))
        self.assertEqual(got["other"], work_auth.STATEMENT[US_PERSONS])

    def test_other_states_leave_the_country_open_question(self):
        got = self.served("Visa sponsorship is available.")
        self.assertEqual((got["countries_mode"], got["other"]), ("unknown", work_auth.STATEMENT[SPONSORSHIP]))
        self.assertIsNone(self.served("Build things.")["other"])


if __name__ == "__main__":
    unittest.main()
