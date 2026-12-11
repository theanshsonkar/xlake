"""TLS trust for page fetches: system roots plus shipped public intermediates.

Some official sites send only their leaf certificate, without the intermediate
that links it to a root. Browsers fetch the missing intermediate from the
leaf's AIA "CA Issuers" URL; Python does not, so the read fails with
``CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate``.

``context()`` is the default verifying context (system trust) with the public
intermediates in ``data/certs/intermediates.pem`` added to its store. Adding an
intermediate grants no new trust: partial chains are refused, so every chain
must still end at a system-trusted, self-signed root. The bundle never holds a
root (``self_signed`` is the check) or a leaf. A missing, empty or malformed
bundle leaves plain system trust and logs one line. Verification is never off.

Refresh the bundle with ``python3 -m tools.fetch_intermediates <host> ...``.
"""

from __future__ import annotations

import os
import re
import ssl
import sys
import threading
import urllib.request
from typing import List, Optional, Tuple

BUNDLE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "data", "certs", "intermediates.pem")

_PEM_RE = re.compile(r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")

_lock = threading.Lock()
_context: Optional[ssl.SSLContext] = None


def pem_blocks(text: str) -> List[str]:
    """The PEM certificate blocks in ``text`` (comments between them ignored)."""
    return _PEM_RE.findall(text or "")


def _tlv(data: bytes, pos: int) -> Tuple[int, int, int]:
    """(tag, start of content, end of content) of the DER element at ``pos``."""
    tag = data[pos]
    length = data[pos + 1]
    pos += 2
    if length & 0x80:
        n = length & 0x7F
        if not 1 <= n <= 4:
            raise ValueError("bad DER length")
        length = int.from_bytes(data[pos:pos + n], "big")
        pos += n
    end = pos + length
    if end > len(data):
        raise ValueError("truncated DER")
    return tag, pos, end


def issuer_subject(der: bytes) -> Tuple[bytes, bytes]:
    """Raw DER (issuer, subject) names of an X.509 certificate."""
    _, cert, _ = _tlv(der, 0)               # Certificate SEQUENCE
    _, pos, _ = _tlv(der, cert)             # TBSCertificate SEQUENCE
    fields = []
    while len(fields) < 6:
        tag, start, end = _tlv(der, pos)
        if not (tag == 0xA0 and not fields):  # skip the optional [0] version
            fields.append(der[pos:end])
        pos = end
    # serial, signature algorithm, issuer, validity, subject
    return fields[2], fields[4]


def self_signed(der: bytes) -> bool:
    """True when the certificate's subject equals its issuer (a root)."""
    issuer, subject = issuer_subject(der)
    return issuer == subject


def load_bundle(path: str = BUNDLE_PATH) -> Tuple[str, Optional[str]]:
    """(PEM text of the usable intermediates, problem or None). A root in the
    bundle is a problem: the whole bundle is refused rather than trusted."""
    try:
        with open(path, encoding="ascii") as handle:
            text = handle.read()
    except OSError as exc:
        return "", "unreadable: {}".format(exc.strerror or exc)
    except ValueError:
        return "", "not ascii"
    blocks = pem_blocks(text)
    if not blocks:
        return "", "no certificates"
    for block in blocks:
        try:
            der = ssl.PEM_cert_to_DER_cert(block)
            if self_signed(der):
                return "", "self-signed certificate in bundle"
        except (ValueError, IndexError):
            return "", "malformed certificate"
    return "\n".join(blocks) + "\n", None


def build_context(path: str = BUNDLE_PATH) -> ssl.SSLContext:
    """A verifying context: system trust plus the bundle's intermediates."""
    ctx = ssl.create_default_context()
    # An intermediate in the store must never act as a trust anchor.
    ctx.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    cadata, problem = load_bundle(path)
    if not problem:
        try:
            ctx.load_verify_locations(cadata=cadata)
        except (ssl.SSLError, ValueError) as exc:
            problem = "rejected by ssl: {}".format(exc)
    if problem:
        print("tls: intermediates bundle not used ({}); system trust only".format(problem),
              file=sys.stderr)
    return ctx


def context() -> ssl.SSLContext:
    """The shared fetch context (built once per process)."""
    global _context
    with _lock:
        if _context is None:
            _context = build_context()
        return _context


def https_handler() -> urllib.request.HTTPSHandler:
    return urllib.request.HTTPSHandler(context=context())
