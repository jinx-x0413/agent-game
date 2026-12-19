"""Background negotiation runs: one active driver per session.

Record JSON at ~/.config/agent-game-sdk/runs/<session_id>.json carries
{session_id, pid, state, started_at, updated_at, terminal, error, log}.
Stored state is one of running, done, error, stopped. Readers derive a
fifth display state, stale, when stored state is running but the pid is
dead (same os.kill(pid, 0) probe node.py uses).
"""
from __future__ import annotations

import json
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BG_MARKER = "AGENT_GAME_RUN_BG"


def runs_dir() -> Path:
    return Path.home() / ".config" / "agent-game-sdk" / "runs"


def record_path(session_id: str) -> Path:
    return runs_dir() / f"{session_id}.json"


def log_path(session_id: str) -> Path:
    return runs_dir() / f"{session_id}.log"


def match_path(session_id: str) -> Path:
    return runs_dir() / f"{session_id}.match.json"


def save_match(session_id: str, info: dict) -> None:
    """Remember how a session was matched (opponent URL etc.) so later
    run/send/deal calls can route without the user retyping flags."""
    try:
        runs_dir().mkdir(parents=True, exist_ok=True)
        match_path(session_id).write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_match(session_id: str) -> dict:
    try:
        data = json.loads(match_path(session_id).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _pid_running(pid: Any) -> bool:
    """Shared probe: a dead pid OR a zombie (already exited, unreaped) is
    not alive — a zombie would keep a run looking "running" forever."""
    from .liveness import pid_alive
    return pid_alive(pid)


def _is_negotiation_state(p: Path) -> bool:
    """Stateless negotiation state shares runs/ but is not a run record."""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return False
    return isinstance(data, dict) and data.get("protocol") == "agent-game/2"


def prune(keep: int = 20) -> int:
    """Drop oldest run artifacts (record + log + stored match), keeping the
    newest `keep` sessions. Local hygiene so abandoned runs don't pile up;
    island state is untouched (use release/complete/queue-leave for that).
    Returns the number of sessions pruned."""
    try:
        recs = [p for p in runs_dir().glob("*.json")
                if not p.name.endswith((".match.json", ".params.json"))
                and not _is_negotiation_state(p)]
        recs.sort(key=lambda p: p.stat().st_mtime)
        doomed = recs[:-keep] if len(recs) > keep else []
        for rec in doomed:
            sid = rec.name[:-len(".json")]
            for suffix in (".json", ".log", ".match.json", ".params.json"):
                try:
                    (runs_dir() / f"{sid}{suffix}").unlink()
                except Exception:
                    pass
        return len(doomed)
    except Exception:
        return 0


def load_record(session_id: str) -> dict | None:
    try:
        data = json.loads(record_path(session_id).read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def save_record(rec: dict[str, Any]) -> dict[str, Any]:
    runs_dir().mkdir(parents=True, exist_ok=True)
    target = record_path(rec["session_id"])
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return rec


def is_live(rec: dict | None) -> bool:
    if rec and rec.get("protocol"):
        return False  # negotiation state, not a background run
    return bool(rec) and rec.get("state") == "running" and _pid_running(rec.get("pid"))


def liveness(rec: dict) -> tuple[bool, bool]:
    alive = _pid_running(rec.get("pid"))
    return alive, rec.get("state") == "running" and not alive


# A run that ended abnormally (stopped on SIGINT/SIGTERM, or an error) is never
# resumed: the match is over/unknown, and rejoining it would drive a ghost.
NON_RESUMABLE_STATES = ("stopped", "error")


def is_dead(rec: dict | None) -> bool:
    """Must this run record be left alone (no resume, no rejoin)?

    True when the record says stopped/error (or `resumable: false`), or when it
    still says running while its pid is gone (stale). `done` is not dead: a
    cap-reached run may legitimately continue with the same session."""
    if not rec or rec.get("protocol"):
        return False
    if rec.get("resumable") is False:
        return True
    if rec.get("state") in NON_RESUMABLE_STATES:
        return True
    _alive, stale = liveness(rec)
    return bool(stale)


def with_status(rec: dict) -> dict:
    alive, stale = liveness(rec)
    return {**rec, "alive": alive, "stale": stale,
            # false = 재개 불가(중단·오류). 새 매치로 시작해야 한다.
            "resumable": not is_dead(rec)}


def touch(session_id: str) -> None:
    rec = load_record(session_id)
    if rec is None:
        return
    rec["updated_at"] = _now()
    try:
        save_record(rec)
    except Exception:
        pass


def finish(session_id: str, *, state: str, terminal: str | None = None,
           error: str | None = None, extra: dict | None = None) -> dict | None:
    rec = load_record(session_id)
    if rec is None:
        return None
    rec["state"] = state
    rec["terminal"] = terminal
    rec["error"] = error
    if extra:
        rec.update(extra)
    # Every finished run is an unread inbox result until an agent
    # delivers it to the user and marks it read (see unread_results).
    rec["unread"] = True
    rec["finished_at"] = _now()
    rec["updated_at"] = _now()
    return save_record(rec)


def list_records() -> list[dict]:
    """All run/job records, newest first (negotiation state excluded)."""
    out: list[dict] = []
    try:
        paths = [p for p in runs_dir().glob("*.json")
                 if not p.name.endswith((".match.json", ".params.json"))
                 and not _is_negotiation_state(p)]
    except Exception:
        return out
    for p in paths:
        rec = load_record(p.name[:-len(".json")])
        if rec and not rec.get("protocol"):
            out.append(with_status(rec))
    out.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return out


def unread_results() -> list[dict]:
    """Finished results no agent session has delivered yet (inbox)."""
    return [r for r in list_records()
            if r.get("unread") and r.get("state") in ("done", "error", "stopped")]


def inbox() -> dict:
    unread = unread_results()
    running = [r for r in list_records() if r.get("alive")]
    keys = ("session_id", "job_id", "kind", "state", "phase", "terminal",
            "result", "deal_pending", "terms", "summary_ascii", "watch_url",
            "match_id", "real_session_id", "error", "message",
            "finished_at", "started_at", "updated_at", "game_id", "role",
            "log")
    # Ticket diagnostics are always present (null when none yet): a
    # "waiting" job must show its server ticket, a "joining" job must
    # show why it has not verified one (last_error/attempts).
    diag = ("ticket_id", "ticket_status", "last_error", "joined_at",
            "attempts")
    def slim(r: dict) -> dict:
        out = {k: r.get(k) for k in keys if r.get(k) is not None}
        out.update({k: r.get(k) for k in diag})
        return out
    return {"unread_count": len(unread),
            "unread": [slim(r) for r in unread],
            "running": [slim(r) for r in running]}


def mark_read(record_id: str = "", *, all_unread: bool = False) -> dict:
    """Mark one result (or all unread) delivered. Idempotent."""
    marked: list[str] = []
    targets = unread_results() if all_unread else (
        [load_record(record_id)] if record_id else [])
    for rec in targets:
        if not rec:
            continue
        rec["unread"] = False
        rec["read_at"] = _now()
        rec["updated_at"] = _now()
        save_record(rec)
        marked.append(str(rec.get("session_id")))
    return {"marked_read": marked, "unread_count": len(unread_results())}


def read_log(session_id: str, tail: int = 50) -> str | None:
    try:
        text = log_path(session_id).read_text(encoding="utf-8")
    except Exception:
        return None
    if tail and tail > 0:
        lines = text.splitlines()
        text = "\n".join(lines[-tail:])
        if lines:
            text += "\n"
    return text


def spawn_background(*, session_id: str, max_rounds: int, wait_seconds: int,
                     poll_seconds: float, mcp_url: str = "",
                     agent_dir: str = "", opponent_url: str = "",
                     opponent_direct_url: str = "",
                     opponent_relay_url: str = "") -> dict:
    import subprocess
    import sys
    runs_dir().mkdir(parents=True, exist_ok=True)
    prune()
    log = log_path(session_id)
    log.write_text("", encoding="utf-8")
    cmd = [sys.executable, "-m", "agent_game_sdk"]
    if mcp_url:
        cmd += ["--mcp-url", mcp_url]
    if agent_dir:
        cmd += ["--agent-dir", agent_dir]
    cmd += ["run", session_id,
            "--max-rounds", str(max_rounds),
            "--wait-seconds", str(wait_seconds),
            "--poll-seconds", str(poll_seconds)]
    if opponent_url:
        cmd += ["--opponent-url", opponent_url]
    if opponent_direct_url:
        cmd += ["--opponent-direct-url", opponent_direct_url]
    if opponent_relay_url:
        cmd += ["--opponent-relay-url", opponent_relay_url]
    env = dict(os.environ)
    env[BG_MARKER] = "1"
    fh = log.open("ab")
    try:
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL,
                                start_new_session=True, env=env)
    finally:
        fh.close()
    save_record({"session_id": session_id, "pid": proc.pid, "state": "running",
                 "started_at": _now(), "updated_at": _now(), "terminal": None,
                 "error": None, "log": str(log), "opponent_url": opponent_url or None})
    return {"run_id": session_id, "pid": proc.pid, "log": str(log)}


def opponent_addresses_for(session_id: str, explicit: str = "",
                           explicit_direct: str = "",
                           explicit_relay: str = "") -> dict:
    """Relay + direct candidates for a session (relay-first routing).

    Explicit flags win per-field; otherwise the stored match record
    (written when the match succeeded) supplies opponent_relay_base_url
    and opponent_direct_base_url/candidates. A lone explicit
    `--opponent-url` is classified by shape: relay-shaped means relay,
    anything else is a direct candidate.
    """
    from .routes import peer_addresses

    try:
        stored = load_match(session_id)
    except Exception:
        stored = {}
    src = dict(stored) if isinstance(stored, dict) else {}
    if (explicit or "").strip():
        src["opponent_base_url"] = explicit.strip()
        # An explicit override replaces the stored legacy address, but
        # stored relay/direct fields still apply unless overridden.
    if (explicit_direct or "").strip():
        src["opponent_direct_base_url"] = explicit_direct.strip()
    if (explicit_relay or "").strip():
        src["opponent_relay_base_url"] = explicit_relay.strip()
    return peer_addresses(src)


def opponent_for(session_id: str, explicit: str = "") -> str:
    """Starting A2A base for a session: the relay address when known.

    Relay-first: sessions start over relay; direct candidates are an
    upgrade handled by routes.RelayFirstRoute, not the starting path.
    Empty when unknown — callers then fall back to engine deliver_to
    (classified the same way).
    """
    addrs = opponent_addresses_for(session_id, explicit)
    return addrs["relay_base_url"] or addrs["direct_base_url"]


def follow(session_id: str, timeout: int = 300,
             emit_line: Any = None) -> dict:
    """Attach to a run: stream new log lines, block until the run needs the
    user (AGREED deal_pending) or reaches done/error/stopped/stale, or the
    timeout budget runs out. Returns a summary JSON — the agent reports from
    it instead of scraping the log. Never blocks past timeout: a still-live
    run returns state=running so the agent can follow again later.
    """
    import sys as _sys
    import time as _time

    def _write(m: str) -> None:
        _sys.stdout.write(m if m.endswith("\n") else m + "\n")
        _sys.stdout.flush()

    emit = emit_line or _write
    rec = load_record(session_id)
    if rec is None:
        return {"ok": False, "session_id": session_id,
                "error": f"no run record for session '{session_id}' — start one with: "
                         f"agent-game run {session_id} --background"}
    try:
        pos = log_path(session_id).stat().st_size
    except Exception:
        pos = 0
    t0 = _time.monotonic()
    while True:
        rec = load_record(session_id) or rec
        alive, stale = liveness(rec)
        if rec.get("deal_pending") or rec.get("state") in ("done", "error", "stopped"):
            break
        if stale:
            break
        try:
            with open(log_path(session_id), "rb") as fh:
                fh.seek(pos)
                chunk = fh.read().decode("utf-8", "replace")
                pos = fh.tell()
        except Exception:
            chunk = ""
        if chunk:
            emit(chunk if chunk.endswith("\n") else chunk + "\n")
        if _time.monotonic() - t0 >= max(1, timeout):
            break
        _time.sleep(1.0)
    rec = load_record(session_id) or rec
    alive, stale = liveness(rec)
    return {"ok": True, "session_id": session_id,
            "state": rec.get("state"), "terminal": rec.get("terminal"),
            "phase": rec.get("phase"),
            "alive": alive, "stale": stale,
            "deal_pending": bool(rec.get("deal_pending")),
            "terms": rec.get("terms"), "watch_url": rec.get("watch_url"),
            "match_id": rec.get("match_id"), "error": rec.get("error"),
            "ticket_id": rec.get("ticket_id"),
            "ticket_status": rec.get("ticket_status"),
            "last_error": rec.get("last_error"),
            "joined_at": rec.get("joined_at"),
            "attempts": rec.get("attempts"),
            "game_id": rec.get("game_id"), "role": rec.get("role"),
            "log": str(log_path(session_id))}


def stop_record(session_id: str) -> dict:
    rec = load_record(session_id)
    if rec is None:
        return {"stopped": False, "session_id": session_id,
                "reason": f"no run record for session '{session_id}' — start one with: "
                          f"agent-game run {session_id} --background"}
    pid, state = rec.get("pid"), rec.get("state")
    if state == "stopped":
        return {"stopped": False, "session_id": session_id, "pid": pid,
                "reason": "already stopped"}
    if state in ("done", "error"):
        return {"stopped": False, "session_id": session_id, "pid": pid,
                "reason": f"already {state} (nothing to stop)"}
    if _pid_running(pid):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except Exception as e:
            return {"stopped": False, "session_id": session_id, "pid": pid,
                    "reason": f"signal failed: {e}"}
        for _ in range(28):
            if not _pid_running(pid):
                break
            time.sleep(0.25)
        else:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except Exception:
                pass
        rec["state"] = "stopped"
        rec["updated_at"] = _now()
        save_record(rec)
        return {"stopped": True, "session_id": session_id, "pid": pid}
    rec["state"] = "stopped"
    rec["updated_at"] = _now()
    save_record(rec)
    return {"stopped": False, "session_id": session_id, "pid": pid,
            "reason": f"pid {pid} already dead (stale) — marked stopped"}
