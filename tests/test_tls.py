"""HTTPS trust: OS store first, certifi retry, clear error, never verification off."""

from __future__ import annotations

import http.server
import shutil
import ssl
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import requests

from labsync import tls, updater

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command")


def _run(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603,S607


@pytest.fixture(scope="module")
def pki(tmp_path_factory) -> Path:
    """A private root CA and a localhost server certificate it signed."""
    d = tmp_path_factory.mktemp("pki")
    _run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2",
         "-subj", "/CN=LabSync Test Root", "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=d)
    _run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr", "-subj", "/CN=localhost",
         cwd=d)
    (d / "ext.cnf").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\n"
                               "extendedKeyUsage=serverAuth\n")
    _run("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.pem",
         "-days", "2", "-extfile", "ext.cnf", cwd=d)
    return d


@pytest.fixture(scope="module")
def server(pki):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pki / "srv.pem", pki / "srv.key")
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"https://localhost:{httpd.server_address[1]}/"
    httpd.shutdown()


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    # urllib caches the proxy opener: make sure the next urlopen builds a fresh one
    monkeypatch.setattr(urllib.request, "_opener", None)


def test_unknown_root_gives_plain_certificate_message(server):
    with pytest.raises(tls.CertificateProblem) as info:
        tls.urlopen(server, timeout=5)
    msg = str(info.value)
    assert "certificate problem" in msg and "Windows Update" in msg
    text = updater.describe_error(info.value)
    assert text.startswith("Could not check for updates.") and updater.RELEASES_PAGE in text


def test_extra_ca_file_is_trusted(server, pki):
    with tls.urlopen(server, timeout=5, ca_bundle=str(pki / "ca.pem")) as resp:
        assert resp.read() == b'{"ok": true}'


def test_falls_back_to_bundled_roots_when_os_store_lacks_the_root(server, pki, monkeypatch):
    """Mirrors the Windows case: the OS store misses the root, the bundled roots have it."""
    calls = []

    def bundled(ca_bundle: str = "") -> ssl.SSLContext:
        calls.append("fallback")
        ctx = ssl.create_default_context()
        ctx.load_verify_locations(pki / "ca.pem")
        return ctx

    monkeypatch.setattr(tls, "fallback_context", bundled)
    with tls.urlopen(server, timeout=5) as resp:
        assert resp.status == 200
    assert calls == ["fallback"]


def test_non_certificate_errors_are_not_retried(monkeypatch):
    monkeypatch.setattr(tls, "fallback_context", lambda *a: pytest.fail("must not retry"))
    with pytest.raises(urllib.error.URLError) as info:
        tls.urlopen("https://127.0.0.1:1/", timeout=2)
    assert not isinstance(info.value, tls.CertificateProblem)


def test_is_cert_error_unwraps_urlerror():
    inner = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate")
    assert tls.is_cert_error(urllib.error.URLError(inner))
    assert not tls.is_cert_error(urllib.error.URLError(ConnectionRefusedError()))


def test_requests_session_uses_os_trust_and_still_verifies(server, pki):
    session = tls.use_os_trust(requests.Session())
    session.trust_env = False
    with pytest.raises(requests.exceptions.SSLError):
        session.get(server, timeout=5)
    assert session.get(server, timeout=5, verify=str(pki / "ca.pem")).json() == {"ok": True}


def test_os_context_verifies():
    ctx = tls.os_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
