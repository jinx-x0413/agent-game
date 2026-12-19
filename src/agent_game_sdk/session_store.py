"""Local session store: the node's inbound memory, shared with the runner.

Node ``/a2a`` used to relay every inbound message to the MCP
server, which held the session and computed the reply inline.
That path is gone: MCP is proposal generation only
(``game_negotiation``, called by the runner). Inbound session messages
are handled HERE, locally:

  - GAME_START  -> session recorded, GAME_READY ack returned at once
  - OFFER / COUNTER_OFFER / ACCEPT / REJECT / WITHDRAW /
    CONFIRM_DEAL / REJECT_DEAL / GAME_READY
                -> recorded, ack returned (no inline counter)

The counter is driven by the existing bgneg runner loop: it polls
``client.decide()``, which merges this store's history with the island
ledger, so the first offer recorded here triggers the seller's
``game_negotiation`` counter on the next poll even if the ledger write
lags or is off. Our own delivered wires are recorded too
(``record_outbound`` via ``client.record``) so a lagging ledger never
makes decide recompute the same turn.

Storage: one JSON file per session under ``runs_dir()/sessions/``
(same home the run records / match routing already use, so node and
bgneg child -- separate processes -- share it). Writes are atomic
(tmp + replace) under a per-session file lock where the platform
offers one. Payloads are public game events only; no private
conditions, keys or secrets are ever stored here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import runs as _runs

CONTROL_EVENTS = ("GAME_START", "GAME_READY")
PROPOSAL_EVENTS = ("OFFER", "COUNTER_OFFER")
TERMINAL_EVENTS = {"ACCEPT": "AGREED", "REJECT": "REJECTED",
                   "WITHDRAW": "WITHDRAWN"}
POST_DECISION_EVENTS = ("CONFIRM_DEAL", "REJECT_DEAL")
KNOWN_EVENTS = (CONTROL_EVENTS + PROPOSAL_EVENTS
                + tuple(TERMINAL_EVENTS) + POST_DECISION_EVENTS)
# Kinds that belong in the game_negotiation history (control and
# post-decision events do not).
HISTORY_KINDS = ("offer", "counter_offer", "accept", "reject",
                 "withdraw")

_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock(session_id: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(str(session_id), threading.Lock())


def store_dir() -> Path:
    return _runs.runs_dir() / "sessions"


def _safe_name(session_id: str) -> str:
    sid = str(session_id or "")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", sid)
    if safe != sid or not safe:
        safe = f"{safe or 'session'}-{hashlib.sha1(sid.encode()).hexdigest()[:8]}"
    return safe


def session_path(session_id: str) -> Path:
    return store_dir() / f"{_safe_name(session_id)}.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _locked(session_id: str) -> Iterator[None]:
    """Per-session lock across node/runner processes (best effort).

    flock on POSIX, msvcrt on Windows; if neither is available the
    atomic replace still prevents torn reads, only a lost update
    under a simultaneous node+runner write remains possible.
    """
    with _thread_lock(session_id):
        store_dir().mkdir(parents=True, exist_ok=True)
        lock_path = store_dir() / f"{_safe_name(session_id)}.lock"
        fh = None
        try:
            fh = open(lock_path, "a+")
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                try:
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                except Exception:
                    pass
            yield
        finally:
            if fh is not None:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                fh.close()


def _load_unlocked(session_id: str) -> dict | None:
    try:
        data = json.loads(session_path(session_id).read_text(
            encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) and data.get("session_id") else None


def _save_unlocked(rec: dict) -> dict:
    store_dir().mkdir(parents=True, exist_ok=True)
    rec["updated_at"] = _now()
    target = session_path(str(rec["session_id"]))
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, target)
    return rec


def load(session_id: str) -> dict | None:
    if not session_id:
        return None
    return _load_unlocked(str(session_id))


def load_by_match(match_id: str) -> dict | None:
    """Session record for a match (newest if somehow several)."""
    if not match_id:
        return None
    best: dict | None = None
    try:
        paths = sorted(store_dir().glob("*.json"),
                       key=lambda p: p.stat().st_mtime)
    except Exception:
        return None
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and str(data.get("match_id") or "") == str(match_id):
            best = data
    return best


def _terms(payload: dict) -> Any:
    terms = payload.get("terms")
    if isinstance(terms, dict) and set(terms) == {"terms"} \
            and isinstance(terms["terms"], dict):
        return terms["terms"]  # ledger-style nesting
    return terms


def _event_type(payload: dict) -> str:
    raw = (payload.get("event_type") or payload.get("type")
           or payload.get("kind") or payload.get("action") or "")
    etype = str(raw).strip().upper()
    # MCP contract kind "counter" == A2A COUNTER_OFFER (older wires).
    return "COUNTER_OFFER" if etype == "COUNTER" else etype


def _sender_id(payload: dict) -> str:
    return str(payload.get("sender_id") or payload.get("from_agent")
               or payload.get("agent_id") or "")


def _sender_role(payload: dict) -> str:
    return str(payload.get("sender_role") or payload.get("role") or "")


def _turn_seq(payload: dict) -> int | None:
    for key in ("turn_seq", "turn"):
        try:
            if payload.get(key) is not None:
                return int(payload[key])
        except (TypeError, ValueError):
            pass
    return None


def _new_record(session_id: str, match_id: str) -> dict:
    return {
        "protocol": "agent-game/local-session/1",
        "session_id": session_id, "match_id": match_id or None,
        "game_id": None, "game_version": None,
        "local_agent_id": None, "local_role": None,
        "remote_agent_id": None, "remote_role": None,
        "remote_url": None, "status": "OPEN", "turn": 0,
        "last_offer": None, "next_role": None,
        "game_start_event_id": None, "ready_event_id": None,
        "deal_decision": None, "events": [],
        "created_at": _now(), "updated_at": _now(),
    }


def _public_state(rec: dict) -> dict:
    return {"status": rec.get("status") or "OPEN",
            "session_id": rec.get("session_id"),
            "match_id": rec.get("match_id"),
            "game_id": rec.get("game_id"),
            "role": rec.get("local_role"),
            "turn": int(rec.get("turn") or 0),
            "last_offer": rec.get("last_offer"),
            "next_role": rec.get("next_role")}


def _is_duplicate(rec: dict, event: dict) -> bool:
    for old in rec.get("events") or []:
        if not isinstance(old, dict):
            continue
        if event.get("event_id") and \
                old.get("event_id") == event["event_id"]:
            return True
        if (event.get("turn_seq") is not None
                and old.get("turn_seq") == event["turn_seq"]
                and old.get("event_type") == event["event_type"]
                and old.get("from_agent") == event["from_agent"]
                and old.get("direction") == event["direction"]):
            return True
    return False


def _apply(rec: dict, event: dict) -> None:
    """Fold one normalized event into the record (no I/O)."""
    rec.setdefault("events", []).append(event)
    rec["events"] = rec["events"][-500:]
    etype = event["event_type"]
    inbound = event["direction"] == "in"
    if etype in PROPOSAL_EVENTS or etype in TERMINAL_EVENTS:
        rec["turn"] = sum(
            1 for e in rec["events"]
            if isinstance(e, dict) and e.get("event_type")
            in PROPOSAL_EVENTS + tuple(TERMINAL_EVENTS))
        if isinstance(event.get("terms"), dict) and event["terms"]:
            rec["last_offer"] = event["terms"]
    if etype in TERMINAL_EVENTS:
        rec["status"] = TERMINAL_EVENTS[etype]
        rec["next_role"] = None
    elif etype in POST_DECISION_EVENTS:
        rec["deal_decision"] = etype
    elif etype == "GAME_START":
        if rec.get("status") not in TERMINAL_EVENTS.values():
            rec["status"] = "OPEN"
        # Opener moves first.
        rec["next_role"] = event.get("role") or rec.get("remote_role")
    elif etype == "GAME_READY":
        rec["next_role"] = (rec.get("local_role") if inbound
                            else rec.get("remote_role"))
    elif etype in PROPOSAL_EVENTS:
        rec["next_role"] = (rec.get("local_role") if inbound
                            else rec.get("remote_role"))


def _normalize(payload: dict, *, direction: str, session_id: str,
               match_id: str) -> dict:
    return {
        "event_type": _event_type(payload),
        "kind": _event_type(payload).lower(),
        "event_id": str(payload.get("event_id") or "") or None,
        "sequence": payload.get("sequence"),
        "turn_seq": _turn_seq(payload),
        "from_agent": _sender_id(payload) or None,
        "role": _sender_role(payload) or None,
        "recipient_id": str(payload.get("recipient_id") or "") or None,
        "terms": _terms(payload),
        "session_id": session_id, "match_id": match_id or None,
        "in_response_to": payload.get("in_response_to"),
        "direction": direction, "ts": _now(),
        "raw": payload,
    }


def record_inbound(payload: dict, *, local_agent_id: str = "",
                   local_role: str = "", game_id: str = "",
                   context_id: str = "") -> dict:
    """Handle one inbound A2A game event locally; return the reply dict.

    GAME_START acks GAME_READY immediately (idempotent on redelivery:
    same ready event id, session never reset). Offers/terminals are
    recorded for the runner and acked -- the counter is NOT computed
    here; ``client.decide`` (bgneg runner poll) generates it via
    ``game_negotiation``. An offer for a session we never saw
    GAME_START for (node restarted) still records: rejecting it as
    unknown_session is what stranded sellers before.
    """
    if not isinstance(payload, dict):
        return {"ok": False, "error": "payload must be an object",
                "http_status": 400}
    etype = _event_type(payload)
    if etype not in KNOWN_EVENTS:
        return {"ok": False, "error": f"unsupported_event: {etype or '?'}",
                "http_status": 400}
    session_id = str(payload.get("session_id") or context_id or "")
    match_id = str(payload.get("match_id") or "")
    if not session_id and match_id:
        known = load_by_match(match_id)
        session_id = str((known or {}).get("session_id") or "")
    if not session_id:
        return {"ok": False,
                "error": "session_id required (no local session for match)",
                "http_status": 400}
    recipient = str(payload.get("recipient_id") or "")
    if local_agent_id and recipient and recipient != local_agent_id:
        return {"ok": False, "error": "unexpected_recipient",
                "http_status": 403}
    sender = _sender_id(payload)
    with _locked(session_id):
        rec = _load_unlocked(session_id) or _new_record(session_id, match_id)
        if match_id and not rec.get("match_id"):
            rec["match_id"] = match_id
        if local_agent_id:
            rec["local_agent_id"] = local_agent_id
        if local_role:
            rec["local_role"] = local_role
        if payload.get("game_id") or game_id:
            rec["game_id"] = str(payload.get("game_id") or game_id)
        if payload.get("game_version"):
            rec["game_version"] = str(payload["game_version"])
        # Sender pinning: once the counterpart is known, a different
        # sender injecting turns into this session is refused. The
        # GAME_START sender (island-delivered, sender = opener) sets it.
        known_remote = str(rec.get("remote_agent_id") or "")
        if sender and known_remote and sender != known_remote:
            return {"ok": False, "error": "unexpected_sender",
                    "http_status": 403}
        if sender:
            rec["remote_agent_id"] = sender
        if _sender_role(payload):
            rec["remote_role"] = _sender_role(payload)
        if payload.get("sender_url"):
            rec["remote_url"] = str(payload["sender_url"])
        event = _normalize(payload, direction="in",
                           session_id=session_id,
                           match_id=str(rec.get("match_id") or ""))
        duplicate = _is_duplicate(rec, event)
        if etype == "GAME_START":
            if rec.get("game_start_event_id") and \
                    event["event_id"] == rec["game_start_event_id"]:
                duplicate = True
            if not duplicate:
                rec["game_start_event_id"] = event["event_id"]
                _apply(rec, event)
            if not rec.get("ready_event_id"):
                rec["ready_event_id"] = f"ready-{uuid.uuid4().hex[:16]}"
            _save_unlocked(rec)
            ready = {
                "protocol": "agent-game", "protocol_version": "1.0",
                "event_type": "GAME_READY",
                "game_id": rec.get("game_id"),
                "game_version": rec.get("game_version"),
                "session_id": session_id,
                "event_id": rec["ready_event_id"],
                "sequence": (int(payload["sequence"]) + 1
                             if isinstance(payload.get("sequence"), int)
                             else None),
                "sender_id": local_agent_id or rec.get("local_agent_id"),
                "sender_role": local_role or rec.get("local_role"),
                "recipient_id": sender or None,
                "terms": None,
                "in_response_to": event["event_id"],
                "timestamp": _now(), "match_id": rec.get("match_id"),
            }
            return {"ok": True, "event": ready,
                    "state": _public_state(rec),
                    "recorded": True, "duplicate": duplicate,
                    "source": "local_session_store"}
        if not duplicate:
            _apply(rec, event)
        _save_unlocked(rec)
        return {"ok": True, "event": None, "state": _public_state(rec),
                "recorded": True, "duplicate": duplicate,
                "next_role": rec.get("next_role"),
                "source": "local_session_store"}


def record_outbound(session_id: str, wire: dict, *,
                    local_agent_id: str = "",
                    local_role: str = "") -> dict | None:
    """Record OUR delivered wire so decide never recomputes the turn
    while the island ledger write lags. Best-effort: returns the
    record, or None when there is nothing identifiable to store."""
    if not isinstance(wire, dict) or _event_type(wire) not in KNOWN_EVENTS:
        return None
    sid = str(session_id or wire.get("session_id") or "")
    if not sid:
        return None
    match_id = str(wire.get("match_id") or "")
    with _locked(sid):
        rec = _load_unlocked(sid) or _new_record(sid, match_id)
        if match_id and not rec.get("match_id"):
            rec["match_id"] = match_id
        if local_agent_id:
            rec["local_agent_id"] = local_agent_id
        if local_role:
            rec["local_role"] = local_role
        event = _normalize(wire, direction="out", session_id=sid,
                           match_id=str(rec.get("match_id") or ""))
        if not event["from_agent"]:
            event["from_agent"] = local_agent_id or rec.get("local_agent_id")
        if not event["role"]:
            event["role"] = local_role or rec.get("local_role")
        if not _is_duplicate(rec, event):
            _apply(rec, event)
        return _save_unlocked(rec)


def mark_status(session_id: str, status: str) -> None:
    if not session_id:
        return
    with _locked(str(session_id)):
        rec = _load_unlocked(str(session_id))
        if rec is None:
            return
        rec["status"] = status
        rec["next_role"] = None
        _save_unlocked(rec)


def history(session_id: str = "", match_id: str = "") -> list[dict]:
    """game_negotiation history entries from the local store."""
    rec = load(session_id) if session_id else None
    if rec is None and match_id:
        rec = load_by_match(match_id)
    if rec is None:
        return []
    out: list[dict] = []
    for e in rec.get("events") or []:
        if not isinstance(e, dict) or e.get("kind") not in HISTORY_KINDS:
            continue
        seq = e.get("turn_seq")
        out.append({
            "seq": int(seq) if isinstance(seq, int) else len(out) + 1,
            "role": e.get("role") or "",
            "kind": e.get("kind"),
            "terms": e.get("terms") if isinstance(e.get("terms"), dict) else {},
            "from_agent": e.get("from_agent") or "",
            # game_negotiation contract direction: inbound = them.
            "from": "them" if e.get("direction") == "in" else "me",
            "ts": e.get("ts") or "",
        })
    return out


def merge_history(ledger_history: list[dict],
                  local_history: list[dict]) -> list[dict]:
    """Ledger history + local turns the ledger has not caught up with.

    A local entry whose seq is already covered by the ledger is the
    same turn (ledger wins); entries past the ledger tail are offers
    received over A2A (or our delivered wires) that must drive the
    next decide even before/without a ledger write.
    """
    merged = list(ledger_history or [])
    covered = len(merged)
    for entry in sorted(local_history or [],
                        key=lambda e: int(e.get("seq") or 0)):
        seq = int(entry.get("seq") or 0)
        if seq and seq <= covered:
            continue
        if any(int(m.get("seq") or 0) == seq and seq for m in merged):
            continue
        merged.append(entry)
    merged.sort(key=lambda e: int(e.get("seq") or 0))
    return merged


def state(session_id: str = "", match_id: str = "") -> dict | None:
    rec = load(session_id) if session_id else None
    if rec is None and match_id:
        rec = load_by_match(match_id)
    return _public_state(rec) if rec else None
