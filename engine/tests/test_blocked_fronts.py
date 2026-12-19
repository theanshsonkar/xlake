"""pipeline.blocked_fronts: discovery of the employer's own careers site for blocked boards."""
import os
import sys
import unittest
import urllib.parse
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import blocked_fronts as bf, resolve  # noqa: E402

A = "acme.wd5.myworkdayjobs.com|acme|Ext"
B = "beta.wd1.myworkdayjobs.com|beta|Ext"
C = "gamma.wd1.myworkdayjobs.com|gamma|Ext"


def res(platform=None, token=None, error=None, vendor=()):
    return SimpleNamespace(platform=platform, token=token, error=error, evidence="ev",
                           careers_url="https://x/careers", vendor_hint=list(vendor))


class BlockedFrontsTest(unittest.TestCase):
    def test_only_blocked_unfronted_boards_are_checked(self):
        registry = [{"platform": "workday", "token": A}, {"platform": "workday", "token": B},
                    {"platform": "workday", "token": C},
                    {"platform": "phenom", "token": "careers.beta.com|us/en", "fronts": ["workday:" + B]}]
        access = {"workday:" + A.lower(): "blocked", "workday:" + B.lower(): "blocked",
                  "workday:" + C.lower(): "readable"}
        todo, done = bf.blocked_entries(registry, access)
        self.assertEqual([e["token"] for e in todo], [A])
        self.assertEqual([e["token"] for e in done], [B])

    def test_classify(self):
        self.assertEqual(bf.classify(res("phenom", "careers.acme.com|us/en"), "workday"), bf.CANDIDATE)
        self.assertEqual(bf.classify(res("workday", A), "workday"), bf.SAME_PLATFORM)
        self.assertEqual(bf.classify(res("bespoke"), "workday"), bf.CUSTOM)
        self.assertEqual(bf.classify(res("smartrecruiters", "acme"), "workday"), bf.CUSTOM)
        self.assertEqual(bf.classify(res(error="bot_blocked"), "workday"), bf.BLOCKED)
        self.assertEqual(bf.classify(res(error="no_careers_page_found"), "workday"), bf.UNKNOWN)

    def test_row_domains_take_the_most_common(self):
        rows = [{"platform": "workday", "token": A, "company_domain": "acme.com"}] * 2 + [
            {"platform": "workday", "token": A, "company_domain": "other.com"}]
        self.assertEqual(bf.row_domains(rows), {("workday", A): "acme.com"})

    def test_run_writes_a_candidate_that_names_the_board_it_would_replace(self):
        entries = [{"platform": "workday", "token": A, "company": "Acme"},
                   {"platform": "workday", "token": B, "company": "Beta"}]
        out = bf.run(entries, {("workday", A): ("acme.com", "registry")},
                     lambda name, dom: res("phenom", "careers.acme.com|us/en"), workers=1)
        self.assertEqual(out[0]["candidate"]["replaces"], ["workday:" + A])
        self.assertEqual(out[0]["candidate"]["source"], bf.SOURCE)
        self.assertEqual((out[1]["outcome"], out[1]["why"]), (bf.UNKNOWN, "no_official_domain"))
        s = bf.summary(out, 0)
        self.assertEqual(s["outcomes"][bf.CANDIDATE], 1)

    def test_no_employer_is_started_after_the_time_budget(self):
        entries = [{"platform": "workday", "token": A, "company": "Acme"},
                   {"platform": "workday", "token": B, "company": "Beta"}]
        doms = {("workday", A): ("acme.com", "registry"), ("workday", B): ("beta.com", "registry")}
        ticks = iter([0, 1, 99])
        out = bf.run(entries, doms, lambda n, d: res("phenom", "careers." + d + "|us/en"), workers=1,
                     max_seconds=10, clock=lambda: next(ticks))
        self.assertEqual([o["outcome"] for o in out], [bf.CANDIDATE, bf.UNKNOWN])
        self.assertEqual(out[1]["why"], "out_of_time")

    def test_name_keys_ignore_legal_suffixes_and_a_leading_the(self):
        self.assertEqual(bf.name_key("The Acme Company, Inc."), bf.name_key("Acme"))
        self.assertNotEqual(bf.name_key("Acme Health"), bf.name_key("Acme"))
        self.assertEqual(bf.title_variants("Acme, Inc.")[:3], ["Acme, Inc.", "Acme", "Acme (company)"])

    def test_registry_domain_of_the_same_company_is_used_when_unambiguous(self):
        reg = [{"platform": "greenhouse", "token": "acme", "company": "Acme Inc.", "company_domain": "acme.com"},
               {"platform": "lever", "token": "dup", "company": "Dup", "company_domain": "dup.com"},
               {"platform": "ashby", "token": "dup2", "company": "Dup Corp", "company_domain": "dup.io"},
               {"platform": "workday", "token": A, "company": "Acme"}]
        by = bf.registry_domains(reg)
        self.assertEqual(by[bf.name_key("Acme")][0], "acme.com")
        self.assertNotIn(bf.name_key("Dup"), by)              # two domains: ambiguous
        got = bf.find_domains([reg[3]], {}, by, lambda url: (None, "x"))
        self.assertEqual(got[("workday", A)][0], "acme.com")

    def test_wikipedia_titles_are_tried_in_turn(self):
        page = '<table class="infobox vcard"><tr><th>Website</th><td><a href="https://www.acme.com/">acme.com</a></td></tr></table>'
        asked = []

        def fetch(url):
            asked.append(url)
            return (page, None) if urllib.parse.unquote(url).endswith("Acme_(company)") else (None, "http_404")
        dom, ev = bf.wiki_domain("Acme", fetch)
        self.assertEqual(dom, "acme.com")
        self.assertEqual(len(asked), 2)

    def test_vendor_hints(self):
        self.assertEqual(resolve.vendor_hints('src="https://careers-acme.icims.com/jobs"'), ["icims"])
        self.assertEqual(resolve.vendor_hints("<p>plain</p>"), [])


if __name__ == "__main__":
    unittest.main()
