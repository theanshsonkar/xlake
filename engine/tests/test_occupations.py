"""Non-tech occupations are named (so full-time ones are not served), tech titles are never lost,
and a talent pool or general application is no posting."""
import unittest

from core import occupations, roles


def served(title, internship=False):
    return roles.served_family(roles.family_of(title), internship, title)


class NonTechOccupations(unittest.TestCase):
    TITLES = (
        "AZ/DZ Drivers", "Package Car Drivers", "Licensed Vocational Nurses", "Medical Assistants",
        "Certified Pathologists' Assistants", "Leasing Specialist", "Automotive Detailer",
        "Mobile Associate Store-in-Store", "Store and Shipping Officer", "Code Enforcement Officer",
        "Bankruptcy Associate", "Visual In Store Sprinter", "Agricultural Research Assistants",
        "Contract Analyst", "Capture Coordinators", "Transfer Pricing Consultant",
        # one or more per occupation table and language
        "Speech Language Pathologist", "Paraprofessional at Canton Charter Academy", "Server - Part Time",
        "Asset Protection Detective", "Commis de Cuisine", "Sprzedawca", "Operador de Producción",
        "Motorista de Distribuição", "LKW Fahrer (m/w/d)", "Agent de maintenance", "Cleaners",
        "Audioprotesista Pavia", "Medizinischer Fachangestellter (MFA)", "Conseiller de vente",
        "Kundenberater (m/w/d)", "Gestionnaire de paie", "Ajustador Siniestros", "Farm Worker",
        "Survey Participants", "Child Care Assistant", "维修员",
    )

    def test_named_and_not_served_full_time(self):
        for title in self.TITLES:
            with self.subTest(title=title):
                self.assertNotIn(roles.family_of(title), roles.TECH_FAMILIES | {roles.UNKNOWN_FAMILY})
                self.assertFalse(served(title))

    def test_internships_stay_served(self):
        for title in ("Store Intern", "Nursing Intern", "Legal Intern", "Warehouse Internship"):
            with self.subTest(title=title):
                self.assertTrue(served(title, internship=True))


class TechTitlesAreKept(unittest.TestCase):
    TITLES = (
        "Software Engineer, Healthcare", "Driver Development Engineer", "Nurse Informatics Developer",
        "Store Systems Engineer", "Tax Technology Developer", "Kernel Driver Engineer",
        "Non-Volatile Memory (NVM) Architect", "Engineering Manager, Production", "Ing. Mecánico Sr",
        "Lead - Application Support, Claims", "Test Manager - Insurance Domain",
        "Configuration Analyst - Scheduling (Hybrid office)", "Asistente de Riesgos de Tecnología",
        "Chef de projets SI MOA", "SPS-Programmierer Automotive", "Production Support", "Analyst - Healthcare",
        "Graduate Programme - Property & Buildings Structures", "Technical Lead",
    )

    def test_served(self):
        for title in self.TITLES:
            with self.subTest(title=title):
                self.assertTrue(served(title))

    def test_generic_titles_stay_unnamed(self):
        for title in ("Manager", "Team Lead", "Associate", "Executive", "Director"):
            with self.subTest(title=title):
                self.assertEqual(roles.family_of(title), roles.UNKNOWN_FAMILY)

    def test_occupation_words_give_nothing_next_to_a_tech_word(self):
        self.assertIsNone(occupations.occupation_family("store digital lead"))
        self.assertEqual(occupations.occupation_family("store lead"), "hospitality_retail")


class TechWordAloneIsNoTechJob(unittest.TestCase):
    TITLES = (
        "Environmental, Health and Safety Advisor - Data Centre", "Data Center Site Selection Manager",
        "Finance Project Team - International Regulatory Business Analyst",
        "Lab Specialist I - Department of Genetics and Biochemistry",
        "Research Specialist I - Department of Biological Sciences", "Medical Laboratory Scientist II",
        "Telemetry Monitoring Tech, PT Nights", "Front End Entry Level", "FRONT END/ASST DEPT LEADER",
        "Civil Craft Truck Driver- Swift Plains", "Floral Designer", "HVAC Tester", "QA/QC Inspector - Electrical",
        "Accountants - AI Training - Memphis, US", "Cantonese - Fluent Speakers - AI Training - Paris, France",
        "Brand Ambassador DE - Consumer Electronics", "NA Sales Representative, Data Platform",
        "FRONT END/COURTESY CLERK", "Front End Supervisor - Food Store", "Nights/Weekends Front-End Associates",
        "Technician-Medical Laboratory", "Lab Assistant I - Histology", "Optical Associate- PT", "Hardware Clerk",
    )

    def test_not_served_full_time(self):
        for title in self.TITLES:
            family = roles.family_of(title)
            with self.subTest(title=title, family=family):
                self.assertNotIn(family, roles.TECH_FAMILIES)

    def test_the_tech_forms_keep_their_family(self):
        for title, family in (
            ("Systems Engineer - Low Observability Testing", "core_engineering"),
            ("Data Center Engineer", "core_engineering"), ("Senior Front End Engineer", "sde_frontend"),
            ("Front End Developer", "sde_frontend"),
            ("Front End Engineering Manager", "sde_frontend"), ("Physical Security Biometrics Engineer", "core_engineering"), ("Senior Swift Developer", "mobile"),
            ("Research Scientist, Department of Biology", "research_science"),
            ("Research Assistant, Department of Computer Science", "research_science"),
            ("Laboratory Technician - Electronic Controls", "research_science"),
            ("Javascript - Senior Developers - AI Training - Raleigh, US", "sde_frontend"),
            ("Software Sales Engineer, Cloud", "sales"),
        ):
            with self.subTest(title=title):
                self.assertEqual(roles.family_of(title), family)


class TalentPools(unittest.TestCase):
    TITLES = (
        "Banco de Talentos", "Banco de Talentos - Brasil", "Talent Pool - Software Engineer",
        "General Application", "Spontaneous Applications", "Candidature spontanée", "Initiativbewerbung",
        "Join our IT Talent Community", "Senior Piping Engineer - Expression of Interest", "Resume Bank",
        "Research Team, General Interest",
    )

    def test_never_served(self):
        for title in self.TITLES:
            for internship in (False, True):
                with self.subTest(title=title, internship=internship):
                    self.assertFalse(served(title, internship))

    def test_a_job_about_talent_pools_is_a_job(self):
        self.assertFalse(roles._NOT_A_POSTING.search(roles.fold("Talent Community Manager")))


class TrialPostings(unittest.TestCase):
    def test_never_served(self):
        for title in ("test", "Test", "TEST 2", "Test Employee - Executive", "Test Job", "Test Requisition - Do Not Apply"):
            for internship in (False, True):
                with self.subTest(title=title, internship=internship):
                    self.assertFalse(served(title, internship))

    def test_testing_jobs_are_jobs(self):
        for title in ("Test Engineer", "Test Engineer II", "Test Lead", "Software Engineer in Test", "Test Automation Engineer",
                      "Test & Reliability Engineer", "Test Job Engineer"):
            with self.subTest(title=title):
                self.assertFalse(roles._NOT_A_POSTING.search(roles.fold(title)))


class NamedDeskTitles(unittest.TestCase):
    """Non-tech desks a title names outright are no longer left unnamed."""

    def test_non_tech_desks(self):
        for title, family in (
                ("Operating Partner - Unit 664", "hospitality_retail"),
                ("Overnight Task Team Associate", "hospitality_retail"),
                ("Little Caesars - Crew - 5792", "hospitality_retail"),
                ("Premium Partner Support Advisor", "customer_success_support"),
                ("Analista de Tesoreria - Quito", "finance"),
                ("Valuation Associate", "finance"),
                ("Specimen Processor I", "healthcare"),
                ("Direct Support Professional 1:1", "healthcare"),
                ("People Regional Partner, EMEA", "hr_people"),
                ("Talent Attraction Partner", "hr_people"),
                ("Entry Level Background Investigator - Southeast Region", "operations"),
                ("Carrier Representative", "operations"),
                ("Business Partner - Bungo", "operations")):
            with self.subTest(title=title):
                self.assertEqual(roles.family_of(title), family)

    def test_tech_and_unclear_titles_stay(self):
        for title in ("Technology Business Partner",
                      "Information Security Officer", "Principal Investigator", "Specialist",
                      "Associate"):
            with self.subTest(title=title):
                self.assertTrue(roles.served_family(roles.family_of(title), False, title))


if __name__ == "__main__":
    unittest.main()
