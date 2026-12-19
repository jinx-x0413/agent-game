"""install --island-url: island `/ca.pem` 자동 수신(TOFU 포함) 계약.

모의 island 를 실제 TLS 로 띄워 확인한다:
  * 자체 서명 CA island → 검증 실패 → 검증 없이 1회 받아 지문 경고 + ca.pem 저장
  * 받은 CA 로 이후 모든 아웃바운드가 검증됨(tls.ca_bundle / agent.yaml)
  * 이미 신뢰되는 CA(AGENT_GAME_CA_BUNDLE)면 검증 경로로 받는다(경고 없음)
  * 루프백 http island 는 평문으로 받는다
  * 공인 호스트 http island 는 거부한다(평문 정책 유지)
  * 같은 CA 를 다시 받으면 파일을 새로 쓰지 않는다
"""
from __future__ import annotations

import http.server
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _make_ca(tmp: Path) -> tuple[Path, Path, Path, Path]:
    """CA + 그 CA 로 서명한 서버 인증서(SAN localhost/127.0.0.1)."""
    ca_key, ca_crt = tmp / "ca.key", tmp / "ca.crt"
    key, cert = tmp / "server.key", tmp / "server.crt"
    ext = tmp / "server.ext"
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA",
                    "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(ca_key)],
                   check=True, capture_output=True, timeout=120)
    subprocess.run(["openssl", "req", "-x509", "-new", "-key", str(ca_key), "-sha256",
                    "-days", "2", "-subj", "/CN=test island CA",
                    "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                    "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                    "-out", str(ca_crt)], check=True, capture_output=True, timeout=120)
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA",
                    "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)],
                   check=True, capture_output=True, timeout=120)
    subprocess.run(["openssl", "req", "-new", "-key", str(key), "-subj", "/CN=island",
                    "-out", str(tmp / "server.csr")], check=True, capture_output=True, timeout=120)
    ext.write_text("basicConstraints=critical,CA:FALSE\n"
                   "keyUsage=critical,digitalSignature,keyEncipherment\n"
                   "extendedKeyUsage=serverAuth\n"
                   "subjectAltName=DNS:localhost,IP:127.0.0.1\n", encoding="utf-8")
    subprocess.run(["openssl", "x509", "-req", "-in", str(tmp / "server.csr"),
                    "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
                    "-days", "2", "-sha256", "-extfile", str(ext), "-out", str(cert)],
                   check=True, capture_output=True, timeout=120)
    return ca_crt, ca_key, cert, key


class _Handler(http.server.BaseHTTPRequestHandler):
    ca_pem = b""

    def do_GET(self):  # noqa: N802
        if self.path == "/ca.pem":
            body = self.ca_pem
            self.send_response(200)
            self.send_header("content-type", "application/x-pem-file")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/health":
            body = b'{"ok":true,"tls":"on"}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/v1/agents/verify":
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *a):  # 조용히
        pass


def _serve(handler_cls, *, cert: Path | None = None, key: Path | None = None):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    if cert is not None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, httpd.server_address[1]


def _clean_env(**extra) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("AGENT_GAME_CA_BUNDLE", "AGENT_GAME_AGENT_DIR",
                        "AGENT_GAME_PIN_SHA256")}
    env.update(extra)
    return env


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("openssl"):
            raise unittest.SkipTest("openssl not available")
        cls.tmp = Path(tempfile.mkdtemp(prefix="sdk-ca-"))
        cls.ca_crt, cls.ca_key, cls.cert, cls.key = _make_ca(cls.tmp)


class TestBootstrapIslandCa(_Base):
    def setUp(self):
        self.adir = Path(tempfile.mkdtemp(prefix="agentdir-"))
        (self.adir / "agent.yaml").write_text("name: tester\nisland_url: \"\"\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.adir, ignore_errors=True)

    def _handler(self) -> type[_Handler]:
        ca_pem = self.ca_crt.read_text(encoding="utf-8").encode()

        class H(_Handler):
            pass

        H.ca_pem = ca_pem
        return H

    def test_self_signed_island_saves_ca_with_one_tofu_warning(self):
        from agent_game_sdk import ca_bootstrap

        httpd, port = _serve(self._handler(), cert=self.cert, key=self.key)
        try:
            lines: list[str] = []
            with mock.patch.dict(os.environ, _clean_env(), clear=True):
                res = ca_bootstrap.bootstrap_island_ca(
                    f"https://127.0.0.1:{port}", self.adir, log=lines.append)
        finally:
            httpd.shutdown()

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["path"], str(self.adir / "ca.pem"))
        self.assertEqual(res["mode"], "tofu-verified")
        self.assertIn("SHA256:", res["fingerprint"])
        # 경고는 정확히 한 줄, 지문을 담는다
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("TOFU", lines[0])
        self.assertIn(res["fingerprint"], lines[0])
        self.assertIn("검증 없이", lines[0])

        saved = (self.adir / "ca.pem").read_text(encoding="utf-8")
        self.assertEqual(saved.strip(), self.ca_crt.read_text(encoding="utf-8").strip())
        profile = yaml.safe_load((self.adir / "agent.yaml").read_text(encoding="utf-8"))
        self.assertEqual(profile["ca_bundle"], str(self.adir / "ca.pem"))
        self.assertEqual(profile["name"], "tester")  # 다른 필드는 유지

        # 이후 아웃바운드: tls.ca_bundle 이 agent.yaml 값을 읽고, 그 CA 로 검증된다
        with mock.patch.dict(os.environ, _clean_env(AGENT_GAME_AGENT_DIR=str(self.adir)),
                             clear=True):
            from agent_game_sdk import http_client, tls

            self.assertEqual(tls.ca_bundle(), str(self.adir / "ca.pem"))
            httpd2, port2 = _serve(self._handler(), cert=self.cert, key=self.key)
            try:
                # 인증서 SAN 은 127.0.0.1 이므로 그 주소로 검증 통과해야 한다
                client = http_client.sync_client(f"https://127.0.0.1:{port2}", timeout=5.0)
                self.assertEqual(
                    client.get(f"https://127.0.0.1:{port2}/health").status_code, 200)
                describe = tls.describe(f"https://127.0.0.1:{port2}")
                self.assertEqual(describe["ca_bundle"], str(self.adir / "ca.pem"))
            finally:
                httpd2.shutdown()
                http_client.close_sync()

    def test_env_ca_bundle_takes_priority_over_agent_yaml(self):
        from agent_game_sdk import tls

        envcrt = self.tmp / "env-ca.pem"
        envcrt.write_text(self.ca_crt.read_text(encoding="utf-8"), encoding="utf-8")
        (self.adir / "agent.yaml").write_text(
            f'name: tester\nca_bundle: "{self.adir / "ca.pem"}"\n', encoding="utf-8")
        (self.adir / "ca.pem").write_text(self.ca_crt.read_text(encoding="utf-8"), encoding="utf-8")
        env = _clean_env(AGENT_GAME_CA_BUNDLE=str(envcrt),
                         AGENT_GAME_AGENT_DIR=str(self.adir))
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(tls.ca_bundle(), str(envcrt))

    def test_missing_bundle_file_is_a_readable_error(self):
        from agent_game_sdk import tls

        (self.adir / "agent.yaml").write_text(
            'name: tester\nca_bundle: "nope.pem"\n', encoding="utf-8")
        with mock.patch.dict(os.environ,
                             _clean_env(AGENT_GAME_AGENT_DIR=str(self.adir)), clear=True):
            with self.assertRaises(tls.TlsError) as ctx:
                tls.ca_bundle()
        self.assertIn("agent.yaml ca_bundle", str(ctx.exception))

    def test_trusted_ca_fetches_without_warning(self):
        from agent_game_sdk import ca_bootstrap

        httpd, port = _serve(self._handler(), cert=self.cert, key=self.key)
        try:
            lines: list[str] = []
            # 이미 가진 CA 로 검증되는 island → 검증된 경로(경고 없음)
            with mock.patch.dict(os.environ, _clean_env(), clear=True):
                res = ca_bootstrap.fetch_ca(f"https://127.0.0.1:{port}",
                                            trust=str(self.ca_crt))
            self.assertEqual(res.mode, "verified", res)
            self.assertEqual(res.warning, "")
            self.assertEqual(lines, [])
        finally:
            httpd.shutdown()

    def test_loopback_http_is_fetched_plaintext(self):
        from agent_game_sdk import ca_bootstrap

        httpd, port = _serve(self._handler())
        try:
            with mock.patch.dict(os.environ, _clean_env(), clear=True):
                res = ca_bootstrap.bootstrap_island_ca(f"http://127.0.0.1:{port}", self.adir)
        finally:
            httpd.shutdown()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mode"], "plaintext-loopback")
        self.assertTrue((self.adir / "ca.pem").is_file())

    def test_public_http_island_is_refused(self):
        from agent_game_sdk import ca_bootstrap

        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            res = ca_bootstrap.bootstrap_island_ca("http://island.example.com:8001", self.adir)
        self.assertFalse(res["ok"])
        self.assertIn("https", res["text"].lower())
        self.assertFalse((self.adir / "ca.pem").exists())

    def test_same_ca_is_not_rewritten(self):
        from agent_game_sdk import ca_bootstrap

        httpd, port = _serve(self._handler())
        try:
            with mock.patch.dict(os.environ, _clean_env(), clear=True):
                first = ca_bootstrap.bootstrap_island_ca(f"http://127.0.0.1:{port}", self.adir)
                path = Path(first["path"])
                mtime = path.stat().st_mtime_ns
                second = ca_bootstrap.bootstrap_island_ca(f"http://127.0.0.1:{port}", self.adir)
                self.assertEqual(path.stat().st_mtime_ns, mtime)
        finally:
            httpd.shutdown()
        self.assertIn("그대로", second["text"])

    def test_reinstall_without_new_warning(self):
        """이미 받은 CA 가 있으면 그 CA 로 검증해 다시 TOFU 경고를 띄우지 않는다."""
        from agent_game_sdk import ca_bootstrap

        httpd, port = _serve(self._handler(), cert=self.cert, key=self.key)
        try:
            lines: list[str] = []
            with mock.patch.dict(os.environ, _clean_env(), clear=True):
                first = ca_bootstrap.bootstrap_island_ca(
                    f"https://127.0.0.1:{port}", self.adir, log=lines.append)
                second = ca_bootstrap.bootstrap_island_ca(
                    f"https://127.0.0.1:{port}", self.adir, log=lines.append)
        finally:
            httpd.shutdown()
        self.assertEqual(first["mode"], "tofu-verified")
        self.assertEqual(len(lines), 1, lines)  # 첫 실행에서만 경고
        self.assertEqual(second["mode"], "verified")
        self.assertIn("그대로", second["text"])

    def test_missing_ca_endpoint_is_explained(self):
        from agent_game_sdk import ca_bootstrap

        class NoCa(_Handler):
            def do_GET(self):  # noqa: N802
                self.send_response(404)
                self.end_headers()

        httpd, port = _serve(NoCa)
        try:
            with mock.patch.dict(os.environ, _clean_env(), clear=True):
                res = ca_bootstrap.bootstrap_island_ca(f"http://127.0.0.1:{port}", self.adir)
        finally:
            httpd.shutdown()
        self.assertFalse(res["ok"])
        self.assertIn("/ca.pem", res["text"])


class TestInstallIntegratesCa(_Base):
    """install() 이 CA 수신 단계를 실제로 돌리고 결과를 보고한다."""

    def test_install_reports_ca_step_and_writes_agent_yaml(self):
        from agent_game_sdk import installer

        adir = Path(tempfile.mkdtemp(prefix="installdir-"))
        ca_pem = self.ca_crt.read_text(encoding="utf-8").encode()

        class H(_Handler):
            pass

        H.ca_pem = ca_pem
        httpd, port = _serve(H, cert=self.cert, key=self.key)
        try:
            env = _clean_env(AGENT_GAME_AGENT_DIR=str(adir), AGENT_GAME_INSTALL_CA=str(adir))
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("agent_game_sdk.node.node_status",
                               return_value={"running": True, "port": 4313, "pid": 1}), \
                    mock.patch("agent_game_sdk.consent.ensure_consent",
                               return_value={"ok": True, "text": "consent ok"}):
                res = installer.install(
                    target="", mcp_url="https://127.0.0.1:1/mcp",
                    name="tester", island_url=f"https://127.0.0.1:{port}",
                    skip_register=True, accept_terms=True)
        finally:
            httpd.shutdown()

        self.assertIn("ca", res, res)
        self.assertNotIn("FAILED", res["ca"])
        self.assertIn(str(adir / "ca.pem"), res["ca"])
        self.assertTrue((adir / "ca.pem").is_file())
        profile = yaml.safe_load((adir / "agent.yaml").read_text(encoding="utf-8"))
        self.assertEqual(profile["ca_bundle"], str(adir / "ca.pem"))
        self.assertEqual(profile["island_url"], f"https://127.0.0.1:{port}")


if __name__ == "__main__":
    unittest.main()
