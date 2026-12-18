"""pipeline.link_fronts: a board takes its employer's domain only from the employer's own
career site naming it (official data), never from a name."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import link_fronts as lf  # noqa: E402

WD = "micron.wd1.myworkdayjobs.com|micron|External"


def registry():
    return [{"platform": "eightfold", "token": "micron|micron.com", "company": "Micron"},
            {"platform": "workday", "token": WD, "company": "Micron Technology"},
            {"platform": "workday", "token": "micron.wd1.myworkdayjobs.com|micron|Campus", "company": "Micron"},
            {"platform": "workday", "token": "other.wd1.myworkdayjobs.com|other|External", "company": "Other"},
            {"platform": "phenom", "token": "careers.acme.com|us/en", "company_domain": "acme.com"},
            {"platform": "workday", "token": "acme.wd5.myworkdayjobs.com|acme|Jobs", "company_domain": "acme.org"}]


class PlanTest(unittest.TestCase):
    def test_every_site_of_the_fronted_tenant_takes_the_front_domain(self):
        plan = lf.plan_links(registry(), {"eightfold:micron|micron.com": ["workday:" + WD]})
        self.assertEqual(sorted(k for k, _d, _e in plan["domains"]),
                         sorted(["workday:" + WD, "workday:micron.wd1.myworkdayjobs.com|micron|Campus"]))
        self.assertTrue(all(d == "micron.com" for _k, d, _e in plan["domains"]))
        self.assertIn("eightfold:micron|micron.com", plan["domains"][0][2])
        self.assertEqual(plan["fronts"], [("eightfold:micron|micron.com", ["workday:" + WD])])

    def test_an_existing_different_domain_is_a_conflict_never_replaced(self):
        reg = registry()
        plan = lf.plan_links(reg, {"phenom:careers.acme.com|us/en": ["workday:acme.wd5.myworkdayjobs.com|acme|Other"]})
        self.assertEqual(plan["domains"], [])
        self.assertEqual(plan["conflicts"], [("workday:acme.wd5.myworkdayjobs.com|acme|Jobs", "acme.org", "acme.com")])
        lf.apply_links(reg, plan)
        self.assertEqual(reg[5]["company_domain"], "acme.org")

    def test_unknown_front_or_no_boards_links_nothing(self):
        self.assertEqual(lf.plan_links(registry(), {"eightfold:nope|x.com": ["workday:" + WD]})["domains"], [])
        self.assertEqual(lf.plan_links(registry(), {"eightfold:micron|micron.com": []})["domains"], [])

    def test_apply_writes_domain_evidence_and_fronts(self):
        reg = registry()
        n = lf.apply_links(reg, lf.plan_links(reg, {"eightfold:micron|micron.com": ["workday:" + WD]}))
        self.assertEqual(n, 3)
        self.assertEqual(reg[1]["company_domain"], "micron.com")
        self.assertTrue(reg[1]["domain_evidence"].startswith("employer career site"))
        self.assertEqual(reg[0]["fronts"], ["workday:" + WD])
        self.assertNotIn("company_domain", reg[3])


class ReadFrontTest(unittest.TestCase):
    def test_eightfold_careers_page_links_the_workday_board(self):
        html = 'x "https:\\/\\/micron.wd1.myworkdayjobs.com\\/en-US\\/External\\/login" y'
        boards, err = lf.read_front({"platform": "eightfold", "token": "micron|micron.com"},
                                    get_page=lambda u: (200, u, html, None))
        self.assertIsNone(err)
        self.assertEqual(boards, ["workday:" + WD])

    def test_a_failed_read_names_nothing(self):
        boards, err = lf.read_front({"platform": "eightfold", "token": "micron|micron.com"},
                                    get_page=lambda u: (403, u, "", "http_403"))
        self.assertIsNone(boards)
        self.assertEqual(err, "http_403")
        res = SimpleNamespace(error="phenom_search_http_403", postings=[], extra={})
        boards, err = lf.read_front({"platform": "phenom", "token": "careers.acme.com|us/en"},
                                    list_board=lambda p, t: res)
        self.assertIsNone(boards)

    def test_phenom_front_names_its_apply_board(self):
        res = SimpleNamespace(error=None, postings=[1], extra={"apply_url_sample": [
            "https://acme.wd5.myworkdayjobs.com/Acme_Careers/job/Pune/Intern_R-1/apply"]})
        boards, err = lf.read_front({"platform": "phenom", "token": "careers.acme.com|us/en"},
                                    list_board=lambda p, t: res)
        self.assertEqual(boards, ["workday:acme.wd5.myworkdayjobs.com|acme|Acme_Careers"])

    def test_front_domain(self):
        self.assertEqual(lf.front_domain({"platform": "eightfold", "token": "micron|micron.com"}), "micron.com")
        self.assertEqual(lf.front_domain({"platform": "phenom", "token": "careers.adobe.com|us/en"}), "adobe.com")
        self.assertEqual(lf.employer_tenant("workday", WD), "workday:micron.wd1.myworkdayjobs.com|micron")
        self.assertIsNone(lf.employer_tenant("greenhouse", "acme"))


if __name__ == "__main__":
    unittest.main()
