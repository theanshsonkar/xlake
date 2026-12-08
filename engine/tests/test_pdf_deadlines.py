"""Official PDFs in the deadline follow-up: the pdftotext wrapper (core.pdftext), the PDF read in
core.webfetch, PDF link selection and the programme-name gate (core.deadline_followup), the
follow-up state per outcome (programme_core._date_followup), and PDF evidence in rechecks."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from categories import guideline_funding as gf  # noqa: E402
from categories import programme_core as pc  # noqa: E402
from categories.programme_core import ProgrammeConfig, collect as core_collect  # noqa: E402
from core import deadline_followup as fu  # noqa: E402
from core import pdftext, webfetch  # noqa: E402

PDF_BYTES = b"%PDF-1.4\n...fake..."
CALL_TEXT = ("Indian Academy of Sciences\nIAS-INSA-NASI Summer Research Fellowship\nProgramme 2027\n\n"
             "Applications are invited from students and teachers.\n\f"
             "Important dates\n\nLast date for receipt of online applications: 31 December 2026\n\n"
             "Selection results will be announced by 15 March 2027.\n")


def done(stdout=b"", code=0):
    return subprocess.CompletedProcess(["pdftotext"], code, stdout=stdout, stderr=b"")


def tiny_pdf(lines):
    """A one-page PDF with the given text lines (Helvetica), built with correct xref offsets."""
    stream = "BT /F1 11 Tf 40 800 Td 14 TL " + " ".join(
        "({}) '".format(line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")) for line in lines) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        "<< /Length {} >>\nstream\n{}\nendstream".format(len(stream), stream),
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write("{} 0 obj\n{}\nendobj\n".format(number, body).encode("latin-1"))
    xref = out.tell()
    out.write("xref\n0 {}\n0000000000 65535 f \n".format(len(objects) + 1).encode())
    for offset in offsets:
        out.write("{:010d} 00000 n \n".format(offset).encode())
    out.write("trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{}\n%%EOF\n".format(len(objects) + 1, xref).encode())
    return out.getvalue()


class PdfTextWrapper(unittest.TestCase):
    WHICH = staticmethod(lambda name: "/usr/bin/pdftotext")

    def test_ok_text_with_pages(self):
        result = pdftext.extract(PDF_BYTES, runner=lambda *a, **k: done(CALL_TEXT.encode()), which=self.WHICH)
        self.assertEqual((result.ok, result.reason), (True, "ok"))
        self.assertIn("IAS-INSA-NASI", pdftext.head_text(result.text, 1))
        self.assertNotIn("Last date", pdftext.head_text(result.text, 1))

    def test_failures_are_results_never_raises(self):
        def timeout(*a, **k):
            raise subprocess.TimeoutExpired("pdftotext", 1)

        def broken(*a, **k):
            raise OSError("exec format error")
        cases = [
            (dict(data=b""), "empty"),
            (dict(data=b"<html>login</html>"), "not_pdf"),
            (dict(data=PDF_BYTES, max_bytes=5), "too_large"),
            (dict(data=PDF_BYTES, which=lambda name: None), "no_pdftotext"),
            (dict(data=PDF_BYTES, runner=timeout), "timeout"),
            (dict(data=PDF_BYTES, runner=broken), "failed"),
            (dict(data=PDF_BYTES, runner=lambda *a, **k: done(code=1)), "failed"),
            (dict(data=PDF_BYTES, runner=lambda *a, **k: done(b"\f \n\f")), "no_text"),  # a scan
        ]
        for kwargs, reason in cases:
            kwargs.setdefault("which", self.WHICH)
            kwargs.setdefault("runner", lambda *a, **k: self.fail("must not run"))
            result = pdftext.extract(kwargs.pop("data"), **kwargs)
            self.assertEqual((result.ok, result.text, result.reason), (False, "", reason))

    def test_html_wrapping_keeps_paragraphs_and_pages(self):
        page = pdftext.to_html("Alpha & Beta\nFellowship\n\nSecond para\fPage two\fPage three")
        self.assertTrue(pdftext.is_pdf_page(page))
        self.assertFalse(pdftext.is_pdf_page("<html><title>x</title></html>"))
        self.assertIn("<p>Alpha &amp; Beta Fellowship</p>", page)
        self.assertEqual(pdftext.page_head(page), "Alpha & Beta Fellowship Second para Page two")
        self.assertEqual(pdftext.page_head(page, 1), "Alpha & Beta Fellowship Second para")

    @unittest.skipUnless(pdftext.available(), "pdftotext not installed")
    def test_real_pdftotext_on_a_tiny_pdf(self):
        result = pdftext.extract(tiny_pdf(["Alpha Beta Fellowship 2027", "Last date for applications: 15 January 2027"]))
        self.assertTrue(result.ok, result.reason)
        self.assertIn("Alpha Beta Fellowship 2027", result.text)
        self.assertIn("15 January 2027", result.text)

    def test_guideline_funding_uses_the_wrapper(self):
        with patch.object(gf.pdftext, "available", return_value=False):
            self.assertIsNone(gf.pdf_text("https://scholarships.gov.in/x.pdf"))


class FakeResponse:
    def __init__(self, body, headers):
        self._body, self.headers = body, headers

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]


class WebfetchPdf(unittest.TestCase):
    def test_pdf_response_becomes_text_page(self):
        with patch.object(webfetch.pdftext, "extract", return_value=pdftext.PdfText(True, "Call\fDates", "ok")):
            page, err = webfetch._read_any(FakeResponse(PDF_BYTES, {"Content-Type": "application/pdf"}), 1000)
        self.assertIsNone(err)
        self.assertTrue(pdftext.is_pdf_page(page))

    def test_too_large_by_header_is_skipped_unread(self):
        resp = FakeResponse(PDF_BYTES, {"Content-Type": "application/pdf", "Content-Length": "9000000"})
        resp.read = lambda n=-1: self.fail("must not read")
        self.assertEqual(webfetch._read_any(resp, 5_000_000), ("", "pdf_skip:too_large"))

    def test_too_large_body_and_unreadable_are_skips(self):
        big = PDF_BYTES + b"x" * 100
        self.assertEqual(webfetch._read_any(FakeResponse(big, {"Content-Type": "application/pdf"}), 50),
                         ("", "pdf_skip:too_large"))
        with patch.object(webfetch.pdftext, "extract", return_value=pdftext.PdfText(False, "", "no_text")):
            self.assertEqual(webfetch._read_any(FakeResponse(PDF_BYTES, {}), 1000), ("", "pdf_skip:no_text"))

    def test_html_reads_as_before(self):
        page, err = webfetch._read_any(FakeResponse(b"<p>Hi</p>", {"Content-Type": "text/html"}), 1000)
        self.assertEqual((page, err), ("<p>Hi</p>", None))


class PdfLinkRules(unittest.TestCase):
    BASE = "https://www.alpha.ac.in/programmes/srf/"

    def test_cues_exclusions_and_same_site(self):
        links = [
            ("Click here", "/docs/Advertisement_SRF_2027.pdf"),             # call, by file name
            ("Important dates (PDF)", "/download.php?id=7"),               # dates, anchor says PDF
            ("Brochure", "https://portal.alpha.ac.in/files/brochure.pdf"),  # same registrable domain
            ("Guidelines", "/wp-content/uploads/2026/10/guidelines.pdf"),  # upload folders are fine
            ("Announcement", "/Resources/News/SRFP2027_Announcement.pdf"), # a call filed under News
            ("Result of SRF 2026", "/docs/notification-result.pdf"),       # results
            ("Merit list", "/docs/srf-merit.pdf"),
            ("Tender notice", "/docs/tender.pdf"),
            ("Answer key", "/docs/answer-key.pdf"),
            ("Notification", "/press/notification.pdf"),                   # press folder
            ("SRFP news", "/docs/srfp-news.pdf"),                           # a news file
            ("Notification", "https://other.example/notification.pdf"),    # other site
            ("Notification", "https://a.gov.in/n.pdf"),                    # public suffix, other org
            ("Annual report", "/docs/annual-report.pdf"),
            ("Photo", "/docs/campus.pdf"),                                 # no cue
            ("Important dates", "/dates"),                                 # HTML page, not a PDF
        ]
        self.assertEqual(fu.pdf_links(links, self.BASE, 10), [
            "https://www.alpha.ac.in/download.php?id=7",
            "https://www.alpha.ac.in/docs/Advertisement_SRF_2027.pdf",
            "https://www.alpha.ac.in/Resources/News/SRFP2027_Announcement.pdf",
            "https://portal.alpha.ac.in/files/brochure.pdf",
            "https://www.alpha.ac.in/wp-content/uploads/2026/10/guidelines.pdf",
        ])

    def test_pdfs_rank_after_html_date_pages_within_the_limit(self):
        links = [("Guidelines", "/docs/guidelines.pdf"), ("Notification", "/docs/notification.pdf"),
                 ("Key dates", "/key-dates"), ("Apply", "/apply"), ("FAQ", "/faq")]
        self.assertEqual(fu.followup_links(links, self.BASE, 5), [
            ("https://www.alpha.ac.in/key-dates", "page"), ("https://www.alpha.ac.in/docs/notification.pdf", "pdf"),
            ("https://www.alpha.ac.in/apply", "page"), ("https://www.alpha.ac.in/docs/guidelines.pdf", "pdf"),
            ("https://www.alpha.ac.in/faq", "page")])
        self.assertEqual(len(fu.followup_links(links, self.BASE)), fu.DATE_PAGES)
        self.assertEqual(fu.date_links(links, self.BASE, 5), [
            "https://www.alpha.ac.in/key-dates", "https://www.alpha.ac.in/apply",
            "https://www.alpha.ac.in/faq"])  # HTML rules unchanged

    def test_pdf_names_programme(self):
        name, org = "IAS-INSA-NASI Summer Research Fellowship Programme", "Indian Academy of Sciences"
        self.assertTrue(fu.pdf_names_programme(pdftext.head_text(CALL_TEXT), name, org))
        self.assertTrue(fu.pdf_names_programme("Summer Research Fellowship of IAS and INSA", name, org))  # 2 of 3
        self.assertFalse(fu.pdf_names_programme("INSA Medal for Young Scientists 2027", name, org))
        self.assertFalse(fu.pdf_names_programme("Alpha", "Fellowship", ""))  # no distinctive word


class PdfFollowupCollect(unittest.TestCase):
    SEED = {"source_id": "a", "programme_id": "alpha-srf", "programme_name": "Alpha Beta Summer Research Fellowship",
            "organizer": "Alpha Institute", "official_url": "https://alpha.ac.in/srf"}
    FIRST = "<h1>Alpha Beta Summer Research Fellowship</h1><p>Official fellowship programme information.</p>{}"
    PDF_URL = "https://alpha.ac.in/docs/srf-notification-2027.pdf"
    LINK = "<a href='/docs/srf-notification-2027.pdf'>Notification</a>"
    CALL = ("Alpha Institute\nAlpha Beta Summer Research Fellowship 2027\n\nApplications are invited.\n\f"
            "Last date for receipt of applications: 15 January 2027\n\nCourse starts on 1 May 2027.\n")

    def run_collect(self, pdfs, td, links=None, pages=None, when=datetime(2026, 12, 8, tzinfo=timezone.utc),
                    robots_patch=True):
        calls = []

        def fetch(url):
            calls.append(("page", url))
            if url == self.SEED["official_url"]:
                return self.FIRST.format(self.LINK if links is None else links), url
            if pages and url in pages:
                return pages[url], url
            raise AssertionError(url)

        def pdf_fetch(url):
            calls.append(("pdf", url))
            value = pdfs[url]
            if isinstance(value, Exception):
                raise value
            return value, url

        cfg = ProgrammeConfig(category="fellowship", opportunity_type="fellowship", source_registry=(self.SEED,),
                              observations_path="", verifications_path="", needs_confirmation_floor=True,
                              next_cycle=True)
        with patch("categories.programme_core.robots.allowed", return_value=(True, "ok")) if robots_patch \
                else contextlib.nullcontext():
            result = core_collect(cfg, fetch=fetch, checked_at=when, lake_path=os.path.join(td, "lake.json"),
                                  observations_path=os.path.join(td, "fellowship_observations.json"),
                                  pdf_fetch=pdf_fetch)
        with open(os.path.join(td, "fellowship_deadline_followups.json")) as handle:
            state = json.load(handle)
        return result["records"][0], state.get("alpha-srf"), calls

    def test_found_deadline_quotes_the_pdf_and_keeps_the_official_page(self):
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({self.PDF_URL: pdftext.to_html(self.CALL)}, td)
        self.assertEqual(record["deadline"], "2027-01-15")
        self.assertEqual(record["official_url"], self.SEED["official_url"])
        evidence = record["official_evidence"]["deadline"]
        self.assertEqual(evidence["url"], self.PDF_URL)
        self.assertIn("15 January 2027", evidence["quote"])
        self.assertLessEqual(len(evidence["quote"]), 300)
        # verbatim PDF text (the page reader ends each paragraph with a full stop)
        self.assertIn(" ".join(evidence["quote"].split()).rstrip("."), " ".join(self.CALL.split()))
        self.assertEqual((state["outcome"], state["url"]), ("found", self.PDF_URL))

    def test_passed_deadline_in_the_pdf_gives_the_next_cycle(self):
        call = self.CALL.replace("15 January 2027", "15 November 2026").replace("1 May 2027", "1 May 2026")
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({self.PDF_URL: pdftext.to_html(call)}, td)
        self.assertEqual((record["programme_status"], record["last_deadline"]), ("upcoming", "2026-11-15"))
        self.assertEqual(state["outcome"], "found")

    def test_an_old_call_pdf_is_not_this_cycle(self):
        call = self.CALL.replace("15 January 2027", "15 January 2019").replace("1 May 2027", "1 May 2019")
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({self.PDF_URL: pdftext.to_html(call)}, td)
        self.assertIsNone(record.get("last_deadline"))
        self.assertIsNone(record["deadline"])
        self.assertEqual(state["outcome"], "not_found")

    def test_an_event_date_alone_is_never_a_deadline(self):
        call = "Alpha Beta Summer Research Fellowship 2027\n\nCourse starts on 1 May 2027.\n"
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({self.PDF_URL: pdftext.to_html(call)}, td)
        self.assertIsNone(record["deadline"])
        self.assertEqual(state["outcome"], "not_found")

    def test_pdf_of_another_programme_does_not_count(self):
        call = self.CALL.replace("Alpha Beta Summer Research Fellowship", "Gamma Delta Prize")
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({self.PDF_URL: pdftext.to_html(call)}, td)
        self.assertIsNone(record["deadline"])
        self.assertEqual(state["outcome"], "not_found")

    def test_name_only_after_the_head_pages_does_not_count(self):
        call = "Alpha Institute circular\f\fAlpha Beta Summer Research Fellowship\n\nLast date: 15 January 2027\n"
        with tempfile.TemporaryDirectory() as td:
            record, _, _ = self.run_collect({self.PDF_URL: pdftext.to_html(call)}, td)
        self.assertIsNone(record["deadline"])

    def test_an_html_answer_from_a_pdf_link_is_not_pdf_evidence(self):
        page = "<title>Alpha Beta Summer Research Fellowship</title><p>Last date: 15 January 2027</p>"
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({self.PDF_URL: page}, td)
        self.assertIsNone(record["deadline"])
        self.assertEqual(state["outcome"], "not_found")

    def test_skipped_pdf_changes_nothing_and_is_not_a_failure(self):
        for reason in ("too_large", "no_text", "no_pdftotext"):
            with tempfile.TemporaryDirectory() as td:
                record, state, _ = self.run_collect({self.PDF_URL: RuntimeError(pdftext.SKIP_PREFIX + reason)}, td)
            self.assertIsNone(record["deadline"])
            self.assertEqual(state["outcome"], "not_found")

    def test_failed_and_refused_reads_back_off(self):
        with tempfile.TemporaryDirectory() as td:
            record, state, _ = self.run_collect({self.PDF_URL: TimeoutError("slow")}, td)
        self.assertIsNone(record["deadline"])
        self.assertEqual((state["outcome"], state["retry_after"], state["fail_count"]), ("fetch_failed", "2026-12-09", 1))
        with tempfile.TemporaryDirectory() as td:
            _, state, _ = self.run_collect({self.PDF_URL: RuntimeError("http_403")}, td)
        self.assertEqual(state["outcome"], "blocked")

    def test_robots_refused_pdf_is_blocked_and_never_fetched(self):
        def allowed(url):
            return (not url.endswith(".pdf"), "ok")
        with tempfile.TemporaryDirectory() as td, patch.object(pc, "robots") as robots:
            robots.allowed.side_effect = allowed
            record, state, calls = self.run_collect({self.PDF_URL: pdftext.to_html(self.CALL)}, td,
                                                    robots_patch=False)
        self.assertIsNone(record["deadline"])
        self.assertEqual(state["outcome"], "blocked")
        self.assertNotIn(("pdf", self.PDF_URL), calls)

    def test_html_date_page_is_read_before_the_pdf(self):
        links = "<a href='/key-dates'>Key dates</a>" + self.LINK
        page = "<title>Key dates | Alpha Beta Summer Research Fellowship</title><p>Application deadline: 20 January 2027.</p>"
        with tempfile.TemporaryDirectory() as td:
            record, _, calls = self.run_collect({self.PDF_URL: pdftext.to_html(self.CALL)}, td, links=links,
                                                pages={"https://alpha.ac.in/key-dates": page})
        self.assertEqual(record["deadline"], "2027-01-20")
        self.assertNotIn(("pdf", self.PDF_URL), calls)

    def test_capped_run_records_nothing(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {pc.HOP_LIMIT_ENV: "0"}):
            record, state, calls = self.run_collect({self.PDF_URL: pdftext.to_html(self.CALL)}, td)
        self.assertIsNone(record["deadline"])
        self.assertIsNone(state)
        self.assertNotIn(("pdf", self.PDF_URL), calls)


class PdfEvidenceRecheck(unittest.TestCase):
    def test_quote_from_a_pdf_reconfirms(self):
        pdf_url = "https://alpha.ac.in/docs/call.pdf"
        rec = {"programme_id": "p1", "official_url": "https://alpha.ac.in/srf", "recheck_after": "2026-01-01",
               "official_evidence": {"deadline": {"quote": "Last date for R&D applications: 15 January 2027",
                                                  "url": pdf_url}}}
        pages = {"https://alpha.ac.in/srf": "<p>SRF</p>",
                 pdf_url: pdftext.to_html("Call\n\nLast date for R&D\napplications: 15 January 2027\n")}
        result = pc.recheck_official_urls([rec], fetch=lambda url: (200, url, pages[url], None),
                                          checked_at=datetime(2026, 12, 8, tzinfo=timezone.utc))
        self.assertIn("p1", result.reconfirmed)


if __name__ == "__main__":
    unittest.main()
