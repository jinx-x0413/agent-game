"""TLS policy for every SDK connection.

Rules (deliberate, no silent downgrade):

  * ``https://`` is the only accepted scheme for a non-loopback address.
    Plain ``http://`` is refused with a readable error. The exceptions are
    a loopback host (127.0.0.0/8, ::1, localhost), which is how the local
    MCP server is reached, and — in ``run_mode=dev`` only — the exact
    ``dev_host`` from config.yaml (the dev server PC on the LAN), for the
    island/MCP/relay server endpoints only. Peer-direct/A2A bases never
    get the dev_host plaintext exception: direct stays island-CA mTLS.
  * Trust is scoped by path. Tunnel entry points (island/MCP https,
    relay wss) verify with the SYSTEM store only — the tunnel presents
    a public certificate. The island CA bundle
    (``AGENT_GAME_CA_BUNDLE`` / agent.yaml ``ca_bundle``) is added ONLY
    for direct LAN A2A peer verification (``trust="direct"``), where the
    peer node certificate is island-CA-signed and no public cert can
    exist for a private IP. ``verify=False`` and process-wide
    ``ssl._create_default_https_context`` monkeypatching are never used.
  * ``AGENT_GAME_PIN_SHA256`` pins the peer's SubjectPublicKeyInfo (base64 or
    hex, optional ``sha256/`` prefix). A mismatch aborts immediately with a
    human-readable error; a failed pin never falls back to no verification.
  * Proxy environment variables are not used: callers build httpx clients
    with ``trust_env=False`` so HTTPS_PROXY cannot reroute a trusted session.

The decision is made when a client is built (see ``http_client``), not per
request.
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

CA_BUNDLE_ENV = "AGENT_GAME_CA_BUNDLE"
CA_BUNDLE_KEY = "ca_bundle"
PIN_ENV = "AGENT_GAME_PIN_SHA256"
LOCAL_MCP_ENV = "AGENT_GAME_ALLOW_LOCAL_MCP"
LOOPBACK_NAMES = ("localhost", "localhost.localdomain", "::1", "[::1]")
MAX_CONNECTIONS = 20
MAX_KEEPALIVE = 10


class TlsError(RuntimeError):
    """A connection the policy forbids or cannot verify (never downgraded)."""


def is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if h in LOOPBACK_NAMES:
        return True
    if h.startswith("127."):
        return True
    if h.startswith("[") and h.endswith("]"):
        return h[1:-1] == "::1"
    return h == "::1"


def host_of(url: str) -> str:
    try:
        return (urlsplit((url or "").strip()).hostname or "").lower()
    except Exception:
        return ""


def port_of(url: str) -> int:
    try:
        parts = urlsplit((url or "").strip())
    except Exception:
        return 0
    if parts.port:
        return parts.port
    return 443 if parts.scheme == "https" else 80


def origin(url: str) -> str:
    parts = urlsplit((url or "").strip())
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return ""
    port = parts.port or (443 if scheme == "https" else 80 if scheme == "http" else 0)
    return f"{scheme}://{host}:{port}"


def _local_mcp_allowed() -> bool:
    """Explicit development opt-in for plain-http loopback MCP.

    Either the legacy flag (AGENT_GAME_ALLOW_LOCAL_MCP=1) or run_mode=dev
    (config.yaml `run_mode`, or a one-off RUN_MODE=dev) counts — dev mode
    is exactly the switch that forces the local MCP address, so requiring
    a second flag on top would make it unusable.
    """
    if (os.getenv(LOCAL_MCP_ENV, "") or "").strip().lower() in (
            "1", "true", "yes", "on"):
        return True
    from . import endpoints as _endpoints

    return _endpoints.dev_mode()


def _is_dev_host(host: str) -> bool:
    """True when host is exactly config's dev_host and mode is dev.

    This is the LAN-dev plaintext exception: another PC reaching the dev
    server (island/MCP/relay) over plain http/ws on the internal network.
    Run mode never matches (dev_host ignored, not even validated), and a
    different LAN host never matches — the exception is one named host.
    """
    h = (host or "").strip().lower().rstrip(".").strip("[]")
    if not h or is_loopback_host(h):
        return False
    from . import endpoints as _endpoints

    effective = _endpoints.effective_dev_host()
    return bool(effective) and h == effective.strip("[]").lower()


def require_mcp_url(url: str) -> str:
    """The MCP server is REMOTE: https only, no local install/start path.

    Plain http to loopback survives only behind an explicit development
    opt-in (run_mode=dev, or AGENT_GAME_ALLOW_LOCAL_MCP=1) and is logged
    as a warning. Plain http to the exact config dev_host survives only
    in run_mode=dev (LAN dev server on another PC). There is no automatic
    local server, no loopback fallback, and no silent downgrade.
    """
    text = (url or "").strip()
    if not text:
        raise TlsError(
            "원격 MCP 주소가 없습니다. 설치할 때 --mcp-url https://<MCP호스트>/mcp "
            "하나로 받습니다(로컬에 MCP를 설치·기동하는 경로는 없습니다).")
    parts = urlsplit(text)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme == "https":
        if not host:
            raise TlsError(f"MCP 주소에 호스트가 없습니다: {text}")
        return text
    if scheme == "http":
        dev = _local_mcp_allowed()
        if is_loopback_host(host) and dev:
            _warn_local_mcp(text)
            return text
        if _is_dev_host(host):
            _warn_local_mcp(text)
            return text
        if is_loopback_host(host):
            raise TlsError(
                "MCP는 원격 HTTPS 서버입니다. http://127.0.0.1 MCP를 로컬에 띄우는 "
                "경로는 없으며, 개발용으로만 run_mode=dev(config.yaml) 또는 " + LOCAL_MCP_ENV + "=1 로 허용됩니다. "
                "운영은 --mcp-url https://<호스트>/mcp 를 쓰세요.")
        raise TlsError(
            f"MCP는 https://만 허용합니다 (got http://{host}). "
            "원격 MCP 주소를 --mcp-url https://<호스트>/mcp 로 받으세요. "
            "내부망 dev 서버라면 config.yaml에 run_mode: dev와 "
            "dev_host: \"<서버-PC-내부-IP>\"를 적으세요.")
    raise TlsError(f"MCP 주소 스킴을 알 수 없습니다: {text}")


_WARNED_LOCAL_MCP = False


def _warn_local_mcp(url: str) -> None:
    global _WARNED_LOCAL_MCP
    if _WARNED_LOCAL_MCP:
        return
    _WARNED_LOCAL_MCP = True
    import logging
    logging.getLogger("agent_game_sdk.tls").warning(
        "로컬 MCP(http) 사용 중 (%s) — run_mode=dev 또는 %s 개발 모드입니다. "
        "운영은 원격 https MCP입니다.",
        url, LOCAL_MCP_ENV)


# Server endpoints that may use the dev_host plaintext exception.
# Peer/card bases are deliberately absent: direct A2A stays mTLS.
_DEV_PLAINTEXT_WHAT = ("island", "mcp", "server")


def require_secure_base(url: str, what: str = "server") -> str:
    """Return the URL unchanged, or raise TlsError explaining the fix.

    Plain HTTP exceptions: loopback (local dev server), and — for the
    island/MCP/server endpoints only, in run_mode=dev — the exact
    config dev_host (dev server PC on the LAN, reached from another PC).
    """
    text = (url or "").strip()
    if not text:
        raise TlsError(f"{what} address is empty")
    parts = urlsplit(text)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme == "https":
        if not host:
            raise TlsError(f"{what} address has no host: {text}")
        return text
    if scheme == "http":
        if is_loopback_host(host):
            return text
        if what.strip().lower() in _DEV_PLAINTEXT_WHAT and _is_dev_host(host):
            return text
        raise TlsError(
            f"{what} address must be https:// (got http://{host}). "
            f"평문 HTTP는 루프백(127.0.0.1/localhost)과, run_mode=dev에서 "
            f"config.yaml dev_host로 지정한 내부망 dev 서버에서만 허용됩니다. "
            f"운영자에게 TLS 주소(https)를 받아 --{what.lower().replace(' ', '-')}-url "
            f"에 넣으세요. TLS를 끄는 대체 경로는 없습니다.")
    raise TlsError(f"{what} address must use http(s): {text}")


def _readable_bundle(path: str, *, source: str) -> str:
    p = os.path.expanduser(path.strip())
    if not os.path.isfile(p):
        raise TlsError(
            f"{source} points at a missing file: {p}. "
            f"PEM 형식 CA 번들 경로를 지정하세요(자체 서명 랜 노드는 그 인증서를 여기 넣습니다).")
    return p


_PROFILE_CACHE: dict[str, tuple[float, str]] = {}


def profile_ca_bundle() -> str:
    """`agent.yaml` 의 `ca_bundle` (install 이 island CA 를 받아 적어 둔 경로).

    상대 경로는 agent dir 기준으로 푼다. 파일이 없으면 TlsError — 조용히
    시스템 CA 로 내려가면 자체 서명 island 에서 알 수 없는 검증 실패만 남는다.
    """
    try:
        from .agent import agent_dir as _agent_dir
    except Exception:  # 설치되지 않은 최소 임포트 경로
        return ""
    profile = _agent_dir() / "agent.yaml"
    if not profile.is_file():
        return ""
    try:
        mtime = profile.stat().st_mtime
    except OSError:
        return ""
    key = str(profile)
    cached = _PROFILE_CACHE.get(key)
    if cached and cached[0] == mtime:
        return cached[1]
    import yaml

    try:
        data = yaml.safe_load(profile.read_text(encoding="utf-8")) or {}
    except Exception:
        return ""
    raw = str((data or {}).get(CA_BUNDLE_KEY) or "").strip()
    if not raw:
        _PROFILE_CACHE[key] = (mtime, "")
        return ""
    path = Path(os.path.expanduser(raw)) if os.path.isabs(os.path.expanduser(raw)) \
        else (profile.parent / os.path.expanduser(raw))
    value = _readable_bundle(str(path), source=f"agent.yaml {CA_BUNDLE_KEY}")
    _PROFILE_CACHE[key] = (mtime, value)
    return value


def ca_bundle() -> str:
    """Explicit CA bundle path (empty when the platform trust store is used).

    우선순위: `AGENT_GAME_CA_BUNDLE`(환경변수) > `agent.yaml` 의 `ca_bundle`
    (install --island-url 이 island `GET /ca.pem` 으로 받아 적은 파일) > 없음(시스템 CA).
    """
    path = (os.getenv(CA_BUNDLE_ENV, "") or "").strip()
    if path:
        return _readable_bundle(path, source=CA_BUNDLE_ENV)
    return profile_ca_bundle()


def pin_value() -> str:
    """Normalized SPKI pin: sha256 base64 (or hex), '' when unset."""
    return normalize_pin((os.getenv(PIN_ENV, "") or "").strip())


def normalize_pin(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    low = text.lower()
    if low.startswith("sha256/"):
        text = text[len("sha256/"):]
    raw_bytes: bytes | None = None
    try:
        if len(text) == 64:
            raw_bytes = bytes.fromhex(text)
        else:
            raw_bytes = base64.b64decode(text, validate=True)
    except Exception:
        raw_bytes = None
    if raw_bytes is None or len(raw_bytes) != 32:
        raise TlsError(
            f"{PIN_ENV} is not a SHA-256 SPKI pin. "
            f"`openssl x509 -pubkey -noout -in cert.pem | openssl pkey -pubin -outform der "
            f"| openssl dgst -sha256 -binary | openssl base64` 결과를 넣으세요.")
    return base64.b64encode(raw_bytes).decode("ascii")


TRUST_SYSTEM = "system"   # tunnel https/wss: public cert, system CAs only
TRUST_DIRECT = "direct"   # direct LAN A2A: system CAs + island CA bundle


def build_context(url: str = "", *, pin: str = "", extra_ca: str = "",
                  trust: str = TRUST_SYSTEM,
                  client_cert: tuple[str, str] | None = None) -> ssl.SSLContext:
    """One SSLContext per client: TLS>=1.2, verification always on.

    ``trust="system"`` (default): platform store only. Island/MCP/relay
    are reached through the tunnel entry point, which presents a public
    certificate — the island CA bundle must NOT widen trust there.

    ``trust="direct"``: system CAs PLUS the island CA bundle. Only for
    direct LAN A2A, where the peer node certificate is signed by the
    island CA (a private IP cannot get a public certificate).

    ``extra_ca`` (optional) is an additional PEM bundle loaded on top,
    used by ca_bootstrap.verify_with_bundle for the CA file it was
    explicitly asked to verify with — which may not yet be the bundle
    recorded in agent.yaml.
    """
    if trust not in (TRUST_SYSTEM, TRUST_DIRECT):
        raise TlsError(f"unknown trust scope: {trust!r}")
    bundle = ca_bundle() if trust == TRUST_DIRECT else ""
    pin = pin or pin_value()
    # System CAs first (cafile=None loads the platform default store).
    ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH, cafile=None)
    if bundle:
        # ADD the island CA on top of the system store; never replace it.
        ctx.load_verify_locations(cafile=bundle)
    if extra_ca and extra_ca != bundle:
        ctx.load_verify_locations(cafile=extra_ca)
    if client_cert:
        # mTLS: present this node's island-CA-signed certificate so the
        # peer can verify us the same way we verify it (direct A2A).
        ctx.load_cert_chain(certfile=client_cert[0], keyfile=client_cert[1])
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    # Pin enforcement happens in the handshake preflight (verify_spki), because
    # httpx/httpcore handshakes inside anyio's memory BIO where the context
    # object is created, not per connection.
    ctx._agent_game_pin = pin  # type: ignore[attr-defined]
    ctx._agent_game_url = url  # type: ignore[attr-defined]
    return ctx


def verify_for(url: str, *, trust: str = TRUST_SYSTEM,
               client_cert: tuple[str, str] | None = None):
    """httpx ``verify`` value for a base URL (SSLContext or False for plain).

    Plain http is loopback, or the exact dev_host in run_mode=dev for
    server (system-trust) calls. Direct peer trust never rides plain
    http to a non-loopback host — that path is island-CA mTLS.
    """
    text = require_secure_base(url)
    parts = urlsplit(text)
    if (parts.scheme or "").lower() == "http":
        if trust == TRUST_DIRECT and not is_loopback_host(parts.hostname or ""):
            raise TlsError(
                f"direct peer address must be https:// (got {text}). "
                "dev_host 평문 예외는 island/MCP/relay 서버 연결 전용이며, "
                "피어 직접 연결은 island CA mTLS(https)만 허용됩니다.")
        return False  # loopback / dev_host server, enforced above
    return build_context(text, trust=trust, client_cert=client_cert)


@dataclass
class PeerCert:
    common_name: str
    spki_sha256_b64: str
    spki_sha256_hex: str


def _tlv(data: bytes, i: int) -> tuple[int, int, int]:
    """Return (tag, content_start, content_len) for the DER element at i."""
    if i + 2 > len(data):
        raise TlsError("certificate DER is truncated")
    tag = data[i]
    i += 1
    length = data[i]
    i += 1
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or i + n > len(data):
            raise TlsError("certificate DER uses an unsupported length")
        length = int.from_bytes(data[i:i + n], "big")
        i += n
    if i + length > len(data):
        raise TlsError("certificate DER element overruns the buffer")
    return tag, i, length


def spki_der(cert_der: bytes) -> bytes:
    """SubjectPublicKeyInfo DER from a certificate DER (RFC 5280 walk)."""
    tag, start, _ = _tlv(cert_der, 0)
    if tag != 0x30:
        raise TlsError("not a DER certificate")
    tag, tbs, _ = _tlv(cert_der, start)
    if tag != 0x30:
        raise TlsError("certificate has no tbsCertificate")
    p = tbs
    tag, c, n = _tlv(cert_der, p)
    if tag == 0xA0:  # explicit version
        p = c + n
    # serialNumber, signature, issuer, validity, subject, then SPKI
    for _ in range(5):
        tag, c, n = _tlv(cert_der, p)
        p = c + n
    tag, c, n = _tlv(cert_der, p)
    if tag != 0x30:
        raise TlsError("certificate subjectPublicKeyInfo missing")
    return cert_der[p:c + n]


def spki_pin(cert_der: bytes) -> str:
    return base64.b64encode(hashlib.sha256(spki_der(cert_der)).digest()).decode("ascii")


def check_pin(cert_der: bytes, pin: str) -> None:
    expected = normalize_pin(pin)
    if not expected:
        return
    got = spki_pin(cert_der)
    if got != expected:
        raise TlsError(
            "SPKI pin mismatch: the server's public key does not match " +
            f"{PIN_ENV}. 연결을 중단했습니다(자동 우회 없음). 서버 인증서가 "
            f"교체됐다면 새 핀을 받아 갱신하세요. got sha256/{got}")


def handshake(url: str, *, timeout: float = 5.0, pin: str = "") -> PeerCert:
    """TLS handshake as the client, returning pin material.

    Used at client-construction time for pinning and for a preflight that
    fails fast when the CA bundle cannot verify the peer. Raises TlsError with
    the readable reason instead of letting a raw SSLError escape.
    """
    require_secure_base(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host:
        raise TlsError(f"no host in {url}")
    ctx = build_context(url, pin=pin)
    port = port_of(url)
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ss:
                der = ss.getpeercert(binary_form=True) or b""
                cert = ss.getpeercert() or {}
    except ssl.SSLCertVerificationError as exc:
        hint = "터널 진입점의 공인 인증서가 유효한지 확인하세요"
        raise TlsError(
            f"TLS 인증서 검증 실패 ({host}:{port}): {exc.verify_message or exc}. "
            f"{hint}. verify=False 같은 우회는 제공하지 않습니다.") from exc
    except (ssl.SSLError, OSError) as exc:
        raise TlsError(f"TLS 연결 실패 ({host}:{port}): {exc}") from exc
    if not der:
        raise TlsError(f"TLS handshake returned no peer certificate ({host}:{port})")
    pin = pin or pin_value()
    if pin:
        check_pin(der, pin)
    subject = cert.get("subject") or []
    cn = ""
    for rdn in subject:
        for key, val in rdn:
            if key == "commonName":
                cn = val
    return PeerCert(common_name=cn, spki_sha256_b64=spki_pin(der),
                    spki_sha256_hex=hashlib.sha256(spki_der(der)).hexdigest())


def describe(url: str) -> dict:
    """What this SDK will do for a base URL — used in status output/docs."""
    text = (url or "").strip()
    parts = urlsplit(text)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme == "https":
        return {"url": text, "scheme": "https", "verify": "ca" ,
                "ca_bundle": ca_bundle() or None, "pin": bool(pin_value()),
                "loopback": is_loopback_host(host)}
    if scheme == "http" and is_loopback_host(host):
        dev = _local_mcp_allowed()
        return {"url": text, "scheme": "http",
                "verify": "loopback-dev-flag" if dev else "refused",
                "ca_bundle": None, "pin": False, "loopback": True}
    if scheme == "http" and _is_dev_host(host):
        return {"url": text, "scheme": "http",
                "verify": "dev-host-plaintext",
                "ca_bundle": None, "pin": False, "loopback": False}
    return {"url": text, "scheme": scheme or None, "verify": "refused",
            "ca_bundle": ca_bundle() or None, "pin": bool(pin_value()),
            "loopback": is_loopback_host(host)}


def ws_url_for_http(url: str) -> str:
    """Relay WebSocket URL for an island base URL.

    https -> wss. A plain http island is accepted ONLY when it is loopback
    (local development) or the exact config dev_host in run_mode=dev
    (LAN dev server), converted to ws and warned about once; any other
    host on http is refused.
    """
    text = (url or "").strip().rstrip("/")
    parts = urlsplit(text)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme == "https":
        return "wss://" + text[len("https://"):] + "/relay/ws"
    if scheme == "http":
        if is_loopback_host(host) or _is_dev_host(host):
            _warn_plaintext_loopback_relay(f"ws://{host}:{port_of(text)}/relay/ws")
            return "ws://" + text[len("http://"):] + "/relay/ws"
        raise TlsError(
            f"릴레이는 wss://만 허용합니다 (island 주소가 http://{host}). "
            f"평문 릴레이는 루프백(127.0.0.1/localhost/::1)과 run_mode=dev의 "
            f"config.yaml dev_host만 예외입니다. "
            f"island를 TLS(https)로 노출하고 등록 응답의 relay.ws_url(wss)을 쓰세요. "
            f"ws:// 폴백은 없습니다.")
    raise TlsError(f"island 주소 스킴을 알 수 없습니다: {text}")


_WARNED_PLAINTEXT_WS = False


def _warn_plaintext_loopback_relay(ws_url: str) -> None:
    """One line, once per process: loopback ws is a dev exception, not a mode."""
    global _WARNED_PLAINTEXT_WS
    if _WARNED_PLAINTEXT_WS:
        return
    _WARNED_PLAINTEXT_WS = True
    import logging
    logging.getLogger("agent_game_sdk.tls").warning(
        "평문 루프백 릴레이 사용 중 (%s) — 로컬 개발 전용입니다. "
        "운영 배포는 wss://만 허용됩니다.", ws_url)


def require_wss(url: str) -> str:
    """Accept wss://; accept ws:// only on loopback/dev_host (with a warning).

    The dev_host exception is the exact config dev_host in run_mode=dev
    (LAN dev island relay). A public host on ws:// is refused when the
    relay is set up, so a misconfigured deployment stops at startup
    instead of carrying negotiation traffic in the clear.
    """
    text = (url or "").strip()
    parts = urlsplit(text)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme == "wss":
        return text
    if scheme == "ws":
        if is_loopback_host(host) or _is_dev_host(host):
            _warn_plaintext_loopback_relay(text)
            return text
        raise TlsError(
            f"공인 호스트로의 ws:// 릴레이는 거부합니다 ({host}). "
            f"운영 배포는 wss://만 허용됩니다 — island가 TLS를 종료하는 "
            f"wss 주소를 받으세요. 평문 예외는 127.0.0.1/localhost/::1과 "
            f"run_mode=dev의 config.yaml dev_host 뿐입니다.")
    raise TlsError(
        f"릴레이 소켓은 ws(s)://여야 합니다 (got {scheme or 'none'}://). "
        f"공인 호스트는 wss://만, 루프백과 run_mode=dev의 dev_host만 "
        f"ws:// 예외입니다.")


def is_cert_verify_error(exc: BaseException) -> bool:
    """True when a failure is TLS certificate verification (CA rotated /
    stale pinned bundle), walking the cause chain httpx wraps it in."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        text = f"{type(cur).__name__}: {cur}"
        if "CERTIFICATE_VERIFY_FAILED" in text or \
                "certificate verify failed" in text:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def is_public_host(host: str) -> bool:
    """Public-internet host (vs loopback/private/LAN/.local).

    CA material for a public host must arrive over a system-CA-verified
    connection — never TOFU, never plaintext. A private/LAN island
    with a self-signed CA is the only TOFU case, and it warns loudly.
    """
    import ipaddress

    h = (host or "").strip().lower().rstrip(".").strip("[]")
    if not h or is_loopback_host(h):
        return False
    if h.endswith((".local", ".lan", ".internal", ".home")) or "." not in h:
        return False
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return True  # public FQDN (ngrok / Let's Encrypt endpoint)
    return not (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_unspecified)


def is_lan_host(host: str) -> bool:
    """Private/LAN host eligible for direct A2A (never a public address).

    Loopback, RFC1918, link-local, CGNAT/overlay (100.64/10, e.g.
    Tailscale), and local names (.local/.lan/.internal/.home, single
    label). Public IPs and public FQDNs are NOT direct candidates:
    relay is the canonical path for anything off-LAN.
    """
    import ipaddress

    h = (host or "").strip().lower().rstrip(".").strip("[]")
    if not h:
        return False
    if is_loopback_host(h):
        return True
    if h.endswith((".local", ".lan", ".internal", ".home")) or "." not in h:
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False  # public FQDN
    if ip in ipaddress.ip_network("100.64.0.0/10"):
        return True  # CGNAT / overlay (Tailscale); is_private is False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def is_lan_url(url: str) -> bool:
    return is_lan_host(host_of(url))
