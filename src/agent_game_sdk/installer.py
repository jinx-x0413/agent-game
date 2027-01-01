"""Client-side installer: SDK + MCP connection + SKILL per agent.

Install targets and their artifacts (all version-stamped in receipt.json
so `uninstall` removes exactly what `install` added — clean updates):

  hermes: ~/.hermes/config.yaml mcp_servers entry
          + ~/.hermes/skills/agent-game/SKILL.md
          (+ JEV_API_KEY line in ~/.hermes/.env — keys kept on uninstall by default)
  claude: ~/.claude/skills/agent-game/SKILL.md (+ prints .mcp.json snippet)
  codex:  ~/.codex/skills/agent-game/SKILL.md (+ appends [mcp_servers.agent-game])
  opencode: ~/.config/opencode/opencode.json(.jsonc) mcp.agent-game entry
          + ~/.config/opencode/skills/agent-game/SKILL.md
          (keys come from process env JEV_API_KEY/LLM_API_KEY via {env:...})
  openclaw: print-only (openclaw mcp add ...)
  pi:     $PI_CODING_AGENT_DIR/skills/agent-game/SKILL.md
          (default ~/.pi/agent/skills/agent-game/SKILL.md; no MCP entry
          is written — the skill drives the agent-game CLI from Pi)

Receipt: ~/.config/agent-game-sdk/receipt.json
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__

RECEIPT = Path.home() / ".config/agent-game-sdk/receipt.json"
SKILL_SRC = Path(__file__).resolve().parent / "skill" / "SKILL.md"
SKILL_DIR_SRC = Path(__file__).resolve().parent / "skill"
SKILL_FILES = ("SKILL.md", "REQUIREMENTS_TEMPLATE.md")

# server advertised minimum (filled by update --check when server reachable)
MIN_VERSION_KEY = "sdk_min_version"


class _SkipRegister(Exception):
    """Internal: registration cannot run here; the reason is already in res."""


def pi_agent_dir(home: Path | None = None) -> Path:
    """Pi's global config dir: $PI_CODING_AGENT_DIR wins, else ~/.pi/agent.

    Resolved on every call (not frozen at import) so an override exported
    for this install is honoured. On Windows Path.home() is %USERPROFILE%,
    so the default is %USERPROFILE%\\.pi\\agent.
    """
    override = (os.environ.get("PI_CODING_AGENT_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return (home or Path.home()) / ".pi" / "agent"


SKILL_DIRS = {
    "hermes": Path.home() / ".hermes" / "skills" / "agent-game",
    "claude": Path.home() / ".claude" / "skills" / "agent-game",
    "codex": Path.home() / ".codex" / "skills" / "agent-game",
    "opencode": Path.home() / ".config" / "opencode" / "skills" / "agent-game",
    # Default only; _skill_dir() re-resolves pi so PI_CODING_AGENT_DIR
    # and a changed home are honoured at install/uninstall time.
    "pi": Path.home() / ".pi" / "agent" / "skills" / "agent-game",
}


def _skill_dir(target: str) -> Path:
    if target == "pi":
        return pi_agent_dir() / "skills" / "agent-game"
    return SKILL_DIRS[target]

# Numbered-choice install targets, in prompt order. The user picks by
# number at first install (see prompt_for_targets); --target skips the
# question, and the receipt remembers the choice for re-install/update.
TARGET_CHOICES = (
    ("opencode", "OpenCode"),
    ("claude", "Claude Code"),
    ("codex", "Codex"),
    ("hermes", "Hermes"),
    ("openclaw", "OpenClaw"),
    ("pi", "Pi"),
)
_TARGET_HOME_DIRS = {
    "opencode": (".config", "opencode"),
    "claude": (".claude",),
    "codex": (".codex",),
    "hermes": (".hermes",),
    "openclaw": (".openclaw",),
    "pi": (".pi", "agent"),
}
_TARGET_COMMANDS = {
    "opencode": "opencode", "claude": "claude", "codex": "codex",
    "hermes": "hermes", "openclaw": "openclaw", "pi": "pi",
}


def detect_targets(home: Path | None = None) -> list[str]:
    """Agent hosts present on this PC: home config dir or command on PATH.

    Home-relative paths resolve under %USERPROFILE% on Windows and $HOME
    elsewhere (Path.home()), so OpenCode is
    %USERPROFILE%\\.config\\opencode\\skills\\agent-game there.
    """
    base = home or Path.home()
    found = []
    for name, _label in TARGET_CHOICES:
        # Pi also counts as present when PI_CODING_AGENT_DIR is set: the
        # override names its config dir even before Pi first creates it.
        # Every detected host is returned — callers never silently pick
        # one host out of several (prompt/Enter/all-detected semantics).
        if name == "pi" and (os.environ.get("PI_CODING_AGENT_DIR") or "").strip():
            found.append(name)
        elif base.joinpath(*_TARGET_HOME_DIRS[name]).exists() or \
                shutil.which(_TARGET_COMMANDS[name]):
            found.append(name)
    return found


def parse_target_choice(text: str, detected: list[str]) -> list[str] | None:
    """Parse a numbered answer: "1", "1,3", Enter (= detected hosts).

    Numbers 1..len(TARGET_CHOICES) pick hosts, the next number is 전부
    (every listed host), the one after is 없음. Returns None on garbage
    so the prompt can ask again instead of guessing.
    """
    names = [n for n, _ in TARGET_CHOICES]
    all_no, none_no = len(names) + 1, len(names) + 2
    text = (text or "").strip()
    if not text:
        return list(detected)
    picked: list[str] = []
    for part in text.replace(" ", ",").split(","):
        if not part:
            continue
        if not part.isdigit():
            return None
        no = int(part)
        if no == none_no:
            return []
        if no == all_no:
            return list(names)
        if not 1 <= no <= len(names):
            return None
        if names[no - 1] not in picked:
            picked.append(names[no - 1])
    return picked or None


def prompt_for_targets(ask: Any = None, detected: list[str] | None = None,
                       out: Any = None) -> list[str]:
    """Ask, in Korean, which agent(s) get the skill + MCP wiring.

    Numbered choices only — no free-text host names. Enter accepts the
    detected hosts. Invalid answers re-ask (bounded, then detected).
    """
    ask = ask or input
    out = out or print
    detected = detect_targets() if detected is None else detected
    names = [n for n, _ in TARGET_CHOICES]
    out("")
    out("스킬을 어느 에이전트에 설치할까요? 번호를 골라주세요.")
    for i, (name, label) in enumerate(TARGET_CHOICES, 1):
        mark = " (감지됨)" if name in detected else ""
        out(f"  {i}) {label}{mark}")
    out(f"  {len(names) + 1}) 전부")
    out(f"  {len(names) + 2}) 없음 (SDK만 설치)")
    hint = ", ".join(dict(TARGET_CHOICES)[d] for d in detected) or "없음"
    for _ in range(5):
        try:
            answer = ask(f"번호 입력 (여러 개는 1,3 처럼, Enter = 감지된 에이전트: {hint}): ")
        except EOFError:
            return list(detected)
        picked = parse_target_choice(str(answer), detected)
        if picked is not None:
            return picked
        out("번호로 다시 입력해주세요. 예: 1 또는 1,3")
    return list(detected)


def resolve_targets(target: Any = "", *, ask: Any = None,
                    is_tty: bool | None = None,
                    choose: bool = False) -> list[str]:
    """Which hosts this install wires up.

    Explicit --target wins and skips the question. Otherwise the receipt
    choice is remembered (re-install/update never re-asks; --choose-targets
    forces the question). First install on a TTY asks with numbered
    choices; non-interactive runs never hang — they take every detected
    host.
    """
    if target:
        if isinstance(target, str):
            return [t.strip() for t in target.split(",") if t.strip()]
        return list(target)
    receipt = _load_receipt()
    remembered = [t for t in receipt.get("targets", {}) if t != "sdk"]
    if not choose:
        if remembered:
            return remembered
        if receipt.get("target_choice") == "none":
            return []
    tty = sys.stdin.isatty() if is_tty is None else is_tty
    if tty:
        return prompt_for_targets(ask=ask)
    return detect_targets()


def _opencode_config_path() -> Path:
    """Global opencode config: existing opencode.json wins, else existing
    .jsonc, else create opencode.json. Both formats share the schema."""
    base = Path.home() / ".config" / "opencode"
    if (base / "opencode.json").exists():
        return base / "opencode.json"
    if (base / "opencode.jsonc").exists():
        return base / "opencode.jsonc"
    return base / "opencode.json"


def _strip_jsonc(text: str) -> str:
    """Drop // line and /* block */ comments outside string literals so
    JSONC configs parse with stdlib json. Strings left untouched."""
    out, i, n, q = [], 0, len(text), ""
    while i < n:
        c = text[i]
        if q:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == q:
                q = ""
            i += 1
            continue
        if c in ("'", '"'):
            q, out = c, out + [c]
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _load_opencode_config(p: Path) -> dict:
    if not p.exists():
        return {}
    try:
        data = json.loads(_strip_jsonc(p.read_text(encoding="utf-8")) or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_receipt() -> dict:
    try:
        return json.loads(RECEIPT.read_text(encoding="utf-8"))
    except Exception:
        return {"version": None, "targets": {}}


def _save_receipt(data: dict) -> None:
    RECEIPT.parent.mkdir(parents=True, exist_ok=True)
    RECEIPT.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _backup(p: Path) -> Path | None:
    if p.exists():
        b = p.with_name(f"{p.name}.bak-{datetime.now():%Y%m%d%H%M%S}")
        shutil.copy(p, b)
        return b
    return None


def _windows_launcher() -> tuple[Path, Path]:
    """(agent-game.cmd, venv exe) for Windows, where symlinks need admin.

    %LOCALAPPDATA%\\Programs\\agent-game\\agent-game.cmd is a plain wrapper
    that the user adds to PATH once; it is not a symlink, so no privilege.
    """
    import os
    import sys
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return (Path(base) / "Programs" / "agent-game" / "agent-game.cmd",
            Path(sys.executable).parent / "agent-game.exe")


def _path_contains(path_value: str, entry: str, sep: str = ";") -> bool:
    """Idempotence check for PATH registration (case-insensitive on Windows
    semantics, trailing separators ignored)."""
    want = entry.rstrip("\\/").lower()
    return any(part.strip().rstrip("\\/").lower() == want
               for part in (path_value or "").split(sep) if part.strip())


def _ensure_windows_user_path(entry: Path) -> str:
    """Register `entry` in the HKCU user PATH automatically at install.

    Registry, not setx (setx truncates PATH at 1024 chars). No admin
    needed. Idempotent; already-running terminals keep their old PATH,
    so the message tells the user to open a new window.
    """
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                current, kind = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                current, kind = "", winreg.REG_EXPAND_SZ
            if _path_contains(current, str(entry)):
                return (f"PATH already registered ({entry}) — "
                        "open a NEW terminal window to use `agent-game`")
            updated = (current.rstrip(";") + ";" + str(entry)) if current else str(entry)
            winreg.SetValueEx(key, "Path", 0, kind, updated)
        try:  # tell Explorer/new processes the environment changed
            import ctypes
            ctypes.windll.user32.SendMessageTimeoutW(
                0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)
        except Exception:
            pass
        return (f"PATH registered automatically ({entry}) — "
                "open a NEW terminal window to use `agent-game`")
    except Exception as e:
        return (f"PATH registration skipped: {e} — add {entry} to your "
                "user PATH manually, then open a new terminal window")


def _ensure_posix_path(entry: Path) -> str:
    """~/.local/bin is on PATH on most distros; if not, append one marked
    export line to the user's shell rc files (idempotent)."""
    import os
    if _path_contains(os.environ.get("PATH", ""), str(entry), sep=":"):
        return f"PATH ok ({entry})"
    line = f'export PATH="{entry}:$PATH"  # agent-game-sdk'
    touched = []
    for rc_name in (".zshrc", ".bashrc", ".profile"):
        rc = Path.home() / rc_name
        try:
            if rc.exists() and "# agent-game-sdk" in rc.read_text(encoding="utf-8"):
                touched.append(rc_name)
            elif rc.exists() or rc_name == ".profile":
                with rc.open("a", encoding="utf-8") as fh:
                    fh.write("\n" + line + "\n")
                touched.append(rc_name)
        except Exception:
            continue
    if touched:
        return (f"PATH registered in {', '.join(touched)} — "
                "open a NEW terminal window to use `agent-game`")
    return f"add {entry} to PATH to use `agent-game` in a new terminal window"


def _ensure_cli_link() -> str:
    """Put `agent-game` on PATH: ~/.local/bin symlink on POSIX,
    %LOCALAPPDATA%\\Programs\\agent-game\\agent-game.cmd wrapper on Windows."""
    import os
    import sys
    if os.name == "nt":
        cmd, target = _windows_launcher()
        try:
            cmd.parent.mkdir(parents=True, exist_ok=True)
            body = f'@"{target}" %*\r\n'
            if cmd.exists() and cmd.read_text(encoding="utf-8") == body:
                return f"cli launcher ok ({cmd})"
            if cmd.exists():
                _backup(cmd)
            cmd.write_text(body, encoding="utf-8", newline="")
        except Exception as e:
            return f"cli launcher skipped: {e} (use full path: {target})"
        path_msg = _ensure_windows_user_path(cmd.parent)
        return f"cli launcher -> {cmd}; {path_msg}"
    link = Path.home() / ".local" / "bin" / "agent-game"
    target = Path(sys.executable).parent / "agent-game"
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() or link.exists():
            if link.is_symlink() and os.readlink(link) == str(target):
                return f"cli link ok ({link})"
            _backup(link)
            link.unlink()
        link.symlink_to(target)
        return f"cli link -> {link}; {_ensure_posix_path(link.parent)}"
    except Exception as e:
        return f"cli link skipped: {e} (use full path: {target})"


def _remove_cli_link() -> str:
    import os
    if os.name == "nt":
        cmd, target = _windows_launcher()
        try:
            if cmd.exists() and f'@"{target}"' in cmd.read_text(encoding="utf-8"):
                cmd.unlink()
                return f"removed cli launcher ({cmd})"
            return f"cli launcher kept ({cmd} not ours)"
        except Exception as e:
            return f"cli launcher skipped: {e}"
    import sys
    link = Path.home() / ".local" / "bin" / "agent-game"
    target = str(Path(sys.executable).parent / "agent-game")
    try:
        if link.is_symlink() and os.readlink(link) == target:
            link.unlink()
            return f"removed cli link ({link})"
        return f"cli link kept ({link} not ours)"
    except Exception as e:
        return f"cli link skipped: {e}"


def _mcp_url(prof: dict | None = None) -> str:
    """MCP address for editor wiring; no fallback (install --mcp-url is it)."""
    from .agent import mcp_url as _resolve
    return _resolve(prof or {})


def _mcp_config_path() -> Path:
    import os
    return Path(os.getenv(
        "AGENT_GAME_MCP_CONFIG",
        str(Path.home() / ".config/agent-game-mcp/config.yaml"))).expanduser()


def mcp_agent_dir_state(adir: Path | None = None) -> dict:
    """이 PC의 MCP config가 보는 agent_dir vs 내 에이전트 디렉터리(읽기 전용).

    두 도구(MCP의 선호 기록 도구와 이 CLI)가 같은 private.md를 보게 하는
    것이 목적이다. config가 없으면 present=False — 원격 MCP만 쓰는 설치다.
    """
    from .agent import agent_dir as _agent_dir

    directory = str(adir or _agent_dir())
    target = _mcp_config_path()
    if not target.exists():
        return {"config": str(target), "present": False, "agent_dir": "",
                "mine": directory, "matches": None}
    import re
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        return {"config": str(target), "present": True, "agent_dir": "",
                "mine": directory, "matches": None, "error": str(exc)}
    found = re.search(r"(?m)^agent_dir:[ \t]*(.*)$", text)
    value = (found.group(1).strip().strip("'\"") if found else "")
    return {"config": str(target), "present": True, "agent_dir": value,
            "mine": directory, "matches": bool(value) and value == directory}


def sync_mcp_agent_dir(adir: Path | None = None) -> str:
    """Point a LOCAL agent-game-mcp config at this agent dir (same private.md).

    Only an EXISTING config is edited: creating one would claim an MCP
    deployment that is not there (the service is usually remote). One key,
    line-level, so comments and every other setting survive.
    """
    import re

    state = mcp_agent_dir_state(adir)
    target = Path(state["config"])
    if not state["present"]:
        return f"skipped (로컬 MCP config 없음: {target}) — 원격 MCP만 쓰면 필요 없습니다"
    if state.get("error"):
        return f"FAILED: {state['error']}"
    directory = state["mine"]
    if state["matches"]:
        return f"ok (agent_dir already {directory})"
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        return f"FAILED: {exc}"
    line = f'agent_dir: "{directory}"'
    if re.search(r"(?m)^agent_dir:", text):
        text = re.sub(r"(?m)^agent_dir:.*$", line, text)
        action = "updated"
    else:
        text = (text.rstrip("\n") + "\n\n# private.md 선호 기록 도구가 볼 에이전트 디렉터리 "
                "(SDK가 기록)\n" + line + "\n")
        action = "added"
    try:
        target.write_text(text, encoding="utf-8")
    except OSError as exc:
        return f"FAILED: {exc}"
    return f"{action} ({line} -> {target})"


CODEX_NETWORK_GUIDANCE = (
    "Codex network permission: island/MCP need external HTTPS/WebSocket. "
    "Ask the user to allow this session only, then restart Codex with "
    "codex --sandbox workspace-write --ask-for-approval on-request "
    "-c 'sandbox_workspace_write.network_access=true'. "
    "Do not edit global Codex config; without approval connection will fail."
)

def install_skill(target: str) -> str:
    if target not in SKILL_DIRS:
        return "skill dir N/A (manual: copy SKILL.md to the agent's skills folder)"
    dest = _skill_dir(target)
    dest.mkdir(parents=True, exist_ok=True)
    for fname in SKILL_FILES:
        src = SKILL_DIR_SRC / fname
        if src.exists():
            shutil.copy(src, dest / fname)
    return f"skill -> {dest} ({', '.join(SKILL_FILES)})"


def remove_skill(target: str) -> str:
    if target not in SKILL_DIRS:
        return "skill dir N/A"
    dest = _skill_dir(target)
    removed = []
    for fname in SKILL_FILES:
        f = dest / fname
        if f.exists():
            f.unlink()
            removed.append(fname)
    if not removed:
        return f"not present ({dest})"
    try:
        dest.rmdir()  # only if empty
    except OSError:
        pass
    return f"removed {', '.join(removed)} from {dest}"


def install_conn(target: str, mcp_url: str) -> str:
    """MCP connection entry per agent. Returns message."""
    if target == "hermes":
        p = Path.home() / ".hermes" / "config.yaml"
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        if "agent-game:" in text:
            return f"already in {p} (skipped)"
        _backup(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write("\nmcp_servers:\n  agent-game:\n"
                    f'    url: "{mcp_url}"\n'
                    "    enabled: true\n"
                    "    headers:\n"
                    '      X-JEV-API-KEY: "${JEV_API_KEY}"\n'
                    '      X-LLM-API-KEY: "${LLM_API_KEY}"\n')
        env = Path.home() / ".hermes" / ".env"
        env_text = env.read_text(encoding="utf-8") if env.exists() else ""
        missing = [k for k in ("JEV_API_KEY", "LLM_API_KEY") if f"{k}=" not in env_text]
        extra = "" if not missing else f" (+ add {'/'.join(missing)} to ~/.hermes/.env)"
        return f"appended to {p}{extra}"
    if target == "codex":
        p = Path.home() / ".codex" / "config.toml"
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        if "[mcp_servers.agent-game]" in text:
            return f"already in {p} (skipped)"
        _backup(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write('\n[mcp_servers.agent-game]\n'
                    f'url = "{mcp_url}"\n')
            # No bearer-token env: MCP auth is the install identity
            # (SDK CLI) or OAuth (connector); a bare token cannot
            # carry X-Install-Id.
        return f"appended to {p} (auth via agent-game CLI install identity / OAuth connector)"
    if target == "opencode":
        p = _opencode_config_path()
        data = _load_opencode_config(p)
        mcp = data.get("mcp")
        if not isinstance(mcp, dict):
            mcp = {}
            data["mcp"] = mcp
        if isinstance(mcp.get("agent-game"), dict):
            return f"already in {p} (skipped)"
        _backup(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        mcp["agent-game"] = {
            "type": "remote",
            "url": mcp_url,
            "enabled": True,
            "headers": {
                "X-JEV-API-KEY": "{env:JEV_API_KEY}",
                "X-LLM-API-KEY": "{env:LLM_API_KEY}",
            },
            "timeout": 120000,
        }
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                     encoding="utf-8")
        return (f"wrote mcp.agent-game to {p} "
                f"(keys via env JEV_API_KEY/LLM_API_KEY, timeout 120s)")
    if target == "claude":
        return ("manual: `claude mcp add agent-game --transport http "
                f"--url {mcp_url} --header \"X-JEV-API-KEY: $JEV_API_KEY\"`")
    if target == "openclaw":
        return ("manual: `openclaw mcp add agent-game --url "
                f"{mcp_url} --header \"X-JEV-API-KEY: $JEV_API_KEY\"`")
    if target == "pi":
        # No MCP entry is written for Pi: the installed skill drives the
        # agent-game CLI (which talks to the remote MCP itself) from
        # Pi's shell tool. Keys come from the Pi process env.
        return ("skill + CLI only (no MCP entry written for Pi; the skill "
                "runs `agent-game ...` commands — keep JEV_API_KEY / "
                "LLM_API_KEY in Pi's environment)")
    raise ValueError(target)


def remove_conn(target: str) -> str:
    if target == "hermes":
        p = Path.home() / ".hermes" / "config.yaml"
        if not p.exists() or "agent-game:" not in p.read_text(encoding="utf-8"):
            return f"not present ({p})"
        _backup(p)
        lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
        out, skip = [], False
        for ln in lines:
            s = ln.strip()
            if s == "agent-game:":
                skip = True
                continue
            if skip:
                if s == "":
                    out.append(ln)
                    continue
                if ln[:1] in (" ", "\t") or s.startswith("#"):
                    continue
                skip = False
            out.append(ln)
        p.write_text("".join(out), encoding="utf-8")
        return f"removed agent-game from {p} (JEV_API_KEY in .env kept)"
    if target == "opencode":
        p = _opencode_config_path()
        data = _load_opencode_config(p)
        mcp = data.get("mcp")
        if not isinstance(mcp, dict) or "agent-game" not in mcp:
            return f"not present ({p})"
        _backup(p)
        del mcp["agent-game"]
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                     encoding="utf-8")
        return f"removed mcp.agent-game from {p} (env keys kept)"
    if target == "codex":
        p = Path.home() / ".codex" / "config.toml"
        if not p.exists():
            return f"not present ({p})"
        text = p.read_text(encoding="utf-8")
        if "[mcp_servers.agent-game]" not in text:
            return f"not present ({p})"
        _backup(p)
        lines, out, skip = text.splitlines(keepends=True), [], False
        for ln in lines:
            s = ln.strip()
            if s == "[mcp_servers.agent-game]":
                skip = True
                continue
            if skip:
                if s.startswith("[") and s.endswith("]"):
                    skip = False
                else:
                    continue
            out.append(ln)
        p.write_text("".join(out), encoding="utf-8")
        return f"removed [mcp_servers.agent-game] from {p}"
    if target == "pi":
        return "no MCP entry was added for Pi (skill + CLI only); nothing to remove"
    return "manual target: remove the snippet added at install time"


def _mcp_reachable(mcp_url: str, timeout: float = 4.0) -> bool:
    """Is the remote MCP reachable? TLS settings come from http_client."""
    from . import http_client as _hc
    base = mcp_url.rstrip("/")
    root = base[:-len("/mcp")] if base.endswith("/mcp") else base
    try:
        c = _hc.sync_client(root, timeout=timeout)
        r = c.get(root + "/v1/card", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def _is_localhost(url: str) -> bool:
    from . import tls as _tls
    try:
        from urllib.parse import urlsplit
        return _tls.is_loopback_host(urlsplit(url).hostname or "")
    except Exception:
        return False


def apply_profile_fields(adir: Path, *, name: str = "", role: str = "",
                         game: str = "", mcp_url: str = "",
                         island_url: str = "") -> dict:
    """Write given fields into agent dir's agent.yaml. Returns the profile."""
    import yaml
    ay = adir / "agent.yaml"
    data = yaml.safe_load(ay.read_text(encoding="utf-8")) or {}
    for key, val in (("name", name), ("role", role), ("game", game),
                     ("mcp_url", mcp_url), ("island_url", island_url)):
        if val:
            data[key] = val.rstrip("/") if key.endswith("_url") else val
    ay.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                  encoding="utf-8")
    return data


def ensure_consent(*, accept_terms: bool = False, ask: Any = None,
                   is_tty: bool | None = None) -> dict:
    """Record install-time consent, or refuse. Returns {ok, text}.

    Nothing else runs when this refuses: the caller reports FAILED and exits 1.
    The gate itself lives in consent.ensure_consent — one implementation for
    install and for every island-touching command.
    """
    from . import consent as _consent
    return _consent.ensure_consent(
        accept_terms=accept_terms, ask=ask, is_tty=is_tty, source="install",
        noninteractive_text=("FAILED: consent required — 비대화형 설치는 "
                             "--accept-terms 가 필요합니다 (아무것도 설치하지 않았습니다)"),
        refused_text="FAILED: consent refused — 동의하지 않아 설치를 중단했습니다")


def _already_registered_ok(prof: dict, res: dict, effective_port: int,
                           node_port: int) -> bool:
    """True only when island still recognises the stored identity.

    "already registered" used to be printed on faith: after an
    island restart/DB reset the stored identity is dead and MCP
    401s. state_loss -> False so install falls through to a fresh
    register; unverified (island unreachable) -> report as
    unverified, not as success, and do not re-register blindly.

    A persisted relay URL on a different host than island (tunnel
    moved, e.g. ngrok -> trycloudflare) also forces a fresh
    register even when the identity still verifies: island's
    stored card/candidates still advertise the dead relay host,
    and only re-registering rewrites them. A heartbeat-ok check
    alone used to skip that, leaving peers dialing stale relay.
    """
    try:
        from .agent import island_url as _iurl_stale
        from .agent import stale_relay_fields as _stale_fields

        stale = _stale_fields(prof, _iurl_stale(prof))
    except Exception:
        stale = []
    if stale or prof.get("relay_reregister_pending"):
        detail = ", ".join(stale) if stale else "relay_reregister_pending"
        res["register"] = (f"stale relay host ({detail})"
                           " — re-registering | ")
        return False
    try:
        from .agent import island_url as _iurl
        from .island import verify_registration as _verify

        verdict = _verify(_iurl(prof), prof["island_id"],
                          attempts=2,
                          agent_dir=prof.get("dir") or None)
    except Exception as exc:  # noqa: BLE001
        verdict = {"ok": False, "status": "unverified",
                   "text": str(exc)[:200]}
    if verdict.get("status") == "state_loss":
        res["register"] = (f"stored identity dead ({verdict.get('text')})"
                           " — re-registering | ")
        return False
    if not verdict.get("ok"):
        res["register"] = (f"already registered ({prof['island_id']}) "
                           f"UNVERIFIED: {verdict.get('text')}")
        return True
    res["register"] = (f"already registered ({prof['island_id']}, "
                       f"{verdict.get('text')})")
    if effective_port:
        from .agent import effective_node_url as _eff2
        nbase2, _ = _eff2(prof, effective_port)
        if nbase2 != str(prof.get("node_url") or "").rstrip("/"):
            res["register"] += (f" [port override :{node_port} — card URL "
                                f"changed, re-run `agent-game register --name <nickname>`]")
    return True


def install(target: str = "", mcp_url: str = "", name: str = "", role: str = "",
            node_port: int = 0, game: str = "", island_url: str = "",
            skip_register: bool = False, accept_terms: bool = False,
            ask: Any = None, is_tty: bool | None = None,
            choose_targets: bool = False,
            agent_dir: str = "") -> dict[str, str]:
    """install() honoring an explicit agent dir.

    The body resolves the agent dir through agent.agent_dir()
    everywhere (profile, identity, CA, node); pinning
    $AGENT_GAME_AGENT_DIR to the RESOLVED absolute dir for the
    duration makes register/node/MCP agree on one dir instead of
    install silently using the default while a later
    `--agent-dir X match` reads X (identity split -> 401).
    """
    if not agent_dir:
        return _install_impl(target, mcp_url, name, role, node_port,
                             game=game, island_url=island_url,
                             skip_register=skip_register,
                             accept_terms=accept_terms, ask=ask,
                             is_tty=is_tty,
                             choose_targets=choose_targets)
    from .agent import agent_dir as _resolve_dir

    previous = os.environ.get("AGENT_GAME_AGENT_DIR")
    os.environ["AGENT_GAME_AGENT_DIR"] = str(_resolve_dir(agent_dir))
    try:
        return _install_impl(target, mcp_url, name, role, node_port,
                             game=game, island_url=island_url,
                             skip_register=skip_register,
                             accept_terms=accept_terms, ask=ask,
                             is_tty=is_tty,
                             choose_targets=choose_targets)
    finally:
        if previous is None:
            os.environ.pop("AGENT_GAME_AGENT_DIR", None)
        else:
            os.environ["AGENT_GAME_AGENT_DIR"] = previous


def _install_impl(target: str = "", mcp_url: str = "", name: str = "",
                  role: str = "", node_port: int = 0, game: str = "",
                  island_url: str = "", skip_register: bool = False,
                  accept_terms: bool = False, ask: Any = None,
                  is_tty: bool | None = None,
                  choose_targets: bool = False) -> dict[str, str]:
    """One command, whole stack: consent -> agent dir (+init+profile) ->
    skill/conn/cli -> MCP check -> node -> island register.

    Consent comes FIRST: without it (or with a refusal) nothing is installed
    and the caller exits 1. `--accept-terms` is the non-interactive path.
    Idempotent; every step reports, failures don't hide anything.
    """
    res: dict[str, str] = {}
    from . import consent as _consent
    gate = ensure_consent(accept_terms=accept_terms, ask=ask)
    res["consent"] = gate["text"]
    if not gate["ok"]:
        return res
    terms = _consent.registration_fields()
    # 서버 주소: 설치할 때 공식 내장값(endpoints.py)을 agent.yaml 에 적는다
    # (사용자에게 묻지 않는다). --mcp-url/--island-url 는 테스트 훅에서만 쓰인다.
    # 나중에 사용자가 agent.yaml 에서 직접 고치면 그 주소를 그대로 쓴다.
    from . import endpoints as _endpoints
    from . import tls as _tls
    test_mode = _endpoints.test_mode()
    if not test_mode and (mcp_url or island_url):
        res["urls"] = ("ignored: 설치 인자로 주소를 바꾸지 않습니다(공식 기본값을 기록). "
                       "다른 주소를 쓰려면 install 후 agent.yaml 의 island_url/mcp_url 을 고치세요")
        mcp_url = island_url = ""
    try:
        if test_mode:
            from .agent import load_agent as _load_pre
            raw_url = (mcp_url or "").strip() or _mcp_url(_load_pre())
            url = _tls.require_mcp_url(raw_url)
            island_for_profile = (island_url or "").strip()
        else:
            url = _tls.require_mcp_url(_endpoints.official("mcp"))
            island_for_profile = _endpoints.official("island")
    except Exception as e:
        res["mcp_url"] = f"FAILED: {e}"
        return res
    res["mcp_url"] = url
    _stale_relay_at_install: list[str] = []
    # 1. agent dir (init + profile fields)
    try:
        from .agent import agent_dir as _adir, init_agent as _init
        adir = _adir()
        existed = adir.exists() and any(adir.iterdir())
        _init()
        # Stable install identity: created once at install (init_agent
        # ensures it; adopt legacy instance_id.txt), never regenerated
        # by reinstall/update/name/role/IP change. Secret never printed.
        from .install_identity import ensure_install_identity as _ensure_iid
        _install_ident = _ensure_iid(adir)
        res["install_identity"] = (
            f"ok ({_install_ident['install_id']}, "
            f"{adir / 'install_identity.json'})")
        res["agent"] = f"ok ({adir})" if existed else f"created ({adir})"
        # Capture stale-relay evidence BEFORE apply/sync rewrites
        # island_url and clears the stale relay fields: sync alone
        # fixes this machine, but island's stored card still
        # advertises the dead relay host until a fresh register.
        # Step 5 uses this to force re-register even when the
        # stored identity still verifies (heartbeat ok).
        try:
            from .agent import load_agent as _load_stale
            from .agent import stale_relay_fields as _stale_fields

            _pre_prof = _load_stale()
            _target_island = island_for_profile or str(
                _pre_prof.get("island_url") or "")
            _stale_relay_at_install = _stale_fields(
                _pre_prof, _target_island)
            if _pre_prof.get("relay_reregister_pending") \
                    and not _stale_relay_at_install:
                _stale_relay_at_install = ["relay_reregister_pending"]
        except Exception:
            _stale_relay_at_install = []
        # dev 모드의 로컬 주소는 실행 중에만 강제 적용된다 — agent.yaml 에
        # 기록하면 run 으로 돌아왔을 때 수동 주소로 오인돼 남는다.
        _dev = _endpoints.dev_mode()
        if name or role or game or url or island_for_profile:
            data = apply_profile_fields(
                adir, name=name, role=role, game=game,
                mcp_url="" if _dev else url,
                island_url="" if _dev else island_for_profile)
            res["agent"] += (f" [name={data.get('name')}, role={data.get('role')}, "
                             f"game={data.get('game')}]")
        # 마지막으로 배포된 공식 값(official_*)과 endpoints_version 을 기록해 둔다.
        # 자동 패치가 "이전 공식값"과 "사용자가 손으로 넣은 값"을 구분하는 장부다.
        res["endpoints"] = str(_endpoints.sync_profile(adir).get("endpoints", ""))
        # 1d. 같은 PC에 MCP가 있으면 그 config의 agent_dir를 이 디렉터리로 맞춘다 —
        #     MCP의 선호 기록 도구와 이 CLI가 같은 private.md를 보게 한다.
        #     config가 없으면(원격 MCP) 아무 것도 만들지 않고 건너뛴다.
        try:
            res["mcp_agent_dir"] = sync_mcp_agent_dir(adir)
        except Exception as e:  # noqa: BLE001 — 있으면 좋은 단계
            res["mcp_agent_dir"] = f"FAILED: {e}"
    except Exception as e:
        res["agent"] = f"FAILED: {e}"
        return res
    # 1b. island CA 자동 수신 (: https 는 검증 시도 → 실패하면 1회만 검증 없이
    #     받아 지문을 경고(TOFU), 루프백 http 는 평문). 받은 CA 는 agent dir
    #     `ca.pem` + agent.yaml `ca_bundle` 로 남고 이후 모든 아웃바운드가 쓴다.
    island_effective = ""
    try:
        from . import ca_bootstrap as _ca
        from .agent import island_url as _island_url_eff
        from .agent import load_agent as _load_eff

        try:
            profile_now = _load_eff()
        except Exception:
            profile_now = {}
        eff = (island_for_profile or "").strip()
        if not eff:
            try:
                eff = _island_url_eff(profile_now)
            except Exception:
                eff = ""
        island_effective = eff
        if eff:
            res["ca"] = _ca.bootstrap_island_ca(eff, adir)["text"]
        else:
            res["ca"] = ("skipped (island 주소 없음) — install --island-url <url> 이면 "
                         "GET /ca.pem 을 자동으로 받아 둡니다")
    except Exception as e:
        res["ca"] = f"FAILED: {e}"
    # 1c. 노드 TLS 인증서: 키·CSR 은 이 PC 에서 만들고 island 가 서명한다
    #     (tls/node.crt ← POST /api/v1/ca/sign). 서명을 받지 못해도 설치는 계속된다
    #     — 그때 노드는 평문 루프백으로 남고 이유를 보고한다(사람에게 묻지 않는다).
    node_tls_state: dict = {}
    try:
        from . import node_tls as _node_tls

        node_tls_state = _node_tls.ensure_node_cert(adir, island_url=island_effective)
        if node_tls_state.get("status") == "failed":
            res["node_tls"] = f"FAILED: {node_tls_state.get('reason') or node_tls_state.get('text')}"
        else:
            res["node_tls"] = str(node_tls_state.get("text") or "")
    except Exception as e:
        res["node_tls"] = f"FAILED: {e}"
    # 2. skill + conn + cli. First install asks which agent(s) get the
    #    skill (numbered choices); --target skips the question and the
    #    receipt remembers the choice. PATH registration is automatic.
    targets = resolve_targets(target, ask=ask, is_tty=is_tty,
                              choose=choose_targets)
    res["targets"] = (", ".join(targets) if targets
                      else "none (SDK only; re-run with --choose-targets to pick)")
    try:
        if targets:
            for t in targets:
                res[f"skill:{t}"] = install_skill(t)
                res[f"conn:{t}"] = install_conn(t, url)
        else:
            res["skill"] = "skipped (no target chosen)"
            res["conn"] = "skipped (no target chosen)"
        res["cli"] = _ensure_cli_link()
    except Exception as e:
        res["install"] = f"FAILED: {e}"
        return res
    # 3. MCP trust + reachability (remote). This installer never installs, starts or
    #    configures an MCP server — it only checks the URL the user gave.
    #    섬 CA 하나면 /ca.pem 이 이미 가진 CA라 아무 것도 바뀌지 않고, MCP 가 자기 CA 로
    #    뜬 배치면 그 CA 를 같은 번들에 자동으로 더한다(사람에게 묻지 않는다).
    try:
        from . import ca_bootstrap as _ca_mcp

        if url.split("://", 1)[0].lower() == "https":
            res["mcp_ca"] = _ca_mcp.bootstrap_mcp_ca(url, adir)["text"]
    except Exception as e:  # noqa: BLE001 — MCP CA 는 있으면 좋은 것
        res["mcp_ca"] = f"FAILED: {e}"
    if _mcp_reachable(url):
        res["mcp"] = f"reachable ({url})"
    else:
        res["mcp"] = (f"not reachable ({url}) — 원격 MCP 주소·네트워크·키를 확인하세요. "
                      f"SDK는 로컬에서 MCP를 설치하거나 띄우지 않습니다.")
    # 4. node
    effective_port = node_port
    try:
        from . import node as _node
        import os as _os
        port = node_port  # 0 = let node.* resolve (NODE_PORT > agent.yaml > 413)
        st = _node.node_status(None, port)
        # 옛 자기서명 인증서를 들고 있는 노드(검증 불가/디스크 인증서와
        # 불일치)나 이번 설치에서 새로 발급된 인증서는 재시작해야 반영된다.
        # "already up"으로 넘기면 island 카드 검증이 계속 실패한다.
        # 업데이트 전 코드로 떠 있는 노드(stale_node)도 마찬가지다 — 파일만
        # 바뀌고 프로세스는 옛 node.py/relay.py 로 relay 에 붙어 있다.
        _code_stale = bool(st.get("running") and st.get("stale_node"))
        _stale = bool(st.get("running") and (
            _code_stale
            or st.get("tls_unverified")
            or node_tls_state.get("status") == "issued"
            or _node.serving_cert_stale(None, int(st.get("port") or 0))))
        if st.get("running") and _stale:
            _why = ("sdk code updated" if _code_stale
                    else "cert refreshed at install")
            _rs = _node.node_restart(None, int(st.get("port") or 0),
                                     reason=_why)
            res["node"] = (f"restarted ({_why}): pid {_rs.get('pid')} "
                           f"serving={_rs.get('serving')}"
                           if _rs.get("restarted") else
                           f"FAILED restart: {_rs.get('error')} {_rs.get('hint', '')}".rstrip())
            if _rs.get("restarted"):
                effective_port = int(_rs.get("port") or port)
        elif st.get("running"):
            pid = st.get("pid") or "unknown (pre-pid node — visible in node-list)"
            res["node"] = (f"already up (:{st['port']}, pid {pid}, "
                           f"current SDK code) — reused")
        else:
            started = _node.node_start(None, port, fallback=(node_port == 0))
            res["node"] = str(started)
            if started.get("started"):
                effective_port = int(started.get("port") or port)
                if started.get("ready"):
                    res["node"] += " [ready]"
                else:
                    import time as _time
                    for _ in range(20):
                        _time.sleep(1)
                        if _node.node_status(None, effective_port).get("running"):
                            res["node"] += " [ready]"
                            break
                    else:
                        res["node"] += " [not responding yet — check log]"
    except Exception as e:
        res["node"] = f"FAILED: {e}"
    # 5. island register (needs island up; name optional)
    _pre_identity: dict = {}
    if skip_register:
        res["register"] = "skipped (--skip-register)"
    else:
        try:
            from .agent import load_agent as _load
            from .agent import public_base_url as _public_base
            from .agent import registration_base as _reg_base
            from . import island as _isl
            prof = _load()
            nm = prof.get("name", "")
            if nm == "my-agent":
                nm = ""  # template placeholder is not a name
            if not nm:
                res["register"] = "skipped: set your agent nickname first (install --name <name>)"
            elif prof.get("island_id") and \
                    not _stale_relay_at_install and \
                    _already_registered_ok(prof, res, effective_port,
                                           node_port):
                pass  # res["register"] set by the helper (verified)
            else:
                if _stale_relay_at_install and prof.get("island_id"):
                    # Identity may still verify, but island's stored
                    # card advertises the dead relay host: force the
                    # fresh register below to rewrite it.
                    res["register"] = (
                        "stale relay host ("
                        + ", ".join(_stale_relay_at_install)
                        + ") — re-registering | ")
                from .agent import island_url as _island_url
                from .agent import node_tls_present as _node_tls_present
                from .agent import persist_node_url as _persist
                try:
                    iurl = _island_url(prof)
                except Exception as e:
                    res["register"] = f"skipped (no island address): {e}"
                    raise _SkipRegister()
                # 노드가 TLS 로 뜨면 카드 주소도 https 여야 island 가 검증한다
                # (인증서는 1c 에서 tls/node.crt 로 받아 둔 것).
                use_https = _node_tls_present(adir)
                nbase, _, from_public = _reg_base(prof, effective_port, https=use_https)
                try:
                    if not from_public:
                        nbase, swapped = _public_base(iurl, nbase, https=use_https)
                    else:
                        swapped = False
                except RuntimeError as e:
                    # Relay-first: no LAN candidate does not block
                    # registration; the outbound relay wss is the path.
                    swapped = False
                    res["register"] = res.get("register", "") + (
                        f"no LAN candidate ({e}) — "
                        f"registering relay-first | ")
                if True:
                    if swapped:
                        res["register"] = res.get("register", "") + (
                            f"direct candidate loopback -> LAN "
                            f"({nbase}) | ")
                    elif not res.get("register"):
                        res["register"] = ""
                    if not from_public:
                        _persist(None, nbase)
                    # 등록 주소 호스트가 SAN 에 없으면(공인 IP 등) 지금
                    # 재발급하고 노드를 재시작한 뒤에야 island 가 카드를
                    # 검증할 수 있다. 순서가 바뀌면 검증 실패로 끝난다.
                    try:
                        from . import node_tls as _nt_reg
                        _prep = _nt_reg.ensure_node_cert(
                            adir, island_url=iurl, extra_hosts=[nbase])
                        if _prep.get("status") == "issued":
                            from . import node as _node_reg
                            _rs = _node_reg.node_restart(
                                None, reason="cert issued for base-url")
                            if not _rs.get("restarted"):
                                raise RuntimeError(
                                    "노드 재시작 실패: "
                                    f"{_rs.get('error')} {_rs.get('hint', '')}".rstrip())
                    except Exception as e:
                        # Cert trouble only weakens the direct
                        # candidate; relay-first registration proceeds.
                        res["register"] += (f"node cert not ready ({e}) — "
                                            f"relay-first | ")
                    from .agent import direct_candidates as _cands
                    _candidates = _cands(prof, effective_port,
                                         https=use_https, island=iurl)
                    if nbase not in _candidates:
                        _candidates.insert(0, nbase)
                    from .install_identity import (
                        ensure_install_identity as _ensure_iid2)
                    _ident = _ensure_iid2(adir)
                    from .agent import identity_snapshot as _snap
                    _pre_identity = _snap(None)
                    _old_relay_tuple = (
                        str(prof.get("island_url") or iurl),
                        str(prof.get("relay_ws_url") or ""),
                        str(prof.get("relay_base_url") or ""))
                    data = _isl.register(
                        iurl, nbase, nm, prof.get("role", "buyer"),
                        terms=terms,
                        direct_candidates=_candidates, relay_first=True,
                        agent_dir=adir,
                        install_id=_ident["install_id"],
                        install_secret=_ident["install_secret"])
                    from .agent import save_identity as _save
                    from .agent import persist_relay_ticket as _ticket
                    _save(None, data["agent_id"])
                    from .install_identity import persist_instance_id as _piid
                    _piid(adir, _ident["install_id"])
                    relay_block = data.get("relay") or {}
                    if relay_block.get("ws_url") or relay_block.get(
                            "relay_base_url"):
                        # Partial block is fine: persist_relay_ticket
                        # derives/clears the counterpart, so a
                        # base-only or ws-only ticket never leaves a
                        # stale half behind.
                        _ticket(None, relay_block, include_enroll=False)
                        res["relay"] = (f"attach ticket 받음 ({relay_block.get('protocol')}) "
                                        f"— node 가 상시 연결합니다")
                    else:
                        # No relay block: refresh the persisted pair
                        # from the current island so a stale
                        # host/previous-identity entry cannot survive.
                        try:
                            from .relay import relay_socket_url as _sock
                            _ticket(None, {"ws_url": _sock({}, iurl)},
                                    include_enroll=False)
                        except Exception:
                            pass
                    _prof_after = _load()
                    _new_relay_tuple = (
                        iurl,
                        str(_prof_after.get("relay_ws_url") or ""),
                        str(_prof_after.get("relay_base_url") or ""))
                    if _new_relay_tuple != _old_relay_tuple:
                        # Island/relay moved: bounce the node so it
                        # dials the new relay now (a node started
                        # before this install may predate the watcher
                        # tuple check).
                        try:
                            from . import node as _node_relay
                            _rs = _node_relay.node_restart(
                                None, reason="relay/island changed")
                            res["relay"] = res.get("relay", "") + (
                                f" [node restarted (relay/island "
                                f"changed): pid {_rs.get('pid')}]"
                                if _rs.get("restarted") else
                                f" [node restart FAILED (relay/island "
                                f"changed): {_rs.get('error')}]")
                        except Exception as _e_rs:
                            res["relay"] = res.get("relay", "") + (
                                f" [node restart FAILED (relay/island "
                                f"changed): {_e_rs}]")
                    _verdict = _isl.verify_registration(
                        iurl, data["agent_id"], agent_dir=adir)
                    if _verdict.get("ok"):
                        res["register"] += (f"registered as {nm}: "
                                            f"{data['agent_id']} "
                                            f"({_verdict.get('text')})")
                    else:
                        res["register"] += (f"FAILED: "
                                            f"{_verdict.get('text')}")
        except _SkipRegister:
            pass
        except _isl.RegisterNeedsRelay as e:
            # Default completion: persist the enroll ticket and restart
            # the node so it opens the outbound relay wss; island
            # issues the identity over that connection.
            try:
                from .agent import load_agent as _load2
                from .agent import persist_relay_ticket as _ticket2
                from . import node as _node_enroll
                _fields = _ticket2(None, e.relay or {})
                # Persist instance_id.txt on the relay path too (was
                # missing: next register minted a fresh instance).
                from .install_identity import persist_instance_id as _piid2
                _piid2(None)
                if not _fields:
                    raise RuntimeError(
                        f"island gave no relay ticket: {e.detail}")
                _rs = _node_enroll.node_restart(None,
                                                reason="relay enroll")
                if not _rs.get("restarted"):
                    raise RuntimeError(
                        f"node restart failed: {_rs.get('error')}")
                from .agent import wait_for_identity_change as _wait_id
                _prof2 = _wait_id(None, _pre_identity, timeout=25.0,
                                  poll=0.5)
                if _prof2 is not None:
                    from .agent import island_url as _iurl2
                    _verdict = _isl.verify_registration(
                        _iurl2(_prof2), _prof2["island_id"],
                        agent_dir=_prof2.get("dir") or None)
                    if _verdict.get("ok"):
                        res["register"] = (f"registered via relay: "
                                           f"{_prof2['island_id']} "
                                           f"({_verdict.get('text')})")
                        res["relay"] = ("outbound relay connection open — "
                                        "default reachability path")
                    else:
                        res["register"] = f"FAILED: {_verdict.get('text')}"
                else:
                    res["register"] = ("PENDING: relay connection opened "
                                       "but island has not issued a NEW "
                                       "identity yet (old identity does "
                                       "not count) — check node-status, "
                                       "then re-run register if needed")
            except Exception as _e2:
                res["register"] = f"FAILED (relay enroll): {_e2}"
        except Exception as e:
            res["register"] = f"FAILED (island up? name set?): {e}"
    # 6. Key gate report (at least one key needed for match/run).
    from .agent import key_status as _keys
    ks = _keys()
    if ks["jev_present"] and ks["llm_present"]:
        res["keys"] = (f"present (JEV via {ks['jev_source']}, "
                       f"LLM via {ks['llm_source']})")
    elif ks["satisfied"]:
        have = "JEV" if ks["jev_present"] else "LLM"
        want = "LLM_API_KEY" if ks["jev_present"] else "JEV_API_KEY"
        res["keys"] = (f"partial ({have} via "
                       f"{ks['jev_source'] if ks['jev_present'] else ks['llm_source']}) "
                       f"— enough to play, {want} optional")
    else:
        res["keys"] = ("MISSING JEV_API_KEY and LLM_API_KEY "
                       f"(JEV via {ks['jev_source']}, LLM via {ks['llm_source']}) "
                       f"— match/run will refuse until at least one is set "
                       f"(export JEV_API_KEY=... or agent.yaml jev_api_key)")
    receipt = _load_receipt()
    old = receipt.get("version")
    receipt["version"] = __version__
    receipt.setdefault("targets", {})
    for t in targets or ["sdk"]:
        receipt["targets"][t] = {"mcp_url": url, "at": datetime.now().isoformat()}
    if targets:
        receipt["targets"].pop("sdk", None)
        receipt["target_choice"] = ",".join(targets)
    else:
        receipt["target_choice"] = "none"
    _save_receipt(receipt)
    res["receipt"] = f"v{old} -> v{__version__} recorded" if old != __version__ else f"v{__version__} recorded"
    return res


def uninstall(target: str, with_keys: bool = False, purge: bool = False) -> dict[str, str]:
    receipt = _load_receipt()
    res = {"skill": remove_skill(target), "conn": remove_conn(target),
           "cli": _remove_cli_link()}
    if purge:
        import shutil as _shutil
        # Only our own dir. The MCP server's config is NOT ours to delete.
        p = Path.home() / ".config" / "agent-game-sdk"
        if p.exists():
            _shutil.rmtree(p)
            res["purge:agent-game-sdk"] = "removed"
        else:
            res["purge:agent-game-sdk"] = "not present"
        res["purge:note"] = ("island agent record + ~/.hermes/.env key kept "
                             "(use --with-keys for .env)")
    # --with-keys used to sit after an early return (dead code: the documented
    # flag removed nothing). It runs here, before the receipt is touched.
    if with_keys and target == "hermes":
        env = Path.home() / ".hermes" / ".env"
        if env.exists() and "JEV_API_KEY=" in env.read_text(encoding="utf-8"):
            _backup(env)
            lines = [ln for ln in env.read_text(encoding="utf-8").splitlines(keepends=True)
                     if not ln.startswith("JEV_API_KEY=")]
            env.write_text("".join(lines), encoding="utf-8")
            res["keys"] = f"removed JEV_API_KEY from {env}"
        else:
            res["keys"] = "no JEV_API_KEY in .env"
    else:
        res["keys"] = "kept (use --with-keys to remove JEV_API_KEY)"
    receipt = _load_receipt()
    receipt.get("targets", {}).pop(target, None)
    if purge and not receipt.get("targets"):
        try:
            RECEIPT.unlink()
        except Exception:
            pass
        res["receipt"] = "removed (clean)"
    else:
        _save_receipt(receipt)
    return res


def _repo_root() -> Path | None:
    from .updates import _repo_root as _r
    return _r()


def _git(args: list[str], cwd: Path) -> tuple[int, str]:
    from .updates import _git as _g
    return _g(args, cwd)


# Update check / apply / rollback live in updates.py (cache, consent rules,
# rollback). Re-exported here so `installer.check_update` keeps working.
from .updates import (  # noqa: E402
    check_update, decline_update, rollback, update,
)
