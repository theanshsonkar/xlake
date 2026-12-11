"""core.tls: shipped intermediates fill an incomplete chain and grant no new trust (offline)."""
import contextlib
import io
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import robots, tls, webfetch  # noqa: E402


def build(path):
    """(context, stderr text) of tls.build_context(path)."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        ctx = tls.build_context(path)
    return ctx, err.getvalue()


def write(tmp, name, text):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="ascii") as handle:
        handle.write(text)
    return path


class ShippedBundle(unittest.TestCase):
    def test_bundle_loads_into_the_context(self):
        cadata, problem = tls.load_bundle()
        self.assertIsNone(problem)
        blocks = tls.pem_blocks(cadata)
        self.assertGreater(len(blocks), 0)
        ctx, err = build(tls.BUNDLE_PATH)
        self.assertEqual(err, "")
        plain = ssl.create_default_context()
        self.assertEqual(ctx.cert_store_stats()["x509_ca"],
                         plain.cert_store_stats()["x509_ca"] + len(blocks))

    def test_bundle_holds_no_root(self):
        with open(tls.BUNDLE_PATH, encoding="ascii") as handle:
            text = handle.read()
        self.assertNotIn("PRIVATE KEY", text)
        blocks = tls.pem_blocks(text)
        for block in blocks:
            der = ssl.PEM_cert_to_DER_cert(block)
            issuer, subject = tls.issuer_subject(der)
            self.assertNotEqual(issuer, subject, block[:80])

    def test_verification_stays_on_and_partial_chains_are_refused(self):
        ctx = tls.context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertFalse(ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN)

    def test_fetchers_use_the_context(self):
        handlers = []
        real = urllib.request.build_opener

        def spy(*hs):
            handlers.extend(hs)
            raise RuntimeError("stop")
        with mock.patch.object(urllib.request, "build_opener", spy):
            with self.assertRaises(RuntimeError):
                webfetch._default_opener(urllib.request.Request("https://a.org/"), 1)
        https = [h for h in handlers if isinstance(h, urllib.request.HTTPSHandler)]
        self.assertEqual(len(https), 1)
        self.assertIs(https[0]._context, tls.context())
        self.assertIs(urllib.request.build_opener, real)

        seen = {}

        def fake_urlopen(req, timeout=None, context=None):
            seen["context"] = context
            raise OSError("offline")
        with mock.patch.object(robots.urllib.request, "urlopen", fake_urlopen):
            robots._fetch_rules("https://a.org")
        self.assertIs(seen["context"], tls.context())


class BadBundle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def assert_system_trust_only(self, path, why):
        ctx, err = build(path)
        self.assertIn("system trust only", err)
        self.assertIn(why, err)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.cert_store_stats()["x509_ca"],
                         ssl.create_default_context().cert_store_stats()["x509_ca"])

    def test_missing_file(self):
        self.assert_system_trust_only(os.path.join(self.tmp, "nope.pem"), "unreadable")

    def test_empty_file(self):
        self.assert_system_trust_only(write(self.tmp, "e.pem", ""), "no certificates")

    def test_malformed_certificate(self):
        bad = "-----BEGIN CERTIFICATE-----\nMIIBAAAA\n-----END CERTIFICATE-----\n"
        self.assert_system_trust_only(write(self.tmp, "m.pem", "# junk\n" + bad), "malformed")


def openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class IncompleteChainServer(unittest.TestCase):
    """A loopback server that sends only its leaf, as the broken official sites do."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        d = cls.tmp
        write(d, "ca.ext", "basicConstraints=critical,CA:true\nkeyUsage=critical,keyCertSign,cRLSign\n"
                           "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n")
        write(d, "leaf.ext", "basicConstraints=critical,CA:false\nkeyUsage=critical,digitalSignature\n"
                             "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost,IP:127.0.0.1\n"
                             "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n")
        for n in ("root", "inter", "leaf"):
            openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", n + ".key", cwd=d)
        openssl("req", "-x509", "-new", "-key", "root.key", "-subj", "/CN=Xlake Test Root", "-days", "2",
                "-addext", "basicConstraints=critical,CA:true", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-addext", "subjectKeyIdentifier=hash", "-out", "root.pem", cwd=d)
        openssl("req", "-new", "-key", "inter.key", "-subj", "/CN=Xlake Test Intermediate", "-out", "inter.csr", cwd=d)
        openssl("x509", "-req", "-in", "inter.csr", "-CA", "root.pem", "-CAkey", "root.key", "-CAcreateserial",
                "-days", "2", "-extfile", "ca.ext", "-out", "inter.pem", cwd=d)
        openssl("req", "-new", "-key", "leaf.key", "-subj", "/CN=localhost", "-out", "leaf.csr", cwd=d)
        openssl("x509", "-req", "-in", "leaf.csr", "-CA", "inter.pem", "-CAkey", "inter.key", "-CAcreateserial",
                "-days", "2", "-extfile", "leaf.ext", "-out", "leaf.pem", cwd=d)
        cls.root = os.path.join(d, "root.pem")
        cls.inter = os.path.join(d, "inter.pem")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def handshake(self, ctx):
        """None on success, else the client's error."""
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(os.path.join(self.tmp, "leaf.pem"), os.path.join(self.tmp, "leaf.key"))
        listener = socket.create_server(("127.0.0.1", 0))
        port = listener.getsockname()[1]

        def serve():
            conn, _ = listener.accept()
            try:
                with server_ctx.wrap_socket(conn, server_side=True):
                    pass
            except (ssl.SSLError, OSError):
                pass
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                with ctx.wrap_socket(sock, server_hostname="localhost"):
                    return None
        except ssl.SSLError as exc:
            return exc
        finally:
            thread.join(5)
            listener.close()

    def test_tooling_sees_root_and_intermediate(self):
        with open(self.root) as r, open(self.inter) as i:
            self.assertTrue(tls.self_signed(ssl.PEM_cert_to_DER_cert(r.read())))
            self.assertFalse(tls.self_signed(ssl.PEM_cert_to_DER_cert(i.read())))

    def test_root_in_bundle_is_refused(self):
        with open(self.root) as r, open(self.inter) as i:
            path = write(self.tmp, "withroot.pem", i.read() + r.read())
        _, problem = tls.load_bundle(path)
        self.assertEqual(problem, "self-signed certificate in bundle")

    def test_leaf_only_fails_without_the_intermediate(self):
        ctx, _ = build(os.path.join(self.tmp, "missing.pem"))
        ctx.load_verify_locations(cafile=self.root)
        err = self.handshake(ctx)
        self.assertIsInstance(err, ssl.SSLCertVerificationError)
        self.assertIn("unable to get local issuer", str(err))

    def test_shipped_intermediate_completes_the_chain(self):
        ctx, err = build(self.inter)
        self.assertEqual(err, "")
        ctx.load_verify_locations(cafile=self.root)  # the "system" root
        self.assertIsNone(self.handshake(ctx))

    def test_intermediate_grants_no_trust_without_its_root(self):
        ctx, _ = build(self.inter)
        err = self.handshake(ctx)
        self.assertIsInstance(err, ssl.SSLCertVerificationError)


if __name__ == "__main__":
    unittest.main()
