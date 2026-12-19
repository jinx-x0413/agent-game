"""Process liveness probe shared by the node and background-run records.

A pid file can outlive its process: the process exited (or was reaped) but
the file still names it, and the port then looks taken. Worse, a *zombie*
(already exited, waiting for its parent to reap it) still answers
os.kill(pid, 0) while never serving a single request — the exact shape of
the "node won't die / run stuck in running" reports.

On Windows os.kill(pid, 0) is NOT a probe: it goes through TerminateProcess
and would kill the process. tasklist is used there instead.
"""
from __future__ import annotations

import os
from typing import Any


def _windows_alive(pid: int) -> bool:
    import subprocess
    try:
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                           capture_output=True, text=True, timeout=10)
        return str(pid) in (r.stdout or "")
    except Exception:
        return False


def _linux_zombie(pid: int) -> bool:
    """True when /proc/<pid> is a zombie/dead task (state Z or X)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read().decode("utf-8", "replace")
        state = stat.rsplit(")", 1)[1].split()[0]
        return state in ("Z", "X", "x")
    except Exception:
        return False


def pid_alive(pid: Any) -> bool:
    """Is pid a live, serving-capable process? Zombies count as dead."""
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_alive(pid)
    try:
        os.kill(pid, 0)
    except Exception:
        return False
    if _linux_zombie(pid):
        return False
    return True


def terminate(pid: int, hard: bool = False) -> None:
    """Ask pid to stop: SIGTERM (POSIX) / taskkill (Windows). Never used on a
    pid that was not verified to be ours by the caller."""
    import signal
    if os.name == "nt":
        import subprocess
        args = ["taskkill", "/PID", str(pid), "/T"]
        if hard:
            args.append("/F")
        subprocess.run(args, capture_output=True, timeout=15)
        return
    os.kill(pid, signal.SIGKILL if hard else signal.SIGTERM)
