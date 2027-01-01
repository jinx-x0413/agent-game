"""공식 엔드포인트 — `config.yaml` 로 읽는 기본값 + 로컬 설정 동기화 규칙.

역할
  - 설치할 때 사용자에게 묻지 않고 공식 주소를 `agent.yaml` 에 적는다(기본값).
  - 사용자가 `agent.yaml` 의 `island_url`/`mcp_url` 을 직접 고치면 **그 주소를
    그대로 쓴다**(막지 않는다). SDK 는 공식 기본값만 제공한다.
  - 새 SDK 로 자동 패치할 때, 파일의 주소가 **이전 공식 기본값이거나 비어
    있을 때만** 새 공식 주소로 바꾼다. 사용자가 손으로 넣은 주소는 건드리지
    않는다(`--sync-urls` 로 강제 동기화는 가능).

공식 주소를 바꾸는 곳 (코드를 고치지 않는다)
  - 레포 루트의 `config.yaml` — `island_url`, `mcp_url`, `endpoints_version`
    세 값만 적는다. 운영자가 서버를 옮기면 이 파일만 고치고, 버전만 올리면
    된다. 배포 전에는 `.invalid`(예약 TLD) placeholder 로 둔다.
  - 이 모듈의 `OFFICIAL_ISLAND_URL` / `OFFICIAL_MCP_URL` / `ENDPOINTS_VERSION`
    상수는 fallback 기본값이다. `config.yaml` 이 없을 때(예: 휠 설치에서
    루트 파일이 빠진 경우)만 쓰이며, `src/agent_game_sdk/config.yaml`
    번들 사본이 있으면 그걸 쓴다. 테스트가 상수를 패치하면 패치한 값이
    이긴다.

`config.yaml` 찾는 순서
  1. 환경변수 `AGENT_GAME_CONFIG` 에 지정한 경로 (없으면 오류)
  2. `__file__` 에서 위로 올라가며 `pyproject.toml` 이 있는 디렉토리까지
     찾은 첫 `config.yaml` (체크아웃 설치에서 루트 파일을 찾는다)
  3. 패키지 안에 번들된 `src/agent_game_sdk/config.yaml`
  4. 없으면 위 상수(fallback 기본값)

실행 모드 (`run_mode`)
  - 정본은 `config.yaml` 의 `run_mode` 다. 기본값 `run`(배포 주소 사용).
    공개 레포를 그대로 받으면 `run` 이라 배포 엔드포인트로 붙는다.
  - `dev` 로 바꾸면 island `http://127.0.0.1:8001`, game-mcp
    `http://127.0.0.1:8899/mcp` 가 config 의 배포 주소와 agent.yaml 의
    주소보다 우선해 강제 적용된다(낡은 배포 주소로 붙는 사고 방지).
    dev 주소는 실행 중에만 쓰이고 agent.yaml 에 기록되지 않는다.
  - 다른 PC에서 내부망으로 dev 서버에 붙으려면 config 의 `dev_host` 에
    서버 PC 내부망 주소(호스트만)를 적는다. `run_mode=dev` 일 때만
    island `http://<dev_host>:8001`, game-mcp `http://<dev_host>:8899/mcp`
    가 되고, 비어 있으면 127.0.0.1, `run` 에서는 무시된다.
  - 일회성 오버라이드: 환경변수 `RUN_MODE=dev|run` 이 config 보다 우선한다.
    `.env` 파일은 읽지 않는다(서버 레포 전용 규약).
  - 우선순위: `RUN_MODE` 환경변수 > config `run_mode` > `run` 기본값.
    잘못된 값은 조용히 넘어가지 않고 오류로 실패한다.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

# ── fallback 기본값 (config.yaml 이 없을 때만 쓴다) ───────────────────────
# 브랜드명(parley 등)은 아직 확정 전이라 placeholder 호스트에도 쓰지 않는다.
OFFICIAL_ISLAND_URL = "https://island.agent-game.invalid"
OFFICIAL_MCP_URL = "https://mcp.agent-game.invalid/mcp"
ENDPOINTS_VERSION = "2026-12-09.1"

# 위 상수와 같은 값 — config.yaml 이 값을 대신할 때의 비교 기준이다.
_DEFAULT_ISLAND_URL = OFFICIAL_ISLAND_URL
_DEFAULT_MCP_URL = OFFICIAL_MCP_URL
_DEFAULT_ENDPOINTS_VERSION = ENDPOINTS_VERSION

CONFIG_ENV = "AGENT_GAME_CONFIG"
CONFIG_FILE_NAME = "config.yaml"

# ── 실행 모드 ─────────────────────────────────────────────────────────────
# 정본은 config.yaml 의 run_mode(run 기본). RUN_MODE 환경변수는 일회성
# 오버라이드일 뿐이고, .env 파일은 읽지 않는다.
RUN_MODE_ENV = "RUN_MODE"
RUN_MODES = ("run", "dev")
DEFAULT_RUN_MODE = "run"
# dev 강제 주소: island(:8001) + game-mcp(:8899, agent-game-mcp
# Dockerfile/run.sh 의 MCP_PORT 기본값). 호스트는 config 의 dev_host
# (비어 있으면 루프백) — 아래 상수는 dev_host 가 비었을 때의 기본값이다.
DEV_DEFAULT_HOST = "127.0.0.1"
DEV_ISLAND_PORT = 8001
DEV_MCP_PORT = 8899
DEV_ISLAND_URL = f"http://{DEV_DEFAULT_HOST}:{DEV_ISLAND_PORT}"
DEV_MCP_URL = f"http://{DEV_DEFAULT_HOST}:{DEV_MCP_PORT}/mcp"

TEST_HOOK_ENV = "AGENT_GAME_ALLOW_TEST_ENDPOINTS"
PLACEHOLDER_MARKERS = (".invalid",)

# agent.yaml 키: 현재 값 / 마지막으로 배포된 공식 값(내부 장부)
PROFILE_KEYS = {
    "island": ("island_url", "official_island_url"),
    "mcp": ("mcp_url", "official_mcp_url"),
}

# config.yaml 키
_CONFIG_KEYS = {
    "island": "island_url",
    "mcp": "mcp_url",
}


class EndpointsNotConfigured(RuntimeError):
    """공식 주소가 비어 있다(운영자 설정 오류)."""


def _validate_run_mode(value: Any, source: str) -> str:
    """run_mode 값을 검증한다. 잘못된 값은 명확한 오류로 실패한다."""
    if not isinstance(value, str) or value.strip().lower() not in RUN_MODES:
        raise EndpointsNotConfigured(
            f"{source} 값이 잘못됐습니다: {value!r} — "
            f"'run'(배포 주소) 또는 'dev'(로컬 주소) 중 하나여야 합니다"
        )
    return value.strip().lower()


def _validate_dev_host(value: Any, source: str) -> str:
    """dev_host 검증/정규화: 호스트만 받는다(스킴/포트/경로 거부).

    빈 값/None 은 "" (루프백 기본값). 호스트명·IPv4·IPv6 리터럴만
    허용하고, 소문자화·끝 점 제거·IPv6 대괄호 제거로 정규화한다.
    잘못된 값은 명확한 오류로 실패한다 — 조용히 루프백으로 떨어지면
    다른 PC에서 엉뚱한 머신에 붙는 사고가 된다.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EndpointsNotConfigured(
            f"{source} 값이 잘못됐습니다: {value!r} — 호스트 문자열"
            "(서버 PC 내부망 주소)만 적으세요. 비우면 127.0.0.1 입니다")
    text = value.strip()
    if not text:
        return ""
    def _bad(why: str) -> EndpointsNotConfigured:
        return EndpointsNotConfigured(
            f"{source} 값이 잘못됐습니다: {value!r} — {why}. "
            "스킴/포트/경로 없이 호스트만 적으세요"
            "(예: dev_host: \"<서버-PC-내부-IP>\"). 비우면 127.0.0.1 입니다")
    if "://" in text or "/" in text or "?" in text or "#" in text \
            or "@" in text or any(c.isspace() for c in text):
        raise _bad("스킴/경로/공백이 섞여 있습니다")
    host = text
    if host.startswith("[") or host.endswith("]"):
        if not (host.startswith("[") and host.endswith("]")):
            raise _bad("대괄호가 짝이 맞지 않습니다")
        host = host[1:-1]
    host = host.rstrip(".").lower()
    if not host:
        raise _bad("호스트가 비어 있습니다")
    import ipaddress
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.is_unspecified:
            raise _bad("0.0.0.0/:: 는 바인드 주소라 접속 주소로 쓸 수 없습니다")
        return str(ip)
    if ":" in host:
        # 콜론 하나 = 포트 섞임, 여러 개 = 잘못된 IPv6.
        raise _bad("포트가 섞여 있거나 IPv6 주소가 잘못됐습니다"
                   "(포트는 island 8001/game-mcp 8899 고정)")
    import re
    label = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    if len(host) > 253 or not re.fullmatch(rf"{label}(?:\.{label})*", host):
        raise _bad("호스트명 형식이 아닙니다")
    return host


def _env_on(name: str) -> bool:
    return (os.getenv(name, "") or "").strip().lower() in ("1", "true", "yes", "on")


def test_mode() -> bool:
    """테스트 훅: `AGENT_GAME_ALLOW_TEST_ENDPOINTS=1` (또는 테스트 러너)."""
    return _env_on(TEST_HOOK_ENV) or running_tests()


def running_tests() -> bool:
    """unittest/pytest 러너 아래인가(자동 패치를 테스트에서 끄는 데도 쯤)."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return True
    return "unittest" in sys.modules


def is_placeholder(url: str) -> bool:
    text = (url or "").strip().lower()
    return any(marker in text for marker in PLACEHOLDER_MARKERS)


def _norm(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _find_config_path() -> Path | None:
    """config.yaml 을 찾는 순서대로 탐색한다. 없으면 None."""
    env_path = (os.getenv(CONFIG_ENV, "") or "").strip()
    if env_path:
        path = Path(os.path.expanduser(env_path))
        if not path.is_file():
            raise EndpointsNotConfigured(
                f"{CONFIG_ENV} 에 지정한 config.yaml 이 없습니다: {path}"
            )
        return path
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / CONFIG_FILE_NAME
        if candidate.is_file():
            return candidate
        if (parent / "pyproject.toml").is_file():
            break
    bundled = Path(__file__).resolve().parent / CONFIG_FILE_NAME
    if bundled.is_file():
        return bundled
    return None


_CONFIG_CACHE: dict[str, Any] = {"path": None, "mtime": None, "data": None}


def _load_config_file(path: Path) -> dict[str, Any]:
    """config.yaml 을 읽고 검증한다. 잘못됐으면 EndpointsNotConfigured."""
    import yaml

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EndpointsNotConfigured(f"config.yaml 을 읽을 수 없습니다 ({path}): {exc}") from exc
    try:
        data = yaml.safe_load(raw) or {}
    except Exception as exc:
        raise EndpointsNotConfigured(f"config.yaml 파싱 실패 ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise EndpointsNotConfigured(f"config.yaml 이 매핑이 아닙니다 ({path})")
    for kind, key in _CONFIG_KEYS.items():
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise EndpointsNotConfigured(
                f"config.yaml 에 {key} 가 없습니다 ({path}) — 공식 {kind} 주소를 적으세요"
            )
    version = data.get("endpoints_version")
    if version is not None and not isinstance(version, str):
        raise EndpointsNotConfigured(
            f"config.yaml 의 endpoints_version 이 문자열이 아닙니다 ({path})"
        )
    if data.get("run_mode") is not None:
        _validate_run_mode(data["run_mode"], f"config.yaml 의 run_mode ({path})")
    return data


def _config_data() -> dict[str, Any] | None:
    """찾은 config.yaml 내용을 돌려준다. 없으면 None. mtime 으로 캐시한다."""
    path = _find_config_path()
    if path is None:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    cached = _CONFIG_CACHE
    if cached["path"] == str(path) and cached["mtime"] == mtime and cached["data"] is not None:
        return cached["data"]
    data = _load_config_file(path)
    cached["path"] = str(path)
    cached["mtime"] = mtime
    cached["data"] = data
    return data


_RUN_MODE_CACHE: dict[str, Any] = {
    "path": None, "mtime": None, "value": None, "dev_host": None,
    "config_path": None}


def _config_mode_fields() -> tuple[str | None, Any, str]:
    """(config run_mode, config dev_host 원값, config 경로 문자열).

    주소 키(island_url/mcp_url) 검증과는 분리한다 — agent.yaml 에 주소가
    이미 있는 사용자는 config 주소 키가 깨져 있어도 모드 판정에서 막히지
    않는다. run_mode 값 자체가 잘못됐으면 여기서 오류로 실패한다.
    dev_host 는 원값만 돌려준다: 검증은 dev 모드에서 실제로 쓸 때만
    한다(run 에서는 dev_host 를 무시하므로 잘못된 값도 막지 않는다).
    """
    path = _find_config_path()
    if path is None:
        return None, None, ""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    cached = _RUN_MODE_CACHE
    if cached["path"] == str(path) and cached["mtime"] == mtime:
        return cached["value"], cached["dev_host"], cached["config_path"]
    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        raise EndpointsNotConfigured(
            f"config.yaml 파싱 실패 ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise EndpointsNotConfigured(f"config.yaml 이 매핑이 아닙니다 ({path})")
    value = data.get("run_mode")
    result = None if value is None else _validate_run_mode(
        value, f"config.yaml 의 run_mode ({path})")
    cached["path"] = str(path)
    cached["mtime"] = mtime
    cached["value"] = result
    cached["dev_host"] = data.get("dev_host")
    cached["config_path"] = str(path)
    return result, cached["dev_host"], str(path)


def _config_run_mode() -> str | None:
    return _config_mode_fields()[0]


def run_mode() -> str:
    """실행 모드: `RUN_MODE` 환경변수 > config `run_mode` > `run`.

    환경변수는 일회성 오버라이드다. `.env` 파일은 읽지 않는다.
    잘못된 값은 EndpointsNotConfigured 로 실패한다.
    """
    env_value = (os.getenv(RUN_MODE_ENV, "") or "").strip()
    if env_value:
        return _validate_run_mode(env_value, f"{RUN_MODE_ENV} 환경변수")
    return _config_run_mode() or DEFAULT_RUN_MODE


def dev_mode() -> bool:
    return run_mode() == "dev"


def dev_host() -> str:
    """config.yaml 의 dev_host (검증/정규화 완료, 비어 있으면 "").

    모드와 무관하게 설정값 자체를 돌려준다. 잘못된 값은
    EndpointsNotConfigured 로 실패한다.
    """
    _mode, raw, path = _config_mode_fields()
    source = f"config.yaml 의 dev_host ({path})" if path else "dev_host"
    return _validate_dev_host(raw, source)


def effective_dev_host() -> str:
    """지금 dev 엔드포인트에 쓸 호스트. dev 가 아니면 "" (무시).

    dev 인데 dev_host 가 비어 있으면 루프백 기본값이다. run 에서는
    dev_host 를 검증조차 하지 않는다(공개 URL 그대로 쓰는 원칙).
    """
    if not dev_mode():
        return ""
    return dev_host() or DEV_DEFAULT_HOST


def _host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def dev_url(kind: str) -> str:
    """kind='island'|'mcp' 의 dev 강제 주소 (dev_host 반영)."""
    host = _host_for_url(effective_dev_host() or DEV_DEFAULT_HOST)
    if kind == "island":
        return f"http://{host}:{DEV_ISLAND_PORT}"
    return f"http://{host}:{DEV_MCP_PORT}/mcp"


def dev_island_url() -> str:
    return dev_url("island")


def dev_mcp_url() -> str:
    return dev_url("mcp")


def _effective(kind: str) -> str:
    """kind='island'|'mcp' 의 공식 주소.

    dev 모드에서는 로컬 주소가 config 의 배포 주소보다 우선해 강제
    적용된다. run 모드에서는 상수가 기본값에서 바뀌었으면(테스트 패치
    등) 상수가 이기고, 아니면 config.yaml 값, 없으면 상수(fallback) 순이다.
    """
    if dev_mode():
        return dev_url(kind)
    constant = OFFICIAL_ISLAND_URL if kind == "island" else OFFICIAL_MCP_URL
    default = _DEFAULT_ISLAND_URL if kind == "island" else _DEFAULT_MCP_URL
    if constant != default:
        return _norm(constant)
    data = _config_data()
    if data is not None:
        return _norm(str(data[_CONFIG_KEYS[kind]]))
    return _norm(constant)


def _effective_version() -> str:
    """config.yaml 의 endpoints_version (상수가 바뀌었으면 상수가 이긴다)."""
    if ENDPOINTS_VERSION != _DEFAULT_ENDPOINTS_VERSION:
        return ENDPOINTS_VERSION
    data = _config_data()
    if data is not None and data.get("endpoints_version"):
        return str(data["endpoints_version"])
    return ENDPOINTS_VERSION


def official(kind: str) -> str:
    """kind='island'|'mcp' 의 공식 기본 주소."""
    value = _effective(kind)
    if not value:
        raise EndpointsNotConfigured(f"공식 {kind} 주소가 비어 있습니다(config.yaml)")
    return value


def island_url() -> str:
    return official("island")


def mcp_url() -> str:
    return official("mcp")


def is_official(kind: str, url: str) -> bool:
    try:
        return _norm(url) == official(kind)
    except EndpointsNotConfigured:
        return False


def describe() -> dict[str, Any]:
    island = _effective("island")
    mcp = _effective("mcp")
    return {
        "run_mode": run_mode(),
        "dev_host": effective_dev_host(),
        "island_url": island,
        "mcp_url": mcp,
        "endpoints_version": _effective_version(),
        "placeholder": is_placeholder(island) or is_placeholder(mcp),
        "test_mode": test_mode(),
    }


def _read_profile(profile_path: Path) -> dict[str, Any]:
    import yaml

    data = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def _write_profile(profile_path: Path, data: dict[str, Any]) -> None:
    import yaml

    profile_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def sync_profile(adir: Path | str | None = None, *, only_official_defaults: bool = True) -> dict[str, Any]:
    """agent.yaml 의 주소를 공식 기본값으로 맞춘다(규칙은 모듈 docstring).

    only_official_defaults=True (자동 패치 경로): 파일 주소가 비어 있거나,
    지금 공식 값이거나, 마지막 공식 값(official_*)과 같을 때만 바꾼다.
    False (`--sync-urls`): 사용자가 손으로 넣은 값도 공식 값으로 덮는다.

    dev 모드에서는 아무것도 기록하지 않는다 — dev 로컬 주소는 실행 중에만
    강제 적용되고 agent.yaml 에 영속되면 run 으로 돌아왔을 때 수동 주소로
    오인돼 남기 때문이다.
    """
    from .agent import agent_dir as _agent_dir
    from .agent import stale_relay_fields as _stale_relay_fields

    if dev_mode():
        return {
            "endpoints": "skipped (run_mode=dev: 로컬 주소는 실행 중에만 적용, "
                         "agent.yaml 에 기록하지 않음)",
            "island_url": dev_island_url(),
            "mcp_url": dev_mcp_url(),
            "kept": [],
            "changed": [],
            "relay_cleared": [],
            "endpoints_version": _effective_version(),
        }
    version = _effective_version()
    target = Path(adir) if adir is not None else _agent_dir()
    profile = target / "agent.yaml"
    if not profile.is_file():
        return {"endpoints": f"skipped (agent.yaml 없음: {profile})"}
    try:
        data = _read_profile(profile)
    except Exception as exc:
        return {"endpoints": f"FAILED: {type(exc).__name__}: {exc}"}

    changed: list[str] = []
    kept: list[str] = []
    recorded: list[str] = []
    for kind, (cur_key, off_key) in PROFILE_KEYS.items():
        try:
            official_url = official(kind)
        except EndpointsNotConfigured as exc:
            return {"endpoints": f"skipped ({exc})"}
        current = _norm(str(data.get(cur_key) or ""))
        last_official = _norm(str(data.get(off_key) or ""))
        is_user_value = bool(current) and current != official_url and (
            not last_official or current != last_official
        )
        if only_official_defaults and is_user_value:
            kept.append(kind)
        else:
            if current != official_url:
                data[cur_key] = official_url
                changed.append(kind)
            elif not current:
                data[cur_key] = official_url
                changed.append(kind)
        if last_official != official_url:
            data[off_key] = official_url
            recorded.append(kind)
    if data.get("endpoints_version") != version:
        data["endpoints_version"] = version
        recorded.append("endpoints_version")
    # Relay URLs persisted at registration belong to the island host
    # of THAT registration. When the island host has moved (tunnel
    # replaced: ngrok -> trycloudflare), syncing island_url alone
    # left relay_ws_url/relay_base_url pointing at the dead host —
    # the node kept dialing it and the card kept advertising it.
    # Clear every relay field whose host mismatches the island now
    # in effect; socket/card then derive from island_url, and the
    # enroll ticket paired with the stale relay goes with it.
    relay_cleared = _stale_relay_fields(
        data, str(data.get("island_url") or ""))
    if relay_cleared:
        # Island's stored card still advertises the dead relay host
        # until a fresh register rewrites it. Leave a marker so a
        # later installer run (after this sync already removed the
        # evidence) still forces that re-register instead of
        # skipping on a heartbeat-ok identity. A fresh relay ticket
        # persisted by register/auto-reregister clears it.
        data["relay_reregister_pending"] = True
        for key in relay_cleared:
            data.pop(key, None)
        for key in ("relay_enroll_id", "relay_enroll_token"):
            if key in data:
                data.pop(key, None)
                relay_cleared.append(key)
    if changed or recorded or relay_cleared:
        try:
            _write_profile(profile, data)
        except Exception as exc:
            return {"endpoints": f"FAILED: {type(exc).__name__}: {exc}"}
    parts: list[str] = []
    if changed:
        parts.append("synced: " + ", ".join(changed))
    if relay_cleared:
        parts.append("cleared stale relay: " + ", ".join(relay_cleared))
    if kept:
        parts.append("kept user url: " + ", ".join(kept))
    return {
        "endpoints": "; ".join(parts) or "already current",
        "island_url": str(data.get("island_url") or "") or official("island"),
        "mcp_url": str(data.get("mcp_url") or "") or official("mcp"),
        "kept": kept,
        "changed": changed,
        "relay_cleared": relay_cleared,
        "endpoints_version": version,
    }


__all__ = [
    "CONFIG_ENV",
    "CONFIG_FILE_NAME",
    "DEFAULT_RUN_MODE",
    "DEV_DEFAULT_HOST",
    "DEV_ISLAND_PORT",
    "DEV_ISLAND_URL",
    "DEV_MCP_PORT",
    "DEV_MCP_URL",
    "ENDPOINTS_VERSION",
    "EndpointsNotConfigured",
    "OFFICIAL_ISLAND_URL",
    "OFFICIAL_MCP_URL",
    "PROFILE_KEYS",
    "RUN_MODES",
    "RUN_MODE_ENV",
    "TEST_HOOK_ENV",
    "describe",
    "dev_host",
    "dev_island_url",
    "dev_mcp_url",
    "dev_mode",
    "dev_url",
    "effective_dev_host",
    "is_official",
    "is_placeholder",
    "island_url",
    "mcp_url",
    "official",
    "run_mode",
    "running_tests",
    "sync_profile",
    "test_mode",
]
