"""TLS policy pins: scheme, trust store, SPKI pin, relay ws, shared clients."""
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

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------
# local HTTPS server with a self-signed certificate (openssl)
# --------------------------------------------------------------------------

def _make_cert(tmp: Path) -> tuple[Path, Path]:
    cert, key = tmp / "cert.pem", tmp / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key),
         "-out", str(cert), "-days", "1", "-nodes", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
        check=True, capture_output=True, timeout=60)
    return cert, key


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b'{"ok":true,"name":"local"}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # quiet
        pass


def _serve_https(cert: Path, key: Path) -> tuple[http.server.HTTPServer, int]:
    httpd = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, httpd.server_address[1]


@unittest.skipUnless(shutil.which("openssl"), "openssl not available")
class TestTls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.cert, cls.key = _make_cert(cls.tmp)
        cls.httpd, cls.port = _serve_https(cls.cert, cls.key)
        der = ssl.PEM_cert_to_DER_cert(cls.cert.read_text(encoding="utf-8"))
        cls.pin = __import__("agent_game_sdk.tls", fromlist=["x"]).spki_pin(der)
        cls.url = f"https://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _env(self, **kw):
        env = {k: v for k, v in os.environ.items()
               if k not in ("AGENT_GAME_CA_BUNDLE", "AGENT_GAME_PIN_SHA256")}
        env.update(kw)
        return mock.patch.dict(os.environ, env, clear=True)

    def test_plain_http_is_refused_except_loopback(self):
        from agent_game_sdk import tls
        for bad in ("http://192.0.2.10:8001", "http://island.example:8001",
                    "http://10.0.0.5:8899"):
            with self.assertRaises(tls.TlsError) as ctx:
                tls.require_secure_base(bad, "island")
            self.assertIn("https", str(ctx.exception))
            self.assertIn("루프백", str(ctx.exception))
        for ok in ("http://127.0.0.1:8899/mcp", "http://localhost:8001",
                   "http://[::1]:8001", "https://island.example:8001"):
            self.assertEqual(tls.require_secure_base(ok), ok)

    def test_self_signed_without_bundle_fails_with_readable_error(self):
        from agent_game_sdk import tls
        with self._env():
            with self.assertRaises(tls.TlsError) as ctx:
                tls.handshake(self.url)
        msg = str(ctx.exception)
        self.assertIn("TLS 인증서 검증 실패", msg)
        self.assertIn("AGENT_GAME_CA_BUNDLE", msg)
        self.assertNotIn("verify=False 같은 우회는 제공하지 않습니다", "x")  # policy text
        self.assertIn("verify=False", msg)

    def test_ca_bundle_makes_it_pass(self):
        from agent_game_sdk import tls
        with self._env(AGENT_GAME_CA_BUNDLE=str(self.cert)):
            info = tls.handshake(self.url)
        self.assertEqual(info.spki_sha256_b64, self.pin)

    def test_pin_mismatch_stops_and_pin_match_passes(self):
        from agent_game_sdk import tls
        wrong = "sha256/" + "A" * 43 + "="
        with self._env(AGENT_GAME_CA_BUNDLE=str(self.cert),
                       AGENT_GAME_PIN_SHA256=wrong):
            with self.assertRaises(tls.TlsError) as ctx:
                tls.handshake(self.url)
            self.assertIn("SPKI pin mismatch", str(ctx.exception))
        with self._env(AGENT_GAME_CA_BUNDLE=str(self.cert),
                       AGENT_GAME_PIN_SHA256=self.pin):
            self.assertEqual(tls.handshake(self.url).spki_sha256_b64, self.pin)

    def test_bad_pin_value_is_rejected_at_parse_time(self):
        from agent_game_sdk import tls
        with self._env(AGENT_GAME_PIN_SHA256="not-a-pin"):
            with self.assertRaises(tls.TlsError):
                tls.pin_value()


    def test_mcp_is_a_remote_https_service(self):
        from agent_game_sdk import tls
        with self._env():
            self.assertEqual(tls.require_mcp_url("https://mcp.example/mcp"),
                             "https://mcp.example/mcp")
            for bad in ("http://192.0.2.10:8899/mcp",
                        "http://mcp.example/mcp",
                        "http://127.0.0.1:8899/mcp",
                        "http://localhost:8899/mcp",
                        ""):
                with self.assertRaises(tls.TlsError):
                    tls.require_mcp_url(bad)
            # Loopback http survives only behind the explicit dev flag.
            tls._WARNED_LOCAL_MCP = False
            with mock.patch.dict(os.environ,
                                 {"AGENT_GAME_ALLOW_LOCAL_MCP": "1"}, clear=False):
                with self.assertLogs("agent_game_sdk.tls", level="WARNING") as logs:
                    self.assertEqual(tls.require_mcp_url("http://127.0.0.1:8899/mcp"),
                                     "http://127.0.0.1:8899/mcp")
                self.assertTrue(any("로컬 MCP" in line for line in logs.output))

    def test_relay_ws_scheme_policy(self):
        from agent_game_sdk import tls
        with self._env():
            with self.assertRaises(tls.TlsError) as ctx:
                tls.require_wss("ws://island.example/relay/ws")
            self.assertIn("wss", str(ctx.exception))
            self.assertEqual(tls.ws_url_for_http("https://island.example:8001"),
                             "wss://island.example:8001/relay/ws")
            with self.assertLogs("agent_game_sdk.tls", level="WARNING") as logs:
                self.assertEqual(tls.require_wss("ws://127.0.0.1:8001/relay/ws"),
                                 "ws://127.0.0.1:8001/relay/ws")
            self.assertTrue(any("평문 루프백 릴레이" in line for line in logs.output))

    def test_client_kwargs_bake_tls_and_no_proxy_env(self):
        from agent_game_sdk import http_client, tls
        with self._env(AGENT_GAME_CA_BUNDLE=str(self.cert), HTTPS_PROXY="http://evil:1"):
            kw = http_client.build_kwargs(self.url, timeout=5)
            self.assertFalse(kw["trust_env"])
            self.assertFalse(kw["follow_redirects"])
            self.assertIsInstance(kw["verify"], ssl.SSLContext)
            self.assertEqual(kw["limits"].max_connections, tls.MAX_CONNECTIONS)
            c1 = http_client.sync_client(self.url, timeout=5)
            c2 = http_client.sync_client(self.url, timeout=5)
            self.assertIs(c1, c2, "one client per origin+timeout, not per request")
            http_client.close_sync()

    def test_http_client_refuses_public_plain_http(self):
        from agent_game_sdk import http_client
        with self._env():
            with self.assertRaises(Exception) as ctx:
                http_client.sync_client("http://192.0.2.10:8001", timeout=2)
            self.assertIn("https", str(ctx.exception))


