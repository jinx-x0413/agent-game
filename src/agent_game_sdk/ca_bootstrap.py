"""신뢰 앵커 자동 수신: island CA(+ 필요하면 MCP CA)를 설치·등록 때 받아 저장한다.

계약(세 저장소 공통):

0. **섬 CA 하나가 기본이다.** MCP 는 섬 CA 로 서명한 인증서를 쓰므로, SDK 는 섬
   `GET /ca.pem` 만 받으면 island·MCP·노드가 같은 앵커로 검증된다.
1. `https://` island 면 **먼저 검증하며** `GET /ca.pem` 을 시도한다(시스템 CA + 이미 가진 번들).
   성공하면 그 CA 를 그대로 저장한다(검증된 CA, 경고 없음). 공인 엔드포인트
   (ngrok 등)는 시스템 CA 검증이 유일한 경로다 — 검증 실패 시 TOFU 로 떨어지지 않는다.
2. 검증이 실패하면 **사설/LAN 자체 서명 island 에 한해** 같은 URL 에서 한 번만 검증 없이 받아
   SHA-256 지문을 경고로 보여 주고 저장한다(TOFU). 공인 호스트에서는 절대
   검증 없이/평문으로 CA 를 받지 않는다.
2b. 이미 가진 CA 와 지문이 다르면 "island restarted, CA changed" 경고를
   옛/새 지문과 함께 크게 남긴다 — island 재시작·상태 소실 신호일 수 있어
   조용히 TOFU 를 반복하지 않는다. 번들 교체는 원자적이다.
3. 루프백 `http://` island 는 평문으로 받는다(로컬 개발 — TLS 가 없어 CA 도 쓰이지 않는다).
   공인 호스트의 `http://` 는 거부한다(정책 유지).
4. 받은 CA 는 agent dir 의 `ca.pem` 에 저장하고 `agent.yaml` 의 `ca_bundle` 에 경로를 적는다.
   이후 모든 아웃바운드는 `tls.ca_bundle()` 이 이 파일을 쓴다
   (`AGENT_GAME_CA_BUNDLE` 환경변수가 있으면 그쪽이 우선).
5. 서버 개인키·리프 인증서는 받지 않는다. `/ca.pem` 은 CA 본문만 준다.
"""
from __future__ import annotations

import hashlib
import os
import re
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from . import tls

CA_FILE_NAME = "ca.pem"
CA_ENDPOINT = "/ca.pem"
DEFAULT_TIMEOUT = 8.0
_PEM_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.S)


class CaBootstrapError(RuntimeError):
    """CA 를 받아올 수 없음(주소·서버·응답 문제)."""


@dataclass
class FetchResult:
    pem: str
    mode: str          # "verified" | "tofu" | "plaintext-loopback"
    warning: str = ""

    @property
    def fingerprint(self) -> str:
        return ca_fingerprint(self.pem)


def ca_fingerprint(pem_text: str) -> str:
    """CA 인증서 DER 의 SHA-256 (openssl -fingerprint -sha256 과 같은 형식)."""
    try:
        der = ssl.PEM_cert_to_DER_cert(pem_text)
    except ValueError as exc:
        raise CaBootstrapError(f"/ca.pem 이 PEM 인증서가 아닙니다: {exc}") from exc
    digest = hashlib.sha256(der).hexdigest().upper()
    pairs = ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))
    return f"SHA256:{pairs}"


def _looks_like_ca(text: str) -> bool:
    return "BEGIN CERTIFICATE" in (text or "")


def _cert_verify_failed(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        text = f"{type(cur).__name__}: {cur}"
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _get(endpoint: str, *, verify, timeout: float) -> httpx.Response:
    # CA 부트스트랩은 trust_env=False 로 프록시 환경변수를 따르지 않는다.
    return httpx.get(endpoint, verify=verify, trust_env=False, timeout=timeout,
                     follow_redirects=False)


def fetch_ca(base_url: str, *, timeout: float = DEFAULT_TIMEOUT,
             trust: bool | str = True, what: str = "island") -> FetchResult:
    """`{base_url}/ca.pem` 을 받아 온다. 정책 검사는 tls.require_secure_base 가 한다.

    `trust` 는 첫 시도(검증 경로)의 `verify` 값이다: True(시스템 CA) 기본,
    이미 가진 CA 번들 경로를 주면 그 CA 로 검증한다(재수신 경로).
    `what` 은 오류 문구에 쓰는 이름(island / MCP).
    """
    base = tls.require_secure_base(base_url, what).rstrip("/")
    endpoint = base + CA_ENDPOINT
    scheme = base.split("://", 1)[0].lower()

    if scheme == "http":
        # require_secure_base 가 루프백만 통과시킨다.
        try:
            response = _get(endpoint, verify=False, timeout=timeout)
        except (httpx.HTTPError, OSError) as exc:
            raise CaBootstrapError(f"{what} 에 연결할 수 없습니다 ({endpoint}): {exc}") from exc
        return FetchResult(pem=_body(response, endpoint, what),
                           mode="plaintext-loopback")

    # Verified attempt = system CAs PLUS any bundle we already hold.
    # Passing the bundle path alone as httpx `verify` REPLACES the
    # system store, so a public ngrok endpoint (public cert) failed
    # verification against the island CA bundle and fell into the
    # unverified TOFU fetch on EVERY refresh — the CA-churn loop.
    verify = trust
    if isinstance(trust, str) and trust:
        verify = tls.build_context(base, extra_ca=trust)
    elif trust is True:
        verify = tls.build_context(base)
    try:
        response = _get(endpoint, verify=verify, timeout=timeout)
    except (httpx.HTTPError, OSError) as exc:
        if not _cert_verify_failed(exc):
            raise CaBootstrapError(
                f"{what} 에 연결할 수 없습니다 ({endpoint}): {exc}") from exc
        if tls.is_public_host(tls.host_of(base)):
            # Public endpoint: CA only over system-CA-verified https.
            # Never accept it unverified/plaintext, however often the
            # island CA rotates behind the tunnel.
            raise CaBootstrapError(
                f"{what} CA 를 시스템 CA 로 검증할 수 없습니다 ({endpoint}): "
                f"{exc}. 공인 엔드포인트에서는 검증 없는 CA 수신(TOFU)을 "
                "하지 않습니다 — island/터널 인증서를 확인하세요.") from exc
        # 사설/LAN 자체 서명 CA: 한 번만 검증 없이 받아 지문을 보여 준다(TOFU).
        try:
            response = _get(endpoint, verify=False, timeout=timeout)
        except (httpx.HTTPError, OSError) as exc2:
            raise CaBootstrapError(
                f"{what} CA 를 받지 못했습니다 ({endpoint}): {exc2}") from exc2
        pem = _body(response, endpoint, what)
        fingerprint = ca_fingerprint(pem)
        warning = (
            f"경고: {what} CA 를 검증 없이 받았습니다(TOFU) {fingerprint} — "
            f"운영자에게 이 지문을 확인하세요. 이후 연결은 이 CA 로만 검증합니다."
        )
        return FetchResult(pem=pem, mode="tofu", warning=warning)

    return FetchResult(pem=_body(response, endpoint, what), mode="verified")


def _body(response: httpx.Response, endpoint: str, what: str = "island") -> str:
    if response.status_code == 404:
        raise CaBootstrapError(
            f"{what} 가 {CA_ENDPOINT} 을 제공하지 않습니다 ({endpoint}). "
            f"구버전 island 이면 운영자에게 certs/ca.crt 를 받아 "
            f"{tls.CA_BUNDLE_ENV} 로 지정하세요.")
    if response.status_code != 200:
        raise CaBootstrapError(
            f"{endpoint} 응답이 {response.status_code} 입니다(200 기대).")
    text = response.text
    if not _looks_like_ca(text):
        raise CaBootstrapError(f"{endpoint} 응답이 PEM 인증서가 아닙니다.")
    return text if text.endswith("\n") else text + "\n"


def _atomic_write(path: Path, text: str) -> None:
    """Same-dir temp + replace: a concurrent reader (node/MCP/client
    building an SSLContext) never sees a half-written CA bundle."""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".ca.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _first_fingerprint(path: Path) -> str:
    try:
        blocks = _pem_blocks(path.read_text(encoding="utf-8"))
    except OSError:
        return ""
    if not blocks:
        return ""
    try:
        return ca_fingerprint(blocks[0])
    except CaBootstrapError:
        return ""


def _pem_blocks(text: str) -> list[str]:
    return [block.strip() + "\n" for block in _PEM_BLOCK.findall(text or "")]


def _write_bundle(path: Path, pem: str) -> bool:
    """island CA 를 번들의 **첫 블록**으로 둔다(뒤에 덧붙인 다른 CA 는 유지).

    같은 내용이면 그대로 둔다. 새로 썼거나 바뀌었으면 True.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    pem = pem.strip() + "\n"
    old = ""
    if path.is_file():
        try:
            old = path.read_text(encoding="utf-8")
        except OSError:
            old = ""
    blocks = _pem_blocks(old)
    rest = [block for block in blocks[1:] if block.strip() != pem.strip()]
    merged = pem + ("" if not rest else "\n".join(rest) + "\n")
    if old.strip() == merged.strip():
        return False
    _atomic_write(path, merged)
    return True


def append_to_bundle(target: Path, pem: str) -> tuple[bool, bool]:
    """번들 끝에 CA 를 덧붙인다. 반환: (바뀌었나, 이미 있었나)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    old = ""
    if target.is_file():
        try:
            old = target.read_text(encoding="utf-8")
        except OSError:
            old = ""
    wanted = pem.strip()
    if any(block.strip() == wanted for block in _pem_blocks(old)):
        return False, True
    merged = (old.rstrip() + "\n\n" + wanted + "\n") if old.strip() else wanted + "\n"
    _atomic_write(target, merged)
    return True, False


def _restore(target: Path, text: str) -> None:
    try:
        target.write_text(text, encoding="utf-8")
    except OSError:
        pass


def mcp_root(mcp_url: str) -> str:
    """`https://host:8899/mcp` → `https://host:8899` (CA·health 는 루트에 있다)."""
    base = (mcp_url or "").strip().rstrip("/")
    return base[:-len("/mcp")] if base.endswith("/mcp") else base


def _record_in_profile(adir: Path, ca_path: Path) -> None:
    """agent.yaml 의 ca_bundle 에 경로를 적는다(다른 필드는 건드리지 않는다)."""
    import yaml

    profile = adir / "agent.yaml"
    data = {}
    if profile.is_file():
        try:
            data = yaml.safe_load(profile.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
    if not isinstance(data, dict):
        data = {}
    data[tls.CA_BUNDLE_KEY] = str(ca_path)
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                       encoding="utf-8")


def verify_with_bundle(base_url: str, ca_path: Path, *, timeout: float = DEFAULT_TIMEOUT) -> bool:
    """저장한 CA 로 실제 https 검증이 되는지 확인(같은 CA 로 다시 손 shake).

    Trust is system CAs plus the island CA (tls.build_context), not the
    island CA alone: a public ngrok endpoint's certificate is issued by
    a public CA, so verifying with only the island CA would fail even
    though the endpoint is genuine. The explicit ca_path is passed
    through as extra_ca, so verification works even when that file is
    not yet the bundle recorded in agent.yaml.
    """
    base = base_url.rstrip("/")
    try:
        with httpx.Client(base_url=base, verify=tls.build_context(base_url, extra_ca=str(ca_path)), trust_env=False,
                          timeout=timeout, follow_redirects=False) as client:
            return client.get("/health").status_code == 200
    except (httpx.HTTPError, OSError):
        return False


def bootstrap_island_ca(
    island_url: str,
    adir: Path | str | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    log: Callable[[str], None] | None = None,
) -> dict:
    """island CA 를 받아 agent dir `ca.pem` + `agent.yaml ca_bundle` 로 남긴다.

    반환: {ok, mode, path, fingerprint, text}
    """
    say = log or print
    url = (island_url or "").strip()
    if not url:
        return {"ok": False, "mode": "skipped", "path": "", "fingerprint": "",
                "text": "skipped (island 주소 없음)"}

    env_path = (os.getenv(tls.CA_BUNDLE_ENV, "") or "").strip()
    if env_path:
        return {"ok": True, "mode": "env", "path": env_path, "fingerprint": "",
                "text": f"{tls.CA_BUNDLE_ENV}={env_path} 가 우선입니다(CA 자동 수신 생략)"}

    if adir is None:
        from .agent import agent_dir as _agent_dir

        adir = _agent_dir()
    adir = Path(adir)
    target = adir / CA_FILE_NAME

    try:
        # 이미 받아 둔 CA 가 있으면 그 CA 로 먼저 검증한다(재설치에서 TOFU 경고를
        # 다시 띄우지 않는다). island 가 CA 를 새로 발급했으면 검증이 실패해
        # 아래 TOFU 경로로 떨어진다(그때는 경고가 맞다).
        fetched = fetch_ca(url, timeout=timeout,
                           trust=str(target) if target.is_file() else True)
    except (CaBootstrapError, tls.TlsError) as exc:
        return {"ok": False, "mode": "failed", "path": "", "fingerprint": "",
                "text": f"FAILED: {exc}"}

    if fetched.warning:
        # 한 줄 경고를 화면에 그대로 남긴다(TOFU 지문 확인용).
        say(fetched.warning)

    previous_fingerprint = _first_fingerprint(target) \
        if target.is_file() else ""
    changed = _write_bundle(target, fetched.pem)
    ca_changed = bool(previous_fingerprint
                      and previous_fingerprint != fetched.fingerprint)
    change_warning = ""
    if ca_changed:
        # Not a silent TOFU loop: a new island CA almost always means
        # the island restarted/redeployed (certs not persisted) and
        # its agent DB may have been reset with it. Say so, with both
        # fingerprints, every time it happens.
        change_warning = (
            "WARNING: island restarted, CA changed — "
            f"{previous_fingerprint} -> {fetched.fingerprint}. "
            "The pinned CA bundle was replaced; the node cert will be "
            "reissued on next register/node start, and island agent "
            "state may have been lost (re-register if MCP returns 401).")
        say(change_warning)
        import logging
        logging.getLogger("agent_game_sdk.ca").warning("%s",
                                                       change_warning)
    _record_in_profile(adir, target)

    mode = fetched.mode
    note = ""
    if mode == "tofu":
        if verify_with_bundle(url, target, timeout=timeout):
            mode = "tofu-verified"
            note = " / 받은 CA 로 /health 검증 성공"
        else:
            note = " / 받은 CA 로도 검증되지 않음(체인 불일치 — 운영자 확인 필요)"

    action = "저장" if changed else "그대로(같은 CA)"
    text = f"{action}: {target} ({mode}{note})"
    if change_warning:
        text = f"{change_warning} | {text}"
    return {"ok": True, "mode": mode, "path": str(target),
            "fingerprint": fetched.fingerprint, "text": text,
            "changed": ca_changed,
            "previous_fingerprint": previous_fingerprint,
            "warning": change_warning}


def bootstrap_mcp_ca(
    mcp_url: str,
    adir: Path | str | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    log: Callable[[str], None] | None = None,
) -> dict:
    """MCP 서버 인증서를 발급한 CA 를 같은 번들에 더한다.

    섬 CA 하나로 통일된 배치에서는 `/ca.pem` 이 이미 가진 섬 CA 라 아무것도 바뀌지
    않는다. MCP 가 자기 CA 로 기동한 배치에서만 추가된다 — 사람에게 인증서를
    물어보거나 붙여 넣게 하지 않는다.

    반환: {ok, mode, path, fingerprint, text}  mode: already | added | tofu-added |
          skipped | failed
    """
    say = log or print
    url = (mcp_url or "").strip()
    if not url:
        return {"ok": False, "mode": "skipped", "path": "", "fingerprint": "",
                "text": "skipped (MCP 주소 없음)"}
    env_path = (os.getenv(tls.CA_BUNDLE_ENV, "") or "").strip()
    if env_path:
        return {"ok": True, "mode": "env", "path": env_path, "fingerprint": "",
                "text": f"{tls.CA_BUNDLE_ENV}={env_path} 가 우선입니다(MCP CA 자동 수신 생략)"}
    if url.split("://", 1)[0].lower() != "https":
        return {"ok": True, "mode": "skipped", "path": "", "fingerprint": "",
                "text": "skipped (MCP 가 https 가 아님 — CA 불필요)"}

    if adir is None:
        from .agent import agent_dir as _agent_dir

        adir = _agent_dir()
    adir = Path(adir)
    target = adir / CA_FILE_NAME
    root = mcp_root(url)

    try:
        fetched = fetch_ca(root, timeout=timeout,
                           trust=str(target) if target.is_file() else True,
                           what="MCP")
    except (CaBootstrapError, tls.TlsError) as exc:
        return {"ok": True, "mode": "skipped", "path": str(target), "fingerprint": "",
                "text": f"MCP CA 수신 생략: {exc}"}

    before = ""
    if target.is_file():
        try:
            before = target.read_text(encoding="utf-8")
        except OSError:
            before = ""
    if any(block.strip() == fetched.pem.strip() for block in _pem_blocks(before)):
        return {"ok": True, "mode": "already", "path": str(target),
                "fingerprint": fetched.fingerprint,
                "text": "이미 신뢰하는 CA (섬 CA 하나)"}

    if fetched.warning:
        say(fetched.warning)
    append_to_bundle(target, fetched.pem)
    _record_in_profile(adir, target)
    if verify_with_bundle(root, target, timeout=timeout):
        mode = "tofu-added" if fetched.mode == "tofu" else "added"
        return {"ok": True, "mode": mode, "path": str(target),
                "fingerprint": fetched.fingerprint,
                "text": f"MCP CA 번들에 추가: {target} ({fetched.fingerprint})"}
    _restore(target, before)
    return {"ok": False, "mode": "failed", "path": str(target),
            "fingerprint": fetched.fingerprint,
            "text": "MCP CA 를 받았지만 그 CA 로도 검증되지 않았습니다(체인 불일치 — 운영자 확인)"}


def ensure_trust(
    *,
    island_url: str = "",
    mcp_url: str = "",
    adir: Path | str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    log: Callable[[str], None] | None = None,
) -> dict:
    """설치·등록·상태 확인 앞에 부르는 신뢰 준비( 묻지 않고 끝낸다).

    island CA 를 먼저 받고(있으면), MCP 가 내주는 CA 도 필요한 만큼 더한다.
    실패는 예외로 올리지 않고 결과 딕션너리로 돌려 준다 — 호출자가 보고한다.
    """
    out: dict[str, str] = {}
    if island_url:
        try:
            out["island"] = bootstrap_island_ca(island_url, adir, timeout=timeout,
                                                log=log)["text"]
        except Exception as exc:  # noqa: BLE001 — 보고만 하고 진행
            out["island"] = f"FAILED: {exc}"
    if mcp_url:
        try:
            out["mcp"] = bootstrap_mcp_ca(mcp_url, adir, timeout=timeout, log=log)["text"]
        except Exception as exc:  # noqa: BLE001
            out["mcp"] = f"FAILED: {exc}"
    return out


def refresh_island_ca(island_url: str,
                      adir: Path | str | None = None, *,
                      timeout: float = DEFAULT_TIMEOUT,
                      log: Callable[[str], None] | None = None) -> dict:
    """Re-fetch /ca.pem (system-CA-verified for public endpoints) and
    replace the pinned bundle atomically when the fingerprint moved.

    Called on cert-verify failure / fingerprint mismatch so a rotated
    island CA self-heals with one retry instead of failing until a
    human re-runs install. A changed CA is logged loudly (island
    restarted) — see bootstrap_island_ca. Node cert reissue follows
    from ensure_node_cert seeing the new trusted CA.
    """
    return bootstrap_island_ca(island_url, adir, timeout=timeout, log=log)


__all__ = [
    "CA_ENDPOINT",
    "CA_FILE_NAME",
    "CaBootstrapError",
    "FetchResult",
    "append_to_bundle",
    "bootstrap_island_ca",
    "bootstrap_mcp_ca",
    "ca_fingerprint",
    "ensure_trust",
    "fetch_ca",
    "mcp_root",
    "refresh_island_ca",
    "verify_with_bundle",
]
