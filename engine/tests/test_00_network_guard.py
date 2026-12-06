"""Offline guard for the whole unit-test run.

`python3 -m unittest discover -s tests` imports test modules in sorted order inside one
process, so this module (sorted first) installs a process-wide guard before any other test
module runs. Any attempt to resolve a non-loopback host or open a non-loopback socket is
recorded and raises NetworkBlocked. Production code often swallows exceptions around network
calls, so a raise alone could hide a leak; the last-sorted module `test_zz_network_report.py`
fails the run if anything was recorded. Loopback and AF_UNIX stay allowed (local fixtures).

Escape hatch for deliberate live experiments: XLAKE_ALLOW_NETWORK=1.
Running a single module on its own does not install the guard; use discover.
"""
import ipaddress
import os
import socket
import unittest

VIOLATIONS = []
CURRENT = ["?"]  # id of the running test; set below so worker-thread calls are attributed too


class NetworkBlocked(AssertionError):
    pass


def _is_local(host):
    if host in (None, "", "localhost"):
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    try:
        return ipaddress.ip_address(str(host).strip("[]")).is_loopback
    except ValueError:
        return False


def _block(what, host):
    where = CURRENT[0]
    VIOLATIONS.append(f"{what} {host} (test {where})")
    raise NetworkBlocked(f"unit tests must not use the network: {what} {host!r}; inject a fake")


def k_is_proxy(key):
    return key.lower() in ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy")


def install():
    if os.environ.get("XLAKE_ALLOW_NETWORK") == "1" or getattr(socket, "_xlake_guard", False):
        return
    # A loopback proxy (sandboxes, some CI) would otherwise hide real traffic from the socket
    # checks, so make urllib connect directly where the guard can see the destination.
    for key in [k for k in os.environ if k.lower().endswith("_proxy")]:
        if k_is_proxy(key):
            os.environ.pop(key, None)
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def getaddrinfo(host, *a, **k):
        if not _is_local(host):
            _block("resolve", host)
        return real_getaddrinfo(host, *a, **k)

    def _addr_host(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            return address[0]
        return None

    def connect(self, address):
        host = _addr_host(self, address)
        if host is not None and not _is_local(host):
            _block("connect", address)
        return real_connect(self, address)

    def connect_ex(self, address):
        host = _addr_host(self, address)
        if host is not None and not _is_local(host):
            _block("connect", address)
        return real_connect_ex(self, address)

    socket.getaddrinfo = getaddrinfo
    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket._xlake_guard = True

    real_run = unittest.TestCase.run

    def run(self, result=None):
        CURRENT[0] = self.id()
        return real_run(self, result)

    unittest.TestCase.run = run


install()


class NetworkGuardTests(unittest.TestCase):
    def setUp(self):
        self._seen = len(VIOLATIONS)

    def tearDown(self):
        del VIOLATIONS[self._seen:]  # these tests trip the guard on purpose

    @unittest.skipIf(os.environ.get("XLAKE_ALLOW_NETWORK") == "1", "guard disabled")
    def test_external_connect_is_blocked(self):
        with self.assertRaises(NetworkBlocked):
            socket.create_connection(("93.184.216.34", 80), timeout=1)

    @unittest.skipIf(os.environ.get("XLAKE_ALLOW_NETWORK") == "1", "guard disabled")
    def test_dns_lookup_is_blocked_and_recorded(self):
        with self.assertRaises(NetworkBlocked):
            socket.getaddrinfo("example.com", 443)
        self.assertEqual(len(VIOLATIONS), self._seen + 1)

    def test_loopback_is_allowed(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        try:
            c = socket.create_connection(srv.getsockname(), timeout=2)
            c.close()
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
