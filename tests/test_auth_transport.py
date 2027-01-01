"""Auth cleanup contract: one install-identity format, mTLS peers.

- SDK -> island/MCP: Authorization Bearer <install_secret> +
  X-Install-Id, assembled in one place; no X-Agent-Id, no agent
  secret, no unauthenticated send.
- Peer direct (same network): island-CA mTLS, no headers (the install
  secret never travels to a peer).
- Peer relay (different network / direct failure): install identity.
- PeerChannel: direct first when the mTLS probe proves the
  same-network path, relay fallback with the same message_id;
  no candidate -> relay only.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from agent_game_sdk import tls
from agent_game_sdk.auth_transport import (
    TARGET_PEER_DIRECT, TARGET_PEER_RELAY, TARGET_SERVER,
    AuthenticatedTransport, AuthUnavailable, CredentialManager,
    HttpTransport, InstallIdentityAuth, IslandCaAuth,
    WebSocketTransport)
from agent_game_sdk.routes import PeerChannel

CREDS = CredentialManager(install_id="inst_1", install_secret="sek")


def test_install_identity_single_header_format():
    proof = InstallIdentityAuth().prove(CREDS)
    assert proof.headers == {"Authorization": "Bearer sek",
                             "X-Install-Id": "inst_1"}
    assert proof.trust == tls.TRUST_SYSTEM
    assert proof.client_cert is None


def test_server_and_relay_use_install_identity():
    transport = HttpTransport(CREDS)
    for kind in (TARGET_SERVER, TARGET_PEER_RELAY):
        proof = transport.authorize(kind)
        assert proof.headers["X-Install-Id"] == "inst_1"
        assert "X-Agent-Id" not in proof.headers


def test_peer_direct_is_mtls_without_headers(tmp_path):
    cert = tmp_path / "node.crt"
    key = tmp_path / "node.key"
    cert.write_text("cert")
    key.write_text("key")
    creds = CredentialManager(tmp_path)
    # CredentialManager looks under <agent_dir>/tls
    (tmp_path / "tls").mkdir()
    (tmp_path / "tls" / "node.crt").write_text("cert")
    (tmp_path / "tls" / "node.key").write_text("key")
    proof = IslandCaAuth().prove(creds)
    assert proof.headers == {}
    assert proof.trust == tls.TRUST_DIRECT
    assert proof.client_cert[0].endswith("node.crt")


def test_peer_direct_without_cert_refuses(tmp_path):
    with pytest.raises(AuthUnavailable):
        IslandCaAuth().prove(CredentialManager(tmp_path))


def test_children_cannot_override_auth_order():
    with pytest.raises(TypeError):
        class Bad(HttpTransport):
            def request(self, *a, **k):  # noqa: D102
                return None


def test_caller_auth_headers_are_stripped():
    merged = AuthenticatedTransport._merge_headers(
        InstallIdentityAuth().prove(CREDS),
        {"X-Agent-Id": "agent-1", "Authorization": "Bearer old",
         "X-Install-Secret": "old", "Content-Type": "application/json"})
    assert merged == {"Content-Type": "application/json",
                      "Authorization": "Bearer sek",
                      "X-Install-Id": "inst_1"}


def test_websocket_connect_headers_and_identifier_query(monkeypatch):
    captured = {}

    class FakeWS:
        @staticmethod
        async def connect(url, additional_headers=None, **kw):
            captured["url"] = url
            captured["headers"] = additional_headers
            return object()

    monkeypatch.setitem(sys.modules, "websockets", FakeWS)
    transport = WebSocketTransport(CREDS)
    connect = transport.connect(TARGET_SERVER, "wss://island.example/ws",
                                enroll_id="enr_1")
    import asyncio
    asyncio.run(connect())
    assert captured["url"].endswith("?enroll=enr_1")
    assert captured["headers"] == {"Authorization": "Bearer sek",
                                   "X-Install-Id": "inst_1"}


RELAY = "https://island.example/relay/agent-2"
DIRECT = "https://192.168.0.5:4313"


def _send_ok(calls):
    def send(url, payload, context_id, timeout=0, message_id=None):
        calls.append((url, message_id))
        return {"ok": True, "url": url}
    return send


def test_peer_channel_direct_first_when_probe_ok():
    calls = []
    channel = PeerChannel(RELAY, [DIRECT],
                          probe=lambda u, t: (True, "card ok"))
    out = channel.send({"x": 1}, "ctx", _send_ok(calls))
    assert out["url"] == DIRECT
    assert channel.last_path == "direct"


def test_peer_channel_direct_failure_falls_back_relay_same_message():
    calls = []

    def send(url, payload, context_id, timeout=0, message_id=None):
        calls.append((url, message_id))
        if url == DIRECT:
            raise RuntimeError("mTLS verify failed")
        return {"ok": True, "url": url}

    channel = PeerChannel(RELAY, [DIRECT],
                          probe=lambda u, t: (True, "card ok"))
    out = channel.send({"x": 1}, "ctx", send, message_id="m1")
    assert out["url"] == RELAY
    assert [c[1] for c in calls] == ["m1", "m1"]


def test_peer_channel_probe_failure_uses_relay():
    calls = []
    channel = PeerChannel(RELAY, [DIRECT],
                          probe=lambda u, t: (False, "unreachable"))
    out = channel.send({"x": 1}, "ctx", _send_ok(calls))
    assert out["url"] == RELAY
    assert channel.probe_state == "failed"


def test_peer_channel_no_candidate_relay_only():
    calls = []
    channel = PeerChannel(RELAY, [])
    assert channel.choose_route() == "relay"
    out = channel.send({"x": 1}, "ctx", _send_ok(calls))
    assert out["url"] == RELAY


def test_peer_channel_public_direct_never_probed():
    channel = PeerChannel(RELAY, ["https://8.8.8.8:4313"],
                          probe=lambda u, t: pytest.fail("probed public"))
    assert channel.direct_candidates == []
    assert channel.choose_route() == "relay"


def test_direct_mtls_mutual_verification(tmp_path, monkeypatch):
    """Island-CA mTLS both ways: peer accepts our node cert, rejects
    a client presenting none."""
    import datetime
    import http.server
    import ipaddress
    import ssl
    import threading
    import urllib.request

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    def key():
        return rsa.generate_private_key(public_exponent=65537,
                                        key_size=2048)

    def pem_cert(cert):
        return cert.public_bytes(serialization.Encoding.PEM)

    def pem_key(k):
        return k.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key, ca_name = key(), x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "island CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name)
          .issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number())
          .not_valid_before(now - datetime.timedelta(minutes=5))
          .not_valid_after(now + datetime.timedelta(days=30))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0),
                         critical=True)
          .sign(ca_key, hashes.SHA256()))

    def leaf(cn):
        k = key()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
        cert = (x509.CertificateBuilder().subject_name(name)
                .issuer_name(ca_name).public_key(k.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(minutes=5))
                .not_valid_after(now + datetime.timedelta(days=30))
                .add_extension(x509.BasicConstraints(ca=False,
                                                     path_length=None),
                               critical=True)
                .add_extension(x509.ExtendedKeyUsage(
                    [ExtendedKeyUsageOID.SERVER_AUTH,
                     ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
                .add_extension(x509.SubjectAlternativeName(
                    [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                    critical=False)
                .sign(ca_key, hashes.SHA256()))
        return cert, k

    ca_file = tmp_path / "ca.pem"
    ca_file.write_bytes(pem_cert(ca))
    server_cert, server_key = leaf("peer")
    client_cert, client_key = leaf("us")
    (tmp_path / "server.crt").write_bytes(pem_cert(server_cert))
    (tmp_path / "server.key").write_bytes(pem_key(server_key))
    (tmp_path / "client.crt").write_bytes(pem_cert(client_cert))
    (tmp_path / "client.key").write_bytes(pem_key(client_key))
    monkeypatch.setenv("AGENT_GAME_CA_BUNDLE", str(ca_file))

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(tmp_path / "server.crt"),
                        str(tmp_path / "server.key"))
    ctx.load_verify_locations(cafile=str(ca_file))
    ctx.verify_mode = ssl.CERT_REQUIRED
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"https://127.0.0.1:{httpd.server_address[1]}/"
    try:
        proof_ctx = tls.build_context(
            url, trust=tls.TRUST_DIRECT,
            client_cert=(str(tmp_path / "client.crt"),
                         str(tmp_path / "client.key")))
        with urllib.request.urlopen(url, context=proof_ctx,
                                    timeout=5) as resp:
            assert resp.read() == b"ok"
        anon_ctx = tls.build_context(url, trust=tls.TRUST_DIRECT)
        with pytest.raises(Exception):
            urllib.request.urlopen(url, context=anon_ctx, timeout=5)
    finally:
        httpd.shutdown()
