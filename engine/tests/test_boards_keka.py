import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import boards  # noqa: E402

HOST = "https://acme.keka.com"
GUID = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"

# The older Angular shell: the board GUID sits in the page.
EMBED_SHELL = ('<html><script src="/careers/embedjobs/js/{}"></script></html>'.format(GUID))

# Keka's 2026 careers template (cdn.keka.com/careers/v/2026): no GUID, an empty
# portalName meta, and the jobs read by its script from /careers/api/jobs/...
PORTAL_SHELL = (
    '<html><head><base href="/careers/" id="baseHref" />'
    '<meta name="portalName"></head><body><div id="kh-jobs-section"></div>'
    '<script src="https://cdn.keka.com/careers/v/2026/scripts/app/app.min.js"></script>'
    '</body></html>'
)
NAMED_PORTAL_SHELL = PORTAL_SHELL.replace(
    '<meta name="portalName">', '<meta name="portalName" content="campus">')

# What Keka serves (HTTP 200, after a redirect) for a careers site made private.
PRIVATE_SHELL = ('<!DOCTYPE html><html><head><title>Forbidden Access</title></head>'
                 '<body>403</body></html>')

PORTAL_JOBS = [
    {
        "id": "149453",
        "title": "Software Engineer Intern",
        "description": "<p>Build <b>things</b></p>",
        "jobLocations": [
            {"id": 1, "name": "Bengaluru", "city": "Bengaluru", "state": "KA",
             "countryCode": "IN", "countryName": "India"},
            {"id": 2, "name": "Bengaluru", "city": "Bengaluru", "state": "KA",
             "countryCode": "IN", "countryName": "India"},
        ],
        "jobType": "2",
        "experience": "0 - 2 years",
        "publishedOn": "2026-12-08T05:40:05.283Z",
    },
]


def fake_request(responses):
    """_request stand-in: url -> (status, body, error); unknown urls are 404."""
    calls = []

    def _req(url, **kw):
        calls.append(url)
        return responses.get(url, (404, None, "http_404"))

    return _req, calls


class KekaAdapterTest(unittest.TestCase):
    def test_embed_template_reads_guid_endpoint(self):
        req, calls = fake_request({
            HOST + "/careers/": (200, EMBED_SHELL, None),
            "{}/careers/api/embedjobs/default/active/{}".format(HOST, GUID): (
                200, [{"id": 7, "title": "Analyst", "jobLocations": [{"city": "Pune"}],
                       "createdOn": "2026-12-01T00:00:00Z"}], None),
        })
        with mock.patch.object(boards, "_request", side_effect=req):
            r = boards._keka("acme")
        self.assertIsNone(r.error)
        self.assertEqual([(p.job_id, p.title, p.location, p.url) for p in r.postings],
                         [("7", "Analyst", "Pune", HOST + "/careers/jobdetails/7")])
        self.assertEqual(calls[1], "{}/careers/api/embedjobs/default/active/{}".format(HOST, GUID))

    def test_2026_template_reads_portal_endpoint(self):
        req, calls = fake_request({
            HOST + "/careers/": (200, PORTAL_SHELL, None),
            HOST + "/careers/api/jobs/default/active": (200, PORTAL_JOBS, None),
        })
        with mock.patch.object(boards, "_request", side_effect=req):
            r = boards._keka("acme")
        self.assertIsNone(r.error)
        self.assertEqual(calls, [HOST + "/careers/", HOST + "/careers/api/jobs/default/active"])
        self.assertEqual(r.count, 1)
        p = r.postings[0]
        self.assertEqual(p.job_id, "149453")
        self.assertEqual(p.url, HOST + "/careers/jobdetails/149453")
        # Repeated location parts are said once; countryName is kept.
        self.assertEqual(p.location, "Bengaluru KA India")
        self.assertEqual(p.description, "Build things")
        self.assertEqual(p.posted_on, "2026-12-08T05:40:05.283Z")
        self.assertTrue(p.meta.get("posted_at", "").startswith("2026-12-08"))
        self.assertEqual(p.meta.get("employment_type"), "internship")

    def test_2026_template_named_portal(self):
        self.assertEqual(boards.keka_job_urls(HOST, "acme", NAMED_PORTAL_SHELL),
                         [HOST + "/careers/api/jobs/campus/active"])

    def test_both_signs_try_guid_first_then_portal(self):
        shell = PORTAL_SHELL.replace("</body>", '<i data-x="{}"></i></body>'.format(GUID))
        urls = boards.keka_job_urls(HOST, "acme", shell)
        self.assertEqual(urls[-1], HOST + "/careers/api/jobs/default/active")
        self.assertTrue(urls[0].endswith("/embedjobs/default/active/" + GUID))
        req, _ = fake_request({
            HOST + "/careers/": (200, shell, None),
            HOST + "/careers/api/jobs/default/active": (200, PORTAL_JOBS, None),
        })
        with mock.patch.object(boards, "_request", side_effect=req):
            r = boards._keka("acme")
        self.assertIsNone(r.error)
        self.assertEqual(r.count, 1)

    def test_empty_portal_board_is_empty_not_error(self):
        req, _ = fake_request({
            HOST + "/careers/": (200, PORTAL_SHELL, None),
            HOST + "/careers/api/jobs/default/active": (200, [], None),
        })
        with mock.patch.object(boards, "_request", side_effect=req):
            r = boards._keka("acme")
        self.assertIsNone(r.error)
        self.assertEqual(r.count, 0)

    def test_private_careers_page_is_blocked_not_read(self):
        req, calls = fake_request({HOST + "/careers/": (200, PRIVATE_SHELL, None)})
        with mock.patch.object(boards, "_request", side_effect=req):
            r = boards._keka("acme")
        self.assertEqual(r.error, "careers_private")
        self.assertEqual(r.status, 403)
        self.assertEqual(calls, [HOST + "/careers/"])  # nothing read around it
        from pipeline import admit_boards
        self.assertEqual(admit_boards.classify_check(r), admit_boards.BLOCKED)

    def test_unknown_shell_is_no_board_guid(self):
        req, _ = fake_request({HOST + "/careers/": (200, "<html>hello</html>", None)})
        with mock.patch.object(boards, "_request", side_effect=req):
            r = boards._keka("acme")
        self.assertEqual(r.error, "no_board_guid")


if __name__ == "__main__":
    unittest.main()
