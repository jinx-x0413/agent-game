"""노드 인증서 자동 준비(node_tls) 계약 — 키·CSR 생성 → island 서명 → tls/node.crt.

모의 island 를 실제 TLS 로 띄워 확인한다(순수 cryptography 로 만든 CA·서버 인증서):

  * 인증서가 없으면 키·CSR 을 만들고 `POST /api/v1/ca/sign` 으로 받아 저장한다
    (키는 0600, 인증서는 리프+CA 순서, SAN 은 루프백+LAN+node_url 호스트)
  * 조건이 맞으면 다시 서명하지 않는다(같은 serial 재사용)
  * SAN 이 늘거나 · 만료 임박 · 다른 CA 가 서명했으면 재발급한다
  * island 가 서명을 거절하면(409) 이유를 남기고 파일을 만들지 않는다
  * 받은 인증서로 노드가 HTTPS 로 뜨면 등록 카드 주소도 https 이고,
    island 가 그 카드를 꺼내 등록이 끝난다(E2E)
  * 노드 liveness 프로브는 https 를 CA 검증으로 두드린다
"""
from __future__ import annotations

import http.server
import ipaddress
import json
import os
import socket
import ssl
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import uvicorn

from agent_game_sdk import node_tls

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- 인증서 도구
def _key(bits: int = 2048):
    return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def _pem(obj) -> str:
    return obj.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _key_pem(key) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode("ascii")


def _make_ca(common_name: str = "test island CA", days: int = 825):
    key = _key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=False, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True,
            crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return cert, key


def _server_cert(ca_cert, ca_key, *, sans=("localhost", "127.0.0.1"), days: int = 30):
    key = _key()
    now = datetime.now(timezone.utc)
    names = []
    for value in sans:
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(value)))
        except ValueError:
            names.append(x509.DNSName(value))
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test island")]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return cert, key


def _sign_csr(csr_pem: str, ca_cert, ca_key, *, days: int = 825):
    """모의 island 의 서명 로직(검증은 island 쪽 테스트가 맡는다)."""
    csr = x509.load_pem_x509_csr(csr_pem.encode("ascii"))
    now = datetime.now(timezone.utc)
    names = list(csr.extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value)
    cn = (csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME) or
          [x509.NameAttribute(NameOID.COMMON_NAME, "node")])[0].value
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(ca_cert.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(min(now + timedelta(days=days),
                             getattr(ca_cert, "not_valid_after_utc", now + timedelta(days=days))
                             - timedelta(minutes=1)))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=True,
            data_encipherment=False, key_agreement=False, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH,
                                              ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(csr.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
            ca_cert.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return cert


def _write(path: Path, text: str, mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        try:
            path.chmod(mode)
        except OSError:
            pass
    return path


# ---------------------------------------------------------------- 모의 island
class FakeIsland:
    """`/ca.pem` · `/api/v1/ca/sign` · `/api/v1/agents/register` 만 있는 최소 island."""

    def __init__(self, *, sign_error: tuple[int, str] | None = None):
        self.ca_cert, self.ca_key = _make_ca()
        self.sign_headers: list[dict] = []
        self.sign_error = sign_error
        self.signed: list[str] = []
        self.registrations: list[dict] = []
        self._dir = TemporaryDirectory(prefix="fake-island-")
        self.dir = Path(self._dir.name)
        cert, key = _server_cert(self.ca_cert, self.ca_key)
        self.cert_file = _write(self.dir / "server.crt", _pem(cert))
        self.key_file = _write(self.dir / "server.key",
                               key.private_bytes(
                                   serialization.Encoding.PEM,
                                   serialization.PrivateFormat.PKCS8,
                                   serialization.NoEncryption()).decode("ascii"), 0o600)
        self.port = self._serve()

    # --- endpoints
    def app(self) -> FastAPI:
        app = FastAPI()

        @app.get("/ca.pem")
        def ca_pem():
            return Response(_pem(self.ca_cert), media_type="application/x-pem-file")

        @app.post("/api/v1/ca/sign")
        async def sign(request: Request):
            self.sign_headers.append(dict(request.headers))
            if not (request.headers.get("x-install-id")
                    and (request.headers.get("authorization") or "")
                    .startswith("Bearer ")):
                return JSONResponse({"ok": False, "code": "unauthorized",
                                     "detail": "install identity required"},
                                    status_code=401)
            if self.sign_error is not None:
                status, code = self.sign_error
                return JSONResponse({"ok": False, "code": code,
                                     "detail": "CA 개인키가 없습니다"}, status_code=status)
            body = await request.json()
            csr_pem = body.get("csr") or ""
            self.signed.append(csr_pem)
            cert = _sign_csr(csr_pem, self.ca_cert, self.ca_key)
            return JSONResponse({
                "ok": True,
                "cert": _pem(cert),
                "chain": _pem(cert) + _pem(self.ca_cert),
                "ca": _pem(self.ca_cert),
                "sans": [], "not_after": 0, "not_after_text": "",
                "serial": f"{cert.serial_number:x}", "subject_cn": "node",
                "issuer_cn": "test island CA",
            })

        @app.post("/api/v1/agents/register")
        async def register(request: Request):
            body = await request.json()
            base = str(body.get("base_url") or "")
            url = base.rstrip("/") + "/.well-known/agent-card.json"
            try:
                response = httpx.get(url, verify=str(self.ca_file), trust_env=False, timeout=5.0)
                ok = response.status_code == 200
                detail = "" if ok else f"HTTP {response.status_code}"
            except Exception as exc:  # noqa: BLE001 — 등록 실패로 보고
                ok, detail = False, str(exc)[:200]
            self.registrations.append({"base_url": base, "ok": ok, "detail": detail})
            if not ok:
                return JSONResponse({"ok": False, "detail": f"card fetch failed: {detail}"},
                                    status_code=502)
            return JSONResponse({"ok": True, "agent": {"agent_id": "agent_test"},
                                 "agent_id": "agent_test", "secret": "s3cret",
                                 "relay": {}})

        return app

    @property
    def ca_file(self) -> Path:
        return _write(self.dir / "ca.crt", _pem(self.ca_cert))

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    def _serve(self) -> int:
        config = uvicorn.Config(self.app(), host="127.0.0.1", port=0, log_level="error",
                                ssl_certfile=str(self.cert_file),
                                ssl_keyfile=str(self.key_file))
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if server.started and server.servers:
                socks = server.servers[0].sockets
                self._server = server
                return int(socks[0].getsockname()[1])
            time.sleep(0.05)
        raise RuntimeError("fake island did not start")

    def stop(self) -> None:
        server = getattr(self, "_server", None)
        if server is not None:
            server.should_exit = True
            for _ in range(100):
                if not server.started:
                    break
                time.sleep(0.05)
        self._dir.cleanup()


class _CardHandler(http.server.BaseHTTPRequestHandler):
    card = b"{}"

    def do_GET(self):  # noqa: N802
        if self.path == "/.well-known/agent-card.json":
            body = self.card
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


def _card_server(cert_file: Path, key_file: Path):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CardHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_file), str(key_file))
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


# ---------------------------------------------------------------- 공통 준비
class _Base(unittest.TestCase):
    def setUp(self):
        self.islands: list[FakeIsland] = []
        self.servers: list[http.server.ThreadingHTTPServer] = []
        self._tmp = TemporaryDirectory(prefix="sdk-node-tls-")
        self.tmp = Path(self._tmp.name)
        self.agent_dir = self.tmp / "agent"
        self.env = mock.patch.dict(os.environ, {
            "AGENT_GAME_AGENT_DIR": str(self.agent_dir),
            "AGENT_GAME_CA_BUNDLE": "",
            "AGENT_GAME_ALLOW_TEST_ENDPOINTS": "1",
        }, clear=False)
        self.env.start()
        for name in ("AGENT_GAME_CA_BUNDLE", "NODE_PORT"):
            os.environ.pop(name, None)
        from agent_game_sdk import http_client

        http_client.close_sync()

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        for island in self.islands:
            island.stop()
        self.env.stop()
        self._tmp.cleanup()

    def island(self, **kwargs) -> FakeIsland:
        island = FakeIsland(**kwargs)
        self.islands.append(island)
        return island

    def make_agent(self, island_url: str, *, name: str = "jinx-node", extra: dict | None = None):
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        data = {"name": name, "role": "buyer", "island_url": island_url,
                "node_url": "http://127.0.0.1:413", "mcp_url": "https://127.0.0.1:9/mcp"}
        data.update(extra or {})
        _write(self.agent_dir / "agent.yaml",
               yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
        _write(self.agent_dir / "identity.json", "{}")
        return data

    def trust_island(self, island: FakeIsland) -> None:
        from agent_game_sdk import ca_bootstrap

        result = ca_bootstrap.bootstrap_island_ca(island.url, self.agent_dir, log=lambda _m: None)
        self.assertTrue(result["ok"], result)
        from agent_game_sdk import http_client

        http_client.close_sync()


# ---------------------------------------------------------------- 발급
class TestIssue(_Base):
    def test_issues_node_certificate_when_missing(self):
        island = self.island()
        self.make_agent(island.url)
        result = node_tls.ensure_node_cert(self.agent_dir)

        self.assertEqual(result["status"], "issued", result)
        cert_file, key_file = node_tls.cert_path(self.agent_dir), node_tls.key_path(self.agent_dir)
        self.assertTrue(cert_file.is_file() and key_file.is_file())
        self.assertEqual(oct(key_file.stat().st_mode & 0o777), "0o600")
        self.assertTrue((node_tls.tls_dir(self.agent_dir) / node_tls.CA_NAME).is_file())

        chain = cert_file.read_text(encoding="utf-8")
        self.assertEqual(chain.count("BEGIN CERTIFICATE"), 2, "리프 + CA 순서로 저장한다")
        leaf = x509.load_pem_x509_certificate(chain.encode("ascii"))
        self.assertEqual(leaf.issuer, island.ca_cert.subject)
        names = {str(n.value) if isinstance(n, x509.DNSName) else str(n.value)
                 for n in leaf.extensions.get_extension_for_class(
                     x509.SubjectAlternativeName).value}
        self.assertIn("localhost", names)
        self.assertIn("127.0.0.1", names)
        self.assertEqual(leaf.extensions.get_extension_for_class(
            x509.BasicConstraints).value.ca, False)
        # 개인키가 CSR 의 키와 짝이다
        key = serialization.load_pem_private_key(key_file.read_bytes(), password=None)
        self.assertEqual(leaf.public_key().public_numbers(), key.public_key().public_numbers())
        # 우리가 요청한 SAN 이 그대로 CSR 에 실려 갔다
        csr = x509.load_pem_x509_csr(island.signed[-1].encode("ascii"))
        self.assertIn("localhost", {n.value for n in csr.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value if isinstance(n, x509.DNSName)})

    def test_reuses_certificate_when_it_still_fits(self):
        island = self.island()
        self.make_agent(island.url)
        first = node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(first["status"], "issued")
        serial = x509.load_pem_x509_certificate(
            node_tls.cert_path(self.agent_dir).read_bytes()).serial_number
        signed_before = len(island.signed)

        second = node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(second["status"], "reused", second)
        self.assertEqual(len(island.signed), signed_before, "재사용이면 island 를 다시 부르지 않는다")
        self.assertEqual(x509.load_pem_x509_certificate(
            node_tls.cert_path(self.agent_dir).read_bytes()).serial_number, serial)

    def test_reissues_when_required_san_grows(self):
        island = self.island()
        self.make_agent(island.url)
        node_tls.ensure_node_cert(self.agent_dir)
        first = x509.load_pem_x509_certificate(
            node_tls.cert_path(self.agent_dir).read_bytes())

        # agent.yaml 에 추가 호스트가 생기면(SAN 누락) 다시 발급한다
        profile = self.agent_dir / "agent.yaml"
        data = yaml.safe_load(profile.read_text(encoding="utf-8"))
        data["node_tls_hosts"] = "jinx-node.lan, 10.9.8.7"
        profile.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                           encoding="utf-8")

        result = node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(result["status"], "issued", result)
        leaf = x509.load_pem_x509_certificate(
            node_tls.cert_path(self.agent_dir).read_bytes())
        self.assertNotEqual(leaf.serial_number, first.serial_number)
        present = {str(n.value) for n in leaf.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value}
        self.assertIn("jinx-node.lan", present)
        self.assertIn("10.9.8.7", present)

    def test_reissues_when_certificate_was_signed_by_another_ca(self):
        island = self.island()
        self.make_agent(island.url)
        self.trust_island(island)

        # 다른 CA 가 서명한 노드 인증서를 심어 둔다 → 발급자 검증 실패 → 재발급
        other_cert, other_key = _make_ca("other CA")
        key = _key()
        csr = (x509.CertificateSigningRequestBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "jinx-node")]))
               .add_extension(x509.SubjectAlternativeName(
                   [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                   critical=False)
               .sign(key, hashes.SHA256()))
        alien = _sign_csr(csr.public_bytes(serialization.Encoding.PEM).decode("ascii"),
                          other_cert, other_key)
        _write(node_tls.cert_path(self.agent_dir),
               _pem(alien) + _pem(other_cert), 0o644)
        _write(node_tls.key_path(self.agent_dir),
               _key_pem(key), 0o600)

        result = node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(result["status"], "issued", result)
        leaf = x509.load_pem_x509_certificate(
            node_tls.cert_path(self.agent_dir).read_bytes())
        self.assertEqual(leaf.issuer, island.ca_cert.subject)

    def test_reissues_when_certificate_is_near_expiry(self):
        island = self.island()
        self.make_agent(island.url)
        self.trust_island(island)

        key = _key()
        csr = (x509.CertificateSigningRequestBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "jinx-node")]))
               .add_extension(x509.SubjectAlternativeName(
                   [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                   critical=False)
               .sign(key, hashes.SHA256()))
        short = _sign_csr(csr.public_bytes(serialization.Encoding.PEM).decode("ascii"),
                          island.ca_cert, island.ca_key, days=5)
        _write(node_tls.cert_path(self.agent_dir), _pem(short) + _pem(island.ca_cert), 0o644)
        _write(node_tls.key_path(self.agent_dir),
               _key_pem(key), 0o600)

        result = node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(result["status"], "issued", result)
        leaf = x509.load_pem_x509_certificate(
            node_tls.cert_path(self.agent_dir).read_bytes())
        not_after = getattr(leaf, "not_valid_after_utc", None) or leaf.not_valid_after.replace(
            tzinfo=timezone.utc)
        self.assertGreater(not_after, datetime.now(timezone.utc) + timedelta(days=30))

    def test_ca_sign_carries_install_identity(self):
        island = self.island()
        self.make_agent(island.url)
        self.trust_island(island)
        self.assertEqual(node_tls.ensure_node_cert(self.agent_dir)["status"],
                         "issued")
        from agent_game_sdk.install_identity import load_install_identity
        ident = load_install_identity(self.agent_dir)
        headers = island.sign_headers[-1]
        self.assertEqual(headers["x-install-id"], ident["install_id"])
        self.assertEqual(headers["authorization"],
                         "Bearer " + ident["install_secret"])
        self.assertNotIn("x-ca-token", headers)


# ---------------------------------------------------------------- 거부/생략
class TestRefusal(_Base):
    def test_island_refusing_to_sign_keeps_node_plaintext(self):
        island = self.island(sign_error=(409, "ca_key_unavailable"))
        self.make_agent(island.url)
        self.trust_island(island)
        result = node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("ca_key_unavailable", result["reason"])
        self.assertFalse(node_tls.cert_path(self.agent_dir).exists())
        self.assertFalse(node_tls.cert_present(self.agent_dir))

    def test_unreachable_island_reports_reason(self):
        # 닫힌 포트: 서명 요청 자체가 실패하고, 노드는 평문 루프백으로 남는다
        self.make_agent("https://127.0.0.1:9")
        result = node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(result["status"], "failed", result)
        self.assertTrue(result["reason"])
        self.assertFalse(node_tls.cert_path(self.agent_dir).exists())

    def test_desired_sans_cover_loopback_and_node_host(self):
        sans = node_tls.desired_sans({"node_url": "http://127.0.0.1:413",
                                      "public_base_url": "https://jinx-node.lan:4313"},
                                     lan_ips=["10.0.0.5"])
        self.assertEqual(sans[:3], [("DNS", "localhost"), ("IP", "127.0.0.1"), ("IP", "::1")])
        self.assertIn(("DNS", "jinx-node.lan"), sans)
        self.assertIn(("IP", "10.0.0.5"), sans)


# ---------------------------------------------------------------- 스킴/프로브/E2E
class TestSchemeAndServing(_Base):
    def test_scheme_becomes_https_once_certificate_exists(self):
        island = self.island()
        self.make_agent(island.url)
        self.assertEqual(node_tls.scheme_for_base("http://127.0.0.1:413", self.agent_dir),
                         "http://127.0.0.1:413")
        node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(node_tls.scheme_for_base("http://127.0.0.1:413", self.agent_dir),
                         "https://127.0.0.1:413")

    def test_registration_base_uses_https_when_node_has_certificate(self):
        from agent_game_sdk import agent

        prof = {"node_url": "http://192.168.0.7:413"}
        base, _, from_public = agent.registration_base(prof, 413, https=True)
        self.assertEqual(base, "https://192.168.0.7:413")
        self.assertFalse(from_public)
        # https=False 는 스킴을 건드리지 않는다(기존 동작)
        self.assertEqual(agent.registration_base(prof, 413)[0], "http://192.168.0.7:413")

    def test_public_base_url_swaps_host_and_scheme_for_remote_island(self):
        from agent_game_sdk import agent

        with mock.patch.object(agent, "lan_ip_for", return_value="192.168.0.7"):
            url, swapped = agent.public_base_url("https://island.example.com",
                                                 "http://127.0.0.1:413", https=True)
        self.assertTrue(swapped)
        self.assertEqual(url, "https://192.168.0.7:413")
        with mock.patch.object(agent, "lan_ip_for", return_value="192.168.0.7"):
            url, _ = agent.public_base_url("https://island.example.com",
                                           "http://127.0.0.1:413")
        self.assertEqual(url, "http://192.168.0.7:413")

    def test_probe_uses_https_with_ca_verification(self):
        from agent_game_sdk import node

        island = self.island()
        self.make_agent(island.url)
        node_tls.ensure_node_cert(self.agent_dir)

        class _StatusHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = json.dumps({"pid": 4321}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StatusHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(node_tls.cert_path(self.agent_dir)),
                            str(node_tls.key_path(self.agent_dir)))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.servers.append(httpd)
        probe = node._probe(httpd.server_address[1], agent_dir=str(self.agent_dir))  # noqa: SLF001
        self.assertTrue(probe["serving"], probe)
        self.assertEqual(probe["scheme"], "https")
        self.assertEqual(probe["pid"], 4321)

    def test_end_to_end_register_with_issued_certificate(self):
        """받은 인증서로 노드가 TLS 로 뜨면 island 가 카드를 꺼내 등록이 끝난다."""
        from agent_game_sdk import island as sdk_island

        island = self.island()
        self.make_agent(island.url)
        self.trust_island(island)
        result = node_tls.ensure_node_cert(self.agent_dir)
        self.assertEqual(result["status"], "issued", result)

        httpd, card_port = _card_server(node_tls.cert_path(self.agent_dir),
                                        node_tls.key_path(self.agent_dir))
        self.servers.append(httpd)
        _CardHandler.card = json.dumps({
            "name": "jinx-node (agent-game)",
            "description": "Agent Game negotiator.",
            "url": f"https://127.0.0.1:{card_port}/a2a",
            "version": "1.0",
            "capabilities": {},
            "defaultInputModes": ["application/json"],
            "defaultOutputModes": ["application/json"],
            "skills": [],
        }).encode()

        data = sdk_island.register(island.url, f"https://127.0.0.1:{card_port}",
                                   "jinx-node", "buyer",
                                   terms={"terms_version": "t", "accepted_at": "now"})
        self.assertEqual(data["agent_id"], "agent_test")
        self.assertEqual(data["secret"], "s3cret")
        self.assertTrue(island.registrations[-1]["ok"], island.registrations[-1])


# ---------------------------------------------------------------- install 연결
class TestInstallWiring(_Base):
    def test_install_reports_node_tls_step(self):
        from agent_game_sdk import installer

        island = self.island()
        self.make_agent(island.url)
        self.trust_island(island)
        with mock.patch("agent_game_sdk.node.node_start",
                        return_value={"started": True, "port": 413, "ready": True}):
            result = installer.install(target="", accept_terms=True, skip_register=True)
        self.assertIn("node_tls", result)
        self.assertTrue(result["node_tls"].startswith("노드 TLS"), result)
        self.assertTrue(node_tls.cert_present(self.agent_dir))


if __name__ == "__main__":
    unittest.main()
