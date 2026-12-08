"""Text of an official PDF (bytes -> text) with the ``pdftotext`` binary (poppler-utils).

Pure apart from running ``pdftotext`` on a temporary file. Never raises into a run: every
failure is a ``PdfText`` with ``ok=False`` and a reason (``no_pdftotext``, ``empty``,
``not_pdf``, ``too_large``, ``timeout``, ``failed``, ``no_text``). A PDF with no text
layer (a scan) gives ``no_text``; nothing is guessed from it.

``to_html`` wraps extracted text as a minimal HTML page (one ``<p>`` per paragraph, page
breaks kept as paragraph breaks) marked ``xlake-source=pdf``, so the HTML readers (the
programme parser's date roles, quote rechecks) read it unchanged; ``is_pdf_page`` tells
such a page apart from a real HTML page.
"""
from __future__ import annotations

import html as _html
import os
import re
import shutil
import subprocess
import tempfile
from typing import Callable, List, NamedTuple, Optional

MAX_BYTES = 5_000_000     # a bigger PDF is skipped, never read in part
TIMEOUT = 60              # seconds for one pdftotext run
HEAD_PAGES = 2            # pages that must name the programme (title page, first page of a call)
PDF_MAGIC = b"%PDF-"
SOURCE_MARK = '<meta name="xlake-source" content="pdf">'
PAGE_BREAK = '<hr class="xlake-pdf-page">\n'
REASONS = ("ok", "no_pdftotext", "empty", "not_pdf", "too_large", "timeout", "failed", "no_text")
SKIP_PREFIX = "pdf_skip:"   # error prefix of a PDF that was skipped (too large, unreadable), not a failed fetch


class PdfText(NamedTuple):
    ok: bool
    text: str
    reason: str


def available(which: Callable[[str], Optional[str]] = shutil.which) -> bool:
    """Whether the ``pdftotext`` binary is installed."""
    return bool(which("pdftotext"))


def looks_like_pdf(data: bytes) -> bool:
    """The bytes start (after at most 1 KB of junk, as readers allow) with ``%PDF-``."""
    return PDF_MAGIC in (data or b"")[:1024]


def extract(data: bytes, max_bytes: int = MAX_BYTES, timeout: float = TIMEOUT,
            runner: Callable = subprocess.run, which: Callable[[str], Optional[str]] = shutil.which) -> PdfText:
    """Text of PDF ``data``; pages are separated by form feeds (``\\f``). Never raises."""
    if not data:
        return PdfText(False, "", "empty")
    if len(data) > max_bytes:
        return PdfText(False, "", "too_large")
    if not looks_like_pdf(data):
        return PdfText(False, "", "not_pdf")
    binary = which("pdftotext")
    if not binary:
        return PdfText(False, "", "no_pdftotext")
    path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
            handle.write(data)
            path = handle.name
        done = runner([binary, "-enc", "UTF-8", path, "-"], capture_output=True, timeout=timeout, check=False)
        if getattr(done, "returncode", 1) != 0:
            return PdfText(False, "", "failed")
        out = done.stdout
        text = out.decode("utf-8", errors="replace") if isinstance(out, bytes) else str(out or "")
    except subprocess.TimeoutExpired:
        return PdfText(False, "", "timeout")
    except Exception:  # noqa: BLE001 - a broken binary or temp dir is a failed read, never a crash
        return PdfText(False, "", "failed")
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
    if not text.replace("\f", "").strip():
        return PdfText(False, "", "no_text")
    return PdfText(True, text, "ok")


def head_text(text: str, pages: int = HEAD_PAGES) -> str:
    """The first ``pages`` pages of extracted text."""
    return "\f".join((text or "").split("\f")[:max(1, pages)])


def paragraphs(text: str) -> List[str]:
    """Paragraphs of extracted text: lines joined by spaces, split at blank lines and pages."""
    out = []
    for block in re.split(r"\n\s*\n|\f", (text or "").replace("\r", "")):
        joined = " ".join(" ".join(line.split()) for line in block.split("\n") if line.strip())
        if joined:
            out.append(joined)
    return out


def to_html(text: str) -> str:
    """Extracted text as a minimal HTML page marked as PDF text (``is_pdf_page``): one
    ``<p>`` per paragraph, ``PAGE_BREAK`` between pages (``page_head``)."""
    pages = []
    for page in (text or "").split("\f"):
        pages.append("".join("<p>{}</p>\n".format(_html.escape(p, quote=False)) for p in paragraphs(page)))
    while len(pages) > 1 and not pages[-1]:
        pages.pop()
    return "<html><head>{}</head><body>\n{}</body></html>".format(SOURCE_MARK, PAGE_BREAK.join(pages))


def page_head(page: str, pages: int = HEAD_PAGES) -> str:
    """Plain text of the first ``pages`` pages of a ``to_html`` page."""
    head = PAGE_BREAK.join((page or "").split(PAGE_BREAK)[:max(1, pages)])
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", head)).split())


def is_pdf_page(page: str) -> bool:
    """A page made by ``to_html`` (text of a PDF), not an HTML page."""
    return SOURCE_MARK in (page or "")[:200]

