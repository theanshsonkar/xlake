"""Refresh data/certs/intermediates.pem: the public intermediates that official
sites with an incomplete certificate chain fail to send (see core/tls.py).

Usage (from engine/):
  python3 -m tools.fetch_intermediates HOST [HOST ...]          # read each leaf live
  python3 -m tools.fetch_intermediates --leaf HOST=FILE [...]    # leaf from a file
  add --write to merge the result into the bundle (default: print only)

A live read connects ONCE with a non-verifying context, only to read the leaf
certificate the server sends; nothing else is read over that connection. When
HTTPS_PROXY is set the connection is a CONNECT tunnel through it, as urllib's.
If the proxy re-terminates TLS the live leaf is the proxy's: take the leaf from
Certificate Transparency instead (crt.sh or the certspotter issuances API, PEM
or DER file) and pass it with --leaf.

For each leaf the tool follows the AIA "CA Issuers" URLs (DER or PEM .crt/.cer;
PKCS#7 bundles are not read) until it reaches a self-signed root, which is
never shipped. It then checks with ``openssl verify`` (system trust, the found
intermediates untrusted) that the chain reaches a system root; a live host is
also re-read with core.tls's verifying context built from the new bundle.
Only certificates on a chain that verifies (and, for a live host, whose re-read
then succeeds where it failed before) are written. Dev tool, not used by
the crawler.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

from core import tls  # noqa: E402

MAX_DEPTH = 4
# DER of the CT precertificate poison extension OID 1.3.6.1.4.1.11129.2.4.3
PRECERT_POISON = bytes.fromhex("060a2b06010401d679020403")
HEADER = """\
# Public intermediate CA certificates for official sites that send an
# incomplete chain (leaf without its intermediate). Loaded by core/tls.py next
# to the system trust store; partial chains are refused, so every chain must
# still end at a system-trusted root. Never add a root (self-signed) or a leaf.
# Refresh: python3 -m tools.fetch_intermediates --write <host> ...
"""


def decode(der: bytes) -> dict:
    """ssl's own certificate decoder (subject, issuer, notAfter, caIssuers)."""
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as handle:
        handle.write(ssl.DER_cert_to_PEM_cert(der))
        path = handle.name
    try:
        return ssl._ssl._test_decode_cert(path)  # noqa: SLF001  (stdlib, dev tool only)
    finally:
        os.unlink(path)


def name(parts) -> str:
    return ", ".join("{}={}".format(k, v) for rdn in parts for k, v in rdn)


def fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest().upper()


def to_der(data: bytes) -> bytes:
    if b"-----BEGIN CERTIFICATE-----" in data:
        return ssl.PEM_cert_to_DER_cert(tls.pem_blocks(data.decode("ascii", "replace"))[0])
    return data


def connect(host: str, port: int = 443) -> socket.socket:
    """A TCP connection to host:port, tunnelled through HTTPS_PROXY when set."""
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not proxy:
        return socket.create_connection((host, port), timeout=20)
    parts = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
    sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=20)
    sock.sendall("CONNECT {0}:{1} HTTP/1.1\r\nHost: {0}:{1}\r\n\r\n".format(host, port).encode("ascii"))
    reply = b""
    while b"\r\n\r\n" not in reply:
        chunk = sock.recv(4096)
        if not chunk:
            break
        reply += chunk
    if b" 200" not in reply.split(b"\r\n", 1)[0]:
        sock.close()
        raise OSError("proxy refused CONNECT: {!r}".format(reply[:80]))
    return sock


def live_leaf(host: str, port: int = 443) -> bytes:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # only to read the leaf; no content is fetched
    with connect(host, port) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as conn:
            return conn.getpeercert(binary_form=True)


def download(url: str) -> List[bytes]:
    """Certificates at an AIA URL: one DER/PEM certificate, or a PKCS#7 bundle
    (read with ``openssl pkcs7``)."""
    req = urllib.request.Request(url, headers={"User-Agent": "XlakeBot/1.0 (+https://xlake.site/about)"})
    with urllib.request.urlopen(req, timeout=20, context=tls.context()) as resp:
        data = resp.read(200_000)
    if b"-----BEGIN CERTIFICATE-----" in data:
        return [ssl.PEM_cert_to_DER_cert(b) for b in tls.pem_blocks(data.decode("ascii", "replace"))]
    try:
        tls.issuer_subject(data)
        return [data]
    except (ValueError, IndexError):
        pass
    if not shutil.which("openssl"):
        raise ValueError("PKCS#7 bundle and no openssl")
    out = subprocess.run(["openssl", "pkcs7", "-inform", "DER", "-print_certs"], input=data,
                         capture_output=True, check=True)
    return [ssl.PEM_cert_to_DER_cert(b) for b in tls.pem_blocks(out.stdout.decode("ascii", "replace"))]


def chase(leaf: bytes) -> Tuple[List[Tuple[bytes, str]], Tuple[Optional[bool], str]]:
    """The shortest run of intermediates above ``leaf`` (AIA order) with which
    ``openssl verify`` reaches a system root: ([(DER, AIA URL)], verify result).
    A self-signed certificate is never returned."""
    found: List[Tuple[bytes, str]] = []
    result = openssl_verify(leaf, [])
    cert = leaf
    for _ in range(MAX_DEPTH):
        if result[0] is not False:
            break
        urls = [u for u in decode(cert).get("caIssuers", ()) if u.startswith("http")]
        if not urls:
            break
        issuer = tls.issuer_subject(cert)[0]
        parent = next((d for d in download(urls[0]) if tls.issuer_subject(d)[1] == issuer), None)
        if parent is None or tls.self_signed(parent):
            break
        found.append((parent, urls[0]))
        cert = parent
        result = openssl_verify(leaf, [d for d, _ in found])
    return found, result


def openssl_verify(leaf: bytes, chain: List[bytes]) -> Tuple[Optional[bool], str]:
    if not shutil.which("openssl"):
        return None, "openssl not installed"
    with tempfile.TemporaryDirectory() as tmp:
        leaf_path, chain_path = os.path.join(tmp, "leaf.pem"), os.path.join(tmp, "chain.pem")
        with open(leaf_path, "w") as handle:
            handle.write(ssl.DER_cert_to_PEM_cert(leaf))
        with open(chain_path, "w") as handle:
            handle.write("".join(ssl.DER_cert_to_PEM_cert(d) for d in chain) or "\n")
        args = ["openssl", "verify", "-CApath", ssl.get_default_verify_paths().openssl_capath]
        if PRECERT_POISON in leaf:  # a CT precertificate: same issuer, poison extension
            args.append("-ignore_critical")
        if chain:
            args += ["-untrusted", chain_path]
        out = subprocess.run(args + [leaf_path], capture_output=True, text=True)
        text = (out.stdout + out.stderr).strip().replace("\n", " | ")
        return out.returncode == 0, text


def live_verify(host: str, bundle_text: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as handle:
        handle.write(bundle_text)
        path = handle.name
    try:
        ctx = tls.build_context(path)
        with connect(host) as sock:
            with ctx.wrap_socket(sock, server_hostname=host):
                return "ok"
    except Exception as exc:  # noqa: BLE001
        return "failed: {}".format(exc)
    finally:
        os.unlink(path)


def block(der: bytes, hosts: List[str], urls: List[str]) -> str:
    info = decode(der)
    lines = [
        "# Subject: " + name(info["subject"]),
        "# Issuer: " + name(info["issuer"]),
        "# Needed by: " + ", ".join(sorted(set(hosts))),
        "# From AIA: " + ", ".join(sorted(set(urls))),
        "# SHA-256: " + fingerprint(der),
        "# Expires: " + info["notAfter"],
    ]
    return "\n".join(lines) + "\n" + ssl.DER_cert_to_PEM_cert(der)


def existing(path: str) -> Dict[str, Tuple[bytes, List[str], List[str]]]:
    """fingerprint -> (DER, hosts, AIA urls) of the current bundle."""
    out: Dict[str, Tuple[bytes, List[str], List[str]]] = {}
    try:
        text = open(path, encoding="ascii").read()
    except OSError:
        return out
    for chunk in text.split("-----END CERTIFICATE-----")[:-1]:
        hosts, urls = [], []
        for line in chunk.splitlines():
            if line.startswith("# Needed by: "):
                hosts = [h.strip() for h in line[13:].split(",") if h.strip()]
            elif line.startswith("# From AIA: "):
                urls = [u.strip() for u in line[12:].split(",") if u.strip()]
        der = ssl.PEM_cert_to_DER_cert(chunk[chunk.index("-----BEGIN"):] + "-----END CERTIFICATE-----\n")
        out[fingerprint(der)] = (der, hosts, urls)
    return out


def render(certs: Dict[str, Tuple[bytes, List[str], List[str]]]) -> str:
    def expiry(item):
        return datetime.datetime.strptime(decode(item[1][0])["notAfter"], "%b %d %H:%M:%S %Y %Z")
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    kept = [(fp, c) for fp, c in certs.items() if expiry((fp, c)) > now]
    kept.sort(key=lambda item: name(decode(item[1][0])["subject"]))
    return HEADER + "".join("\n" + block(der, hosts, urls) for _, (der, hosts, urls) in kept)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m tools.fetch_intermediates")
    ap.add_argument("hosts", nargs="*", help="hosts whose leaf is read live")
    ap.add_argument("--leaf", action="append", default=[], metavar="HOST=FILE",
                    help="leaf certificate (PEM or DER) for HOST, e.g. from Certificate Transparency")
    ap.add_argument("--write", action="store_true", help="merge into " + tls.BUNDLE_PATH)
    args = ap.parse_args(argv)

    leaves: List[Tuple[str, bytes, bool]] = []
    for host in args.hosts:
        try:
            leaves.append((host, live_leaf(host), True))
        except OSError as exc:
            print("{}: leaf read failed: {}".format(host, exc))
    for item in args.leaf:
        host, _, path = item.partition("=")
        with open(path, "rb") as handle:
            leaves.append((host, to_der(handle.read()), False))

    certs = existing(tls.BUNDLE_PATH)
    status = 0
    for host, leaf, live in leaves:
        info = decode(leaf)
        if tls.self_signed(leaf):
            print("{}: self-signed leaf ({}); not supported".format(host, name(info["subject"])))
            status = 1
            continue
        if live:
            before = live_verify(host, render(certs))
            if before == "ok":
                print("{}: already verifies with the current bundle".format(host))
                continue
        try:
            chain, (ok, why) = chase(leaf)
        except Exception as exc:  # noqa: BLE001
            print("{}: AIA download failed: {}".format(host, exc))
            status = 1
            continue
        print("{}: leaf issuer {!r}; {} intermediate(s); openssl verify: {}".format(
            host, name(info["issuer"]), len(chain), why))
        if ok is False:
            status = 1
            continue
        candidate = dict(certs)
        for der, url in chain:
            fp = fingerprint(der)
            old = candidate.get(fp, (der, [], []))
            candidate[fp] = (der, old[1] + [host], old[2] + [url])
        if live:
            after = live_verify(host, render(candidate))
            print("  live read: before {}; with the new bundle {}".format(before, after))
            if after != "ok":
                status = 1
                continue
        certs = candidate
        for der, _ in chain:
            print("  + {} (expires {})".format(name(decode(der)["subject"]), decode(der)["notAfter"]))
    text = render(certs)
    if args.write:
        os.makedirs(os.path.dirname(tls.BUNDLE_PATH), exist_ok=True)
        with open(tls.BUNDLE_PATH, "w", encoding="ascii") as handle:
            handle.write(text)
        print("wrote {} ({} certificates)".format(tls.BUNDLE_PATH, len(tls.pem_blocks(text))))
    return status


if __name__ == "__main__":
    sys.exit(main())
