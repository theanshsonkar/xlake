import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402
from pipeline import admit_boards, enumerate_boards, resolve  # noqa: E402


def job(jid, title, desc_ref, offices, **kw):
    j = {
        "id": jid, "account_id": 1291, "title": title, "listed": True,
        "kind": "internal_and_external", "is_confidential": False,
        "on_career_page": True, "launch_at": "2026-08-11T06:02:43.000Z", "end_at": None,
        "ats_job": {
            "job_description": desc_ref, "workplace": "office",
            "employment_type": "full_time", "work_type_name": "Full time",
            "ats_department": {"id": 1, "name": "Engineering", "depth": 0},
            "offices": offices,
        },
    }
    j.update(kw)
    return j


BLR = {"id": 1, "name": "Acme BLR", "location": "Bengaluru, Karnataka, India",
       "country": "India", "country_code": "IN", "city": "Bengaluru"}
SF = {"id": 2, "name": "SF", "location": "San Francisco, California, United States",
      "country": "United States", "country_code": "US"}

JOBS = [
    job(5565, "Software Development Engineer 1", "$1e", [BLR]),
    job(5566, "Data Science Intern", "$1f", [BLR, BLR, SF],
        ats_job={"job_description": "$1f", "workplace": "hybrid",
                 "employment_type": "internship", "offices": [BLR, BLR, SF],
                 "compensation": {"base_salary": {"currency": "INR", "interval": "monthly",
                                                  "min_amount": "40000.00",
                                                  "max_amount": "60000.00"}}}),
    job(5567, "Internal only", "$20", [BLR], kind="internal"),
    job(5568, "Unlisted", "$20", [BLR], listed=False),
    job(5569, "Confidential", "$20", [BLR], is_confidential=True),
]

# Text rows are length-prefixed in UTF-8 BYTES and not newline-terminated; the
# first description holds a multi-byte character so a char count would misread.
DESC_1 = "<p>Build payments — at scale</p>"
DESC_2 = "<p>Learn <b>models</b></p>"


def text_row(key, text):
    return "{}:T{:x},{}".format(key, len(text.encode("utf-8")), text)


FLIGHT = ('1:"$Sreact.fragment"\n'
          + text_row("1e", DESC_1) + text_row("1f", DESC_2)
          + '21:["$","$L1f",null,{"jobs":' + json.dumps(JOBS) + ',"accountName":"acme"}]\n')

JSONLD = ('<script type="application/ld+json">{"@context":"https://schema.org/",'
          '"@type":"Organization","name":"Acme Payments Private Limited",'
          '"url":"https://www.acme.com/","logo":"https://assets.kula.ai/images/career/x"}'
          '</script>')


def page(flight=FLIGHT, head=JSONLD):
    half = len(flight) // 2
    pushes = "".join(
        "<script>self.__next_f.push([1,{}])</script>".format(json.dumps(part))
        for part in (flight[:half], flight[half:]))
    return ("<html><head>{}</head><body><script>(self.__next_f=self.__next_f||[])"
            ".push([0])</script>{}</body></html>".format(head, pushes))


class KulaAdapterTest(unittest.TestCase):
    def read(self, body, status=200, error=None):
        with mock.patch.object(boards, "_request",
                               return_value=(status, body, error)) as req:
            r = boards._kula("acme")
        return r, req

    def test_board_page_is_read_and_filtered(self):
        r, req = self.read(page())
        req.assert_called_once_with("https://careers.kula.ai/acme", want_json=False)
        self.assertIsNone(r.error)
        self.assertEqual([p.job_id for p in r.postings], ["5565", "5566"])
        a, b = r.postings
        self.assertEqual(a.url, "https://careers.kula.ai/acme/5565")
        self.assertEqual(a.location, "Bengaluru, Karnataka, India")
        self.assertEqual(a.description, "Build payments — at scale")
        self.assertEqual(a.meta["employment_type"], "full-time")
        self.assertEqual(a.meta["workplace"], "onsite")
        self.assertEqual(a.meta["team"], "Engineering")
        self.assertTrue(a.meta["posted_at"].startswith("2026-08-11"))
        self.assertEqual(b.description, "Learn models")
        self.assertEqual(b.location,
                         "Bengaluru, Karnataka, India; San Francisco, California, United States")
        self.assertEqual(b.locations, ["Bengaluru, Karnataka, India",
                                       "San Francisco, California, United States"])
        self.assertEqual(b.meta["employment_type"], "internship")
        self.assertEqual(b.meta["workplace"], "hybrid")
        self.assertEqual(b.meta["salary_currency"], "INR")
        self.assertEqual(b.meta["salary_interval"], "month")

    def test_employer_identity_from_organization_jsonld(self):
        r, _ = self.read(page())
        self.assertEqual(r.extra["company_display_name"], "Acme Payments Private Limited")
        self.assertEqual(r.extra["company_domain"], "acme.com")

    def test_kula_own_host_is_never_the_employer_domain(self):
        head = JSONLD.replace("https://www.acme.com/", "https://hire.kula.ai/")
        r, _ = self.read(page(head=head))
        self.assertNotIn("company_domain", r.extra)

    def test_empty_board_is_empty_not_error(self):
        flight = '21:["$","$L1f",null,{"jobs":[],"accountName":"acme"}]\n'
        r, _ = self.read(page(flight=flight))
        self.assertIsNone(r.error)
        self.assertEqual(r.count, 0)

    def test_page_without_job_list_is_an_error(self):
        r, _ = self.read(page(flight='1:"$Sreact.fragment"\n'))
        self.assertEqual(r.error, "no_job_list")

    def test_http_error_is_returned(self):
        r, _ = self.read(None, status=404, error="http_404")
        self.assertEqual(r.error, "http_404")
        self.assertEqual(admit_boards.classify_check(r), admit_boards.DEAD)

    def test_text_rows_walk_byte_lengths(self):
        rows = boards.kula_text_rows(FLIGHT)
        self.assertEqual(rows["1e"], DESC_1)
        self.assertEqual(rows["1f"], DESC_2)


class KulaDiscoveryTest(unittest.TestCase):
    def test_registered_everywhere(self):
        self.assertIn("kula", boards.PLATFORMS)
        self.assertIn("kula", resolve.READABLE)
        self.assertEqual(admit_boards.PLATFORM_POLICY.get("kula"), "admit")
        self.assertIn("kula", enumerate_boards.SOURCES)

    def test_resolver_finds_board_on_careers_page(self):
        html = ('<a href="https://careers.kula.ai/_next/static/x.js"></a>'
                '<a href="https://careers.kula.ai/cashfree/5565-sde-1">Jobs</a>')
        platform, token, _ev = resolve._scan(html, "https://www.cashfree.com/careers")
        self.assertEqual((platform, token), ("kula", "cashfree"))

    def test_kula_host_is_not_a_company_domain(self):
        self.assertIsNone(resolve.normalize_company_domain("careers.kula.ai/acme"))

    def test_admission_evidence_names_the_board(self):
        e = admit_boards.build_entry("kula", "acme", "acme", 12)
        self.assertTrue(e["evidence"].startswith("careers.kula.ai/acme "))


if __name__ == "__main__":
    unittest.main()
