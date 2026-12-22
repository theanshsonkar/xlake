"""Tech-first serving (owner decision 2026-12-13): job and internship rows whose role family
is not tech stay in the lake but are not served; ``other`` (no family named) still is."""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import removal_guard, roles  # noqa: E402
from pipeline import export_d1 as ex  # noqa: E402
from pipeline import publish_supabase as ps  # noqa: E402
from pipeline import sync_d1  # noqa: E402


def job(title, **kw):
    r = {"url": "https://boards.test/j/" + title.replace(" ", "-"), "title": title, "lifecycle": "open"}
    r.update(kw)
    return r


class TechFamiliesTest(unittest.TestCase):
    def test_tech_families_are_families(self):
        self.assertTrue(roles.TECH_FAMILIES <= set(roles.FAMILIES))
        self.assertEqual(len(roles.TECH_FAMILIES), 18)
        self.assertNotIn("other", roles.TECH_FAMILIES)

    def test_served_family(self):
        self.assertTrue(roles.served_family("sde_backend"))
        self.assertTrue(roles.served_family("core_engineering"))
        self.assertTrue(roles.served_family("other"))  # a missed tech title is never hidden
        self.assertTrue(roles.served_family(None))
        for fam in ("healthcare", "sales", "skilled_trades", "hospitality_retail", "finance", "operations",
                    "program_project", "consulting", "marketing_growth", "hr_people", "legal", "content",
                    "education", "customer_success_support"):
            self.assertFalse(roles.served_family(fam), fam)


class GateTest(unittest.TestCase):
    def test_non_tech_job_and_internship_not_served(self):
        self.assertFalse(ps.is_serving(job("Registered Nurse")))
        self.assertTrue(ps.is_serving(job("Marketing Intern", is_internship=True)))  # every field (2026-12-22)
        self.assertEqual(ps.unserved_reason(job("Registered Nurse")), "non_tech")
        self.assertEqual(ps.unserved_reason(job("Internship Talent Community", is_internship=True)), "non_tech")

    def test_tech_and_unknown_family_served(self):
        self.assertTrue(ps.is_serving(job("Software Engineer")))
        self.assertTrue(ps.is_serving(job("Engineer II")))
        self.assertTrue(ps.is_serving(job("Data Science Intern", is_internship=True)))
        self.assertTrue(ps.is_serving(job("Fellows")))  # family other
        self.assertIsNone(ps.unserved_reason(job("Fellows")))

    def test_department_counts(self):
        self.assertTrue(ps.is_serving(job("Associate", team="Engineering - Backend")))
        self.assertFalse(ps.is_serving(job("Associate", team="Sales")))

    def test_senior_rule_still_named_first(self):
        self.assertEqual(ps.unserved_reason(job("Registered Nurse", level="senior")), "senior_job")

    def test_other_types_untouched(self):
        self.assertTrue(ps.is_serving(job("Nursing Scholarship", record_type="programme")))
        self.assertTrue(ps.is_serving(job("Sales Hackathon", record_type="hackathon")))

    def test_route_drops_non_tech(self):
        rows = [job("Software Engineer", company_name="Acme", is_live=True, last_seen="2026-12-13T00:00:00Z"),
                job("Registered Nurse", company_name="Acme", is_live=True, last_seen="2026-12-13T00:00:00Z")]
        routed = ex.route(rows)
        self.assertEqual([r["title"] for r in routed["jobs"]], ["Software Engineer"])

    def test_removal_is_a_rule_removal(self):
        self.assertEqual(removal_guard.classify("non_tech"), removal_guard.RULE)


class D1RemovalTest(unittest.TestCase):
    def test_large_non_tech_removal_is_applied_not_guarded(self):
        # 70 of 100 served rows become non_tech: an intentional rule change, not a bad read
        now = datetime(2026, 12, 13, tzinfo=timezone.utc)
        existing = {"job:%d" % i: {"id": "job:%d" % i, "src": "jobs-workday", "h": "x", "status": "open"}
                    for i in range(100)}
        cur = [{"id": "job:%d" % i} for i in range(30)]
        explained = {"job:%d" % i: ("Registered Nurse", "non_tech") for i in range(30, 100)}
        st = sync_d1.Stats()
        plan = sync_d1._plan("jobs", "jobs-workday", cur, existing, now, set(), st, explained)
        self.assertEqual(len([k for k, _, _ in plan if k == "delete"]), 70)
        self.assertNotIn("guarded_deletes", st.c)
        self.assertIn("rule: non_tech=70", st.plan[0]["delete_split"])


if __name__ == "__main__":
    unittest.main()
