"""Update check, apply, rollback, and the run-time auto-patch (H1-H8).

Design notes
------------
- The check is what an agent runs at session start, so it must be cheap:
  the result is cached for UPDATE_TTL (6h) and the network probe is capped at
  `timeout` seconds. A failed probe is cached too, for a shorter time, so a
  dead network does not turn into a retry loop (H7).
- `auto_patch()` runs before every CLI command (except update/uninstall): a
  newer SDK is pulled and reinstalled on the spot, then the local
  island/MCP addresses are re-synced from `endpoints.py` (and the CA bundle
  re-fetched from the new island). `AGENT_GAME_SKIP_UPDATE_CHECK=1` disables
  it (tests, E2E, air-gapped machines).
- `update` refuses to run while a negotiation run is live (H5) and records the
  pre-update commit in receipt.json so `rollback` can put the checkout back.
- After the files change, a running node still executes the OLD node.py/
  relay.py it loaded at start (its relay connection is the old build).
  So update/rollback compare the node's reported code fingerprint with
  the fingerprint of the code now on disk and restart the node when they
  differ; a matching node is reused untouched. This also runs on the
  already-up-to-date path, so re-running `update` heals a stale node
  left behind by an older updater.
- A private-repo auth failure is final: say it once, never retry (H7).
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__

CACHE = Path.home() / ".config" / "agent-game-sdk" / "update-check.json"
UPDATE_TTL = 6 * 3600        # manual/quiet checks: at most every 6h
FAIL_TTL = 10 * 60           # a failed probe retries quietly after 10 min
CHECK_TIMEOUT = 2.0          # H2: never block a session on the network
SKIP_ENV = "AGENT_GAME_SKIP_UPDATE_CHECK"
AUTO_TTL = int(os.getenv("AGENT_GAME_UPDATE_CHECK_TTL_S", "300") or 300)
WARN_TTL = 10 * 60           # offline 경고는 10분에 한 번만
PUBLIC_REPO_URL = "https://github.com/jinx-x0413/agent-game.git"
LEGACY_PUBLIC_REPO_URLS = {
    "https://github.com/jinx-x0413/agent-game-sdk-pub",
    "https://github.com/jinx-x0413/agent-game-sdk-pub.git",
    "git@github.com:jinx-x0413/agent-game-sdk-pub.git",
    "ssh://git@github.com:jinx-x0413/agent-game-sdk-pub.git",
}


def _load_cache() -> dict:
    try:
        data = json.loads(CACHE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(data: dict) -> None:
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    except Exception:
        pass


def _load_receipt() -> dict:
    from .installer import _load_receipt as _lr
    return _lr()


def _save_receipt(data: dict) -> None:
    from .installer import _save_receipt as _sr
    _sr(data)


def _ensure_install_identity() -> str:
    """Lazily create/adopt the stable install identity on update.

    Existing installs predating install_identity.json get one here
    (adopting a legacy instance_id.txt); an existing identity is
    returned verbatim — update NEVER regenerates it. Only touches an
    agent dir that already exists (update alone is not an install).
    Returns the install_id, or "" when there is nothing to do.
    """
    try:
        from .agent import agent_dir
        from .install_identity import ensure_install_identity

        adir = agent_dir()
        if not adir.is_dir():
            return ""
        return ensure_install_identity(adir)["install_id"]
    except Exception:
        return ""


def _python_line() -> str:
    """Item 10: show the requirement next to the interpreter actually running."""
    import platform
    return (f"requires >=3.11, running {platform.python_version()} "
            f"({sys.executable})")


def _git(args: list[str], cwd: Path, timeout: float = 60.0) -> tuple[int, str]:
    import subprocess
    try:
        r = subprocess.run(["git", *args], capture_output=True, text=True,
                           cwd=cwd, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 1, str(e)


def _normalize_public_remote(root: Path, source: str = "origin") -> None:
    """Point clones made before the public repo rename at agent-game."""
    if source != "origin":
        return
    code, url = _git(["remote", "get-url", source], root, timeout=10)
    if code == 0 and url.strip() in LEGACY_PUBLIC_REPO_URLS:
        _git(["remote", "set-url", source, PUBLIC_REPO_URL], root, timeout=10)


def _repo_root() -> Path | None:
    here = Path(__file__).resolve()
    try:
        out = _git(["rev-parse", "--show-toplevel"], here.parent, timeout=10)
        if out[0] == 0 and out[1].strip():
            return Path(out[1].strip())
    except Exception:
        pass
    for parent in here.parents:
        if (parent / ".git").exists():
            return parent
    return None


def _current_branch(root: Path) -> str | None:
    code, out = _git(["rev-parse", "--abbrev-ref", "HEAD"], root, timeout=10)
    branch = out.strip()
    return branch if code == 0 and branch and branch != "HEAD" else None


def _resolve_ref(root: Path, ref: str | None) -> str:
    """명시한 ref가 없으면 지금 체크아웃한 브랜치를 따른다.

    dev에서 설치한 사용자가 `agent-game update`를 치면 origin/dev를 당겨야
    한다. main으로 고정하면 dev 체크아웃에 main을 ff-only로 당기려다
    실패하거나, 엉뚱한 버전으로 간다. detached HEAD면 main으로 폴백한다.
    """
    return ref or _current_branch(root) or "main"


def _dirty_files(root: Path) -> list[str]:
    """로컬 변경 목록. 번들 config 사본은 제외한다.

    update가 루트 config.yaml을 번들 사본에 동기화하면 그 파일만 dirty가
    될 수 있는데, 그건 update 자신이 만든 변경이라 다음 update를 막으면
    안 된다.
    """
    code, out = _git(["status", "--porcelain"], root, timeout=15)
    if code != 0:
        return []
    files = []
    for line in out.splitlines():
        path = line[3:].strip().strip('"') if len(line) > 3 else ""
        if path and path != "src/agent_game_sdk/config.yaml":
            files.append(path)
    return files


def _sync_bundled_config(root: Path) -> str:
    """루트 config.yaml을 패키지 번들 사본에 맞춘다(문서·설정 최신화)."""
    src = root / "config.yaml"
    dst = root / "src" / "agent_game_sdk" / "config.yaml"
    if not src.is_file():
        return "루트 config.yaml 없음 — 건너뜀"
    try:
        data = src.read_bytes()
        if dst.is_file() and dst.read_bytes() == data:
            return "이미 최신"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        return "루트 config.yaml로 동기화함"
    except Exception as e:
        return f"FAILED: {e}"


def _endpoint_info(root: Path) -> dict[str, str]:
    """지금 적용 중인 공식 엔드포인트(config.yaml 기준)."""
    info: dict[str, str] = {}
    try:
        text = (root / "config.yaml").read_text(encoding="utf-8")
    except Exception:
        return info
    import re
    for key in ("island_url", "mcp_url", "endpoints_version"):
        m = re.search(rf'(?m)^{key}:\s*"?([^"\n]+)"?\s*$', text)
        if m:
            info[key] = m.group(1).strip()
    return info


def _remote_version(root: Path, source: str, ref: str) -> str | None:
    """Best-effort version label of the remote (from the last fetched ref)."""
    code, out = _git(["show", f"{source}/{ref}:src/agent_game_sdk/version.json"],
                     root, timeout=10)
    if code != 0:
        return None
    try:
        return str(json.loads(out).get("version") or "") or None
    except Exception:
        return None


def _has_commit(root: Path, sha: str) -> bool:
    return _git(["cat-file", "-e", f"{sha}^{{commit}}"], root, timeout=10)[0] == 0


def _is_ancestor(root: Path, older: str, newer: str) -> bool:
    return _git(["merge-base", "--is-ancestor", older, newer], root, timeout=15)[0] == 0


def _live_runs() -> list[str]:
    try:
        from . import runs as _runs
        live = []
        for p in _runs.runs_dir().glob("*.json"):
            if p.name.endswith(".match.json"):
                continue
            sid = p.name[:-len(".json")]
            if _runs.is_live(_runs.load_record(sid)):
                live.append(sid)
        return sorted(live)
    except Exception:
        return []


def check_update(source: str = "origin", ref: str | None = None,
                 quiet: bool = False, timeout: float = CHECK_TIMEOUT,
                 use_cache: bool = True, ttl: int = UPDATE_TTL) -> dict[str, str]:
    """Compare this checkout with the remote. Read-only (never pulls/fetches).

    Result keys (all strings, so callers can print them as-is):
      local, remote, remote_version?, status (up-to-date|available|unknown),
      update (human sentence), python, server_requires?, declined?, cached?
    """
    root = _repo_root()
    res: dict[str, str] = {"python": _python_line()}
    if root is None:
        res["status"] = "unknown"
        res["update"] = ("not a git checkout (installed from a copy or a wheel) "
                         "— reinstall manually to update")
        return res

    cache = _load_cache()
    if ref is None:
        # 캐시에 브랜치가 있으면 git 없이 캐시 히트 경로를 유지한다.
        ref = cache.get("branch") or _resolve_ref(root, None)
    res["branch"] = ref
    key = f"{source}/{ref}"
    if use_cache and cache.get("key") == key and cache.get("at"):
        age = time.time() - float(cache["at"])
        limit = FAIL_TTL if cache.get("status") == "unknown" else ttl
        if 0 <= age < limit:
            out = dict(cache.get("result") or {})
            out["cached"] = f"{int(age)}s ago"
            if cache.get("declined"):
                out["declined"] = ",".join(cache["declined"])
            if quiet:
                return out
            return out

    _normalize_public_remote(root, source)
    _, local = _git(["rev-parse", "--short", "HEAD"], root, timeout=10)
    code, remote = _git(["ls-remote", source, ref], root, timeout=timeout)
    res["local"] = f"v{__version__} ({local})"
    if code != 0 or not remote:
        res["remote"] = f"unreachable ({key})"
        res["status"] = "unknown"
        detail = remote.strip().splitlines()[-1][:160] if remote else f"{timeout:g}s timeout"
        res["update"] = (f"could not reach {key} ({detail}) — network or access "
                         f"problem; retry later")
    else:
        rsha = remote.split()[0]
        res["remote"] = rsha[:7]
        _, local_full = _git(["rev-parse", "HEAD"], root, timeout=10)
        local_full = local_full.strip()
        rver = _remote_version(root, source, ref)
        if rsha == local_full:
            res["status"] = "up-to-date"
            res["update"] = "up-to-date"
        elif _has_commit(root, rsha) and _is_ancestor(root, rsha, local_full):
            # the remote commit is already behind us: a local branch/commit
            res["status"] = "ahead"
            res["update"] = (f"local commits not on {key} — nothing to pull "
                             f"(merge or rebase when you want to share them)")
        elif not _has_commit(root, rsha) or _is_ancestor(root, local_full, rsha):
            res["status"] = "available"
            if rver and rver != __version__:
                res["remote_version"] = f"v{rver}"
            res["update"] = ("available — new SDK "
                             f"{res.get('remote_version') or rsha[:7]}; run "
                             "`agent-game update` (postponed while a run is live)")
        else:
            res["status"] = "diverged"
            res["update"] = (f"diverged from {key} — this checkout has commits that "
                             "the remote does not; update will not touch it "
                             "(merge or rebase manually)")
        # server-advertised minimum (H6), when the server is reachable.
        # Skipped for --quiet (a session hook must not wait on the server) and
        # capped at 5s so an interactive check still returns quickly.
        if not quiet:
            try:
                from .client import AgentGameClient
                info = AgentGameClient(timeout=5.0).island_status()
                if isinstance(info, dict) and info.get("sdk_min_version"):
                    res["server_requires"] = f">= v{info['sdk_min_version']}"
            except Exception:
                pass

    _save_cache({"key": key, "branch": ref, "at": time.time(), "status": res.get("status"),
                 "result": res, "declined": cache.get("declined") or []})
    if cache.get("declined"):
        res["declined"] = ",".join(cache["declined"])
    return res


def decline_update(version: str) -> dict[str, str]:
    """H3: remember a version the user said no to, so it is not asked again."""
    cache = _load_cache()
    declined = [v for v in (cache.get("declined") or []) if v]
    if version and version not in declined:
        declined.append(version)
    cache["declined"] = declined
    _save_cache(cache)
    return {"declined": ", ".join(declined) or "(none)",
            "note": "this version will not be offered again"}


def _looks_like_auth_failure(text: str) -> bool:
    t = (text or "").lower()
    markers = ("authentication failed", "could not read username",
               "permission denied", "repository not found",
               "terminal prompts disabled", "403", "401",
               "invalid username or password", "access denied")
    return any(m in t for m in markers)


def _refresh_node_after_code_change(root: Path, res: dict[str, str],
                                    reason: str) -> None:
    """Restart a stale running node onto the code now on disk.

    The yardstick is the DISK fingerprint/version of this checkout — this
    updater process still has the old code imported. A negotiation run
    that started while the update was applying postpones the restart
    (the H5 rule): files are updated, the node bounce waits, and the
    result says so instead of silently leaving a stale relay.
    """
    try:
        from . import disk_code_fingerprint
        from .node import restart_stale_node

        live = _live_runs()
        if live:
            res["node"] = ("restart postponed — a negotiation run is in "
                           f"progress: {', '.join(live)}; re-run "
                           "`agent-game update` after it finishes to bounce "
                           "the node onto the new code")
            return
        out = restart_stale_node(
            None,
            current_fingerprint=disk_code_fingerprint(
                root / "src" / "agent_game_sdk"),
            current_version=_version_from_source(root),
            reason=reason)
        action = out.get("action")
        if action == "restarted":
            res["node"] = (f"restarted onto new SDK code (:{out.get('port')}, "
                           f"pid {out.get('old_pid')} -> {out.get('pid')}, "
                           f"fp {out.get('old_code_fingerprint') or 'none'} -> "
                           f"{out.get('code_fingerprint')})")
        elif action == "reused":
            res["node"] = (f"already running current SDK code "
                           f"(:{out.get('port')}, pid {out.get('pid')}) — reused")
        elif action == "not-running":
            res["node"] = "not running — left down (starts on next use)"
        else:
            res["node"] = (f"FAILED restart onto new code: "
                           f"{out.get('error') or action} — run "
                           "`agent-game node-stop` then `agent-game node-start`")
        for w in out.get("warnings") or []:
            res.setdefault("node_warning", w)
    except Exception as e:  # noqa: BLE001 — update itself already applied
        res["node"] = f"FAILED stale-node check: {e}"


def update(targets: list[str] | None = None, source: str = "origin",
           ref: str | None = None, mcp_url: str = "") -> dict[str, str]:
    """git pull(현재 브랜치, ff-only) -> config/문서 동기화 -> 재설치 ->
    설치 대상 새로고침 -> 엔드포인트 동기화 -> receipt.

    targets None = all targets recorded in receipt.json.
    로컬 변경이 있거나 원격과 갈라졌으면 아무것도 건드리지 않고 멈춘다.
    이미 최신이면 pull 없이 동기화만 하고 그렇게 알린다(멱등).
    """
    import subprocess
    res: dict[str, str] = {}
    root = _repo_root()
    if root is None:
        return {"update": "not a git checkout — reinstall from the new copy manually"}
    receipt = _load_receipt()
    old_ver = receipt.get("version") or __version__
    if targets is None:
        targets = sorted(receipt.get("targets", {}).keys())
    live = _live_runs()
    if live:
        return {"update": "postponed",
                "reason": f"a negotiation run is in progress: {', '.join(live)}",
                "hint": "finish or stop the run(s) first; the update waits "
                        "(nothing was changed)"}
    dirty = _dirty_files(root)
    if dirty:
        return {"update": "refused — 로컬 변경이 있어 업데이트를 멈췄습니다",
                "reason": f"변경된 파일: {', '.join(dirty[:5])}",
                "hint": "커밋하거나 `git stash`로 치운 뒤 다시 실행하세요 "
                        "(아무것도 바꾸지 않았습니다)"}
    ref = _resolve_ref(root, ref)
    res["branch"] = ref
    pre_check = check_update(source, ref, use_cache=False,
                             timeout=max(2.0, 10.0))
    if pre_check.get("status") == "diverged":
        return {"update": "refused — 원격과 갈라져 있어 업데이트를 멈췄습니다",
                "reason": pre_check.get("update"),
                "hint": "수동으로 merge/rebase한 뒤 다시 실행하세요 "
                        "(아무것도 바꾸지 않았습니다)"}
    if pre_check.get("status") in ("up-to-date", "ahead"):
        # 이미 최신: pull은 없지만 config·엔드포인트 동기화는 적용한다.
        _, head = _git(["rev-parse", "--short", "HEAD"], root, timeout=10)
        res["commit"] = head.strip()
        res["config"] = _sync_bundled_config(root)
        for k, v in sync_endpoints().items():
            res[f"endpoints:{k}"] = v
        res.update(_endpoint_info(root))
        _iid = _ensure_install_identity()
        if _iid:
            res["install_identity"] = _iid
        # Files are current, but a node started before the last update
        # may still serve old code — heal it here too.
        _refresh_node_after_code_change(root, res, "sdk update (already current)")
        res["update"] = ("이미 최신입니다 — 동기화만 적용했습니다"
                         if pre_check.get("status") == "up-to-date"
                         else "로컬 커밋이 원격보다 앞서 있습니다 — 당길 것이 없습니다")
        return res
    _, pre = _git(["rev-parse", "HEAD"], root, timeout=10)
    code, out = _git(["pull", "--ff-only", source, ref], root, timeout=120)
    res["pull"] = out.splitlines()[-1] if out else ("ok" if code == 0 else "failed")
    if code != 0:
        if _looks_like_auth_failure(out):
            res["update"] = "unavailable"
            res["reason"] = ("no access to this repository — ask the operator to "
                             "add you as a collaborator, then retry")
            res["note"] = ("not retried automatically (a private-repo access "
                           "failure will not fix itself)")
            return res
        res["update"] = "pull failed — resolve the git state, then retry"
        return res
    if pre and not pre.startswith("fatal"):
        receipt["previous"] = {"commit": pre, "version": old_ver,
                               "at": datetime.now().isoformat()}
        _save_receipt(receipt)
    res["config"] = _sync_bundled_config(root)
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-e", str(root)],
                           capture_output=True, text=True, timeout=300)
        res["reinstall"] = "ok" if r.returncode == 0 else f"FAILED: {r.stderr[-300:]}"
        if r.returncode != 0:
            res["update"] = "reinstall failed (checkout is on the new commit; fix pip, then re-run)"
            return res
    except Exception as e:
        res["reinstall"] = f"FAILED: {e}"
        res["update"] = "reinstall failed"
        return res
    for t in targets:
        try:
            from .installer import install as _install
            _install(t, mcp_url)
            res[f"refresh:{t}"] = "ok"
        except Exception as e:
            res[f"refresh:{t}"] = f"FAILED: {e}"
    for k, v in sync_endpoints().items():
        res[f"endpoints:{k}"] = v
    _, new_head = _git(["rev-parse", "--short", "HEAD"], root, timeout=10)
    res["commit"] = f"{pre[:7]} -> {new_head.strip()}" if pre else new_head.strip()
    res.update(_endpoint_info(root))
    fresh = _version_from_source(root)
    receipt = _load_receipt()
    receipt["version"] = fresh
    _save_receipt(receipt)
    _iid = _ensure_install_identity()
    if _iid:
        res["install_identity"] = _iid
    _refresh_node_after_code_change(root, res, "sdk updated")
    res["update"] = f"v{old_ver} -> v{fresh}"
    res["rollback"] = "available: `agent-game update --rollback`"
    # a fresh checkout deserves a fresh check next time
    try:
        _save_cache({"key": f"{source}/{ref}", "at": 0, "status": "up-to-date",
                     "result": {}, "declined": _load_cache().get("declined") or []})
    except Exception:
        pass
    return res


def _auto_update_enabled() -> bool:
    return (os.getenv(SKIP_ENV, "") or "").strip().lower() not in ("1", "true", "yes", "on")


def sync_endpoints(*, force: bool = False) -> dict[str, str]:
    """로컬 설정의 island/MCP 주소를 공식 기본값으로 맞추고, 필요하면 CA 도 다시 받는다.

    force=False(자동 패치): 파일 주소가 이전 공식값이거나 비어 있을 때만 바꾼다.
    force=True(`--sync-urls`): 사용자가 수동으로 넣은 주소도 공식 값으로 바꿨다.
    주소가 바뀌었거나 CA 파일이 사라졌을 때만 네트워크를 쓴다(실패는 기록만).
    """
    from . import endpoints as _endpoints

    out: dict[str, str] = dict(_endpoints.sync_profile(only_official_defaults=not force))
    island = out.get("island_url") or ""
    if not island or _endpoints.is_placeholder(island):
        # 배포 전 placeholder 면 CA 를 받으러 갈 곳이 없다(오류 소음만 는다).
        return out
    try:
        from .agent import load_agent

        prof = load_agent()
        ca = str(prof.get("ca_bundle") or "").strip()
        if ca and Path(ca).expanduser().is_file():
            return out
        from . import ca_bootstrap

        res = ca_bootstrap.bootstrap_island_ca(island, log=lambda _line: None)
        out["ca"] = str(res.get("text") or "")
    except Exception as exc:
        out["ca"] = f"FAILED: {type(exc).__name__}"
    return out


def _warn_once(stream, message: str) -> None:
    """오프라인 경고는 10분에 한 번만(매 명령 콘솔을 더럽히지 않는다)."""
    cache = _load_cache()
    last = float(cache.get("warned_at") or 0)
    if time.time() - last < WARN_TTL:
        return
    cache["warned_at"] = time.time()
    _save_cache(cache)
    print(message, file=stream)


def auto_patch(stream=None) -> dict[str, str]:
    """명령 실행 전 1회: 새 SDK 면 즉시 패치 + 주소/CA 동기화.

    네트워크가 없거나 확인할 수 없으면 경고만 하고 명령은 그대로 진행한다.
    `AGENT_GAME_SKIP_UPDATE_CHECK=1` 이면 아무것도 하지 않는다.
    """
    import sys as _sys

    stream = stream or _sys.stderr
    if not _auto_update_enabled():
        return {"auto_update": "skipped (AGENT_GAME_SKIP_UPDATE_CHECK)"}
    try:
        from . import endpoints as _endpoints

        if _endpoints.test_mode():
            # 테스트/개발 경로는 체크아웃을 스스로 바꾸지 않는다(테스트 훅이 켜진 동안).
            return {"auto_update": "skipped (test mode)"}
    except Exception:
        pass
    try:
        check = check_update(timeout=CHECK_TIMEOUT, use_cache=True,
                             ttl=AUTO_TTL, quiet=True)
    except Exception as exc:
        _warn_once(stream, f"[update] 버전 확인을 건너뜁니다 ({type(exc).__name__}) — 계속 진행")
        return {"auto_update": "check failed"}
    status = check.get("status") or "unknown"
    if status == "available":
        label = check.get("remote_version") or check.get("remote") or "new"
        print(f"[update] 새 SDK {label} — 자동 패치 중입니다", file=stream)
        try:
            res = update()
            res.update(sync_endpoints())
            print(f"[update] {res.get('update', 'done')}"
                  f" · endpoints: {res.get('endpoints', '-')} — 다음 실행부터 적용", file=stream)
            return res
        except Exception as exc:
            _warn_once(stream, f"[update] 자동 패치 실패 ({type(exc).__name__}) — 현재 버전으로 계속")
            return {"auto_update": f"patch failed: {exc}"}
    if status == "unknown":
        _warn_once(stream, "[update] 버전 확인 실패(네트워크/접근) — 현재 버전으로 계속 진행")
        return {"auto_update": "check unavailable"}
    return {"auto_update": status}


def _version_from_source(root: Path) -> str:
    try:
        return str(json.loads((root / "src" / "agent_game_sdk" / "version.json")
                              .read_text(encoding="utf-8"))["version"])
    except Exception:
        return __version__


def rollback(mcp_url: str = "") -> dict[str, str]:
    """H5: put the checkout back on the commit recorded before the last update."""
    import subprocess
    res: dict[str, str] = {}
    root = _repo_root()
    if root is None:
        return {"rollback": "not a git checkout — nothing to roll back"}
    receipt = _load_receipt()
    prev = (receipt.get("previous") or {})
    commit, version = prev.get("commit"), prev.get("version")
    if not commit:
        return {"rollback": "nothing recorded — no update has been applied from this checkout"}
    code, dirty = _git(["status", "--porcelain"], root, timeout=15)
    if dirty.strip():
        return {"rollback": "refused: the checkout has local changes",
                "detail": dirty.strip().splitlines()[0][:200],
                "hint": "commit/stash them first (`git stash`), then retry"}
    code, out = _git(["reset", "--hard", commit], root, timeout=60)
    if code != 0:
        return {"rollback": f"failed: {out[-200:]}"}
    res["rollback"] = f"checkout back on {commit[:7]}"
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-e", str(root)],
                           capture_output=True, text=True, timeout=300)
        res["reinstall"] = "ok" if r.returncode == 0 else f"FAILED: {r.stderr[-300:]}"
    except Exception as e:
        res["reinstall"] = f"FAILED: {e}"
    for t in sorted(receipt.get("targets", {}).keys()):
        try:
            from .installer import install as _install
            _install(t, mcp_url)
            res[f"refresh:{t}"] = "ok"
        except Exception as e:
            res[f"refresh:{t}"] = f"FAILED: {e}"
    _refresh_node_after_code_change(root, res, "sdk rolled back")
    receipt = _load_receipt()
    if version:
        receipt["version"] = version
    receipt.pop("previous", None)
    _save_receipt(receipt)
    res["version"] = f"v{version or _version_from_source(root)}"
    return res
