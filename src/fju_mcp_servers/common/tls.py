"""TLS helpers for school servers that send an incomplete certificate chain.

Browsers fetch a missing intermediate certificate from the URL in the server
certificate's Authority Information Access (AIA) extension. OpenSSL does not, so
Python fails with "unable to get local issuer certificate" where a browser works.

`repair_chain()` does what the browser does: it reads the server certificate,
downloads the issuers named in AIA, and caches them. They are only used as
chain-building material. Verification stays on, and the chain must still end at
a root in certifi's bundle, the system store, or FJU_CA_BUNDLE, because partial
chains are not accepted as trust anchors.
"""

from __future__ import annotations

import hashlib
import os
import socket
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import certifi
import httpx
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.hazmat.primitives.serialization.pkcs7 import load_der_pkcs7_certificates, load_pem_pkcs7_certificates
from cryptography.x509.oid import AuthorityInformationAccessOID, ExtensionOID

from fju_mcp_servers.common.envfile import env

DEFAULT_CACHE_DIR = Path(os.path.expanduser("~/.config/fju-mcp/ca-cache"))
MAX_DEPTH = 4
MAX_CERT_BYTES = 64 * 1024


class ChainError(Exception):
    """The chain could not be completed to a trusted root."""


def is_issuer_error(exc: BaseException) -> bool:
    """True when an exception (or its causes) is a verify failure for a missing issuer."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        text = str(cur)
        if isinstance(cur, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in text:
            if "local issuer" in text or "issuer certificate" in text or getattr(cur, "verify_code", 0) in (2, 20):
                return True
        cur = cur.__cause__ or cur.__context__
    return False


def _cache_dir() -> Path:
    raw = env("FJU_CA_CACHE_DIR")
    return Path(os.path.expanduser(raw)) if raw else DEFAULT_CACHE_DIR


def cached_pems(cache_dir: Path | None = None) -> list[str]:
    d = cache_dir or _cache_dir()
    if not d.is_dir():
        return []
    return [p.read_text() for p in sorted(d.glob("*.pem"))]


def build_ssl_context(extra_pems: list[str] | None = None, cache_dir: Path | None = None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=certifi.where())
    try:
        ctx.load_default_certs()
    except Exception:  # noqa: BLE001 - the system store is optional
        pass
    bundle = env("FJU_CA_BUNDLE")
    if bundle:
        ctx.load_verify_locations(cafile=os.path.expanduser(bundle))
    for pem in [*cached_pems(cache_dir), *(extra_pems or [])]:
        ctx.load_verify_locations(cadata=pem)
    # Never let a cached intermediate act as a trust anchor.
    partial = getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    if partial:
        ctx.verify_flags &= ~partial
    return ctx


def _handshake(host: str, port: int, ctx: ssl.SSLContext, timeout: float) -> bytes:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
            if not der:
                raise ChainError(f"{host} sent no certificate.")
            return der


def _leaf(host: str, port: int, timeout: float) -> x509.Certificate:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # only to read the certificate; nothing is sent over this connection
    return x509.load_der_x509_certificate(_handshake(host, port, ctx, timeout))


def _aia_urls(cert: x509.Certificate) -> list[str]:
    try:
        aia = cert.extensions.get_extension_for_oid(ExtensionOID.AUTHORITY_INFORMATION_ACCESS).value
    except x509.ExtensionNotFound:
        return []
    urls = []
    for desc in aia:
        if desc.access_method == AuthorityInformationAccessOID.CA_ISSUERS and isinstance(
            desc.access_location, x509.UniformResourceIdentifier
        ):
            url = desc.access_location.value
            if urlsplit(url).scheme in ("http", "https"):
                urls.append(url)
    return urls


def _parse_certs(data: bytes) -> list[x509.Certificate]:
    loaders = (
        lambda b: [x509.load_der_x509_certificate(b)],
        lambda b: x509.load_pem_x509_certificates(b),
        load_der_pkcs7_certificates,
        load_pem_pkcs7_certificates,
    )
    for load in loaders:
        try:
            certs = load(data)
        except Exception:  # noqa: BLE001 - try the next format
            continue
        if certs:
            return list(certs)
    return []


def _download(url: str, timeout: float) -> list[x509.Certificate]:
    with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": "fju-mcp-servers/tls"}) as c:
        resp = c.get(url)
        resp.raise_for_status()
        if len(resp.content) > MAX_CERT_BYTES:
            raise ChainError(f"Issuer certificate at {url} is unexpectedly large.")
        return _parse_certs(resp.content)


def _issued_by(child: x509.Certificate, parent: x509.Certificate) -> bool:
    try:
        child.verify_directly_issued_by(parent)
        return True
    except Exception:  # noqa: BLE001
        return False


def _self_signed(cert: x509.Certificate) -> bool:
    return cert.issuer == cert.subject and _issued_by(cert, cert)


def _name(cert: x509.Certificate) -> str:
    return cert.subject.rfc4514_string()


@dataclass
class ChainReport:
    host: str
    verified_before: bool
    verified_after: bool = False
    leaf_subject: str = ""
    leaf_issuer: str = ""
    fetched: list[str] = field(default_factory=list)
    error: str = ""

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def repair_chain(host: str, port: int = 443, timeout: float = 10.0, cache_dir: Path | None = None) -> ChainReport:
    """Make sure `host` verifies, fetching and caching missing intermediates if needed."""
    cache = cache_dir or _cache_dir()
    try:
        _handshake(host, port, build_ssl_context(cache_dir=cache), timeout)
        return ChainReport(host=host, verified_before=True, verified_after=True)
    except ssl.SSLCertVerificationError as exc:
        if not is_issuer_error(exc):
            return ChainReport(host=host, verified_before=False, error=str(exc))

    leaf = _leaf(host, port, timeout)
    report = ChainReport(
        host=host,
        verified_before=False,
        leaf_subject=_name(leaf),
        leaf_issuer=leaf.issuer.rfc4514_string(),
    )
    found: list[x509.Certificate] = []
    current = leaf
    for _ in range(MAX_DEPTH):
        if _self_signed(current):
            break
        parent = None
        for url in _aia_urls(current):
            try:
                candidates = _download(url, timeout)
            except Exception as exc:  # noqa: BLE001
                report.error = f"Could not download {url}: {exc}"
                continue
            parent = next((c for c in candidates if _issued_by(current, c)), None)
            if parent is not None:
                break
        if parent is None:
            break
        found.append(parent)
        current = parent

    if not found:
        report.error = report.error or (
            "The server's certificate names no downloadable issuer. Set FJU_CA_BUNDLE to a PEM file with the "
            f"issuer of: {report.leaf_issuer}"
        )
        return report

    pems = [c.public_bytes(Encoding.PEM).decode() for c in found if not _self_signed(c)]
    try:
        _handshake(host, port, build_ssl_context(extra_pems=pems, cache_dir=cache), timeout)
    except ssl.SSLCertVerificationError as exc:
        top = found[-1]
        report.fetched = [_name(c) for c in found]
        report.error = (
            f"Still not trusted after fetching intermediates ({exc.verify_message}). The chain ends at "
            f"'{top.issuer.rfc4514_string()}', which is not in the trusted roots here. If you trust it, put that "
            "root certificate in a PEM file and set FJU_CA_BUNDLE to its path."
        )
        return report

    cache.mkdir(parents=True, exist_ok=True)
    os.chmod(cache, 0o700)
    for pem in pems:
        name = hashlib.sha256(pem.encode()).hexdigest()[:16]
        (cache / f"{name}.pem").write_text(pem)
    report.fetched = [_name(c) for c in found]
    report.verified_after = True
    return report
