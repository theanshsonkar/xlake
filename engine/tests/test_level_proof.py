"""A served level is proven by the programme's own words (core.level_proof): one test per rule."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from core import audience, level_proof as LP, recheck
from pipeline import rowshape


def lv(sentence):
    return sorted(LP.of_sentence(sentence).all, key=LP.ORDER.index)


def row(name="Example Award", eligibility=None, description=None, level_quote=None, **extra):
    evidence = {"level": {"quote": level_quote, "url": "https://example.org"}} if level_quote else {}
    return {"programme_name": name, "eligibility": eligibility, "description": description,
            "official_evidence": evidence, **extra}


def judge(record, stored=(), experience=None):
    return LP.judge(record, record["programme_name"], list(stored), experience)


class Sentences(unittest.TestCase):
    def test_a_bachelors_degree_held_is_graduate_level(self):
        self.assertEqual(lv("Applicants must hold a bachelor's degree."), ["grad"])
        self.assertEqual(lv("Open to students pursuing a bachelor's degree."), ["undergrad"])

    def test_a_doctorate_held_is_postdoc(self):
        self.assertEqual(lv("Fellowships are open to PhD holders and current PhD students."), ["grad", "postdoc"])
        self.assertEqual(lv("Open to current PhD students."), ["grad"])

    def test_years_of_university_study_are_undergraduate(self):
        self.assertEqual(lv("Applicants must have completed two years of university."), ["undergrad"])
        self.assertEqual(lv("Applicants must have completed two years of work."), [])

    def test_class_years(self):
        self.assertEqual(lv("Open to current sophomores in any major."), ["undergrad"])
        self.assertEqual(lv("Open to rising juniors at a high school."), ["high_school"])
        self.assertEqual(lv("Senior researchers may apply."), [])

    def test_masters_and_phd_students(self):
        self.assertEqual(lv("Applicants must be enrolled in a master's programme."), ["grad"])
        self.assertEqual(lv("Open to master's or PhD students."), ["grad"])

    def test_graduates_of_a_university_finished_a_degree(self):
        self.assertEqual(lv("Open to graduates of Indian universities."), ["grad"])
        self.assertNotIn("grad", lv("Open to graduates of a high school in Ohio."))

    def test_a_negated_level_is_not_served(self):
        self.assertEqual(lv("This award is not open to graduate students."), [])
        self.assertEqual(lv("Open to undergraduates, but not to graduate students."), ["undergrad"])

    def test_an_advert_a_list_of_awards_and_a_subset_rule_prove_nothing(self):
        self.assertEqual(lv("M.Sc. programmes online application - apply now."), [])
        self.assertEqual(lv("Fellowships and grants for postdocs and early career chemists."), [])
        self.assertEqual(lv("If you are a high school senior, you must live near campus."), [])
        self.assertEqual(lv("If you are a current undergraduate student, you are welcome to apply."), ["undergrad"])

    def test_an_aspiration_is_not_a_level(self):
        self.assertEqual(lv("Undergraduate students with an interest in pursuing postgraduate studies (M.Sc. or PhD)."),
                         ["undergrad"])

    def test_the_people_an_awardee_teaches_are_not_applicants(self):
        self.assertEqual(lv("Fellows may be asked to give tutoring to master's students."), [])

    def test_a_job_title_is_not_an_applicant(self):
        self.assertEqual(lv("The Associate Dean for Undergraduate Affairs was honoured."), [])


class FoundationPages(unittest.TestCase):
    def levels_of(self, sentence):
        return LP.of_sentence(sentence).all

    def test_words_about_all_awards_prove_nothing(self):
        for text in ("These include scholarships for high school, college, and graduate students pursuing a variety of fields.",
                     "High school seniors, current college students, graduate students, and non-traditional students "
                     "will be using the same application form."):
            self.assertEqual(self.levels_of(text), set(), text)

    def test_a_church_and_a_school_leaver_are_no_graduate_student(self):
        self.assertEqual(self.levels_of("Applicants must be high school seniors who attend an A.M.E. Church."), {"high_school"})
        self.assertEqual(self.levels_of("Applicants must be a graduate of a school in the Mildred District."), set())

    def test_college_students_named_between_two_levels(self):
        self.assertEqual(self.levels_of("Applicants must be graduating high school seniors, current college students, "
                                        "or graduate students."), {"high_school", "undergrad", "grad"})


class Rows(unittest.TestCase):
    def test_a_name_that_states_the_level_is_exact(self):
        got = judge(row("Summer Undergraduate Research Fellowship", "Open to undergraduate and master's students."))
        self.assertEqual((got.state, got.levels), (LP.TITLE, ["undergrad"]))

    def test_a_dual_degree_name_states_no_graduate_level(self):
        self.assertEqual(LP.of_title("MD–PhD Undergraduate Summer Fellowship"), {"undergrad"})
        self.assertEqual(LP.of_title("Bachelor of Photography Scholarship"), {"undergrad"})

    def test_an_early_career_name_takes_the_sentences_levels_too(self):
        got = judge(row("Early Career Fellowship", "Applicants must hold a PhD."))
        self.assertEqual(got.levels, ["postdoc", "early_career"])

    def test_a_class_year_requirement_narrows(self):
        got = judge(row(level_quote="Student Level: Undergraduate and Graduate Students.",
                        eligibility="Must be a freshman enrolled full-time."), ["undergrad", "grad"])
        self.assertEqual(got.levels, ["undergrad"])

    def test_a_passing_level_word_never_adds_to_the_stored_level(self):
        got = judge(row(eligibility="Open to undergraduate students; graduate students help run it."), ["undergrad"])
        self.assertEqual(got.levels, ["undergrad"])

    def test_sentences_correct_an_opposite_stored_level(self):
        got = judge(row(eligibility="Applicants must be enrolled in a master's programme."), ["undergrad"])
        self.assertEqual((got.state, got.levels), (LP.QUOTE, ["grad"]))

    def test_sentences_against_the_description_are_a_conflict(self):
        got = judge(row(eligibility="Students must be PhD students at the partner university.",
                        description="This fellowship supports postdoctoral researchers."), ["postdoc"])
        self.assertEqual((got.state, got.levels), (LP.CONFLICT, []))

    def test_the_description_only_confirms_a_stored_level(self):
        record = row(description="This scholarship supports undergraduate students.")
        self.assertEqual(judge(record, ["undergrad"]).state, LP.CONFIRMED)
        self.assertEqual(judge(record).levels, [])

    def test_a_stored_level_with_no_words_is_blank(self):
        got = judge(row(eligibility="Only citizens may apply."), ["undergrad", "grad"])
        self.assertEqual((got.state, got.levels), (LP.UNPROVEN, []))

    def test_nothing_stored_needs_a_rule_sentence(self):
        self.assertEqual(judge(row(eligibility="We help workplaces develop young professionals.")).state, LP.NONE)
        self.assertEqual(judge(row(eligibility="You must hold at least a bachelor's degree.")).levels, ["grad"])


class Audience(unittest.TestCase):
    def test_school_and_postdoc_need_the_level(self):
        self.assertEqual(LP.audience_kind(audience.SCHOOL, []), audience.UNKNOWN)
        self.assertEqual(LP.audience_kind(audience.POSTDOC, ["grad"]), audience.STUDENT)
        self.assertEqual(LP.audience_kind(audience.POSTDOC, ["postdoc"]), audience.POSTDOC)

    def test_women_needs_a_sentence_about_this_award(self):
        other = {"quote": "Monticello College Foundation Fellowship for Women supports one woman.", "url": "u"}
        record = {"programme_name": "Long-Term Fellowships", "gender": "women", "official_evidence": {"gender": other}}
        self.assertFalse(LP.women_proven(record))
        record["official_evidence"]["gender"]["quote"] = "Applicants must be women."
        self.assertTrue(LP.women_proven(record))

    def test_the_served_row_carries_the_proven_level(self):
        record = {"record_type": "programme", "category": "research", "programme_name": "Example Program",
                  "programme_id": "x", "levels": ["high school"], "official_url": "https://example.org/p",
                  "eligibility": "Applicants must be citizens."}
        served = rowshape.to_standard(record)
        self.assertEqual((served["level"], served["audience"]), ([], audience.UNKNOWN))


class Reader(unittest.TestCase):
    """The reader keeps the sentence that proves the level (``read_page``)."""

    def test_a_sentence_never_overrules_a_plain_name(self):
        text = "The wider goal is to increase the number of applicants and of the students recruited on PhD programmes."
        self.assertEqual(LP.read_page(text, "Example Undergraduate Research Experience"), ([], None))
        self.assertEqual(LP.read_page(text, "Example Research Experience")[0], ["phd"])

    def test_the_best_proving_sentence_is_kept_whole(self):
        text = ("Example Fellowship. Fellows are mentored by PhD researchers. Applicants must have completed two "
                "years of university. Apply by March.")
        self.assertEqual(LP.read_page(text, "Example Fellowship"),
                         (["undergraduate"], "Applicants must have completed two years of university."))

    def test_a_short_item_under_an_eligibility_heading(self):
        self.assertEqual(LP.read_page("Eligibility. Current sophomores in any major. Apply today.", "Example Award"),
                         (["undergraduate"], "Current sophomores in any major."))

    def test_a_list_item_in_lower_case_and_a_degree_initial(self):
        self.assertEqual(LP.read_page("We award scholarships to students who:. are enrolled in an undergraduate or "
                                      "graduate degree;. study business.", "Example Award")[0],
                         ["undergraduate", "graduate"])
        self.assertEqual(LP.read_page("Eligibility. Open to any B.E./B. Tech students of a college.", "Example Award")[1],
                         "Open to any B.E./B. Tech students of a college.")

    def test_one_item_of_an_either_or_list_proves_nothing(self):
        text = "You must be one of the following:. accepted into a graduate program;. a high school senior."
        self.assertEqual(LP.read_page(text, "Example Award"), ([], None))

    def test_past_high_school_and_help_applying_are_not_levels(self):
        self.assertEqual(lv("Applicants must be beyond high school level."), [])
        self.assertEqual(lv("Guidance in the process of applying to PhD programs."), [])
        self.assertEqual(lv("Young pre-/post-doctoral researchers are invited."), ["grad", "postdoc"])
        self.assertEqual(lv("Class: Junior."), ["undergrad"])
        self.assertEqual(lv("Post Graduate Teacher (PGT)."), [])
        self.assertEqual(judge(row(eligibility="Any B. Arch or M.Sc. student may apply."), ["undergrad", "grad"]).levels,
                         ["undergrad", "grad"])

    def test_an_advert_and_another_awards_section_prove_nothing(self):
        self.assertEqual(LP.read_page("M.Sc. online application is open - apply now.", "Example Award"), ([], None))
        html = ("<h2>Jane Roe Scholarship</h2><p>Deadline soon.</p>"
                "<h2>John Doe Scholarship</h2><p>Applicants must be enrolled in a master's programme.</p>")
        text = "Applicants must be enrolled in a master's programme."
        self.assertEqual(LP.read_page(text, "Jane Roe Scholarship", html), ([], None))
        self.assertEqual(LP.read_page(text, "John Doe Scholarship", html)[0], ["graduate"])

    def test_a_level_copied_from_another_read_carries_its_sentence(self):
        from categories import programme_core as core
        quoted = {"quote": "Open to PhD students.", "url": "u"}
        row = {"levels": ["undergraduate"], "official_evidence": {}}
        core._take_level(row, {"levels": ["phd"], "official_evidence": {"level": quoted}})
        self.assertEqual((row["levels"], row["official_evidence"]["level"]), (["phd"], quoted))


class Kept(unittest.TestCase):
    def test_a_read_that_states_no_level_keeps_the_stored_sentence(self):
        from categories.programme_core import merge_programmes
        url, quoted = "https://example.org/p", {"quote": "Open to PhD students.", "url": "https://example.org/p/who"}
        old = {"programme_id": "p", "record_type": "programme", "official_url": url, "programme_status": "open",
               "deadline": "2099-01-01", "levels": ["phd"], "official_evidence": {"level": quoted}}
        new = dict(old, official_evidence={})
        del new["levels"]
        with tempfile.TemporaryDirectory() as td:
            lake, obs = os.path.join(td, "lake.json"), os.path.join(td, "obs.json")
            with open(lake, "w") as fh:
                json.dump([old], fh)
            row = merge_programmes([new], [], lake, obs)[0]
        self.assertEqual((row["levels"], row["official_evidence"]["level"]), (["phd"], quoted))


class Reread(unittest.TestCase):
    """A stored level with no proof is read again once (``core.recheck.level_rereads``)."""

    def rows(self, count, **extra):
        return [dict({"programme_id": "p%d" % i, "record_type": "programme", "source_mechanism": "official_html",
                      "official_url": "https://example.org/%d" % i, "levels": ["undergraduate"], "lifecycle": "open",
                      "deadline": "2027-09-01", "last_checked_at": "2026-12-24T00:00:00+00:00"}, **extra)
                for i in range(count)]

    def test_unproven_rows_are_due_once_and_a_few_per_host(self):
        now = datetime(2026, 12, 25, tzinfo=timezone.utc)
        rows = self.rows(30)
        due = recheck.level_rereads(rows, now)
        self.assertEqual(len(due), recheck.LEVEL_PER_HOST)
        row = next(r for r in rows if r["programme_id"] in due)
        self.assertEqual(recheck.programme_due(row, now, due), (True, recheck.LEVEL_UNPROVEN))
        self.assertFalse(recheck.programme_due(row, now)[0])
        for r in rows:
            r["level_read"] = recheck.LEVEL_READER
        self.assertEqual(recheck.level_rereads(rows, now), set())

    def test_a_proven_hand_verified_or_unread_source_row_is_not_asked(self):
        now = datetime(2026, 12, 25, tzinfo=timezone.utc)
        for extra in ({"eligibility": "Open to undergraduate students."}, {"manually_verified": True},
                      {"source_mechanism": "official_listing"}, {"levels": []}):
            self.assertEqual(recheck.level_rereads(self.rows(2, **extra), now), set(), extra)



class ListItemForms(unittest.TestCase):
    def read(self, text):
        return LP.read_page(text)[0]

    def levels_of(self, sentence):
        return LP.of_sentence(sentence).all

    def test_new_freshman(self):
        self.assertEqual(self.levels_of("Be an incoming freshman."), {"undergrad"})
        self.assertNotIn("undergrad", self.levels_of("Open to incoming high school freshmen."))

    def test_class_level_student(self):
        self.assertEqual(self.levels_of("Candidates must be a junior or senior level student."), {"undergrad"})
        self.assertEqual(self.levels_of("Must be a sophomore, junior, or senior full-time, including but not limited to business."),
                         {"undergrad"})

    def test_in_a_graduate_program(self):
        self.assertIn("grad", self.levels_of("Applicants must be students in a counseling graduate program."))
        self.assertNotIn("grad", self.levels_of("Students are mentored in the lab."))

    def test_indian_degrees_beside_students(self):
        self.assertEqual(self.levels_of("Who can apply: Final year students of B.E., M.Tech and MCA."), {"undergrad", "grad"})
        self.assertEqual(self.levels_of("The course is taught by a B.E. holder."), set())

    def test_item_that_opens_with_the_rule(self):
        self.assertTrue(self.read("Eligibility criteria are listed. Be an incoming freshman. Apply."))

if __name__ == "__main__":
    unittest.main()
