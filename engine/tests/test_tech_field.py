"""core.tech_field: the one tech rule for programme rows (serving default order), and its projections."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import seed_filters, tech_field  # noqa: E402
from core.tech_field import row_tech, tech_evidence  # noqa: E402
from categories import hub_seeds  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402


def tech(*args, **kw):
    return tech_evidence(*args, **kw)[0]


class KeywordHomeTest(unittest.TestCase):
    def test_one_list_reexported(self):
        self.assertIs(hub_seeds.TECH_RELEVANCE_KEYWORDS, seed_filters.TECH_RELEVANCE_KEYWORDS)

    def test_generic_words_are_not_terms(self):
        for word in ("research", "data", "technology", "tech", "digital", "security", "stem", "ai"):
            self.assertNotIn(word, tech_field.TECH_TERMS)


class NotTechFieldTest(unittest.TestCase):
    def test_the_study_of_technology_is_not_tech(self):
        for name in ("Science, Technology, and Society Scholarships", "Technology and Society Award",
                     "Science and Technology Studies Fellowship"):
            self.assertFalse(tech_field.tech_evidence(name)[0], name)
        self.assertTrue(tech_field.tech_evidence("Science and Technology Scholarship")[0])


class NameTest(unittest.TestCase):
    def test_tech_names(self):
        for name in ("Google PhD Fellowship in Machine Learning", "Women in Engineering Scholarship",
                     "Computer Science Summer Research Program", "Duluth Mathematics REU",
                     "Scholarships for Women in STEM", "AI Grant", "Women in Tech Scholarship",
                     "Developer Student Clubs", "Physics Summer School", "Cybersecurity Scholarship for Service",
                     "Data Science for Social Good", "MLH Fellowship", "NVIDIA Graduate Fellowship",
                     "Science and Engineering Research Board Core Grant", "Software Engineering Internship Programme"):
            self.assertTrue(tech(name), name)

    def test_non_tech_names(self):
        for name in ("National Press Club Scholarships", "Coca-Cola Scholars Program", "Coro Fellows in Public Affairs",
                     "Herbert Scoville Jr. Peace Fellowship", "Rhodes Scholarship", "Grants to Artists",
                     "Summer Research Program", "Science Fellowship", "Faculty of Science Award",
                     "Data Protection Scholarship", "National Security Fellowship", "Digital Journalism Award"):
            self.assertFalse(tech(name), name)

    def test_lower_case_ai_and_stem_are_not_words(self):
        self.assertFalse(tech("Te Ao Mārama ai Scholarship"))
        self.assertFalse(tech("Plant stem cell award"))
        self.assertTrue(tech("STEM Scholars"))

    def test_reason_names_the_word(self):
        self.assertEqual(tech_evidence("Robotics Fellowship"), (True, "name:robotics"))
        self.assertEqual(tech_evidence("Rhodes Scholarship"), (False, "none"))


class CategoryTest(unittest.TestCase):
    def test_hackathons_and_open_source_are_tech(self):
        self.assertEqual(tech_evidence("Spring Jam", category="hackathon"), (True, "category"))
        self.assertTrue(tech("Season of Docs", category="open_source"))

    def test_other_categories_need_evidence(self):
        self.assertFalse(tech("Founders Programme", category="startup"))


class OrganiserTest(unittest.TestCase):
    def test_tech_organiser(self):
        self.assertEqual(tech_evidence("Generation Scholarship", "Google"), (True, "org:google"))
        self.assertTrue(tech("Graduate Fellowship", "IEEE Computer Society"))
        self.assertTrue(tech("Scholars Programme", "Society of Women Engineers"))

    def test_institution_names_are_not_evidence(self):
        for org in ("Indian Institute of Technology Bombay", "Indian Institute of Science", "Nanyang Technological University",
                    "Tata Institute of Fundamental Research", "Weizmann Institute of Science"):
            self.assertFalse(tech("Summer Research Programme", org), org)

    def test_organiser_naming_other_fields(self):
        self.assertFalse(tech("Ford Foundation Fellowship", "National Academies of Sciences, Engineering, and Medicine"))


class TextTest(unittest.TestCase):
    def test_text_word_counts(self):
        self.assertEqual(tech_evidence("Smith Scholarship", text="For students majoring in computer science."),
                         (True, "text:computer science"))
        self.assertTrue(tech("Smith Award", text="Open to women pursuing STEM degrees."))

    def test_text_generic_science_is_not_evidence(self):
        self.assertFalse(tech("Smith Award", text="For students in the Faculty of Science."))
        self.assertFalse(tech("Smith Award", text="Supports research and development in the region."))

    def test_any_field_text(self):
        self.assertEqual(tech_evidence("Merit Award", text="Open to students of any discipline, e.g. engineering."),
                         (False, "text_any_field"))

    def test_general_award_listing_many_fields(self):
        self.assertEqual(tech_evidence("Merit Award", text="Students of engineering, nursing, business or law."),
                         (False, "text_general"))
        self.assertTrue(tech("Merit Award", text="Students of engineering or business."))


class TechOkTest(unittest.TestCase):
    def test_weak_name_word_confirmed_by_seed_gate(self):
        self.assertFalse(tech("Digital Futures Award"))
        self.assertEqual(tech_evidence("Digital Futures Award", tech_ok=True), (True, "tech_ok:digital"))

    def test_seed_gate_alone_is_not_evidence(self):
        self.assertFalse(tech("Rhodes Scholarship", tech_ok=True))
        self.assertFalse(tech("Summer Research Programme", tech_ok=True))


class RowTest(unittest.TestCase):
    def test_row_fields(self):
        self.assertTrue(row_tech({"record_type": "programme", "programme_name": "Smith Scholarship",
                                  "eligibility": "Open to undergraduates in electrical engineering"}))
        self.assertTrue(row_tech({"record_type": "programme", "title": "Award", "tech_ok": True,
                                  "programme_name": "Cloud Credits"}))
        self.assertTrue(row_tech({"record_type": "hackathon", "title": "Spring Jam"}))
        self.assertTrue(row_tech({"record_type": "programme", "category": "open_source", "title": "Season of X"}))
        self.assertFalse(row_tech({"record_type": "programme", "title": "Rhodes Scholarship",
                                   "summary": "A postgraduate award at Oxford."}))

    def test_standard_row_used(self):
        self.assertTrue(row_tech({"title": "x"}, {"title": "Robotics Fellowship", "org": "", "type": "fellowship"}))


class ProjectionTest(unittest.TestCase):
    def test_tech_column_on_programme_and_hackathon_rows_only(self):
        self.assertEqual(ex.tech_of({"record_type": "programme", "title": "Robotics Fellowship"}, {}), 1)
        self.assertEqual(ex.tech_of({"record_type": "programme", "title": "Rhodes Scholarship"}, {}), 0)
        self.assertEqual(ex.tech_of({"record_type": "hackathon", "title": "Jam"}, {}), 1)
        self.assertIsNone(ex.tech_of({"title": "Software Engineer"}, {}))  # a job posting
        self.assertIsNone(ex.tech_of({"record_type": "contribution", "title": "Fix a bug"}, {}))

    def test_added_integer_column(self):
        self.assertIn("tech", ex.ADDED_COLUMNS)
        self.assertEqual(ex.ADDED_COLUMN_TYPES["tech"], "INTEGER")
        self.assertIn("tech INTEGER", ex.TABLE_SCHEMA)

    def test_add_columns_uses_the_type(self):
        from pipeline import sync_d1

        class Client:
            def __init__(self):
                self.sql = []

            def query(self, title, sql, params=None):
                self.sql.append(sql)
                return [[]]

        c = Client()
        sync_d1.add_columns(c, "xlake-test")
        self.assertIn("ALTER TABLE opportunities ADD COLUMN tech INTEGER;", c.sql)
        self.assertIn("ALTER TABLE opportunities ADD COLUMN topics TEXT;", c.sql)

    def test_hash_unchanged_for_rows_without_tech(self):
        from pipeline import sync_d1
        rec = {c: None for c in ex.COLUMNS}
        rec.update(id="job:1", type="job", title="t")
        before = dict(rec)
        before.pop("tech")
        self.assertEqual(sync_d1.rec_hash(rec), sync_d1.rec_hash(before))
        self.assertNotEqual(sync_d1.rec_hash(dict(rec, tech=0)), sync_d1.rec_hash(rec))

    def test_report_line_shows_tech_share(self):
        from collections import Counter
        lines = ex.format_report({"scholarships": Counter(served=4, served_tech=1, served_official_over_aggregator=0)})
        self.assertIn("served=4 tech=1 (25%)", lines[0])


class OrderSpecTest(unittest.TestCase):
    def test_default_region_order(self):
        # Mirrored in xlake-frontend (mcp/src/order.ts, worker/lib/order.ts): change all three together.
        self.assertEqual(tech_field.DEFAULT_REGION_ORDER, ("US", None, "IN"))


if __name__ == "__main__":
    unittest.main()
