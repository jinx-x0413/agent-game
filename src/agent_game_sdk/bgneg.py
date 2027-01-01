"""Start-and-return background negotiation (match + drive, detached).

The agent session must never block waiting for an opponent or for turns.
`agent-game match --background` spawns a detached child running this
module's driver: it joins the island queue, waits for a counterpart up to
a queue expiry (default 4 hours), drives the negotiation to a terminal
state or deal_pending, and records the outcome as an UNREAD result in
runs/ (see runs.unread_results / `agent-game inbox`). The next agent
session delivers it. Polling/heartbeat never counts as node activity;
the live job record itself keeps the node from idle-exiting (node._busy).

Canonical phase model (job record ``phase``, mirrored by island
lifecycle/debug, MCP tool results and agent guidance):
joining -> "waiting" (ticket-verified queue) -> "matched" (paired,
session not opened -- NOT negotiating) -> "session_opened"
(opener/buyer opened the session, no offer yet) -> "negotiating"
(only after the first offer is received) -> "agreed" (deal reached,
verdict may pend; ``deal_pending`` stays as the boolean).
Terminal failures are named by how far it got: "match_failed"
(never paired), "session_open_failed" (paired, session never
opened), "first_offer_failed" (session opened, no first offer),
"negotiating_failed" (after the first offer). ``failure_phase``,
``last_error``, ``error_kind`` (relay_disconnected /
a2a_disconnected / timeout / duplicate_message), ``error_hop``
(which leg failed) and ``error_direction`` (who -> who) are recorded
alongside, with matched_at / session_opened_at / first_offer_at
stamps. A seller must never read "negotiating" before the first
offer lands.

Session opening is direct-to-island, never an MCP duel_match start:
duel_match only queues/pairs. Once paired, the buyer/opener records
"matched", then POSTs island /api/v1/matches/{match_id}/open-session
itself and records "session_opened" (island session_id, no offer yet)
or "session_open_failed" (island error_kind preserved). A 502 on that
POST is ambiguous: island may have created the session and delivered
GAME_START (seller already "session_opened", waiting for the first
offer) while the reply leg failed. So a retryable open failure is
reconciled against island match lifecycle before any redelivery or
terminal failure: an existing session_opened session is resumed
idempotently (same session_id, no second GAME_START) and the driver
proceeds to generate/send the first offer (runner -> decide ->
game_negotiation). Only a lifecycle with no opened evidence (still
matched / session_open_failed) keeps the bounded open retries and
then records session_open_failed. The seller
records "matched" and polls island match lifecycle
(GET /api/v1/matches/{match_id}) until the opener's session_id
appears. MCP is kept for proposal generation only (game_run /
game_decide referencing that session_id); "negotiating" still begins
only at the first offer.

Ticket-verified waiting: phase is "joining" until the server confirms a
queue ticket (ok + waiting/queued + non-empty ticket_id). An error dict,
a waiting status without a ticket, or a response without ok is NEVER
reported as waiting — it is classified (hard / expired ticket /
transient), recorded as last_error, and either finished as an unread
error, re-joined with a fresh ticket, or retried with backoff. A live
ticket is NEVER dropped locally to "refresh" it: island join only
reuses pending tickets, so re-joining after the counterpart matched
our ticket creates a NEW pending ticket and abandons the match (the
non-opener waits for an opener that now queues forever). Polling /
resuming the same ticket is the keepalive; the server re-joins in-call
if it expired and reports the match if it matched.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from typing import Any, Callable

from . import runs as _runs

DEFAULT_QUEUE_EXPIRY_SECONDS = 4 * 3600  # 4h: long enough for a counterpart
# to show up, short enough that a forgotten ticket does not wait forever.
TERMINAL = ("AGREED", "REJECTED", "WITHDRAWN", "EXHAUSTED")
NONTERMINAL_RUN = ("waiting_for_opponent", "waiting_for_opener",
                   "cap_reached", "waiting")
# Island queue tickets live ~300s; re-join (island reuse refreshes the
# ticket) once ours is older than this, so a live job never sits on a
# dead ticket for the whole queue expiry.
TICKET_REFRESH_AFTER_SECONDS = 240
# Consecutive match failures (transient errors, raised exceptions,
# unverified responses, instantly-expired tickets) tolerated before the
# job finishes as an unread error instead of looping silently. A verified
# waiting ticket resets the counter, so a long queue wait that survives
# periodic ticket expiry/refresh is unaffected.
MAX_CONSECUTIVE_MATCH_FAILURES = 12
# Non-opener session materialisation window: the opener's session_id
# is visible on island lifecycle possibly before GAME_START lands in
# our node's LOCAL session store (same session_id). Driving it in
# that gap can return "unknown session"/waiting_for_opener — that is
# NOT terminal: retry bounded by both a deadline and an attempt cap,
# then surface as an unread error. Once the first offer is recorded
# locally, the runner's decide poll counters via game_negotiation.
UNKNOWN_SESSION_RETRY_SECONDS = 600
MAX_UNKNOWN_SESSION_RETRIES = 120
_MATCH_DEAD_STATES = ("expired", "aborted", "cancelled", "canceled",
                      "completed", "closed", "match_failed",
                      "session_open_failed", "first_offer_failed",
                      "negotiating_failed")
_MATCH_LIVE_STATES = ("proposed", "opening", "active", "matched",
                      "pending", "open")
# Paired-but-no-session statuses duel_match may report. The buyer
# (opener) then opens directly on island; the seller polls island
# lifecycle. Neither is "negotiating" -- no offer exists yet.
_MATCHED_STATUSES = ("matched", "matched_waiting_for_opener",
                     "matched_ready_to_open", "ready_to_open",
                     "matched_opener", "session_open_pending",
                     "waiting_for_opener")
# Direct open-session retries: the island endpoint is idempotent for
# an already-opened match, so a transient failure may be retried a
# bounded number of times before recording session_open_failed. Each
# retryable failure first reconciles island lifecycle (see module
# docstring): a session that actually opened behind a 502 is resumed,
# never redelivered to and never terminally failed.
MAX_OPEN_SESSION_ATTEMPTS = 3
_OPEN_RETRY_KINDS = ("timeout", "relay_disconnected",
                     "a2a_disconnected")

_HARD_PATTERNS = (
    "needs_registration", "needs registration", "not registered",
    "unknown_game", "unknown game", "unknown_role", "unknown role",
    "unsupported_game", "unsupported game", "unsupported_role",
    "invalid_game", "invalid game", "invalid_role", "invalid role",
    "game_not_found", "game not found", "role_not_found",
    "unauthorized", "unauthorised", "forbidden",
    "invalid credentials", "authentication failed", "auth failed",
    "missing_provider_key", "agentblocked", "agent blocked",
)
_EXPIRED_PATTERNS = (
    "ticket_expired", "ticket expired", "expired ticket",
    "ticket_not_found", "ticket not found", "ticket_cancelled",
    "ticket_canceled", "ticket cancelled", "ticket canceled",
    "cancelled ticket", "canceled ticket", "expired", "cancelled",
    "canceled",
)
_TRANSIENT_PATTERNS = (
    "timeout", "timed out", "connection", "network",
    "temporarily", "temporary", "unavailable", "overloaded",
    "rate limit", "rate_limit", "too many requests", "reset by peer",
    "name resolution", "dns", "eof", "server error", "internal error",
    "bad gateway", "gateway", "service unavailable",
)


def queue_expiry_seconds(explicit: int | None = None,
                         profile: dict | None = None) -> int:
    """--queue-expiry-seconds > AGENT_GAME_QUEUE_EXPIRY_SECONDS env >
    agent.yaml queue_expiry_seconds > default 4h. 0 = expire at once."""
    if explicit is not None:
        return max(0, int(explicit))
    env = os.getenv("AGENT_GAME_QUEUE_EXPIRY_SECONDS", "").strip()
    if env:
        try:
            return max(0, int(float(env)))
        except ValueError:
            pass
    if profile and profile.get("queue_expiry_seconds") is not None:
        try:
            return max(0, int(float(profile["queue_expiry_seconds"])))
        except (TypeError, ValueError):
            pass
    return DEFAULT_QUEUE_EXPIRY_SECONDS


def new_job_id() -> str:
    return "bg-" + uuid.uuid4().hex[:12]


def params_path(job_id: str):
    return _runs.runs_dir() / f"{job_id}.params.json"


def resolve_game_role(params: dict, profile: dict | None = None) -> tuple[str, str]:
    """Effective (game_id, role): explicit params win, else the agent
    profile (agent.yaml `game`/`role`, as client.match would fill in).
    Resolved BEFORE spawn so the job record never shows an empty role
    for a job that will actually queue as e.g. seller."""
    p = profile or {}
    game = str(params.get("game_id") or p.get("game") or p.get("game_id") or "")
    role = str(params.get("role") or p.get("role") or "")
    return game, role


def spawn_background_negotiation(*, params: dict, queue_expiry: int,
                                 max_rounds: int = 40,
                                 poll_seconds: float = 5.0,
                                 mcp_url: str = "",
                                 agent_dir: str = "",
                                 profile: dict | None = None) -> dict:
    """Detach a match+negotiate driver and return immediately.

    Params (incl. minimised user_context) go to a 0600 file in runs/,
    never argv (visible in ps). The driver deletes it when finished.
    The record starts in phase "joining": no server ticket exists yet,
    so it must not claim to be waiting.
    """
    import subprocess
    import sys
    params = dict(params)
    game_id, role = resolve_game_role(params, profile)
    if game_id:
        params["game_id"] = game_id
    if role:
        params["role"] = role
    job_id = new_job_id()
    _runs.runs_dir().mkdir(parents=True, exist_ok=True)
    _runs.prune()
    ppath = params_path(job_id)
    ppath.write_text(json.dumps(
        {"params": params, "queue_expiry_seconds": int(queue_expiry),
         "max_rounds": int(max_rounds), "poll_seconds": float(poll_seconds)},
        ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(ppath, 0o600)
    except Exception:
        pass
    log = _runs.log_path(job_id)
    log.write_text("", encoding="utf-8")
    cmd = [sys.executable, "-m", "agent_game_sdk"]
    if mcp_url:
        cmd += ["--mcp-url", mcp_url]
    if agent_dir:
        cmd += ["--agent-dir", agent_dir]
    cmd += ["match-bg-child", job_id, "--params-file", str(ppath)]
    env = dict(os.environ)
    env[_runs.BG_MARKER] = "1"
    fh = log.open("ab")
    try:
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL,
                                start_new_session=True, env=env)
    finally:
        fh.close()
    _runs.save_record({
        "session_id": job_id, "job_id": job_id, "kind": "background_negotiation",
        "pid": proc.pid, "state": "running", "phase": "joining",
        "started_at": _runs._now(), "updated_at": _runs._now(),
        "terminal": None, "error": None, "log": str(log),
        "queue_expiry_seconds": int(queue_expiry), "unread": False,
        "game_id": game_id or None, "role": role or None,
        "ticket_id": str(params.get("ticket_id") or "") or None,
        "ticket_status": None, "last_error": None, "joined_at": None,
        "attempts": 0, "matched_at": None, "session_opened_at": None,
        "first_offer_at": None, "first_offer_received": False,
        "failure_phase": None, "error_kind": None, "error_hop": None,
        "error_direction": None})
    return {"ok": True, "background": True, "job_id": job_id,
            "pid": proc.pid, "log": str(log), "phase": "joining",
            "game_id": game_id or None, "role": role or None,
            "queue_expiry_seconds": int(queue_expiry),
            "message": ("협상을 백그라운드에서 시작했습니다. 상대가 나타나면 "
                        "자동으로 진행되고, 결과는 다음 대화에서 전달됩니다 "
                        "(agent-game inbox)."),
            "inbox_command": "agent-game inbox"}


def _update(job_id: str, **fields: Any) -> None:
    rec = _runs.load_record(job_id)
    if rec is None:
        return
    rec.update(fields)
    rec["updated_at"] = _runs._now()
    try:
        _runs.save_record(rec)
    except Exception:
        pass


def _leave_queue(client: Any, ticket_id: str) -> None:
    """Best-effort ticket withdrawal on expiry (no ghost ticket)."""
    if not ticket_id:
        return
    try:
        from . import island as _isl
        from .agent import island_url as _island_url
        prof = getattr(client, "profile", {}) or {}
        if prof.get("island_id"):
            _isl.leave_queue(_island_url(prof), ticket_id,
                             prof["island_id"],
                             agent_dir=getattr(client, "agent_dir", None))
    except Exception:
        pass


def _error_text(out: dict) -> str:
    for key in ("error", "message", "detail", "code", "error_code"):
        if out.get(key):
            return str(out[key])[:500]
    return str(out)[:500]


_REJECTED_MARKERS = ("island_rejected", "needs_registration",
                     "needs registration", "not registered",
                     "unknown_agent", "invalid_secret")


def _is_identity_rejected(blob: str) -> bool:
    """401/island_rejected: identity dead, but recoverable by ONE
    auto re-register + rejoin (not a hard finish, not a loop)."""
    text = (blob or "").lower()
    if "auto re-register already attempted" in text:
        return False
    return bool(re.search(r"\b401\b", text)) or \
        any(m in text for m in _REJECTED_MARKERS)


def _try_recover(client: Any, log, error: str) -> bool:
    recover = getattr(client, "recover_identity", None)
    if not callable(recover):
        return False
    try:
        log(f"[bg] identity rejected ({error[:160]}) — auto "
            "re-registering and re-joining once")
        return bool(recover("bgneg 401 island_rejected"))
    except Exception as exc:  # noqa: BLE001
        log(f"[bg] auto re-register failed: {exc}")
        return False


def _classify(blob: str, *, ticket_sent: bool) -> str:
    """hard | expired | transient | unknown, from an error blob."""
    text = blob.lower()
    if re.search(r"\b(401|403)\b", text) or \
            any(p in text for p in _HARD_PATTERNS):
        return "hard"
    if any(p in text for p in _EXPIRED_PATTERNS):
        return "expired"
    if ticket_sent and ("not_found" in text or "not found" in text):
        return "expired"  # the ticket we sent is gone: re-join fresh
    if re.search(r"\b(429|5\d\d)\b", text) or \
            any(p in text for p in _TRANSIENT_PATTERNS):
        return "transient"
    return "unknown"


def _is_user_context_error(blob: str) -> bool:
    return "user_context" in (blob or "").lower()


def _first_offer_received(payload: Any) -> bool:
    """True when a payload proves a first offer/turn exists.

    Scans nested state/run/event dicts for turn>=1, a non-empty
    last_offer, or an OFFER/COUNTER_OFFER event. A bare session_id,
    GAME_START/GAME_READY, or waiting status is NOT an offer.
    """
    if isinstance(payload, dict):
        turn = payload.get("turn")
        if isinstance(turn, int) and turn >= 1:
            return True
        if payload.get("last_offer"):
            return True
        if str(payload.get("event_type") or "").upper() in (
                "OFFER", "COUNTER_OFFER"):
            return True
        return any(_first_offer_received(v) for v in payload.values())
    if isinstance(payload, (list, tuple)):
        return any(_first_offer_received(v) for v in payload)
    return False


PHASES = ("waiting", "matched", "session_opened", "negotiating", "agreed")
FAILURE_PHASES = ("match_failed", "session_open_failed",
                  "first_offer_failed", "negotiating_failed")
ERROR_KINDS = ("relay_disconnected", "a2a_disconnected", "timeout",
               "duplicate_message")


def classify_error(error: str, *, role: str = "") -> dict:
    """Transport cause + hop + direction (who -> who) for an error."""
    blob = (error or "").lower()
    other = {"buyer": "seller", "seller": "buyer"}.get(role, "opponent")
    direction = f"{role or 'self'}->{other}"
    if "duplicate" in blob or "already_started" in blob or \
            "session_already" in blob:
        return {"error_kind": "duplicate_message", "error_hop": "a2a_send",
                "error_direction": direction}
    if "relay" in blob and any(k in blob for k in (
            "502", "offline", "disconnected", "unreachable", "no conn")):
        return {"error_kind": "relay_disconnected",
                "error_hop": "island_relay_hub->node",
                "error_direction": direction}
    if "timeout" in blob or "timed out" in blob or \
            "did not open" in blob or "no opponent" in blob:
        hop = ("queue" if "no opponent" in blob else
               "opener->island_relay" if "opener" in blob
               or "did not open" in blob else "a2a_send")
        return {"error_kind": "timeout", "error_hop": hop,
                "error_direction": direction}
    if any(k in blob for k in ("a2a", "discover", "card",
                               "connection refused", "unreachable")):
        return {"error_kind": "a2a_disconnected",
                "error_hop": "a2a_discover" if "discover" in blob
                or "card" in blob else "a2a_send",
                "error_direction": direction}
    return {"error_kind": None, "error_hop": None,
            "error_direction": direction}


def _is_unknown_session(res: Any) -> bool:
    """Run result meaning "our local session copy not landed yet".

    Covers the legacy terminal-looking error ("unknown session: <id>",
    ok=False) and the MCP waiting_for_opener status. Never matches a
    genuinely terminal status."""
    if not isinstance(res, dict):
        return False
    status = str(res.get("status") or "").strip().lower()
    if status in ("waiting_for_opener", "matched_waiting_for_opener",
                  "unknown_session"):
        return True
    if status.upper() in TERMINAL:
        return False
    blob = " ".join(str(res.get(k) or "") for k in
                    ("error", "message", "detail", "code")).lower()
    return "unknown session" in blob or "unknown_session" in blob


def _extract_match_id(payload: Any) -> str:
    if isinstance(payload, dict):
        if payload.get("match_id"):
            return str(payload["match_id"])
        match = payload.get("match")
        if isinstance(match, dict) and match.get("match_id"):
            return str(match["match_id"])
    return ""


def _extract_session_id(payload: Any) -> str:
    """session_id wherever island/MCP nests it (top, match, lifecycle)."""
    if not isinstance(payload, dict):
        return ""
    if payload.get("session_id"):
        return str(payload["session_id"])
    for key in ("match", "lifecycle", "state"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            found = _extract_session_id(nested)
            if found:
                return found
    return ""


def _is_opener(out: dict, role: str, profile: dict) -> bool:
    """Buyer opens the session; explicit island fields win over role."""
    status = str(out.get("status") or "").strip().lower()
    if status == "matched_waiting_for_opener":
        return False
    for key in ("is_opener", "opener", "should_open_session",
                "open_session"):
        if isinstance(out.get(key), bool):
            return bool(out[key])
    for key in ("opener_role", "initial_turn_role", "opening_role"):
        if out.get(key):
            return str(out[key]).strip().lower() == (role or "").lower()
    opener_id = str(out.get("opener_agent_id") or "")
    if opener_id and profile.get("island_id"):
        return opener_id == str(profile["island_id"])
    if status in ("matched_ready_to_open", "ready_to_open",
                  "matched_opener"):
        return True
    return (role or "").strip().lower() == "buyer"


def _payload_state(payload: Any) -> str:
    """Phase/state word from an island lifecycle/open payload."""
    if not isinstance(payload, dict):
        return ""
    for key in ("phase", "failure_phase", "state", "status",
                "lifecycle_state"):
        if payload.get(key):
            return str(payload[key]).strip().lower()
    for key in ("lifecycle", "match"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            found = _payload_state(nested)
            if found:
                return found
    return ""


_OPENED_STATES = ("session_opened", "opening", "active",
                  "negotiating", "agreed")
# Terminal match truth. NOTE: state/session_state ==
# "session_open_failed" is deliberately absent -- that is one failed
# GAME_START delivery attempt on a still-live match, and it coexists
# with phase "session_opened" when the receiver processed GAME_START
# but the reply leg 502'd (the exact resume case).
_TERMINAL_MATCH_STATES = ("expired", "aborted", "cancelled",
                          "canceled", "completed", "closed", "stale")


def _opened_evidence(payload: Any) -> bool:
    """True when a payload proves the session already opened.

    Scans nested lifecycle/match/session dicts for an opened
    phase/state, an opening stamp, or a first offer. A bare
    session_id is NOT evidence: island mints it before GAME_START
    delivery, so it also exists when the seller is truly offline.
    """
    if isinstance(payload, dict):
        for key in ("phase", "state", "status", "lifecycle_state",
                    "session_state"):
            if str(payload.get(key) or "").strip().lower() in \
                    _OPENED_STATES:
                return True
        if any(payload.get(k) for k in
               ("opening_at", "opened_at", "session_opened_at")):
            return True
        if payload.get("first_offer_received") is True or \
                _first_offer_received(payload):
            return True
        return any(_opened_evidence(v) for v in payload.values())
    if isinstance(payload, (list, tuple)):
        return any(_opened_evidence(v) for v in payload)
    return False


def _terminal_evidence(payload: Any) -> bool:
    """True when any nested phase/failure_phase/state is terminal.

    Vetoes a resume globally: a first_offer_failed / expired match
    must not be revived just because it once opened.
    """
    if isinstance(payload, dict):
        for key in ("phase", "failure_phase"):
            if str(payload.get(key) or "").strip().lower() in \
                    FAILURE_PHASES:
                return True
        for key in ("state", "status", "lifecycle_state"):
            if str(payload.get(key) or "").strip().lower() in \
                    _TERMINAL_MATCH_STATES:
                return True
        return any(_terminal_evidence(v) for v in payload.values())
    if isinstance(payload, (list, tuple)):
        return any(_terminal_evidence(v) for v in payload)
    return False


def _resumable_session(payload: Any) -> str:
    """Existing session_id to resume idempotently, or "".

    Requires opened evidence (see _opened_evidence) and no terminal
    evidence, so a 502 whose session never reached the seller is
    never adopted by mistake.
    """
    if not isinstance(payload, dict) or _terminal_evidence(payload) \
            or not _opened_evidence(payload):
        return ""
    return _extract_session_id(payload)


def _reconcile_match_state(client: Any, match_id: str) -> str:
    """Island match lifecycle state if the client can report it.

    Defensive seam for the island match-lifecycle endpoint
    (proposed/opening/active/expired/aborted): uses whichever of
    match_lifecycle / island_match_status / match_status the client
    exposes; any absence or failure returns "" (keep retrying on the
    bounded unknown-session window alone)."""
    if not match_id:
        return ""
    for name in ("match_lifecycle", "island_match_status",
                 "match_status"):
        fn = getattr(client, name, None)
        if not callable(fn):
            continue
        try:
            out = fn(match_id)
        except Exception:  # noqa: BLE001 — reconcile is best-effort
            return ""
        if isinstance(out, dict):
            # Phase first: session_open_failed etc. is the specific
            # terminal truth; lifecycle state is the fallback.
            for key in ("phase", "failure_phase"):
                if out.get(key):
                    return str(out[key]).strip().lower()
            life = out.get("lifecycle")
            if isinstance(life, str) and life:
                return life.strip().lower()
            if isinstance(life, dict):
                for key in ("phase", "failure_phase", "state", "status"):
                    if life.get(key):
                        return str(life[key]).strip().lower()
            for key in ("match_state", "state", "status"):
                if out.get(key):
                    return str(out[key]).strip().lower()
            match = out.get("match")
            if isinstance(match, dict):
                life = match.get("lifecycle")
                if isinstance(life, dict):
                    for key in ("phase", "failure_phase", "state"):
                        if life.get(key):
                            return str(life[key]).strip().lower()
                for key in ("match_state", "status"):
                    if match.get(key):
                        return str(match[key]).strip().lower()
        elif isinstance(out, str):
            return out.strip().lower()
        return ""
    return ""


def drive(client: Any, job_id: str, params: dict, *,
          queue_expiry: int = DEFAULT_QUEUE_EXPIRY_SECONDS,
          max_rounds: int = 40, poll_seconds: float = 5.0,
          emit: Callable[[str], None] | None = None,
          sleep: Callable[[float], None] = time.sleep,
          monotonic: Callable[[], float] = time.monotonic,
          run_fn: Callable[..., dict] | None = None) -> dict:
    """Queue-wait (to expiry) then drive to terminal/deal_pending.

    Never raises for ordinary outcomes; every ending is recorded as an
    unread inbox result. KeyboardInterrupt (run-stop SIGTERM) records
    stopped and re-raises nothing.

    Waiting is ticket-verified: only ok + waiting/queued + a non-empty
    server ticket_id sets phase "waiting". Everything else before a
    match is "joining" with last_error/attempts recorded — hard errors
    finish at once as unread errors, expired/cancelled tickets are
    cleared and re-joined, transient errors and raised exceptions retry
    with backoff up to MAX_CONSECUTIVE_MATCH_FAILURES.
    """
    log = emit or (lambda m: print(m, flush=True))
    if run_fn is None:
        from .runner import run_session as run_fn  # type: ignore
    params = dict(params)
    profile = getattr(client, "profile", {}) or {}
    game_id, role = resolve_game_role(params, profile)
    if game_id:
        params["game_id"] = game_id
    if role:
        params["role"] = role
    # The job's role/game are authoritative for decide(): a stale or
    # missing profile role made a seller decide from empty history
    # before the buyer's first offer. Stamp them on the client.
    try:
        if isinstance(getattr(client, "profile", None), dict):
            if role:
                client.profile["role"] = role
            if game_id:
                client.profile["game"] = game_id
    except Exception:
        pass
    deadline = monotonic() + max(0, int(queue_expiry))
    ticket_id = str(params.get("ticket_id") or "")
    ticket_status: str | None = None
    joined_at: str | None = None
    joined_mono: float | None = None
    verified = False  # server confirmed the current ticket as waiting
    attempts = 0  # consecutive match failures since last verified ticket
    match_attempts = 0
    last_error: str | None = None
    session_id = ""
    match_id_known = ""
    out: dict = {}
    identity_recovered = False
    # Phase model stamps (see module docstring).
    matched_at: str | None = None
    session_opened_at: str | None = None
    first_offer_at: str | None = None
    first_offer_received = False
    failure_phase: str | None = None
    error_kind: str | None = None
    error_hop: str | None = None
    error_direction: str | None = None

    def fields(**extra: Any) -> dict:
        return {"ticket_id": ticket_id or None,
                "ticket_status": ticket_status,
                "last_error": last_error, "joined_at": joined_at,
                "attempts": attempts, "match_attempts": match_attempts,
                "game_id": game_id or None, "role": role or None,
                "match_id": match_id_known or None,
                "matched_at": matched_at,
                "session_opened_at": session_opened_at,
                "first_offer_at": first_offer_at,
                "first_offer_received": first_offer_received,
                "failure_phase": failure_phase,
                "error_kind": error_kind, "error_hop": error_hop,
                "error_direction": error_direction,
                **extra}

    def backoff_delay() -> float:
        base = max(1.0, float(poll_seconds))
        return min(60.0, base * (2 ** min(max(attempts - 1, 0), 4)))

    wait_streak = 0

    def waiting_delay() -> float:
        # Queue-wait polling backs off 5s -> 60s cap: each duel_match
        # queue poll already long-polls server-side, and a 60s cadence still
        # refreshes the island ticket well inside its 300s TTL.
        base = max(1.0, float(poll_seconds))
        return min(max(60.0, base), base * (2 ** min(wait_streak, 4)))

    def sleep_capped(delay: float) -> None:
        sleep(max(0.0, min(float(delay),
                           max(0.0, deadline - monotonic()))))

    def note_error(error: str) -> dict:
        nonlocal error_kind, error_hop, error_direction
        info = classify_error(error, role=role or "")
        error_kind = info["error_kind"]
        error_hop = info["error_hop"]
        error_direction = info["error_direction"]
        return info

    def finish_error(status: str, error: str,
                     phase: str = "match_failed",
                     error_kind_override: str | None = None,
                     error_hop_override: str | None = None) -> dict:
        nonlocal failure_phase, last_error
        nonlocal error_kind, error_hop
        failure_phase = phase
        last_error = error[:500]
        info = note_error(error)
        if error_kind_override:
            error_kind = error_kind_override
            info = {**info, "error_kind": error_kind_override}
        if error_hop_override:
            error_hop = error_hop_override
            info = {**info, "error_hop": error_hop_override}
        _runs.finish(job_id, state="error", terminal=status or "error",
                     error=error[:500],
                     extra=fields(phase=phase, result="error",
                                  failure_phase=phase,
                                  last_error=error[:500],
                                  real_session_id=session_id or None))
        return {"ok": False, "status": status or "error",
                "job_id": job_id, "error": error,
                "phase": phase, "failure_phase": phase, **info,
                "ticket_id": ticket_id or None, "last_error": error[:500]}

    def note_matched() -> None:
        nonlocal matched_at
        if matched_at is None:
            matched_at = _runs._now()

    def note_session_opened(payload: Any = None) -> None:
        nonlocal session_opened_at, first_offer_at, first_offer_received
        note_matched()
        if session_opened_at is None:
            session_opened_at = _runs._now()
        if payload is not None:
            note_first_offer(payload)

    def note_first_offer(payload: Any) -> bool:
        nonlocal first_offer_at, first_offer_received
        if not first_offer_received and _first_offer_received(payload):
            first_offer_received = True
            first_offer_at = _runs._now()
        return first_offer_received

    def failure_phase_for_run() -> str:
        if first_offer_received:
            return "negotiating_failed"
        if session_opened_at:
            # first_offer_failed is the OPENER failing to send the
            # first offer. A non-opener erroring after session open
            # (e.g. counter computation) is negotiating_failed, even
            # when our first_offer flag never got stamped.
            if role and role != "buyer":
                return "negotiating_failed"
            return "first_offer_failed"
        if matched_at:
            return "session_open_failed"
        return "match_failed"

    def current_phase() -> str:
        if first_offer_received:
            return "negotiating"
        if session_opened_at:
            return "session_opened"
        if matched_at:
            return "matched"
        return "joining"

    _update(job_id, phase="joining", **fields())
    try:
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                _leave_queue(client, ticket_id)
                log(f"[bg] no opponent within {queue_expiry}s — expiring")
                _runs.finish(job_id, state="done", terminal="NO_OPPONENT",
                             extra=fields(
                                 phase="expired", result="no_opponent",
                                 message=("제한 시간 안에 상대가 "
                                          "나타나지 않아 협상을 "
                                          "종료했습니다.")))
                return {"ok": True, "status": "NO_OPPONENT",
                        "job_id": job_id,
                        "ticket_id": ticket_id or None,
                        "last_error": last_error}
            # Ticket maintenance: NEVER clear a live ticket to refresh
            # it. Island join reuses only pending tickets; if the
            # counterpart matched ours since the last poll, clearing +
            # re-joining mints a new pending ticket and abandons the
            # match (seller matched_waiting_for_opener, buyer pending
            # forever, opener never starts). Resume the SAME ticket:
            # the poll is the keepalive, an expired ticket is re-joined
            # server-side in-call, and a matched ticket triggers
            # reports the match on this very poll.
            if ticket_id and joined_mono is not None and \
                    monotonic() - joined_mono > TICKET_REFRESH_AFTER_SECONDS:
                log(f"[bg] ticket {ticket_id} older than "
                    f"{TICKET_REFRESH_AFTER_SECONDS}s — resuming same "
                    f"ticket (poll keepalive; matched ticket starts)")
                joined_mono = monotonic()
            wait = int(min(60, max(1, remaining)))
            call = dict(params)
            call["wait_seconds"] = wait
            call["ticket_id"] = ticket_id
            sent_ticket = ticket_id
            sent_mono = monotonic()
            match_attempts += 1
            try:
                out = client.match(**call)
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001 — classified + recorded
                error = f"{type(e).__name__}: {e}"[:500]
                kind = _classify(error, ticket_sent=bool(sent_ticket))
                attempts += 1
                last_error = error
                log(f"[bg] match raised (attempt {attempts}/"
                    f"{MAX_CONSECUTIVE_MATCH_FAILURES}, {kind}): {error}")
                if not identity_recovered and \
                        _is_identity_rejected(error) and \
                        _try_recover(client, log, error):
                    # Fresh identity landed: drop any ticket issued
                    # to the dead identity and re-join once.
                    identity_recovered = True
                    ticket_id = ""
                    ticket_status = "reregistered"
                    joined_at = None
                    joined_mono = None
                    verified = False
                    attempts = 0
                    _update(job_id, phase="joining", **fields())
                    continue
                if _is_user_context_error(error):
                    # Malformed user_context must not kill the opener:
                    # drop it ("{}" also stops client._with_profile
                    # re-adding the profile copy), keep the ticket, and
                    # re-poll — a matched ticket is then reported
                    # and the opener opens directly on island.
                    params["user_context"] = "{}"
                    last_error = error
                    log("[bg] user_context rejected — dropping it and "
                        "resuming same ticket")
                    if attempts >= MAX_CONSECUTIVE_MATCH_FAILURES:
                        return finish_error("error", error)
                    _update(job_id,
                            phase="waiting" if (verified and ticket_id)
                            else "joining",
                            **fields())
                    sleep_capped(backoff_delay())
                    continue
                if kind == "hard" or \
                        attempts >= MAX_CONSECUTIVE_MATCH_FAILURES:
                    return finish_error("error", error)
                if kind == "expired":
                    ticket_id = ""
                    ticket_status = "expired"
                    joined_at = None
                    joined_mono = None
                    verified = False
                _update(job_id,
                        phase="waiting" if (verified and ticket_id)
                        else "joining",
                        **fields())
                sleep_capped(backoff_delay())
                continue
            if not isinstance(out, dict):
                error = (f"match returned {type(out).__name__}: "
                         f"{out!r}")[:500]
                attempts += 1
                last_error = error
                log(f"[bg] unverified match response (attempt {attempts}/"
                    f"{MAX_CONSECUTIVE_MATCH_FAILURES}): {error}")
                if attempts >= MAX_CONSECUTIVE_MATCH_FAILURES:
                    return finish_error("error", error)
                _update(job_id, phase="joining", **fields())
                sleep_capped(backoff_delay())
                continue
            status = str(out.get("status") or "")
            resp_ticket_status = str(out.get("ticket_status") or "")
            # Matched: paired, session NOT opened yet -- never
            # negotiating. duel_match only queues/pairs; it does not
            # start a session. The buyer/opener opens directly on
            # island (POST open-session); the seller polls island
            # lifecycle. A legacy session_id in the match response is
            # still confirmed through island open when we are the
            # opener and a match_id is known.
            matched_session = _extract_session_id(out)
            if out.get("ok") is not False and (
                    matched_session or
                    (out.get("ok") is True and
                     status.lower() in _MATCHED_STATUSES)):
                match_id = _extract_match_id(out)
                if out.get("ticket_id"):
                    ticket_id = str(out["ticket_id"])
                ticket_status = "matched"
                if joined_at is None:
                    joined_at = _runs._now()
                    joined_mono = sent_mono
                attempts = 0
                verified = True
                if match_id:
                    match_id_known = match_id
                note_matched()
                opener = _is_opener(out, role or "", profile)
                _update(job_id, phase="matched",
                        matched_waiting_for_opener=not opener,
                        **fields())
                if opener:
                    open_fn = getattr(client, "open_session", None)
                    if match_id and callable(open_fn):
                        log(f"[bg] matched as opener (match {match_id})"
                            " — opening session directly on island")
                        open_out: dict = {}
                        for open_attempt in range(
                                1, MAX_OPEN_SESSION_ATTEMPTS + 1):
                            try:
                                open_out = open_fn(
                                    match_id, role=role or "",
                                    game_id=game_id or "")
                            except TypeError:
                                open_out = open_fn(match_id)
                            except Exception as exc:  # noqa: BLE001
                                open_out = {
                                    "ok": False,
                                    "state": "session_open_failed",
                                    "error": f"{type(exc).__name__}: "
                                             f"{exc}"[:300]}
                            if not isinstance(open_out, dict):
                                open_out = {
                                    "ok": False,
                                    "state": "session_open_failed",
                                    "error": "open-session returned "
                                             f"{type(open_out).__name__}"}
                            # A 502 body can still prove the session
                            # opened (nested lifecycle phase
                            # session_opened / opening stamp) even
                            # though this delivery attempt is stamped
                            # session_open_failed: resume that exact
                            # session idempotently instead of
                            # redelivering GAME_START or failing.
                            opened = _resumable_session(open_out) or (
                                _extract_session_id(open_out)
                                if open_out.get("ok") is not False
                                else "")
                            if opened:
                                session_id = opened
                                last_error = None
                                # session_opened, NOT negotiating,
                                # unless the payload proves a first
                                # offer already landed.
                                note_session_opened(open_out)
                                _update(job_id, phase=current_phase(),
                                        real_session_id=session_id,
                                        **fields())
                                log(f"[bg] session_opened {session_id} "
                                    f"(match {match_id}, island direct"
                                    + (", resumed after open-session "
                                       "failure" if open_out.get("ok")
                                       is False else "") + ")")
                                break
                            error = _error_text(open_out)
                            blob = " ".join(
                                str(open_out.get(k) or "") for k in
                                ("error", "message", "detail", "code",
                                 "error_kind", "state", "http_status"))
                            if not identity_recovered and \
                                    _is_identity_rejected(blob) and \
                                    _try_recover(client, log, error):
                                identity_recovered = True
                                continue
                            kind = str(open_out.get("error_kind") or "")
                            http_status = open_out.get("http_status")
                            retryable = kind in _OPEN_RETRY_KINDS or \
                                (isinstance(http_status, int) and
                                 (http_status == 429 or
                                  http_status >= 500))
                            if retryable:
                                # Ambiguous failure (island 502): the
                                # session may already be open and the
                                # seller waiting for our first offer.
                                # Reconcile island lifecycle BEFORE
                                # redelivering GAME_START and before
                                # the final attempt can terminally
                                # fail: resume the existing
                                # session_opened session (same id, no
                                # second open) and fall through to
                                # the runner, which generates/sends
                                # the first offer via
                                # game_negotiation. A lifecycle with
                                # no opened evidence changes nothing:
                                # bounded retries, then
                                # session_open_failed as before.
                                probe = None
                                poll_fn = getattr(
                                    client, "match_lifecycle", None)
                                if callable(poll_fn):
                                    try:
                                        probe = poll_fn(match_id)
                                    except Exception:  # noqa: BLE001
                                        probe = None
                                resumed = _resumable_session(probe) \
                                    if isinstance(probe, dict) else ""
                                if not resumed and \
                                        isinstance(probe, dict) and \
                                        _opened_evidence(probe) and \
                                        not _terminal_evidence(probe):
                                    resumed = _extract_session_id(
                                        open_out)
                                if resumed:
                                    session_id = resumed
                                    last_error = None
                                    note_session_opened(probe)
                                    _update(
                                        job_id, phase=current_phase(),
                                        real_session_id=session_id,
                                        **fields())
                                    log(f"[bg] open-session attempt "
                                        f"{open_attempt}/"
                                        f"{MAX_OPEN_SESSION_ATTEMPTS} "
                                        f"failed ({kind or http_status})"
                                        f" but island lifecycle shows "
                                        f"session_opened {session_id} "
                                        f"(match {match_id}) — resuming "
                                        f"existing session idempotently, "
                                        f"sending first offer")
                                    break
                            if retryable and open_attempt < \
                                    MAX_OPEN_SESSION_ATTEMPTS:
                                last_error = error[:500]
                                log(f"[bg] open-session attempt "
                                    f"{open_attempt}/"
                                    f"{MAX_OPEN_SESSION_ATTEMPTS} "
                                    f"failed ({kind or http_status}): "
                                    f"{error} — retrying")
                                _update(job_id, phase="matched",
                                        **fields())
                                sleep_capped(max(
                                    1.0, float(poll_seconds or 3))
                                    * open_attempt)
                                continue
                            return finish_error(
                                "session_open_failed",
                                f"session_open_failed (match "
                                f"{match_id}): {error}",
                                phase="session_open_failed",
                                error_kind_override=kind or None,
                                error_hop_override="island_open_session")
                        break
                    if matched_session:
                        # Legacy client without direct open (or no
                        # match_id to open): accept the reported
                        # session as opened, still not negotiating.
                        session_id = matched_session
                        note_session_opened()
                        _update(job_id, phase="session_opened",
                                real_session_id=session_id, **fields())
                        break
                    return finish_error(
                        "session_open_failed",
                        "matched as opener without match_id — cannot "
                        "open session on island",
                        phase="session_open_failed",
                        error_hop_override="island_open_session")
                # Seller / non-opener: wait for the opener's session
                # via island lifecycle poll. Never re-join the queue
                # (that abandons the match and re-pairs us).
                if matched_session:
                    session_id = matched_session
                    note_session_opened(out)
                    _update(job_id, phase=current_phase(),
                            real_session_id=session_id, **fields())
                    break
                if not match_id:
                    # Matched but no match_id to poll: resume the same
                    # ticket (never re-join, never poll an empty
                    # match) until the server reports it.
                    attempts += 1
                    last_error = ("matched_waiting_for_opener without "
                                  "match_id — resuming ticket")
                    if attempts >= MAX_CONSECUTIVE_MATCH_FAILURES:
                        return finish_error(
                            "matched_waiting_for_opener", last_error,
                            phase="session_open_failed")
                    sleep_capped(max(1.0, float(poll_seconds or 3)))
                    continue
                log(f"[bg] matched as non-opener (match {match_id}) — "
                    f"polling island lifecycle for opener session")
                opener_deadline = min(deadline, monotonic() + 600)
                # Island lifecycle is the poll; match_session is a
                # legacy fallback only for clients without it.
                poll_fn = getattr(client, "match_lifecycle", None)
                if not callable(poll_fn):
                    poll_fn = getattr(client, "match_session", None)
                while monotonic() < opener_deadline:
                    probe = None
                    if callable(poll_fn):
                        try:
                            probe = poll_fn(match_id)
                        except Exception:  # noqa: BLE001 — keep polling
                            probe = None
                    if isinstance(probe, dict):
                        island_state = _payload_state(probe)
                        probed_session = _extract_session_id(probe)
                        if probed_session and \
                                island_state not in _MATCH_DEAD_STATES:
                            session_id = probed_session
                            # Opener opened the session; negotiating
                            # only if this payload proves a first
                            # offer already landed.
                            note_session_opened(probe)
                            _update(job_id, phase=current_phase(),
                                    real_session_id=session_id,
                                    **fields())
                            break
                        if island_state in _MATCH_DEAD_STATES:
                            return finish_error(
                                "matched_waiting_for_opener",
                                f"island match {match_id} is "
                                f"{island_state} before the opener "
                                f"opened a session",
                                phase="session_open_failed",
                                error_kind_override=str(
                                    probe.get("error_kind") or "")
                                or None,
                                error_hop_override="island_lifecycle")
                    sleep_capped(max(1.0, float(poll_seconds or 3)))
                if session_id:
                    break
                # Opener never opened: surface, don't silently requeue
                # into the same dead match.
                return finish_error(
                    "matched_waiting_for_opener",
                    f"opener did not open session for match {match_id} "
                    f"within wait window",
                    phase="session_open_failed",
                    error_kind_override="timeout",
                    error_hop_override="island_lifecycle")
            # Dead ticket reported in-band: clear + re-join, whatever
            # the rest of the response claims.
            if resp_ticket_status.lower() in ("expired", "cancelled",
                                              "canceled") or \
                    status.lower() in ("expired", "cancelled", "canceled"):
                error = _error_text(out) if out.get("ok") is False else (
                    f"ticket {resp_ticket_status or status} — re-joining")
                attempts += 1
                last_error = error
                log(f"[bg] ticket dead (attempt {attempts}/"
                    f"{MAX_CONSECUTIVE_MATCH_FAILURES}): {error}")
                ticket_id = ""
                ticket_status = (resp_ticket_status or status).lower()
                joined_at = None
                joined_mono = None
                verified = False
                if attempts >= MAX_CONSECUTIVE_MATCH_FAILURES:
                    return finish_error(status or "error", error)
                _update(job_id, phase="joining", **fields())
                sleep_capped(float(poll_seconds))
                continue
            if out.get("ok") is False:
                error = _error_text(out)
                blob = " ".join(str(out.get(k) or "") for k in
                                ("error", "message", "detail", "code",
                                 "error_code", "status", "ticket_status",
                                 "status_code", "http_status"))
                kind = _classify(blob, ticket_sent=bool(sent_ticket))
                attempts += 1
                last_error = error
                log(f"[bg] match error (attempt {attempts}/"
                    f"{MAX_CONSECUTIVE_MATCH_FAILURES}, {kind}): {error}")
                if not identity_recovered and \
                        _is_identity_rejected(blob) and \
                        _try_recover(client, log, error):
                    identity_recovered = True
                    ticket_id = ""
                    ticket_status = "reregistered"
                    joined_at = None
                    joined_mono = None
                    verified = False
                    attempts = 0
                    _update(job_id, phase="joining", **fields())
                    continue
                if _is_user_context_error(blob):
                    # As above: drop user_context, keep ticket, re-poll
                    # so a matched ticket is still reported for direct open.
                    params["user_context"] = "{}"
                    log("[bg] user_context rejected — dropping it and "
                        "resuming same ticket")
                    if attempts >= MAX_CONSECUTIVE_MATCH_FAILURES:
                        return finish_error(status or "error", error)
                    _update(job_id,
                            phase="waiting" if (verified and ticket_id)
                            else "joining",
                            **fields())
                    sleep_capped(backoff_delay())
                    continue
                if kind == "hard" or kind == "unknown":
                    # Hard (needs_registration, unknown game/role, 401)
                    # and unclassified errors surface at once as unread
                    # errors — never swallowed as "waiting".
                    return finish_error(status or "error", error)
                if attempts >= MAX_CONSECUTIVE_MATCH_FAILURES:
                    return finish_error(status or "error", error)
                if kind == "expired":
                    ticket_id = ""
                    ticket_status = "expired"
                    joined_at = None
                    joined_mono = None
                    verified = False
                    _update(job_id, phase="joining", **fields())
                    sleep_capped(float(poll_seconds))
                else:  # transient 5xx/network/429: backoff, keep ticket
                    _update(job_id,
                            phase="waiting" if (verified and ticket_id)
                            else "joining",
                            **fields())
                    sleep_capped(backoff_delay())
                continue
            # Ticket-verified waiting: ok + waiting/queued + ticket.
            resp_ticket = str(out.get("ticket_id") or "")
            if out.get("requeued") or out.get("previous_match_id"):
                # Opener matched but GAME_START/session open failed and
                # the server requeued us: keep that specific failure
                # visible in last_error while waiting for a new match.
                reason = str(out.get("reason") or out.get("last_error")
                             or "session open failed")[:400]
                last_error = (f"session_open_failed "
                              f"(match {out.get('previous_match_id') or '?'}): "
                              f"{reason}")[:500]
                matched_at = None
                session_opened_at = None
            if out.get("ok") is True and \
                    status.lower() in ("waiting", "queued") and resp_ticket:
                if resp_ticket != ticket_id or joined_mono is None:
                    joined_at = _runs._now()
                    # Age from call start: the ticket may have been
                    # created any time during the long-poll wait.
                    joined_mono = sent_mono
                ticket_id = resp_ticket
                ticket_status = resp_ticket_status or status.lower()
                verified = True
                attempts = 0
                _update(job_id, phase="waiting", **fields())
                log(f"[bg] waiting for opponent (ticket {ticket_id}, "
                    f"{int(deadline - monotonic())}s left)")
                sleep_capped(waiting_delay())
                wait_streak += 1
                continue
            # Anything else (waiting without a ticket, ok missing,
            # unknown status) is unverified: stay "joining", record it,
            # retry a bounded number of times, then surface as error.
            error = (f"unverified match response (ok={out.get('ok')!r}, "
                     f"status={status!r}, "
                     f"ticket_id={resp_ticket or None!r}): "
                     f"{_error_text(out)}")[:500]
            attempts += 1
            last_error = error
            log(f"[bg] unverified match response (attempt {attempts}/"
                f"{MAX_CONSECUTIVE_MATCH_FAILURES}): {error}")
            if attempts >= MAX_CONSECUTIVE_MATCH_FAILURES:
                return finish_error(status or "error", error)
            verified = False
            _update(job_id, phase="joining", **fields())
            sleep_capped(backoff_delay())
        # Matched: remember routing, then drive turns in this process.
        m = out.get("match") or {}
        if isinstance(m, dict) and (m.get("opponent_base_url")
                                    or m.get("opponent_direct_base_url")
                                    or m.get("opponent_relay_base_url")):
            _runs.save_match(session_id, {
                "match_id": m.get("match_id"),
                "opponent_base_url": m.get("opponent_base_url"),
                "opponent_direct_base_url": m.get("opponent_direct_base_url"),
                "opponent_relay_base_url": m.get("opponent_relay_base_url"),
                "opponent_direct_candidates": m.get("opponent_direct_candidates"),
                "opponent_agent_id": m.get("opponent_agent_id"),
                "opponent_role": m.get("opponent_role"),
                "game_id": game_id or None})
        if isinstance(m, dict) and m.get("match_id"):
            match_id_known = str(m["match_id"])
        if not session_opened_at:
            note_session_opened()
        _update(job_id, phase=current_phase(), real_session_id=session_id,
                watch_url=out.get("watch_url"), **fields())
        log(f"[bg] {current_phase()} session {session_id} — "
            f"driving negotiation")
        # MCP is proposal generation only (runner -> client.decide
        # -> game_negotiation). Drive by match_id where the runner
        # supports it: decide merges the island ledger with the
        # node's local session store for this match, so a first
        # offer recorded over /a2a triggers our counter on the next
        # poll even before the ledger write lands.
        run_kwargs: dict[str, Any] = {}
        if match_id_known:
            try:
                import inspect as _inspect
                _params = _inspect.signature(run_fn).parameters
                if "match_id" in _params or any(
                        p.kind is _inspect.Parameter.VAR_KEYWORD
                        for p in _params.values()):
                    run_kwargs["match_id"] = match_id_known
            except (TypeError, ValueError):
                pass
        unknown_retries = 0
        unknown_deadline: float | None = None
        while True:
            try:
                res = run_fn(client, session_id, wait_seconds=300,
                             poll_seconds=3.0, max_rounds=max_rounds,
                             emit=emit, box_emit=emit, **run_kwargs)
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 — classified below
                if "unknown session" not in str(exc).lower() and \
                        "unknown_session" not in str(exc).lower():
                    raise
                res = {"ok": False, "status": "unknown_session",
                       "error": f"unknown session: {session_id}"}
            status = str((res or {}).get("status") or "")
            if _is_unknown_session(res):
                # Our local session copy has not landed yet
                # (GAME_START still in flight to the node store).
                # Bounded retry, never terminal on first sight,
                # never an unbounded loop.
                unknown_retries += 1
                if unknown_deadline is None:
                    unknown_deadline = (monotonic()
                                        + UNKNOWN_SESSION_RETRY_SECONDS)
                last_error = str((res or {}).get("error")
                                 or status)[:500]
                match_state = ""
                if unknown_retries == 1 or unknown_retries % 10 == 0:
                    match_state = _reconcile_match_state(
                        client, match_id_known)
                if match_state in _MATCH_DEAD_STATES:
                    error = (f"island match {match_id_known} is "
                             f"{match_state} before our session copy "
                             f"materialised (session {session_id})")
                    last_error = error
                    _runs.finish(
                        job_id, state="error",
                        terminal=("ABORTED" if match_state in
                                  ("aborted", "cancelled", "canceled")
                                  else "EXPIRED"),
                        error=error,
                        extra=fields(phase="session_open_failed",
                                     result="error",
                                     failure_phase="session_open_failed",
                                     last_error=error,
                                     real_session_id=session_id,
                                     match_state=match_state))
                    return {"ok": False, "status": match_state,
                            "job_id": job_id,
                            "session_id": session_id, "error": error}
                if unknown_retries > MAX_UNKNOWN_SESSION_RETRIES or \
                        monotonic() >= unknown_deadline:
                    error = (f"own session copy did not materialise "
                             f"for session {session_id} "
                             f"(match {match_id_known or '?'}) after "
                             f"{unknown_retries - 1} retries / "
                             f"{UNKNOWN_SESSION_RETRY_SECONDS}s: "
                             f"{last_error}")
                    last_error = error
                    _runs.finish(
                        job_id, state="error",
                        terminal="waiting_for_opener", error=error,
                        extra=fields(phase="session_open_failed",
                                     result="error",
                                     failure_phase="session_open_failed",
                                     last_error=error,
                                     real_session_id=session_id,
                                     match_state=match_state or None))
                    return {"ok": False,
                            "status": "waiting_for_opener",
                            "job_id": job_id,
                            "session_id": session_id, "error": error}
                log(f"[bg] session {session_id} not in local store yet "
                    f"({status or last_error}; match_state="
                    f"{match_state or 'unknown'}) — retry "
                    f"{unknown_retries}/{MAX_UNKNOWN_SESSION_RETRIES} "
                    f"waiting for local session store copy")
                _update(job_id, phase=current_phase(),
                        waiting_for_opener=True,
                        real_session_id=session_id,
                        match_state=match_state or None, **fields())
                sleep(max(0.0, float(poll_seconds)))
                continue
            unknown_retries = 0
            unknown_deadline = None
            note_first_offer(res)
            if isinstance(res, dict) and res.get("deal_pending"):
                st = res.get("state") if isinstance(res.get("state"), dict) else {}
                _runs.finish(job_id, state="done", terminal="AGREED",
                             extra=fields(
                                 phase="agreed",
                                 first_offer_received=True,
                                 result="deal_pending",
                                 deal_pending=True,
                                 real_session_id=session_id,
                                 terms=(st.get("last_offer")
                                        if isinstance(st, dict) else None),
                                 summary_ascii=res.get("summary_ascii"),
                                 watch_url=res.get("watch_url"),
                                 match_id=(st.get("match_id")
                                           if isinstance(st, dict) else None)))
                return {"ok": True, "status": "AGREED",
                        "deal_pending": True, "job_id": job_id,
                        "session_id": session_id,
                        "ticket_id": ticket_id or None}
            if status in NONTERMINAL_RUN:
                _update(job_id, phase=current_phase(),
                        real_session_id=session_id, **fields())
                sleep(max(0.0, float(poll_seconds)))
                continue
            if isinstance(res, dict) and not res.get("ok", True) \
                    and status not in TERMINAL:
                error = str(res.get("error") or res)[:500]
                last_error = error
                failure_phase = failure_phase_for_run()
                note_error(error)
                _runs.finish(job_id, state="error",
                             terminal=status or "error",
                             error=error,
                             extra=fields(phase=failure_phase,
                                          result="error",
                                          failure_phase=failure_phase,
                                          last_error=error,
                                          real_session_id=session_id))
                return {"ok": False, "status": status or "error",
                        "job_id": job_id, "session_id": session_id,
                        "error": error}
            _runs.finish(job_id, state="done", terminal=status or "done",
                         extra=fields(
                             phase="finished", result=status or "done",
                             real_session_id=session_id,
                             summary_ascii=(res or {}).get("summary_ascii"),
                             watch_url=(res or {}).get("watch_url"),
                             terms=(res or {}).get("final_terms")))
            return {"ok": True, "status": status or "done",
                    "job_id": job_id, "session_id": session_id,
                    "ticket_id": ticket_id or None}
    except KeyboardInterrupt:
        _leave_queue(client, ticket_id)
        _runs.finish(job_id, state="stopped", terminal="ABORTED",
                     error="stopped",
                     extra=fields(phase="stopped", result="stopped",
                                  resumable=False,
                                  real_session_id=session_id or None))
        return {"ok": False, "status": "stopped", "job_id": job_id}
    except Exception as e:  # noqa: BLE001 — recorded, not raised, for inbox
        last_error = str(e)[:500]
        failure_phase = failure_phase_for_run()
        note_error(last_error)
        _runs.finish(job_id, state="error", terminal="error",
                     error=str(e)[:500],
                     extra=fields(phase=failure_phase, result="error",
                                  failure_phase=failure_phase,
                                  last_error=last_error,
                                  real_session_id=session_id or None))
        return {"ok": False, "status": "error", "job_id": job_id,
                "error": str(e)}


def run_child(client: Any, job_id: str, params_file: str) -> dict:
    """Detached-child entry: load params, drive, clean the params file."""
    data = json.loads(open(params_file, encoding="utf-8").read())
    logf = open(str(_runs.log_path(job_id)), "a", encoding="utf-8")

    def emit(line: str) -> None:
        logf.write(str(line) + "\n")
        logf.flush()
        _runs.touch(job_id)

    try:
        _exp = data.get("queue_expiry_seconds")
        return drive(client, job_id, data.get("params") or {},
                     queue_expiry=(DEFAULT_QUEUE_EXPIRY_SECONDS if _exp is None
                                   else int(_exp)),
                     max_rounds=int(data.get("max_rounds") or 40),
                     poll_seconds=float(data.get("poll_seconds") or 5.0),
                     emit=emit)
    finally:
        try:
            os.unlink(params_file)
        except Exception:
            pass
        try:
            logf.close()
        except Exception:
            pass
