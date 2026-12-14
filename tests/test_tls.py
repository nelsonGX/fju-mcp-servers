"""Offline check of the incomplete-chain repair, with a local CA, server and AIA host."""

import datetime as dt
import http.server
import ipaddress
import socket
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import AuthorityInformationAccessOID, NameOID

from fju_mcp_servers.common import tls


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _cert(subject, issuer, key, signer, *, ca, aia=None, san=None):
    now = dt.datetime.now(dt.UTC)
    b = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if aia:
        b = b.add_extension(
            x509.AuthorityInformationAccess(
                [x509.AccessDescription(AuthorityInformationAccessOID.CA_ISSUERS, x509.UniformResourceIdentifier(aia))]
            ),
            critical=False,
        )
    if san:
        b = b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(san))]), critical=False)
    return b.sign(signer, hashes.SHA256())


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def broken_chain_server(tmp_path, monkeypatch):
    root_key, int_key, leaf_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(3))
    root = _cert("Test Root", "Test Root", root_key, root_key, ca=True)
    aia_port = _free_port()
    inter = _cert("Test Intermediate", "Test Root", int_key, root_key, ca=True)
    leaf = _cert(
        "127.0.0.1",
        "Test Intermediate",
        leaf_key,
        int_key,
        ca=False,
        aia=f"http://127.0.0.1:{aia_port}/inter.cer",
        san="127.0.0.1",
    )
    inter_der = inter.public_bytes(serialization.Encoding.DER)

    class AIA(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/pkix-cert")
            self.end_headers()
            self.wfile.write(inter_der)

        def log_message(self, *a):
            pass

    aia_srv = http.server.HTTPServer(("127.0.0.1", aia_port), AIA)
    threading.Thread(target=aia_srv.serve_forever, daemon=True).start()

    # The TLS server sends the leaf only, like a misconfigured web server.
    (tmp_path / "leaf.pem").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "leaf.key").write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    (tmp_path / "root.pem").write_bytes(root.public_bytes(serialization.Encoding.PEM))
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(tmp_path / "leaf.pem", tmp_path / "leaf.key")
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen()
    tls_port = lsock.getsockname()[1]
    stop = threading.Event()

    def serve():
        lsock.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = lsock.accept()
            except TimeoutError:
                continue
            try:
                with sctx.wrap_socket(conn, server_side=True):
                    pass
            except (ssl.SSLError, OSError):
                pass

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setenv("FJU_CA_BUNDLE", str(tmp_path / "root.pem"))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    yield tls_port, tmp_path / "cache"
    stop.set()
    aia_srv.shutdown()
    lsock.close()


def test_repair_fetches_missing_intermediate(broken_chain_server):
    port, cache = broken_chain_server
    report = tls.repair_chain("127.0.0.1", port, timeout=5, cache_dir=cache)
    assert report.verified_before is False
    assert report.verified_after is True, report.error
    assert report.fetched == ["CN=Test Intermediate"]
    assert len(list(cache.glob("*.pem"))) == 1
    assert oct(cache.stat().st_mode & 0o777) == "0o700"
    # Next time the cached intermediate is enough.
    again = tls.repair_chain("127.0.0.1", port, timeout=5, cache_dir=cache)
    assert again.verified_before is True


def test_cached_intermediate_is_not_a_trust_anchor(broken_chain_server, monkeypatch):
    port, cache = broken_chain_server
    assert tls.repair_chain("127.0.0.1", port, timeout=5, cache_dir=cache).verified_after
    monkeypatch.delenv("FJU_CA_BUNDLE")  # root no longer trusted
    with pytest.raises(ssl.SSLCertVerificationError):
        tls._handshake("127.0.0.1", port, tls.build_ssl_context(cache_dir=cache), 5)


def test_is_issuer_error():
    err = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate")
    wrapped = RuntimeError("connect failed")
    wrapped.__cause__ = err
    assert tls.is_issuer_error(wrapped)
    assert not tls.is_issuer_error(RuntimeError("timeout"))


async def test_client_repairs_chain_and_retries(monkeypatch, tmp_path):
    import httpx

    from fju_mcp_servers.common.tokenstore import TokenStore
    from fju_mcp_servers.sis.client import SisClient, SisSettings

    client = SisClient(SisSettings(store=TokenStore(tmp_path / "s.json")))
    calls = {"n": 0, "repaired": []}

    async def fake_request(method, url, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            cause = ssl.SSLCertVerificationError(1, "certificate verify failed: unable to get local issuer certificate")
            raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]") from cause
        return httpx.Response(200, json={"result": {"ok": True}})

    def fake_repair(host):
        calls["repaired"].append(host)
        return tls.ChainReport(host=host, verified_before=False, verified_after=True)

    monkeypatch.setattr(tls, "repair_chain", fake_repair)
    fake_http = type(
        "H", (), {"request": staticmethod(fake_request), "aclose": staticmethod(_noop), "is_closed": False}
    )
    monkeypatch.setattr(client, "_make_http", lambda: fake_http())
    client._http = client._make_http()
    resp = await client._send("GET", "https://travellerlink.fju.edu.tw/x")
    assert resp.status_code == 200
    assert calls["repaired"] == ["travellerlink.fju.edu.tw"]


async def _noop():
    return None
