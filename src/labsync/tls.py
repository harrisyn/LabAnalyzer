"""One place that decides which certificate authorities LabSync trusts for HTTPS.

Why: Python's own TLS (OpenSSL) only sees the root certificates that are already
installed on a Windows machine. Windows downloads most roots on demand, the first
time something like Edge needs them, so a freshly installed PC can lack the root
that GitHub or a server uses and OpenSSL fails with "unable to get local issuer
certificate" while the browser works fine. Hospital networks that inspect HTTPS
add their own root to the Windows store, which OpenSSL with certifi never sees.

So every HTTPS call verifies through the operating system (``truststore``), the
same way the browser does. If that still fails with a certificate error we try
once more with Mozilla's root list (``certifi``) plus whatever OpenSSL can read
from the OS store. Verification is never turned off here.
"""

from __future__ import annotations

import logging
import ssl
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger("labsync.tls")

CERT_HELP = (
    "The secure connection could not be verified (certificate problem). "
    "This usually means the computer's root certificates are out of date, or a firewall or antivirus "
    "is inspecting HTTPS traffic. Run Windows Update, or ask IT to install the network's root certificate "
    "in Windows, then try again."
)


class CertificateProblem(Exception):
    """HTTPS certificate verification failed with every trust store we tried."""

    def __init__(self, url: str, detail: str):
        super().__init__(f"{CERT_HELP} ({detail})")
        self.url = url
        self.detail = detail


def os_context(ca_bundle: str = "") -> ssl.SSLContext:
    """Verify against the operating system trust store, plus an optional extra CA file."""
    try:
        import truststore

        ctx: ssl.SSLContext = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:  # pragma: no cover - truststore is a declared dependency
        ctx = fallback_context()
    if ca_bundle:
        ctx.load_verify_locations(ca_bundle)
    return ctx


def fallback_context(ca_bundle: str = "") -> ssl.SSLContext:
    """OpenSSL verification with Mozilla's roots (certifi) plus the roots OpenSSL can read from the OS."""
    ctx = ssl.create_default_context()  # also loads the Windows ROOT and CA stores
    try:
        import certifi

        ctx.load_verify_locations(certifi.where())
    except (ImportError, OSError) as exc:  # pragma: no cover - certifi ships with requests
        log.warning("certifi roots unavailable: %s", exc)
    if ca_bundle:
        ctx.load_verify_locations(ca_bundle)
    return ctx


def is_cert_error(exc: BaseException | None) -> bool:
    """True when ``exc`` (or what it wraps) is a certificate verification failure."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        if isinstance(exc, ssl.SSLError) and "CERTIFICATE_VERIFY_FAILED" in str(exc):
            return True
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            exc = reason
            continue
        exc = exc.__cause__ or exc.__context__
    return False


def urlopen(req: urllib.request.Request | str, timeout: float = 15, ca_bundle: str = "") -> Any:
    """``urllib.request.urlopen`` that verifies like the browser, with one certifi retry.

    Raises :class:`CertificateProblem` with plain words when no trust store accepts the server.
    """
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    try:
        return urllib.request.urlopen(req, timeout=timeout, context=os_context(ca_bundle))  # noqa: S310
    except (urllib.error.URLError, ssl.SSLError) as exc:
        if not is_cert_error(exc):
            raise
        first = exc
    log.warning("OS trust store rejected %s (%s); retrying with bundled roots", url, first)
    try:
        return urllib.request.urlopen(req, timeout=timeout, context=fallback_context(ca_bundle))  # noqa: S310
    except (urllib.error.URLError, ssl.SSLError) as exc:
        if not is_cert_error(exc):
            raise
        log.error("certificate verification failed for %s: %s / %s", url, first, exc)
        detail = getattr(exc, "reason", exc)
        raise CertificateProblem(url, str(getattr(detail, "verify_message", "") or detail)) from exc


def use_os_trust(session: Any, ca_bundle: str = "") -> Any:
    """Make a ``requests.Session`` verify HTTPS through the OS trust store (and ``ca_bundle`` if given).

    Calls that pass ``verify=False`` still skip verification; that stays the caller's explicit choice.
    """
    from requests.adapters import HTTPAdapter

    class _OsTrustAdapter(HTTPAdapter):
        def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
            kwargs["ssl_context"] = os_context(ca_bundle)
            super().init_poolmanager(*args, **kwargs)

        def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
            kwargs["ssl_context"] = os_context(ca_bundle)
            return super().proxy_manager_for(*args, **kwargs)

    session.mount("https://", _OsTrustAdapter())
    return session
