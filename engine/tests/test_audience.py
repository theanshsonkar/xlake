"""core.audience: one explicit audience kind per programme, shared by serving and discovery."""
import unittest

from core import audience as A


def kind(title, elig=None, desc=None, **kw):
    return A.classify(title, elig, desc, **kw).kind


class KindTests(unittest.TestCase):
    """One test per kind: true positives and near-misses."""

    def test_faculty(self):
        for t in ("Burroughs Wellcome Fund Career Awards", "DOE Visiting Faculty Program", "HHMI Investigator Program",
                  "Microsoft Research Faculty Fellowship Program", "Faculty Early Career Development Program (CAREER)",
                  "NSF CAREER", "ERC Consolidator Grant", "ERC Advanced Grant", "ERC Starting Grant",
                  "Tenure-Track Assistant Professor Award", "Junior Faculty Award"):
            self.assertEqual(kind(t), A.FACULTY, t)
        self.assertEqual(kind("X Award", None, "Open to tenure-track faculty at US universities."), A.FACULTY)
        self.assertEqual(kind("Y Programme", None, "Helps researchers start their own independent research group."),
                         A.FACULTY)

    def test_faculty_near_misses(self):
        for t in ("Career Prep Program", "Faculty for the Future", "Google PhD Fellowship", "Early Career Awards",
                  "Ai2 Predoctoral Young Investigators Program"):
            self.assertNotEqual(kind(t), A.FACULTY, t)
        # a professor named as a contact is not the audience
        self.assertNotEqual(kind("CyberCorps Scholarship for Service",
                                 "Contact: Assistant professor of Computer Science at Loyola University Chicago"), A.FACULTY)
        # faculty named next to students is not faculty-only
        self.assertNotEqual(kind("Z Fellowship", "Open to graduate students and assistant professors."), A.FACULTY)

    def test_organisation_only_for_grants(self):
        for t, desc, usd in (("Amazon Research Awards", None, 250000), ("Kauffman Foundation Grants", None, None),
                             ("BIRAC Calls", None, None), ("Innovate UK Smart Grants", "business-led innovation", None),
                             ("DOE SBIR/STTR", "small business", None), ("Ford Foundation Grants", None, None),
                             ("Wellcome Discovery Awards", None, None)):
            self.assertEqual(kind(t, None, desc, category="grant", funding_usd=usd), A.ORGANISATION, t)
        self.assertEqual(kind("X Grant", "Applicants must be a registered organisation.", category="grants"),
                         A.ORGANISATION)
        self.assertEqual(kind("X Grant", "Open to universities and research institutions only", category="grant"),
                         A.ORGANISATION)
        self.assertEqual(A.classify("X Fund", category="grant", funding_usd=5_000_000).rule, "organisation_pool")
        # the same title in another category is not an organisation grant
        self.assertNotEqual(kind("Amazon Research Awards", category="fellowship"), A.ORGANISATION)
        self.assertNotEqual(kind("Accelerator", "Startups and companies may apply", category="startup"), A.ORGANISATION)

    def test_organisation_near_misses(self):
        g = dict(category="grant")
        self.assertNotEqual(kind("Z Fellows", "$10k for early-stage founders", **g), A.ORGANISATION)
        self.assertNotEqual(kind("Big Fund", "students and organisations may apply", funding_usd=5_000_000, **g),
                            A.ORGANISATION)
        self.assertNotEqual(kind("eBPF Fellowship", None, "grants for organisations and institutions", **g),
                            A.ORGANISATION)
        self.assertNotEqual(kind("GitHub Secure Open Source Fund", None, "Funding for open source maintainers.",
                                 funding_usd=1_250_000, **g), A.ORGANISATION)
        self.assertNotEqual(A.classify("GitHub Fund", None, "invests in startups companies", row_id="programme:grant-github-fund",
                                       **g).kind, A.ORGANISATION)
        self.assertNotEqual(kind("Mitacs Globalink Research Award", None, "international research collaboration", **g),
                            A.ORGANISATION)
        # a programme for entrepreneurs (people) is not a pool for organisations, even with a large total
        self.assertNotEqual(kind("TEF Entrepreneurship Programme", "Applicants must be at least 18 years old.",
                                 "empowering a new generation of African entrepreneurs", funding_usd=3_990_000, **g),
                            A.ORGANISATION)
        # an organisation pool stays hidden
        self.assertEqual(kind("Skoll Awards", "To receive a Skoll Award, an organization must be a legally incorporated entity.",
                              "selected organizations receive $2 million", funding_usd=2_000_000, **g), A.ORGANISATION)

    def test_postdoc(self):
        for t in ("EMBO Postdoctoral Fellowships", "Simons Society of Fellows", "Marie Sk\u0142odowska-Curie Postdoctoral Fellowships",
                  "HFSP Postdoctoral Fellowships", "JSPS Postdoctoral Fellowship for Research in Japan",
                  "Humboldt Research Fellowship for Postdocs", "Leverhulme Early Career Fellowships"):
            self.assertEqual(kind(t), A.POSTDOC, t)
        self.assertEqual(kind("Hanna Gray", None, "supports postdoctoral scientists as they launch careers"), A.POSTDOC)
        self.assertEqual(kind("Royal Society Dorothy Hodgkin Fellowship", None,
                              "a first step for researchers to develop an independent research career"), A.POSTDOC)
        self.assertEqual(kind("X Fellowship", levels=["postdoc"]), A.POSTDOC)
        # a negated mention names who may NOT apply
        self.assertNotEqual(kind("CIFAR Global Scholars", "Note: Postdoctoral fellows are not eligible to apply."), A.POSTDOC)

    def test_postdoc_near_misses(self):
        self.assertEqual(kind("Mitacs Globalink", "Open to undergraduates, graduate students and postdocs"), A.STUDENT)
        self.assertEqual(kind("Undergraduate and Postdoctoral Research Program"), A.STUDENT)
        self.assertEqual(kind("Y Fellowship", None, "for postdoctoral researchers and PhD students"), A.STUDENT)

    def test_school(self):
        for t in ("Financial Assistance For Education To The Wards Of Beedi Workers - Pre Matric",
                  "Scholarship for Class 9 to 10 students", "No Sweat Scholarship (Age 13+; Grades 8–12 or Homeschooled; No Essay)",
                  "Teens Hack Houston", "Redshifted Cortex - AI built by High Schoolers"):
            self.assertEqual(kind(t), A.SCHOOL, t)
        self.assertEqual(kind("ONHacks", "High School Students who applied"), A.SCHOOL)
        self.assertEqual(kind("Z", levels=["high school"]), A.SCHOOL)

    def test_school_near_misses(self):
        for t in ("Post Matric Scholarship for SC Students", "Icar Post Graduate Scholarship(Pgs)",
                  "Scholarship for Class 12 pass-outs entering college", "Scholarship for grades 11-12 entering college",
                  "$2,000 No-Essay Scholarship (Age 16+; HS Jr/Sr or College)"):
            self.assertNotEqual(kind(t), A.SCHOOL, t)
        self.assertNotEqual(kind("College Hackathon", "High school and university students"), A.SCHOOL)
        self.assertNotEqual(kind("Z", levels=["high school", "undergraduate"]), A.SCHOOL)

    def test_experienced(self):
        v = A.classify("Leaders Program", "Applicants need at least 5 years of professional experience")
        self.assertEqual((v.kind, v.experience), (A.EXPERIENCED, "Applicants need at least 5 years of professional experience"))
        self.assertTrue(v.ranked_last)
        self.assertFalse(v.hidden)
        for quote in ("You need to have at least five years of professional experience.",
                      "Journalists with at least five years' experience, or equivalent expertise.",
                      "Eligibility: A minimum of three years of professional experience in the social sector.",
                      "Applicants must have 5 years of journalism experience.", "3+ years experience required"):
            self.assertEqual(kind("Journalism Fellowship", quote), A.EXPERIENCED, quote)
            self.assertEqual(A.experience_requirement([quote]), quote)

    def test_experience_near_misses(self):
        for quote in ("have no more than five years' active full-time postdoctoral experience post-PhD",
                      "a maximum of 1-2 years of postdoctoral or residency experience",
                      "Early-career professionals with 1-3 years of post-college experience",
                      "Five years of professional experience is preferred.",
                      "A PhD in a qualifying field, or an MS in engineering plus three years of engineering experience",
                      "Students with at least three years of programming experience",
                      "Recent graduates (less than 1 year of full-time experience)", "0-2 years of experience"):
            self.assertIsNone(A.experience_requirement([quote]), quote)
            self.assertNotEqual(kind("Fellowship", quote), A.EXPERIENCED, quote)

    def test_experience_from_official_quotes_not_description(self):
        row = {"eligibility": "Open to journalists…",
               "official_evidence": {"eligibility": {"quote": "You need at least five years of professional experience.",
                                                     "url": "https://jsk.stanford.edu/eligibility"}}}
        self.assertEqual(A.experience_quote(row), "You need at least five years of professional experience.")
        self.assertEqual(A.classify_row({**row, "title": "JSK Fellowship"}).kind, A.EXPERIENCED)
        other = {"title": "REU", "description": "Professional journalists with at least five (5) years of experience "
                                                "are invited to apply for a fellowship in the Logan Science Journalism Program."}
        self.assertIsNone(A.experience_quote(other))
        self.assertNotEqual(A.classify_row(other).kind, A.EXPERIENCED)

    def test_student_and_unknown(self):
        self.assertEqual(kind("PhD Fellowship", "Open to PhD students"), A.STUDENT)
        self.assertEqual(kind("Google PhD Fellowship"), A.STUDENT)
        self.assertEqual(kind("Z Award", levels=["undergraduate"]), A.STUDENT)
        self.assertEqual(kind("Google Summer of Code"), A.UNKNOWN)
        self.assertEqual(A.classify("Google Summer of Code").rule, "none")


class OrderTests(unittest.TestCase):
    """Transitions: which kind wins when several rules match (faculty > organisation > postdoc > school >
    experienced > student > unknown); hidden kinds never carry the experience quote."""

    def test_faculty_beats_organisation(self):
        self.assertEqual(kind("Faculty Research Award", "Principal investigators may apply", category="grant"), A.FACULTY)

    def test_postdoc_title_beats_faculty_text(self):
        self.assertEqual(kind("Fulbright-Nehru Postdoctoral Research Fellowships", None,
                              "The fellowships are designed for early-career faculty and researchers in India."), A.POSTDOC)

    def test_organisation_beats_postdoc(self):
        self.assertEqual(kind("HFSP Research Grant", category="grant"), A.ORGANISATION)
        self.assertEqual(kind("HFSP Research Grant", category="fellowship"), A.POSTDOC)

    def test_postdoc_beats_school_and_experienced(self):
        v = A.classify("Postdoctoral Fellowship", "Applicants need at least 5 years of professional experience.")
        self.assertEqual(v.kind, A.POSTDOC)
        self.assertTrue(v.experience)  # still ranked last
        self.assertTrue(v.ranked_last)

    def test_school_beats_experienced(self):
        self.assertEqual(kind("Pre Matric Scholarship", "Applicants need at least 5 years of professional experience."),
                         A.SCHOOL)

    def test_experienced_beats_student(self):
        self.assertEqual(kind("MBA Scholarship", "Graduate students must have at least 3 years of work experience."),
                         A.EXPERIENCED)

    def test_student_beats_unknown_and_hidden_drops_quote(self):
        self.assertEqual(kind("Summer Undergraduate Research"), A.STUDENT)
        v = A.classify("Visiting Faculty Program", "Applicants need at least 5 years of professional experience.")
        self.assertEqual((v.kind, v.experience, v.hidden), (A.FACULTY, None, True))

    def test_every_kind_is_listed_once(self):
        self.assertEqual(len(set(A.KINDS)), 7)
        self.assertEqual(A.HIDDEN, {A.FACULTY, A.ORGANISATION})


class ScopeTests(unittest.TestCase):
    def test_scope_defaults_to_open(self):
        self.assertEqual(A.scope_of({}), A.SCOPE_OPEN)
        self.assertEqual(A.scope_of({"scope": "institution_entrants"}), A.SCOPE_INSTITUTION_ENTRANTS)
        self.assertEqual(A.normalise_scope("something else"), A.SCOPE_OPEN)
        self.assertEqual(A.SCOPES, (A.SCOPE_OPEN, A.SCOPE_INSTITUTION_ENTRANTS, A.SCOPE_INSTITUTION_STUDENTS))


if __name__ == "__main__":
    unittest.main()
