"""노드 TLS 자동 준비: 키·CSR 생성 → island 서명 → `tls/node.crt` 확보.

계약(세 저장소 공통, island `POST /api/v1/ca/sign`):

1. **개인키는 이 PC 에서만 만든다.** `tls/node.key`(0600) 는 어떤 경로로도 나가지
   않고, island 에는 CSR 만 올라간다.
2. island 가 자기 CA 로 서명한 리프를 주면 `tls/node.crt` 에 **리프 → CA 순서**로
   저장한다(uvicorn `ssl_certfile` 에 그대로 쓸 수 있는 순서).
3. 재사용 조건: 키·인증서가 짝이 맞고, 만료까지 30일 초과이고, 지금 필요한 SAN
   (루프백 + LAN IP + `node_url`/`public_base_url` 호스트 + `node_tls_hosts`)을
   모두 덮고, 신뢰하는 island CA(`ca.pem`)가 발급자이며 서명이 실제로 검증될 때.
   그 밖(파일 없음 · 만료 임박 · SAN 누락 · CA 교체 · 키 불일치)은 새로 발급한다.
4. island 주소가 없거나 서명 경로가 없으면(구버전 island, 프록시 단독 배포의 409)
   노드는 평문 루프백으로 남고 이유를 한 줄로 보고한다 — 사람에게 인증서를 묻지도,
   `verify=False` 로 넘기지도 않는다.
5. 생성·검사는 순수 파이썬(`cryptography`)이다. openssl CLI 를 쓰지 않는다.
"""
from __future__ import annotations

import ipaddress
import os
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from . import tls as _tls

try:  # 노드 기동 경로를 막지 않도록 임포트 실패는 함수에서 CertProvisionError 로.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    _HAS_CRYPTO = True
except ImportError:  # pragma: no cover - pyproject 가 보장한다
    _HAS_CRYPTO = False

SIGN_PATH = "/api/v1/ca/sign"
CERT_NAME = "node.crt"
KEY_NAME = "node.key"
# 노드 인증서를 서명한 CA 만 따로 (로컬 프로브·진단용, 신뢰 앵커 아님)
CA_NAME = "node.ca.pem"
KEY_BITS = 2048
RENEW_BEFORE_DAYS = 30
NOT_BEFORE_SKEW_MINUTES = 5
NOT_AFTER_SKEW_MINUTES = 1
CN_FALLBACK = "agent-game node"
CN_MAX = 64
MAX_SANS = 32
DEFAULT_TIMEOUT = 15.0
# CA 서명 요청 인증은 install 정체성 단일 형식이다(auth_transport).
# SAN 에 추가로 넣을 이름/IP 목록(쉼표). agent.yaml 키도 같은 이름이다.
HOSTS_KEY = "node_tls_hosts"


class CertProvisionError(RuntimeError):
    """노드 인증서를 준비할 수 없음(키 생성·서명 요청·응답 검증 실패)."""


def _require_crypto() -> None:
    if not _HAS_CRYPTO:
        raise CertProvisionError(
            "cryptography 패키지가 없어 노드 인증서를 만들 수 없습니다 — "
            "`pip install -e .` 로 SDK 의존성을 설치하세요."
        )


# ---------------------------------------------------------------- 경로
def tls_dir(agent_dir: Path | str | None = None) -> Path:
    from .agent import agent_dir as _agent_dir

    return Path(_agent_dir(agent_dir)) / "tls"


def cert_path(agent_dir: Path | str | None = None) -> Path:
    return tls_dir(agent_dir) / CERT_NAME


def key_path(agent_dir: Path | str | None = None) -> Path:
    return tls_dir(agent_dir) / KEY_NAME


def cert_present(agent_dir: Path | str | None = None) -> bool:
    """`tls/node.crt` + `tls/node.key` 가 둘 다 있는가(스킴 판단용)."""
    return cert_path(agent_dir).is_file() and key_path(agent_dir).is_file()


def disk_cert_fingerprint(agent_dir: Path | str | None = None) -> str:
    """디스크 `tls/node.crt` 리프의 SHA-256 지문(hex). 없으면 "".

    서빙 중인 인증서 지문과 비교해 "파일은 새것인데 프로세스는 옛 자기서명
    인증서를 들고 있는" 상태를 잡는 데 쓴다.
    """
    import hashlib

    cert_file = cert_path(agent_dir)
    if not cert_file.is_file():
        return ""
    try:
        cert = _load_cert(cert_file)
        return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    except Exception:
        return ""


def probe_ca_path(agent_dir: Path | str | None = None) -> str:
    """로컬 노드 프로브에 쓸 CA 파일: ca_bundle(env·agent.yaml) > tls/node.ca.pem."""
    try:
        bundle = _tls.ca_bundle()
    except Exception:
        bundle = ""
    if bundle:
        return bundle
    candidate = tls_dir(agent_dir) / CA_NAME
    return str(candidate) if candidate.is_file() else ""


# ---------------------------------------------------------------- SAN
def _usable_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
        return False
    return not ip.is_link_local


def detect_lan_ips() -> list[str]:
    """이 호스트의 비루프백 IPv4/IPv6. UDP connect 는 패킷을 보내지 않는다."""
    found: set[str] = set()
    for probe in ("192.0.2.1", "2001:db8::1"):
        family = socket.AF_INET if ":" not in probe else socket.AF_INET6
        try:
            sock = socket.socket(family, socket.SOCK_DGRAM)
        except OSError:
            continue  # 이 호스트에 그 주소 체계가 없다
        try:
            sock.connect((probe, 9))
            address = sock.getsockname()[0]
        except OSError:
            address = ""
        finally:
            sock.close()
        if address and _usable_ip(address):
            found.add(str(ipaddress.ip_address(address)))
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            address = info[4][0]
            if address and _usable_ip(address):
                found.add(str(ipaddress.ip_address(address)))
    except OSError:
        pass
    return sorted(found, key=lambda value: (":" in value, value))


def _classify(value: str) -> tuple[str, str] | None:
    text = (value or "").strip().strip("[]")
    if not text:
        return None
    if "://" in text:
        from urllib.parse import urlsplit

        text = (urlsplit(text).hostname or "").strip()
        if not text:
            return None
    try:
        return ("IP", str(ipaddress.ip_address(text)))
    except ValueError:
        pass
    host = text.lower().rstrip(".")
    if not host or "/" in host or " " in host:
        return None
    return ("DNS", host)


def _split_hosts(raw: str | list[str] | tuple[str, ...]) -> list[str]:
    if isinstance(raw, str):
        values = raw.replace(";", ",").replace("\n", ",").split(",")
    else:
        values = list(raw or [])
    return [piece.strip() for value in values for piece in str(value).split() if piece.strip()]


def desired_sans(prof: dict | None = None, *, port: int = 0,
                 lan_ips: list[str] | None = None,
                 extra_hosts: list[str] | tuple[str, ...] | None = None
                 ) -> list[tuple[str, str]]:
    """노드 인증서가 덮어야 할 SAN 목록(순서 고정·중복 제거).

    루프백 → 등록 base_url(extra_hosts) → node_url/public_base_url 호스트 →
    node_tls_hosts → LAN IP.
    node_url 이 `http://127.0.0.1:413` 이면 루프백만 남고, 등록 base_url 이 LAN
    주소면 그 IP·이름이 들어간다. `--base-url https://<공인IP>:413` 처럼
    agent.yaml 에 없는 주소로 등록하면 그 호스트는 extra_hosts 로만 알 수
    있다 — 빠뜨리면 공인 IP SAN 없는 인증서가 "재사용"돼 island 검증이
    호스트명 불일치로 실패한다.
    """
    prof = prof or {}
    ordered: list[tuple[str, str]] = [("DNS", "localhost"), ("IP", "127.0.0.1"), ("IP", "::1")]
    for value in extra_hosts or []:
        pair = _classify(str(value or ""))
        if pair:
            ordered.append(pair)
    for key in ("node_url", "public_base_url"):
        pair = _classify(str(prof.get(key) or ""))
        if pair:
            ordered.append(pair)
    for value in _split_hosts(str(prof.get(HOSTS_KEY) or "")):
        pair = _classify(value)
        if pair:
            ordered.append(pair)
    for address in (detect_lan_ips() if lan_ips is None else lan_ips):
        pair = _classify(address)
        if pair:
            ordered.append(pair)

    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    for pair in ordered:
        if pair in seen:
            continue
        seen.add(pair)
        unique.append(pair)
    if len(unique) > MAX_SANS:
        # 상한(SDK·island 공통 32)을 넘으면 루프백·앞쪽 이름을 남기고 자른다.
        unique = unique[:MAX_SANS]
    return unique


# ---------------------------------------------------------------- 인증서 읽기/검사
def _load_cert(path: Path) -> "x509.Certificate":
    _require_crypto()
    data = path.read_bytes()
    try:
        return x509.load_pem_x509_certificate(data)
    except Exception as exc:
        raise CertProvisionError(f"인증서를 읽을 수 없습니다: {path} ({exc})") from exc


def _cert_pairs(cert: "x509.Certificate") -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    try:
        extension = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return out
    for name in extension.value:
        if isinstance(name, x509.DNSName):
            out.add(("DNS", str(name.value).lower().rstrip(".")))
        elif isinstance(name, x509.IPAddress):
            out.add(("IP", str(name.value)))
    return out


def _not_after(cert: "x509.Certificate") -> datetime:
    return getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after.replace(
        tzinfo=timezone.utc)


def _load_key(path: Path):
    _require_crypto()
    try:
        return serialization.load_pem_private_key(path.read_bytes(), password=None)
    except Exception as exc:
        raise CertProvisionError(f"노드 개인키를 읽을 수 없습니다: {path} ({exc})") from exc


def _same_public_key(cert: "x509.Certificate", key) -> bool:
    try:
        return (cert.public_key().public_numbers() == key.public_key().public_numbers())
    except AttributeError:  # 공개키 비교가 안 되는 종류는 raw 바이트로
        return cert.public_key().public_bits() == key.public_key().public_bits()


def _signed_by(cert: "x509.Certificate", ca: "x509.Certificate") -> bool:
    """리프의 서명이 CA 공개키로 실제 검증되는가(발급자 이름만 같아도 통과 못 함)."""
    try:
        public = ca.public_key()
        algorithm = cert.signature_hash_algorithm
        if isinstance(public, rsa.RSAPublicKey):
            public.verify(cert.signature, cert.tbs_certificate_bytes,
                          padding.PKCS1v15(), algorithm)
        elif isinstance(public, ec.EllipticCurvePublicKey):
            public.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(algorithm))
        else:
            public.verify(cert.signature, cert.tbs_certificate_bytes)
    except Exception:
        return False
    return True


def _cert_problems(cert: "x509.Certificate", key, ca_cert: "x509.Certificate | None",
                   wanted: list[tuple[str, str]], *, now: datetime | None = None) -> list[str]:
    """재사용하면 안 되는 이유 목록(비어 있으면 그대로 써도 된다)."""
    problems: list[str] = []
    now = now or datetime.now(timezone.utc)
    try:
        if not _same_public_key(cert, key):
            problems.append("키와 인증서의 공개키가 다름")
    except Exception:
        problems.append("키와 인증서를 비교할 수 없음")
    remaining = _not_after(cert) - now
    if remaining.total_seconds() <= RENEW_BEFORE_DAYS * 86400:
        problems.append(f"만료 임박({_not_after(cert):%Y-%m-%d})")
    present = _cert_pairs(cert)
    missing = [f"{kind}:{value}" for kind, value in wanted if (kind, value) not in present]
    if missing:
        more = "" if len(missing) <= 4 else f" 외 {len(missing) - 4}개"
        problems.append("SAN 누락(" + ", ".join(missing[:4]) + more + ")")
    if ca_cert is None:
        problems.append("신뢰하는 island CA 가 없음")
    else:
        if cert.issuer != ca_cert.subject:
            problems.append("발급자가 현재 island CA 가 아님")
        elif not _signed_by(cert, ca_cert):
            problems.append("발급자가 현재 island CA 와 다름(서명 검증 실패)")
    try:
        constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        if constraints.ca is not False:
            problems.append("리프가 CA 로 표시됨")
    except x509.ExtensionNotFound:
        problems.append("basicConstraints(CA:FALSE) 없음")
    try:
        eku = cert.extensions.get_extension_for_class(
            x509.ExtendedKeyUsage).value
        # mTLS 상호 검증: 서버 인증(serverAuth)과 클라이언트 제시
        # (clientAuth) 둘 다 필요하다. 하나만 있으면 재발급한다.
        if ExtendedKeyUsageOID.SERVER_AUTH not in eku:
            problems.append("EKU serverAuth 없음")
        if ExtendedKeyUsageOID.CLIENT_AUTH not in eku:
            problems.append("EKU clientAuth 없음(mTLS 상호 검증 불가)")
    except x509.ExtensionNotFound:
        problems.append("EKU 없음")
    return problems


# ---------------------------------------------------------------- 생성/서명
def _write_key(path: Path, key) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    path.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption()))
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _build_csr(key, sans: list[tuple[str, str]], cn: str) -> str:
    names: list[x509.GeneralName] = []
    for kind, value in sans:
        if kind == "IP":
            names.append(x509.IPAddress(ipaddress.ip_address(value)))
        else:
            names.append(x509.DNSName(value))
    builder = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn[:CN_MAX])]))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
    )
    csr = builder.sign(key, hashes.SHA256())
    return csr.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _ca_pem_path() -> str:
    try:
        return _tls.ca_bundle()
    except Exception:
        return ""


def _load_trusted_ca() -> "x509.Certificate | None":
    path = _ca_pem_path()
    if not path:
        return None
    try:
        return x509.load_pem_x509_certificate(Path(path).read_bytes())
    except Exception:
        return None


def _sign_request(island_url: str, csr_pem: str, *, timeout: float,
                  agent_dir=None) -> dict:
    """`POST {island}/api/v1/ca/sign` — island CA 로 리프를 받아 온다.

    인증은 install 정체성 단일 형식(Bearer + X-Install-Id, 부모
    transport 강제). 무인증 서명/별도 토큰 경로는 없다.
    """
    from .auth_transport import (TARGET_SERVER, CredentialManager,
                                 HttpTransport)

    url = island_url.rstrip("/") + SIGN_PATH
    transport = HttpTransport(CredentialManager(agent_dir))
    try:
        response = transport.request(
            TARGET_SERVER, "POST", url, json={"csr": csr_pem},
            headers={"content-type": "application/json"},
            timeout=timeout, ca_base_url=island_url)
    except (httpx.HTTPError, OSError) as exc:
        raise CertProvisionError(f"island 에 서명을 요청할 수 없습니다 ({url}): {exc}") from exc
    try:
        body = response.json()
    except Exception:
        body = {}
    if response.status_code != 200 or not isinstance(body, dict) or not body.get("ok"):
        code = (body or {}).get("code") or f"http_{response.status_code}"
        detail = (body or {}).get("detail") or response.text[:200]
        if code in ("ca_key_unavailable", "ca_sign_disabled"):
            raise CertProvisionError(
                f"island 가 노드 인증서를 발급하지 않습니다({code}): {detail}")
        raise CertProvisionError(f"island 서명 실패({code}): {detail}")
    return body


def _validate_signed(body: dict, key, wanted: list[tuple[str, str]]) -> tuple[str, str]:
    """(리프 PEM, CA PEM) — 응답 인증서가 우리 키·SAN·CA 에 맞는지 확인한다."""
    cert_pem = str(body.get("cert") or "")
    ca_pem = str(body.get("ca") or "")
    if "BEGIN CERTIFICATE" not in cert_pem or "BEGIN CERTIFICATE" not in ca_pem:
        raise CertProvisionError("island 응답에 인증서 PEM 이 없습니다.")
    try:
        leaf = x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
        ca_cert = x509.load_pem_x509_certificate(ca_pem.encode("ascii"))
    except Exception as exc:
        raise CertProvisionError(f"island 가 준 인증서를 읽을 수 없습니다: {exc}") from exc
    if not _same_public_key(leaf, key):
        # 우리 키가 아닌 인증서가 오면 저장하지 않는다(서버·프록시 혼동 대비).
        raise CertProvisionError("island 가 준 인증서의 공개키가 우리 키와 다릅니다 — 저장하지 않았습니다.")
    present = _cert_pairs(leaf)
    missing = [f"{kind}:{value}" for kind, value in wanted if (kind, value) not in present]
    if missing:
        raise CertProvisionError(
            "island 가 준 인증서에 필요한 SAN 이 없습니다: " + ", ".join(missing[:6]))
    if leaf.issuer != ca_cert.subject or not _signed_by(leaf, ca_cert):
        raise CertProvisionError("island 가 준 인증서가 응답의 CA 로 검증되지 않습니다.")
    try:
        if leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is not False:
            raise CertProvisionError("island 가 준 인증서가 리프(CA:FALSE)가 아닙니다.")
        eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        if ExtendedKeyUsageOID.SERVER_AUTH not in eku:
            raise CertProvisionError("island 가 준 인증서에 EKU serverAuth 가 없습니다.")
        if ExtendedKeyUsageOID.CLIENT_AUTH not in eku:
            raise CertProvisionError(
                "island 가 준 인증서에 EKU clientAuth 가 없습니다 — "
                "직접 A2A mTLS 상호 검증에 필요합니다.")
    except x509.ExtensionNotFound as exc:
        raise CertProvisionError(f"island 가 준 인증서에 필수 확장이 없습니다: {exc}") from exc
    return cert_pem, ca_pem


def ensure_node_cert(
    agent_dir: Path | str | None = None,
    *,
    island_url: str = "",
    port: int = 0,
    lan_ips: list[str] | None = None,
    force: bool = False,
    extra_hosts: list[str] | tuple[str, ...] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    log: Callable[[str], None] | None = None,
) -> dict:
    """노드 인증서를 확보한다(있으면 재사용, 조건이 어긋나면 재발급).

    반환: `{ok, status: reused|issued|skipped|failed, cert, key, sans, reason, text}`
    `skipped` 는 island 주소·CA 가 없어 평문 루프백으로 남는 경우다(예외 아님).
    """
    say = log or (lambda _msg: None)
    _require_crypto()
    from .agent import load_agent

    prof = load_agent(agent_dir)
    directory = tls_dir(agent_dir)
    cert_file, key_file = directory / CERT_NAME, directory / KEY_NAME
    wanted = desired_sans(prof, port=port, lan_ips=lan_ips,
                          extra_hosts=extra_hosts)
    shown = [f"{kind}:{value}" for kind, value in wanted]

    island = (island_url or "").strip()
    if not island:
        try:
            from .agent import island_url as _island_url

            island = _island_url(prof)
        except Exception as exc:
            return {"ok": False, "status": "skipped", "cert": str(cert_file),
                    "key": str(key_file), "sans": shown,
                    "reason": f"island 주소를 알 수 없음({exc})",
                    "text": "노드 TLS 생략: island 주소가 없어 평문 루프백으로 둡니다"}

    # 서명 요청은 island TLS 검증을 통과해야 한다. CA 는 재사용 판정 전에
    # 항상 새로고침한다: island 재배포로 CA 가 바뀌면 옛 CA 로 서명된 노드
    # 인증서는 "재사용" 판정을 통과해 버리고 island 가 거부한다. 새로고침
    # (공인 엔드포인트는 시스템 CA 검증, 지문 변경 시 큰 경고) 뒤에야
    # _cert_problems 가 새 CA 기준으로 재발급을 결정한다. island 가
    # 내려가 있으면 기존 번들로 진행한다(기동 차단 금지).
    if island.lower().startswith("https://"):
        try:
            from . import ca_bootstrap as _ca_early

            early = _ca_early.refresh_island_ca(
                island, agent_dir, timeout=timeout, log=say)
            if early.get("changed"):
                say("island CA changed — node cert will be reissued "
                    "against the new CA")
            elif not early.get("ok") and not _ca_pem_path():
                say(f"island CA 수신 실패: {early.get('text')}")
        except Exception as exc:  # noqa: BLE001 — 기존 번들로 진행
            if not _ca_pem_path():
                say(f"island CA 수신 실패: {exc}")

    key = None
    if key_file.is_file():
        try:
            key = _load_key(key_file)
        except CertProvisionError:
            key = None  # 깨진 키는 새로 만든다(아래에서 생성)
    ca_cert = _load_trusted_ca() if (_ca_pem_path() and not force) else None
    entry: dict = {"cert": str(cert_file), "key": str(key_file), "sans": shown}

    if cert_file.is_file() and key is not None and ca_cert is not None and not force:
        problems = _cert_problems(_load_cert(cert_file), key, ca_cert, wanted)
        if not problems:
            return {**entry, "ok": True, "status": "reused",
                    "reason": "", "text": f"노드 TLS 재사용: {cert_file}"}
        reason = "; ".join(problems)
    elif force:
        reason = "강제 재발급"
    elif not cert_file.is_file() or not key_file.is_file():
        reason = "인증서·키 없음"
    elif key is None:
        reason = "개인키를 읽을 수 없음(새 키 발급)"
    else:
        reason = "신뢰하는 island CA 없음(ca.pem)"
    say(f"노드 인증서 발급: {reason}")

    if key is None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=KEY_BITS)
    cn = str(prof.get("name") or "").strip() or CN_FALLBACK
    if cn == "my-agent":
        cn = CN_FALLBACK
    csr_pem = _build_csr(key, wanted, cn)

    try:
        body = _sign_request(island, csr_pem, timeout=timeout,
                             agent_dir=agent_dir)
        cert_pem, ca_pem = _validate_signed(body, key, wanted)
        trusted = _ca_pem_path()
        if trusted:
            try:
                trusted_pem = Path(trusted).read_text(encoding="utf-8").strip()
            except OSError:
                trusted_pem = ""
            if trusted_pem and trusted_pem != ca_pem.strip():
                # island CA 가 재발급됐다 — 그 CA 를 받아 다시 확인한다(경고는 수신 쪽이 남긴다).
                from . import ca_bootstrap as _ca

                _ca.bootstrap_island_ca(island, agent_dir, timeout=timeout, log=say)
                refreshed = _load_trusted_ca()
                if refreshed is None or not _signed_by(
                        x509.load_pem_x509_certificate(cert_pem.encode("ascii")), refreshed):
                    raise CertProvisionError(
                        "island CA 가 바뀌었지만 새 CA 로도 인증서가 검증되지 않습니다 — "
                        "운영자에게 island 의 /ca.pem 을 확인하세요.")
    except CertProvisionError as exc:
        return {**entry, "ok": False, "status": "failed",
                "reason": str(exc), "text": f"노드 TLS 실패: {exc}"}

    directory.mkdir(parents=True, exist_ok=True)
    try:
        directory.chmod(0o700)
    except OSError:
        pass
    _write_key(key_file, key)
    cert_file.write_text(cert_pem.rstrip() + "\n" + ca_pem.strip() + "\n", encoding="utf-8")
    try:
        cert_file.chmod(0o644)
    except OSError:
        pass
    # 서명한 CA 만 따로 둔다: ca.pem(agent.yaml ca_bundle)이 없어도 로컬 liveness
    # 프로브가 노드의 TLS 를 검증할 수 있다(검증을 끄지 않는다).
    ca_only = directory / CA_NAME
    ca_only.write_text(ca_pem.strip() + "\n", encoding="utf-8")
    try:
        ca_only.chmod(0o644)
    except OSError:
        pass
    return {**entry, "ok": True, "status": "issued", "reason": reason,
            "text": (f"노드 TLS 발급: {cert_file} (SAN {', '.join(shown[:6])}"
                     f"{'' if len(shown) <= 6 else ' 외'})")}


# ---------------------------------------------------------------- 판단 도우미
def scheme_for_base(url: str, agent_dir: Path | str | None = None) -> str:
    """노드 카드 주소의 스킴. 인증서가 있으면 https(공개 바인딩), 없으면 원래 스킴."""
    text = (url or "").strip()
    if not text:
        return text
    if not cert_present(agent_dir):
        return text
    if text.lower().startswith("http://"):
        return "https://" + text[len("http://"):]
    return text


def describe(agent_dir: Path | str | None = None) -> dict:
    """`status` 출력용 한 줄 상태(파일·SAN·만료)."""
    cert_file, key_file = cert_path(agent_dir), key_path(agent_dir)
    if not (cert_file.is_file() and key_file.is_file()):
        return {"present": False, "cert": str(cert_file), "key": str(key_file)}
    info: dict = {"present": True, "cert": str(cert_file), "key": str(key_file)}
    try:
        cert = _load_cert(cert_file)
        info["sans"] = [f"{k}:{v}" for k, v in sorted(_cert_pairs(cert))]
        info["not_after"] = _not_after(cert).isoformat()
        info["issuer_cn"] = (cert.issuer.get_attributes_for_oid(NameOID.COMMON_NAME) or [None])[0]
        if info["issuer_cn"] is not None:
            info["issuer_cn"] = str(info["issuer_cn"].value)
    except Exception as exc:  # 상태 출력은 실패해도 죽지 않는다
        info["error"] = str(exc)
    return info


__all__ = [
    "CA_NAME",
    "CERT_NAME",
    "CertProvisionError",
    "HOSTS_KEY",
    "KEY_NAME",
    "SIGN_PATH",
    "cert_path",
    "cert_present",
    "describe",
    "desired_sans",
    "disk_cert_fingerprint",
    "detect_lan_ips",
    "ensure_node_cert",
    "key_path",
    "probe_ca_path",
    "scheme_for_base",
    "tls_dir",
]
