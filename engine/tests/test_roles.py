"""Role facts: family, level, workplace and city from a posting (core/roles.py)."""
import unittest

from core import roles

# (title, family, level). Level None means the title says nothing about seniority.
TITLES = [
    # software
    ("Software Engineer", "sde_general", None),
    ("SDE-1", "sde_general", "entry"),
    ("SDE 1", "sde_general", "entry"),
    ("SDE II", "sde_general", "mid"),
    ("Software Development Engineer III", "sde_general", "senior"),
    ("Associate Software Engineer", "sde_general", "entry"),
    ("Software Engineer I", "sde_general", "entry"),
    ("Software Engineer II", "sde_general", "mid"),
    ("Senior Software Engineer", "sde_general", "senior"),
    ("Sr. Software Engineer", "sde_general", "senior"),
    ("Staff Software Engineer", "sde_general", "lead_staff"),
    ("Principal Software Engineer", "sde_general", "lead_staff"),
    ("Engineering Manager", "other", "manager"),
    ("Director of Engineering", "other", "director_plus"),
    ("VP Engineering", "other", "director_plus"),
    ("Member of Technical Staff", "sde_general", None),
    ("Founding Engineer", "sde_general", None),
    ("Forward Deployed Engineer", "sde_general", None),
    ("Software Engineer, New Grad 2026", "sde_general", "entry"),
    ("Junior Developer", "sde_general", "entry"),
    ("Software Engineer Intern", "sde_general", "intern"),
    ("Software Engineering Internship - Summer 2027", "sde_general", "intern"),
    ("Backend Engineer", "sde_backend", None),
    ("Senior Backend Engineer (Go)", "sde_backend", "senior"),
    ("Java Developer", "sde_backend", None),
    ("Python Developer - Freshers", "sde_backend", "entry"),
    ("Backend Developer Intern", "sde_backend", "intern"),
    ("Frontend Engineer", "sde_frontend", None),
    ("React Developer", "sde_frontend", None),
    ("Senior Frontend Engineer", "sde_frontend", "senior"),
    ("UI Developer", "sde_frontend", None),
    ("Full Stack Developer", "sde_fullstack", None),
    ("Fullstack Engineer", "sde_fullstack", None),
    ("MERN Stack Developer", "sde_fullstack", None),
    ("Full-Stack Engineer Intern", "sde_fullstack", "intern"),
    ("Android Developer", "mobile", None),
    ("iOS Engineer", "mobile", None),
    ("Senior Mobile Engineer", "mobile", "senior"),
    ("Flutter Developer", "mobile", None),
    # data and ai
    ("Data Scientist", "data_science", None),
    ("Senior Data Scientist", "data_science", "senior"),
    ("Data Science Intern", "data_science", "intern"),
    ("Data Engineer", "data_engineering", None),
    ("Data Engineer II", "data_engineering", "mid"),
    ("Big Data Engineer", "data_engineering", None),
    ("ETL Developer", "data_engineering", None),
    ("Data Analyst", "data_analytics", None),
    ("Analyst - Freshers", "other", "entry"),  # bare "analyst": family unknown,
    ("Business Analyst", "data_analytics", None),
    ("Business Intelligence Analyst", "data_analytics", None),
    ("Product Analyst", "data_analytics", None),
    ("Power BI Developer", "data_analytics", None),
    ("Machine Learning Engineer", "ml_ai", None),
    ("ML Engineer Intern", "ml_ai", "intern"),
    ("AI Engineer", "ml_ai", None),
    ("Senior Applied Scientist, LLM", "ml_ai", "senior"),
    ("Computer Vision Engineer", "ml_ai", None),
    ("NLP Engineer", "ml_ai", None),
    # infra, security, quality
    ("DevOps Engineer", "devops_sre_cloud", None),
    ("Site Reliability Engineer", "devops_sre_cloud", None),
    ("SRE - Data Engineering", "devops_sre_cloud", None),
    ("Cloud Engineer", "devops_sre_cloud", None),
    ("Platform Engineer", "devops_sre_cloud", None),
    ("Security Engineer", "security", None),
    ("SOC Analyst L1", "security", "entry"),
    ("Cyber Security Analyst", "security", None),
    ("Penetration Tester", "security", None),
    ("QA Engineer", "qa_testing", None),
    ("Software Test Engineer", "qa_testing", None),
    ("SDET", "qa_testing", None),
    ("Automation Test Engineer", "qa_testing", None),
    ("Quality Assurance Analyst", "qa_testing", None),
    ("Embedded Software Engineer", "embedded_hardware", None),
    ("Firmware Engineer", "embedded_hardware", None),
    ("ASIC Design Verification Engineer", "embedded_hardware", None),
    ("VLSI Design Engineer", "embedded_hardware", None),
    ("FPGA Engineer", "embedded_hardware", None),
    ("IT Support Engineer", "it_support", None),
    ("Help Desk Technician", "it_support", None),
    ("System Administrator", "devops_sre_cloud", None),
    ("Network Engineer", "devops_sre_cloud", None),
    # core engineering and science
    ("Graduate Engineer Trainee", "core_engineering", "entry"),
    ("GET - Mechanical", "core_engineering", "entry"),
    ("Mechanical Engineer", "core_engineering", None),
    ("Civil Engineer", "core_engineering", None),
    ("Electrical Design Engineer", "core_engineering", None),
    ("Process Engineer", "core_engineering", None),
    ("Field Service Engineer", "core_engineering", None),
    ("Research Scientist", "research_science", None),
    ("Research Associate", "research_science", "entry"),
    ("Postdoctoral Researcher", "research_science", None),
    ("Lab Technician", "research_science", None),
    # business
    ("Product Manager", "product_management", None),
    ("Associate Product Manager", "product_management", "entry"),
    ("Senior Product Manager", "product_management", "senior"),
    ("Group Product Manager", "product_management", None),
    ("Product Designer", "design", None),
    ("UX Designer", "design", None),
    ("Graphic Designer", "design", None),
    ("UI/UX Design Intern", "design", "intern"),
    ("Project Manager", "program_project", None),
    ("Technical Program Manager", "program_project", None),
    ("Scrum Master", "program_project", None),
    ("Management Consultant", "consulting", None),
    ("Associate Consultant", "consulting", "entry"),
    ("Financial Analyst", "finance", None),
    ("Accountant", "finance", None),
    ("Chartered Accountant", "finance", None),
    ("Credit Analyst", "finance", None),
    ("Investment Banking Analyst", "finance", None),
    ("Accounts Payable Specialist", "finance", None),
    ("Account Executive", "sales", None),
    ("Sales Development Representative", "sales", None),
    ("Business Development Executive", "sales", None),
    ("Inside Sales Associate", "sales", "entry"),
    ("Regional Sales Manager", "sales", None),  # may be an individual quota role,
    ("Marketing Manager", "marketing_growth", None),
    ("Digital Marketing Executive", "marketing_growth", None),
    ("SEO Specialist", "marketing_growth", None),
    ("Growth Marketing Intern", "marketing_growth", "intern"),
    ("Brand Manager", "marketing_growth", None),
    ("Content Writer", "content", None),
    ("Copywriter", "content", None),
    ("Technical Writer", "content", None),
    ("Video Editor", "content", None),
    ("Customer Success Manager", "customer_success_support", None),
    ("Customer Support Executive", "customer_success_support", None),
    ("Technical Support Engineer", "customer_success_support", None),
    ("Operations Associate", "operations", "entry"),
    ("Operations Manager", "operations", "manager"),
    ("Supply Chain Analyst", "operations", None),
    ("Procurement Specialist", "operations", None),
    ("HR Executive", "hr_people", None),
    ("Talent Acquisition Specialist", "hr_people", None),
    ("Technical Recruiter", "hr_people", None),
    ("Management Trainee - HR", "hr_people", "entry"),
    ("Legal Counsel", "legal", None),
    ("Paralegal", "legal", None),
    ("Compliance Analyst", "legal", None),
    # non-desk
    ("Registered Nurse", "healthcare", None),
    ("Staff Nurse - ICU", "healthcare", None),
    ("Pharmacist", "healthcare", None),
    ("Physical Therapist", "healthcare", None),
    ("Medical Assistant", "healthcare", None),
    ("Teacher", "education", None),
    ("Math Tutor", "education", None),
    ("Electrician", "skilled_trades", None),
    ("CDL Truck Driver", "skilled_trades", None),
    ("Warehouse Associate", "skilled_trades", "entry"),
    ("Maintenance Technician II", "skilled_trades", "mid"),
    ("Cashier", "hospitality_retail", None),
    ("Barista", "hospitality_retail", None),
    ("Line Cook", "hospitality_retail", None),
    ("Store Manager", "hospitality_retail", "manager"),
    ("Chief of Staff", "operations", "director_plus"),
    # non-English
    ("Softwareentwickler (m/w/d)", "sde_general", None),
    ("Werkstudent Softwareentwicklung (m/w/d)", "sde_general", "intern"),
    ("Praktikant Marketing (m/w/d)", "marketing_growth", "intern"),
    ("Junior Projektmanager (m/w/d)", "program_project", "entry"),
    ("Mechatroniker (m/w/d)", "embedded_hardware", None),
    ("Ingeniero de Software Senior", "sde_general", "senior"),
    ("Desarrollador Backend", "sde_backend", None),
    ("Analista de Datos Junior", "data_analytics", "entry"),
    ("Becario de Ingeniería", None, "intern"),
    ("Estágio em Engenharia de Software", "sde_general", "intern"),
    ("Ingénieur logiciel", "sde_general", None),
    ("Stage - Data Scientist", "data_science", "intern"),
    ("Développeur Full Stack", "sde_fullstack", None),
    ("Jeune diplômé - Ingénieur commercial", None, "entry"),
    ("ソフトウェアエンジニア", "sde_general", None),
    ("バックエンドエンジニア", "sde_backend", None),
    ("プロダクトマネージャー", "product_management", None),
    ("データサイエンティスト", "data_science", None),
    ("新卒採用 エンジニア", "sde_general", "entry"),
    # recall on titles that named no family before (weak signals read after the department)
    ("Engineer II", "core_engineering", "mid"),
    ("Engineer I", "core_engineering", "entry"),
    ("Automation Engineer", "core_engineering", None),
    ("Controls Engineer", "core_engineering", None),
    ("System Engineer", "core_engineering", None),
    ("Process and Equipment Development Engineer", "core_engineering", None),
    ("Ingénieur Conception 3D", "core_engineering", None),
    ("Inżynier ds. Testowania i Walidacji", "core_engineering", None),
    ("Junior projektmérnök", "core_engineering", "entry"),
    ("Πολιτικός Μηχανικός", "core_engineering", None),
    ("製程工程師", "core_engineering", None),
    ("Simulation Engineer", "core_engineering", None),
    ("Revit Drafter - Data Center", "core_engineering", None),
    ("Engineering Manager", "other", "manager"),  # engineering management names no specialty
    ("Intern, AI Innovation", "ml_ai", "intern"),
    ("STAGE - Optimisation d'un agent IA (F/H)", "ml_ai", "intern"),
    ("Werkstudent Digitalisierung und KI (m/w/d)", "ml_ai", "intern"),
    ("Algorithm Engineering Intern (GPU/CUDA)", "ml_ai", "intern"),
    ("ML and Optimization Engineer", "ml_ai", None),
    ("Data Intern", "data_analytics", "intern"),
    ("GIS Analyst", "data_analytics", None),
    ("Stage – Analyse Topologique de Données Acoustiques H/F", "data_analytics", "intern"),
    ("Network Specialist", "devops_sre_cloud", None),
    ("Analista de Redes", "devops_sre_cloud", None),
    ("Talent Network", "hr_people", None),  # a sign-up, not a job
    ("Storage Engineer", "devops_sre_cloud", None),
    ("IT Intern", "it_support", "intern"),
    ("IT Infrastructure Specialist", "it_support", None),
    ("Business Systems Analyst", "it_support", None),
    ("Systems Analyst", "it_support", None),
    ("SAP Trainee", "it_support", "entry"),
    ("Robot Learning Engineer", "embedded_hardware", None),
    ("Radar Signal Processing Engineer", "embedded_hardware", None),
    ("Intern, RISC-V CPU (USA)", "embedded_hardware", "intern"),
    ("Mechanical Engineer - Radar", "core_engineering", None),  # the role noun decides
    ("Software Engineer, GPU Infrastructure", "sde_general", None),
    ("Site Reliablity Engineer", "devops_sre_cloud", None),
    ("Forward-Deployed Engineer (FDE)", "sde_general", None),
    ("Forward Deployed Creatives", None, None),
    ("Applications Development Engineer", "sde_general", None),
    ("Intern, Compiler Engineer", "sde_general", "intern"),
    ("Edge AI SW Engineer", "sde_general", None),
    ("Security Research Intern", "security", "intern"),
    ("Ingénieur Intégration Applications de Cybersécurité OT H/F", "security", None),
    ("Computer Network Defense Analyst (CNDA) Level 1", "security", "entry"),
    ("Identity and Access Management Engineer", "security", None),
    ("SQA Engineer", "qa_testing", None),
    ("Bioinformatics Specialist III", "data_science", "senior"),
    ("Research Intern", "research_science", "intern"),
    # tech titles a finance or healthcare domain word must not take
    ("Backend Engineer, Fraud Protection", "sde_backend", None),
    ("Software Engineering Intern, AML Platform", "sde_general", "intern"),
    ("Full Stack Developer – Capital Markets", "sde_fullstack", None),
    ("QA Engineer - Mortgage", "qa_testing", None),
    # non-tech titles that named no family before
    ("Claims Representative, Auto", "finance", None),
    ("Property Adjuster", "finance", None),
    ("Part-Time Teller", "finance", None),
    ("Fraud Operations Specialist", "finance", None),
    ("Board Certified Behavior Analyst", "healthcare", None),
    ("Vascular Ultrasound Technologist 3", "healthcare", "senior"),
    ("Facharzt (m/w/d) für Innere Medizin", "healthcare", None),
    ("Board-Certified Neurologist", "healthcare", None),
    ("Project Coordinator, Neurology", "program_project", None),
    ("Intervention Specialist", "education", None),
    ("Telesales Representatives HK, SMB", "sales", None),
    ("Bilingual Internal Wholesaler", "sales", None),
    ("Athlete / Asesor.a de Venta FT 40H", "sales", None),
    ("Data Protection Sales Specialist", "sales", None),
    ("Market Research Intern", "marketing_growth", "intern"),
    ("Kurdish Linguist", "content", None),
    ("Video Ads Producer", "content", None),
    ("Monteur vidéo - stage", "content", "intern"),
    ("Clothing Outfitter", "hospitality_retail", None),
    ("General Warehouse- 1st shift", "skilled_trades", None),
    ("Maintenance Helper", "skilled_trades", None),
    ("Stationary Engineer", "skilled_trades", None),
    ("Helfer in der Paketzustellung (m/w/d)", "skilled_trades", None),
    ("Trust & Safety Specialist", "operations", None),
    ("Agent logistique (réception/expédition) H/F", "operations", None),
    # a qualifier after a tech role names the team, not the job; "Salesforce" is a product
    ("Associate Software Engineer - DTI Marketing", "sde_general", "entry"),
    ("Software Engineer – Operations Software Automation", "sde_general", None),
    ("Platform Engineer, Finance Systems", "devops_sre_cloud", None),
    ("Backend Engineer, Banking", "sde_backend", None),
    ("Salesforce Developer", "sde_general", None),
    ("Software Engineer I - Salesforce Developer", "sde_general", "entry"),
    ("FBS Agile Dev Team Member II- Java Full Stack Developer", "sde_fullstack", "mid"),
    ("Technical Recruiter - Software Engineers", "hr_people", None),
    ("Sales Engineer - Software", "sales", None),
    ("Tencent Cloud - Associate Sales Representative", "sales", "entry"),
    ("Coder - Outpatient Surgical", "healthcare", None),
    ("Restaurant Team Member", "hospitality_retail", None),
    ("Salesforce Account Executive", "sales", None),
]


class FamilyLevelTest(unittest.TestCase):
    def test_table_is_large(self):
        self.assertGreaterEqual(len(TITLES), 150)

    def test_titles(self):
        bad = []
        for title, family, level in TITLES:
            got_f = roles.family_of(title)
            got_l = roles.level_of(title)
            if (family is not None and got_f != family) or got_l != level:
                bad.append((title, got_f, got_l, family, level))
        self.assertEqual(bad, [])

    def test_engineered_things_are_not_product_design_code_or_software_tests(self):
        for title, family in (
                ("Civil 3D Designer", "core_engineering"), ("Design Manager - Data Centres", "core_engineering"),
                ("Construction Materials Testing (CMT) Intern", "core_engineering"),
                ("Lead Testing & Commissioning Engineer", "core_engineering"),
                ("Front End CPIE Process Integration (PI) MTS", "core_engineering"),
                ("Food Safety & Quality Assurance Manager", "hospitality_retail"),
                ("Product Designer", "design"), ("UX Design Manager", "design"),
                ("Senior Frontend Engineer", "sde_frontend"), ("Front End Developer", "sde_frontend"),
                ("QA Automation Engineer", "qa_testing"), ("Test Engineer", "qa_testing"),
                ("DRAM CAD Design Environment Engineer", "embedded_hardware")):
            self.assertEqual(roles.family_of(title), family, title)

    def test_vocab(self):
        for title, family, level in TITLES:
            self.assertIn(roles.family_of(title), roles.FAMILIES)
            self.assertIn(roles.level_of(title), roles.LEVELS + (None,))

    def test_unknown_is_allowed(self):
        self.assertEqual(roles.family_of(""), "other")
        self.assertEqual(roles.family_of(None), "other")
        self.assertIsNone(roles.level_of(None))
        self.assertIsNone(roles.level_of("Office Coordinator"))

    def test_department_is_only_a_fallback(self):
        self.assertEqual(roles.family_of("Associate", "Engineering - Backend"), "sde_backend")
        self.assertEqual(roles.family_of("Data Analyst", "Engineering - Backend"), "data_analytics")

    def test_not_a_lead(self):
        self.assertNotEqual(roles.level_of("Lead Generation Executive"), "lead_staff")

    def test_ic_manager_is_not_a_people_manager(self):
        self.assertIsNone(roles.level_of("Product Manager"))
        self.assertEqual(roles.level_of("Manager, Product Management"), "manager")

    def test_strong_entry_beats_senior_word_only_without_senior(self):
        self.assertEqual(roles.level_of("Graduate Engineer Trainee"), "entry")
        self.assertEqual(roles.level_of("Senior Trainer"), "senior")


class LevelSignalsTest(unittest.TestCase):
    def test_internship_flag(self):
        self.assertEqual(roles.level_of("Marketing", internship=True), "intern")
        self.assertEqual(roles.level_of("Marketing", employment_type="internship"), "intern")

    def test_title_beats_board_level(self):
        self.assertEqual(roles.level_of("Senior Data Engineer", board_level="entry"), "senior")

    def test_board_level_fallback(self):
        self.assertEqual(roles.level_of("Data Engineer", board_level="new_grad"), "entry")
        self.assertEqual(roles.level_of("Data Engineer", board_level="intern"), "intern")

    def test_experience_fallback(self):
        self.assertEqual(roles.level_of("Data Engineer", experience_min=0), "entry")
        self.assertEqual(roles.level_of("Data Engineer", experience_min=3), "mid")
        self.assertEqual(roles.level_of("Data Engineer", experience_min=8), "senior")
        self.assertIsNone(roles.level_of("Data Engineer", experience_min="n/a"))

    def test_stage_fallback(self):
        self.assertEqual(roles.level_of("Data Engineer", stage="early"), "entry")
        self.assertEqual(roles.level_of("Data Engineer", stage="senior"), "senior")


class WorkplaceTest(unittest.TestCase):
    def test_structured_wins(self):
        self.assertEqual(roles.workplace_of("Remote, India", structured="onsite"), "onsite")
        self.assertEqual(roles.workplace_of("Pune", structured="Hybrid"), "hybrid")

    def test_location_text(self):
        self.assertEqual(roles.workplace_of("Remote - India"), "remote")
        self.assertEqual(roles.workplace_of("Bengaluru (Hybrid)"), "hybrid")
        self.assertEqual(roles.workplace_of("Berlin, Home Office"), "remote")
        self.assertEqual(roles.workplace_of("Madrid (Teletrabajo)"), "remote")
        self.assertEqual(roles.workplace_of("Mumbai - On-site"), "onsite")
        self.assertEqual(roles.workplace_of("東京 リモート可"), "remote")

    def test_hybrid_beats_remote(self):
        self.assertEqual(roles.workplace_of("Remote or Hybrid - London"), "hybrid")

    def test_plain_city_is_unknown(self):
        self.assertIsNone(roles.workplace_of("Hyderabad, Telangana"))
        self.assertIsNone(roles.workplace_of(None))

    def test_title_words_that_are_not_workplace(self):
        self.assertIsNone(roles.workplace_of("Pune", "Hybrid Cloud Engineer"))
        self.assertIsNone(roles.workplace_of(None, "Remote Sensing Scientist"))
        self.assertEqual(roles.workplace_of(None, "Data Engineer (Remote)"), "remote")


class CityTest(unittest.TestCase):
    def test_india_aliases(self):
        self.assertEqual(roles.city_of("Bangalore, Karnataka, India"), "Bengaluru")
        self.assertEqual(roles.city_of("Bengaluru"), "Bengaluru")
        self.assertEqual(roles.city_of("Gurgaon, Haryana"), "Gurugram")
        self.assertEqual(roles.city_of("Gurugram"), "Gurugram")
        self.assertEqual(roles.city_of("Bombay"), "Mumbai")
        self.assertEqual(roles.city_of("Hyderabad, Telangana", "IN"), "Hyderabad")
        self.assertEqual(roles.city_of("Greater Noida"), "Noida")
        self.assertEqual(roles.city_of("Poona"), "Pune")
        self.assertEqual(roles.city_of("Allahabad, Uttar Pradesh"), "Prayagraj")

    def test_ncr_only_when_nothing_more_specific(self):
        self.assertEqual(roles.city_of("Delhi NCR"), "Delhi-NCR")
        self.assertEqual(roles.city_of("NCR"), "Delhi-NCR")
        self.assertEqual(roles.city_of("Noida, Delhi NCR"), "Noida")

    def test_global(self):
        self.assertEqual(roles.city_of("London, United Kingdom", "GB"), "London")
        self.assertEqual(roles.city_of("San Francisco, CA"), "San Francisco")
        self.assertEqual(roles.city_of("Singapore"), "Singapore")
        self.assertEqual(roles.city_of("東京"), "Tokyo")

    def test_country_guard(self):
        # a city name whose country disagrees with the row's country is not trusted
        self.assertEqual(roles.city_of("London, Ontario"), "London")
        self.assertIsNone(roles.city_of("London, Ontario", "CA"))
        self.assertIsNone(roles.city_of("Hyderabad, Sindh", "PK"))
        self.assertEqual(roles.city_of("Hyderabad, Telangana", "IN"), "Hyderabad")

    def test_us_town_fallback(self):
        self.assertEqual(roles.city_of("Plano, TX"), "Plano")
        self.assertEqual(roles.city_of("Springfield, Illinois, USA", "US"), "Springfield")
        self.assertIsNone(roles.city_of("Remote, US", "US"))
        self.assertIsNone(roles.city_of("Plano, TX", "IN"))

    def test_unknown(self):
        self.assertIsNone(roles.city_of(None))
        self.assertIsNone(roles.city_of("Remote"))
        self.assertIsNone(roles.city_of("Multiple Locations"))


class CountryTest(unittest.TestCase):
    CASES = [
        # Workday and other US board shapes
        ("Plano, TX", "US"), ("Herndon, VA", "US"), ("KS - Topeka", "US"), ("Newton-MA", "US"),
        ("Burlington NC", "US"), ("Grimes, IA 50111", "US"), ("Erie PA, 16502, 232 West 25th St", "US"),
        ("13329 FM 1488 Rd Magnolia TX 77354", "US"), ("Boise, ID - Main Site", "US"), ("US-CA-San Jose", "US"),
        ("Springfield, Illinois", "US"), ("Albuquerque, New Mexico", "US"), ("Remote, US", "US"),
        ("Rome, NY", "US"), ("Melbourne, FL", "US"),  # a US state code beats a world city of the same name
        # India keeps the sweep's own rule (filters.INDIA_RE / state codes)
        ("Bengaluru, Karnataka", "IN"), ("IND-Bangalore", "IN"), ("Bangalore, IN", "IN"),
        ("Hosur Krishnagiri TN", "IN"), ("Gurgaon", "IN"),
        # country names, ISO codes, regions and known cities
        ("Taichung, Taiwan", "TW"), ("Romania, Cluj-Napoca, Decembrie", "RO"), ("Dresden,DEU", "DE"),
        ("SGP - Woodlands", "SG"), ("JPN - TOKYO", "JP"), ("Japan - Tokyo", "JP"), ("Graz, AT", "AT"),
        ("Ramos Arizpe, MX", "MX"), ("Worksop, UK", "GB"), ("Belfast, Northern Ireland", "GB"),
        ("Nisku-Alberta-Canada", "CA"), ("CA.ON.Mississauga.2251 Speakman Drive", "CA"),
        ("CA-QC-LONGUEUIL-J01", "CA"), ("Toronto, ON", "CA"), ("Surrey, British Columbia", "CA"),
        ("Stuttgart, Baden-Wurttemberg", "DE"), ("London", "GB"), ("Getafe Area", "ES"),
        ("Healthway Medical Center - Abu Dhabi Abu Dhabi AZ", "AE"), ("Barcelona, CT, Spain", "ES"),
        # nothing explicit, or parts that disagree: unknown, never guessed
        ("2 Locations", None), ("Remote", None), ("", None), (None, None), ("Europe", None),
        ("Bengaluru; London", None), ("Hong Kong, Hong Kong; Singapore, Singapore", None),
        ("Austin, TX; Seattle, WA", "US"),
    ]

    def test_cases(self):
        bad = [(loc, roles.country_of(loc), want) for loc, want in self.CASES if roles.country_of(loc) != want]
        self.assertEqual(bad, [])


class ListedLocationTest(unittest.TestCase):
    def test_workday_primary_location_from_url(self):
        u = "https://intel.wd1.myworkdayjobs.com/External/job/India-Bengaluru/Engineer_JR1"
        self.assertEqual(roles.listed_location("2 Locations", u), "India Bengaluru")
        self.assertEqual(roles.listed_location("Bengaluru", u), "Bengaluru")  # a stated location is kept
        self.assertEqual(roles.listed_location("2 Locations", "https://example.com/job/India/1"), "2 Locations")
        self.assertEqual(roles.listed_location(None, None), "")

    def test_job_country(self):
        self.assertEqual(roles.job_country({"location": "Chennai, IN", "location_bucket": "us_located"}), "IN")
        self.assertEqual(roles.job_country({"location": "", "location_bucket": "india_remote"}), "IN")
        self.assertEqual(roles.job_country({"location": "", "platform": "keka"}), "IN")
        self.assertIsNone(roles.job_country({"location": "2 Locations"}))


class FactsTest(unittest.TestCase):
    def test_facts(self):
        row = {"title": "Backend Developer - Freshers", "location": "Bangalore (Hybrid)", "level": None}
        self.assertEqual(roles.facts(row, "IN", "job"),
                         {"family": "sde_backend", "level": "entry", "workplace": "hybrid", "city": "Bengaluru"})

    def test_internship_record(self):
        row = {"title": "Marketing", "location": "Gurgaon", "is_internship": True}
        self.assertEqual(roles.facts(row, "IN", "internship")["level"], "intern")
        self.assertEqual(roles.facts(row, "IN", "internship")["city"], "Gurugram")


if __name__ == "__main__":
    unittest.main()


class ScopeRulesTest(unittest.TestCase):
    """Served jobs are tech and early-career: titles from served rows that slipped through, and the
    early-career titles that must keep passing."""

    def test_senior_abbreviations_and_mts(self):
        self.assertEqual(roles.level_of("Princ Engr-Technology Strategy"), "lead_staff")  # job:ee65c35be07643b3e7ff
        self.assertEqual(roles.level_of("Princ Design Enablement Engineer PDK"), "lead_staff")
        self.assertEqual(roles.level_of("Member of Technical Staff - AI Training Data"), "lead_staff")  # job:c7bea6f42f7efba4a4f7
        self.assertEqual(roles.level_of("Sr Software Engineer"), "senior")
        self.assertIsNone(roles.level_of("Princeton Research Analyst"))

    def test_exec_office_is_a_team_not_a_title(self):
        self.assertIsNone(roles.level_of("Cybersecurity Operations Engineer (CIO Office)"))
        self.assertEqual(roles.level_of("CIO"), "director_plus")

    def test_early_career_titles_still_early(self):
        for title, level in (("Member of Technical Staff - New Grad", "entry"),
                             ("Member of Technical Staff, University Graduate", "entry"),
                             ("Software Engineer I", "entry"), ("Associate Software Engineer", "entry"),
                             ("Graduate Software Engineer", "entry"), ("Junior Data Engineer", "entry"),
                             ("Software Engineering Intern", "intern"), ("Data Analyst", None),
                             ("Software Engineer", None), ("Engineer II", "mid")):
            self.assertEqual(roles.level_of(title), level, title)

    def test_non_tech_families(self):
        self.assertEqual(roles.family_of("Assoc Analyst-Revenue Quality"), "finance")
        self.assertEqual(roles.family_of("Revenue Cycle Analyst"), "finance")
        self.assertEqual(roles.family_of("Donor Relations Specialist"), "marketing_growth")
        self.assertEqual(roles.family_of("Fundraising Professional"), "marketing_growth")
        self.assertEqual(roles.family_of("Health Information Specialist I - Temp"), "healthcare")
        self.assertEqual(roles.family_of("Medical Records Clerk"), "healthcare")
        for fam in ("finance", "marketing_growth", "healthcare"):
            self.assertFalse(roles.served_family(fam))

    def test_titles_with_no_role_noun_the_rules_know(self):
        for title, fam in (("Horticulture Extension Agent", "education"), ("4-H Agent", "education"),
                           ("Captain-Aviation", "skilled_trades"), ("Service Center Support PT", "customer_success_support"),
                           ("Landscape Specialist", "skilled_trades"), ("Client Exec", "sales"),
                           ("Mobile Food Processing Associate", "skilled_trades"),
                           ("CBL Christmas Photo Set Manager", "hospitality_retail"),
                           ("Licensed Clinical Practitioner", "healthcare"), ("Join our Graduate Talent Community", "hr_people"),
                           ("Board of Directors", "hr_people")):
            self.assertEqual(roles.family_of(title), fam, title)
            self.assertFalse(roles.served_family(fam), title)
        self.assertEqual(roles.family_of("Enterprise Security Intern (Summer 2027)"), "security")
        # only titles nothing else named: a role noun still wins
        self.assertEqual(roles.family_of("Talent Pool - Software Engineer"), "sde_general")
        for title in ("Drone Test Pilot", "Linux Intern", "Agent Builder"):
            self.assertTrue(roles.served_family(roles.family_of(title)), title)

    def test_tech_families_unchanged(self):
        for title, fam in (("Health Informatics Analyst", "it_support"), ("Revenue Data Engineer", "data_engineering"),
                           ("Software Engineer, Revenue Platform", "sde_general"), ("Data Analyst", "data_analytics"),
                           ("IT Support Specialist", "it_support")):
            self.assertEqual(roles.family_of(title), fam, title)
            self.assertTrue(roles.served_family(fam), title)
