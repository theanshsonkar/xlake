"""Internship / student-position titles in every language we sweep.

Titles are real ones from the 2026-12-08 sweep shards (some shortened). The
English "stage" titles are the false positives the rule must keep out.
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import filters  # noqa: E402
from pipeline import sweep  # noqa: E402

POSITIVES = {
    "english": ["Software Engineering Intern", "Internship: Change Management (non-thesis)",
                "Management Trainee - Operations", "Apprentice Field Service Technician"],
    "fr_stage_head": ["STAGE - Ingénieur Data Analyse & Data Science – F/H",
                      "STAGE 2027 - Développeur logiciel embarqué",
                      "Stage : Ingénieur systèmes", "Stage Assistant(e) RH – F/H",
                      "Stage Ingénieur Qualité H/F", "Stage en Assurance Qualité H/F",
                      "(STAGE) Coordonnateur(trice) ressources humaines",
                      "« STAGE 2027 - Achats stratégiques (h/f) »",
                      "Stage Data Analyst / Support Applicatifs Finance"],
    "fr_stage_inside": ["Consultant DATA/IA en stage - F/H Paris",
                        "Stage de fin d'études - Consultant.e Business Consulting F/H",
                        "Paid Media Consultant (SEA/SMA) - Stage H/F",
                        "Business Operations Consultant (stage) - H/F",
                        "Chargé(e) de RH généraliste (Alternance/Stage)",
                        "Assistant Chef de Produit (Stage, Janv. 2027)",
                        "Ingénieur Patrimonial - Stage (Juillet 2027)",
                        "PROGRAMME DE STAGE WEECAP - OFI 2026",
                        "ATR - Stage - Support à la Transformation",
                        "R0344329 STAGE – Ingénieur architecture d’interconnexions optiques",
                        "Monteur vidéo - stage"],
    "fr_words": ["Stagiaire SAP iXp - Communications", "Stagiaires pour nos services (H/F)",
                 "Alternance - Finance F/H", "Alternant Technicien de maintenance H/F",
                 "Alternant(e) Assistant(e) Marketing", "ALTERNANTE QUALITÉ"],
    "it": ["Stage per neodiplomati e/o neolaureati in area Industry&Process",
           "Inside Sales - Energia Rinnovabile (Stage 6 mesi) | Milano",
           "Stage in Marketing Immunology (IBD) Pharma",
           "Tirocinio curriculare - Ingegneria", "Tirocinante amministrazione",
           "Stagista Ufficio Progettazione"],
    "nl": ["Stagiair – HBO/WO - Asset Management", "Stage-/afstudeeropdracht - HBO - Game Artist",
           "Afstudeerstage Data & AI"],
    "pt": ["Estágio em Engenharia e Projetos", "Estagio Compras MRO", "ESTÁGIO MARTECH",
           "Estagiário(a) de Assuntos Regulatórios", "Pessoa Estagiária de Customer Success",
           "Estagiaria de Marketing"],
    "de": ["Praktikum Business Development & Media (m/w/d)", "Praktikant M&A Due Diligence (m/f/d)",
           "Praktikantin Marketing", "Praktikant:in (w/m/d) - Integration",
           "Werkstudent (w/m/d) - Digital Content Creator", "Werkstudentin HR (m/w/d)",
           "Werkstudenten (m/w/d) in der Klinischen Forschung",
           "Working Student (f/m/d) - SAP Cloud ALM",
           "Duales Studium - Bachelor (B.Sc.) Informatik 2027",
           "Dualer Student (m/w/d) BWL - Logistik (B.A.)",
           "Duale Studierende (m/w/d) für den Studiengang BWL",
           "Dual Study Program Business Administration (Industry) - 2027",
           "Praktika klientų aptarnavimo srityje"],
    "es": ["Prácticas profesionales - Consultoría", "Practicas profesionales - Song",
           "Practicante de Ingeniería Mecánica", "Becario de Seguridad y Salud",
           "Becaria de Desarrollo Organizacional", "Marketing becarios",
           "Pasante de IT", "Pasantía Recursos Humanos", "Pasantia en Ventas"],
    "thesis": ["Master Thesis (f/m/d)", "Master's Thesis in Structural Engineering (d/f/m)",
               "Master´s thesis – Bridging the protocol gap",
               "Bachelor's Thesis „Geometry Database Creation“",
               "Mandatory Bachelor/Master Thesis - Future Flight Operations",
               "Thesis Work - Tactile-Aware Reinforcement Learning",
               "Masterarbeit: Virtuelle Erstkalibration", "Bachelorarbeit im Bereich Akustik",
               "Bachelor-/Masterarbeit: Bewertung von Schweißnähten",
               "Abschlussarbeit im biomechanischen Testlabor",
               "Werkstudenten-Jobs / Praktika / Abschlußarbeiten"],
}

NEGATIVES = [
    "Stage Manager - Mountain Winery", "Technical Stage Manager", "Stage Lead",
    "Stage Gate Assurance - PMO (Q - CO)", "Senior Manager, Stage Gate",
    "Backstage Crew", "Part-Time Stage Hands", "Stage Technician",
    "Stage Test Engineer", "Stage Responsible Engineer (RE)",
    "Stage Training Coördinator", "Stage II Clinical Trials Lead", "Stage 2 Engineer",
    "Stage Fluids Engineer II", "Senior Stage Fluid Systems Engineer I",
    "Multi-stage Rocket Engineer", "Program Team Lead, Late-stage Nephrology",
    "Program Lead - Late Stage - Oncology", "SDR - CyberSec / Late-stage growth",
    "Collection Analyst (Early Stage)", "Tech Nation Programme Manager - Early Stage",
    "Senior Data Scientist (growth-stage startup)", "Staging Environment Engineer",
    "Mechanical Engineer, Flight Mechanisms & Stage Separation",
    "Avionics - Stage Integration & Test Engineer", "Ontario Reign - Stage Manager",
    "Workshop Delegate at The Learning Stage",
    "Licensed Practical Nurse", "Dual Fuel Engineer", "Dual Services Officer",
    "PHD Thesis: Neural Processing Units for Avionics",
    "Research Scientist, Program Synthesis", "Senior Software Engineer",
]


class InternshipTitleTest(unittest.TestCase):
    def test_positives_every_language(self):
        for lang, titles in POSITIVES.items():
            for t in titles:
                with self.subTest(lang=lang, title=t):
                    self.assertTrue(filters.is_internship_title(t))
                    self.assertTrue(filters.classify(t, "Paris, France").is_internship)

    def test_english_stage_false_positives(self):
        for t in NEGATIVES:
            with self.subTest(title=t):
                self.assertFalse(filters.is_internship_title(t))
                self.assertFalse(filters.classify(t, "Paris, France").is_internship)

    def test_internship_beats_senior_words(self):
        for t in ("Stage - Chef de projet Senior Manager", "Praktikant Head of Office Support",
                  "Werkstudent Lead Generation Manager", "Product Manager, Intern"):
            with self.subTest(title=t):
                v = filters.classify(t, "Berlin, Germany")
                self.assertTrue(v.keep)
                self.assertNotEqual(v.stage, "senior")
                self.assertTrue(v.is_internship)
        # The description's experience years do not make an internship senior.
        res = filters.resolve_stage("unknown", "Requires 5+ years of experience.",
                                    "STAGE - Ingénieur logiciel")
        self.assertNotEqual(res.stage_resolved, "senior")
        # A plain senior title is still senior.
        self.assertEqual(filters.classify("Stage Manager", "Paris").stage, "senior")

    def test_internship_title_is_early_stage(self):
        self.assertEqual(filters.stage_of("STAGE - Ingénieur Data"), "early")
        self.assertEqual(filters.stage_of("Werkstudentin HR"), "early")


def _row(title, is_internship, employment_type=None):
    r = {
        "platform": "workday", "token": "thales", "job_id": "1",
        "title": title, "location": "Paris, France",
        "url": "https://thales.wd3.myworkdayjobs.com/job/1",
        "posted_on": "2026-12-01", "description": None, "company_name": "Thales",
        "stage": "unknown", "stage_title": "unknown", "stage_resolved": "unknown",
        "technical": None, "discipline": "unknown", "needs_description": True,
        "experience_min": None, "experience_max": None, "eligibility_evidence": {},
        "hidden_reason": None, "location_bucket": "global",
        "is_internship": is_internship, "source_mechanism": "board",
    }
    if employment_type:
        r["employment_type"] = employment_type
    return r


class SweepMergeReclassifyTest(unittest.TestCase):
    def _merge(self, existing, incoming):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "jobs.json")
            with open(path, "w") as fh:
                json.dump([existing], fh)
            sweep._merge_store(path, [incoming], {("workday", "thales")})
            with open(path) as fh:
                return [r for r in json.load(fh) if not r.get("record_type")][0]

    def test_job_row_becomes_internship_on_resweep_from_title(self):
        title = "STAGE - Ingénieur logiciel embarqué - F/H"
        v = filters.classify(title, "Paris, France")
        merged = self._merge(_row(title, False), _row(title, v.is_internship))
        self.assertIs(merged["is_internship"], True)

    def test_job_row_becomes_internship_from_ats_employment_type(self):
        merged = self._merge(_row("Engineer", False),
                             _row("Engineer", True, employment_type="internship"))
        self.assertIs(merged["is_internship"], True)

    def test_no_true_to_false_flip(self):
        merged = self._merge(_row("Stage Manager", True), _row("Stage Manager", False))
        self.assertIs(merged["is_internship"], True)

    def test_job_stays_job(self):
        merged = self._merge(_row("Stage Manager", False), _row("Stage Manager", False))
        self.assertIs(merged["is_internship"], False)


if __name__ == "__main__":
    unittest.main()


class EnglishFormsTests(unittest.TestCase):
    def test_plural_and_ship_forms_are_internships(self):
        from core.filters import is_internship_title
        for t in ("Summer Interns 2027", "Graduate Trainees", "Engineering Traineeship",
                  "Electrical Apprenticeship", "Apprentices - Manufacturing"):
            self.assertTrue(is_internship_title(t), t)
        for t in ("Internal Auditor", "International Sales Manager", "Internist"):
            self.assertFalse(is_internship_title(t), t)
