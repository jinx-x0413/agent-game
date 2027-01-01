"""agent-game node: YOUR A2A citizen (localhost, default :413).

What it is:
  - YOUR card (/.well-known/agent-card.json, your name/role/game)
  - YOUR /a2a endpoint (receives GAME_START/offers when opponents initiate)
  - YOUR island heartbeat (your creds, your name)

What it is NOT: it holds no negotiation brain and relays nothing to
MCP. Inbound A2A session messages are handled locally
(session_store): GAME_START is acked with GAME_READY at once, offers
are recorded to the local session store file shared with the bgneg
runner, and the runner's poll (client.decide -> game_negotiation,
the ONLY MCP proposal path) generates the counter. No JEV key or
private conditions ever travel on the inbound path.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import __code_fingerprint__, __version__
from .liveness import pid_alive

DEFAULT_PORT = int(os.getenv("NODE_PORT", "413"))
CONFIG_DIR = Path.home() / ".config" / "agent-game-sdk"
# legacy single-node files (read as fallback only, never written anymore)
PID_FILE = CONFIG_DIR / "node.pid"
LOG_FILE = CONFIG_DIR / "node.log"

# --- lifecycle settings (I1/I3/I5) -----------------------------------------
# NODE_IDLE_TTL=0 keeps the node up forever (shared/always-on hosts).

def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def idle_ttl(agent_dir: str | None = None) -> float:
    """Seconds without REAL activity before the node stops by itself.

    Precedence: NODE_IDLE_TTL env > agent.yaml `node_idle_ttl` > 1800
    (30 min). 0 = never (shared/always-on hosts). Heartbeat, island
    polling, relay keepalive and status probes do NOT count as activity
    (see _is_activity) — otherwise the node's own polling would keep it
    alive forever as a zombie after the agent host closes.
    """
    if os.getenv("NODE_IDLE_TTL", "").strip():
        return _env_float("NODE_IDLE_TTL", 1800.0)
    try:
        prof = _profile(agent_dir)
        if prof.get("node_idle_ttl") is not None:
            return float(prof["node_idle_ttl"])
    except Exception:
        pass
    return 1800.0


# Paths that are polling/keepalive, never activity: island monitoring
# (card, match-session), our own CLI probes (status/health), relay
# bookkeeping. Counting these reset the idle timer on every poll, so
# idle shutdown could never trigger while island was watching.
_POLLING_PATHS = ("/.well-known/agent-card.json", "/node/status",
                  "/node/health", "/node/relay",
                  "/api/agent-game/match-session/")


def _is_activity(method: str, path: str) -> bool:
    """True only for real negotiation/session/user-triggered events.

    POST /a2a (inbound offer, direct or relay-dispatched) and the
    explicit /node/touch heartbeat count. Every GET poll, the island
    heartbeat POST the node sends itself, and relay ping/pong frames
    (which never reach this app) do not.
    """
    path = (path or "").rstrip("/") or "/"
    if path == "/node/touch":
        return True
    if (method or "").upper() == "POST" and path == "/a2a":
        return True
    return False


def heartbeat_grace() -> float:
    """Slack on top of TTL so a caller's heartbeat in flight is not cut off."""
    return _env_float("NODE_HEARTBEAT_GRACE", 90.0)


def shutdown_wait() -> float:
    """Seconds to wait for a graceful stop before SIGKILL (I5)."""
    return _env_float("NODE_SHUTDOWN_WAIT", 5.0)


# Runtime activity state of THIS node process. `last_active` is what the idle
# timer reads; the lease file carries the same number for other processes and
# for a human reading node-status.
_RUNTIME: dict[str, Any] = {
    "pid": os.getpid(),
    "started": time.monotonic(),
    "started_at": datetime.now(timezone.utc).isoformat(),
    "last_active": time.monotonic(),
    "inflight": 0,
    "lease_written": 0.0,
    "exit_reason": "",
}


def _pid_file(port: int) -> Path:
    """Per-port pid file — what makes several nodes coexist on one PC."""
    return CONFIG_DIR / f"node-{port}.pid"


def _log_file(port: int) -> Path:
    return CONFIG_DIR / f"node-{port}.log"


def _lease_file(port: int) -> Path:
    """Last-activity lease: memory state made visible across processes."""
    return CONFIG_DIR / f"node-{port}.lease.json"

_card_cache: dict[str, Any] = {}


def _profile(agent_dir: str | None = None) -> dict:
    from .agent import load_agent
    return load_agent(agent_dir)


def _mcp_base(prof: dict) -> str:
    """MCP address from the profile/env; raises when never configured."""
    from .agent import mcp_url as _resolve
    return _resolve(prof)


def _mcp_root(prof: dict) -> str:
    """MCP root, validated as a REMOTE address (https, or dev-flag loopback)."""
    from . import tls as _tls
    base = _tls.require_mcp_url(_mcp_base(prof))
    return base[:-len("/mcp")] if base.endswith("/mcp") else base


def _node_url(prof: dict, port: int) -> str:
    try:
        from .agent import effective_node_url as _eff
        base, _ = _eff(prof, port)
        return base
    except Exception:
        return str(prof.get("node_url") or f"http://127.0.0.1:{port}").rstrip("/")


async def fetch_card(prof: dict) -> dict:
    """Public game catalog from YOUR MCP server, personalized here."""
    from . import http_client as _hc
    url = _mcp_root(prof) + "/v1/card"
    c = await _hc.async_client(url, timeout=15.0)
    r = await c.get(url, timeout=15.0)
    r.raise_for_status()
    return r.json()


def personalize_card(card: dict, prof: dict, port: int) -> dict:
    """This node's card: relay endpoint default, direct as candidates.

    supportedInterfaces[0] is the island relay entry (reachable via
    the outbound wss, no public address needed); direct/LAN/public
    candidates follow for the background probe + upgrade. The public
    base is used verbatim (no local port appended, no scheme rewrite)
    — previously every interface was overwritten with the local
    node_url, ignoring public_base_url entirely.
    """
    import copy

    from .agent import direct_candidates as _candidates
    from .agent import island_url as _island_url
    from .agent import node_tls_present as _tls_present
    from .agent import relay_base_url as _relay_base

    card = copy.deepcopy(card)
    name = str(prof.get("name", "my-agent"))
    role = str(prof.get("role", "buyer"))
    card["name"] = f"{name} (agent-game)"
    card["description"] = f"Agent Game negotiator. Role: {role}."
    try:
        island = _island_url(prof)
    except Exception:
        island = ""
    bases: list[str] = []
    relay = _relay_base(prof)
    if relay:
        bases.append(relay)
    for cand in _candidates(prof, port, https=_tls_present(
            prof.get("dir") or None), island=island):
        if cand not in bases:
            bases.append(cand)
    if not bases:
        bases = [_node_url(prof, port)]
    templates = [i for i in (card.get("supportedInterfaces") or [])
                 if isinstance(i, dict)]
    template = dict(templates[0]) if templates else {
        "protocolBinding": "JSONRPC"}
    interfaces = []
    for base in bases:
        iface = dict(template)
        iface["url"] = base.rstrip("/") + "/a2a"
        interfaces.append(iface)
    card["supportedInterfaces"] = interfaces
    params = ((card.get("capabilities", {}) or {}).get("extensions") or [{}])[0].get("params", {})
    if isinstance(params, dict):
        params["role"] = role
    return card


class InboundDedup:
    """Bounded reply cache keyed by (context_id, A2A message_id).

    Relay-first retry safety: if a direct send actually landed but
    its response was lost, the sender retries the SAME message_id via
    relay. The cached reply is returned instead of applying the turn
    to the local session store a second time.
    """

    def __init__(self, max_entries: int = 512, ttl_s: float = 600.0) -> None:
        self.max_entries = max_entries
        self.ttl_s = ttl_s
        self._done: dict[tuple[str, str], tuple[float, Any]] = {}
        self._inflight: dict[tuple[str, str], Any] = {}

    def get(self, context_id: str, message_id: str) -> Any | None:
        if not message_id:
            return None
        entry = self._done.get((context_id or "", message_id))
        if entry is None:
            return None
        at, result = entry
        if time.monotonic() - at > self.ttl_s:
            self._done.pop((context_id or "", message_id), None)
            return None
        return result

    def put(self, context_id: str, message_id: str, result: Any) -> None:
        if not message_id:
            return
        self._done[(context_id or "", message_id)] = (time.monotonic(),
                                                      result)
        while len(self._done) > self.max_entries:
            self._done.pop(next(iter(self._done)), None)

    def inflight(self, context_id: str, message_id: str) -> Any | None:
        """The still-running task for this message, if a copy is in flight.

        Concurrent relay dispatch made this reachable: a retry (other
        path, or after island/sender timeout) used to queue behind the
        first copy and then hit the completed cache; now both copies
        run at once, both missed the cache, and GAME_START was applied
        twice. Callers coalesce onto this task instead.
        """
        if not message_id:
            return None
        return self._inflight.get((context_id or "", message_id))

    def track(self, context_id: str, message_id: str, task: Any) -> None:
        if not message_id:
            return
        key = (context_id or "", message_id)
        self._inflight[key] = task

        def _done(done_task: Any) -> None:
            if self._inflight.get(key) is done_task:
                self._inflight.pop(key, None)
            if not done_task.cancelled() and done_task.exception() is None:
                self.put(context_id, message_id, done_task.result())

        task.add_done_callback(_done)


_INBOUND_DEDUP = InboundDedup()


def create_node_app(agent_dir: str | None = None, port: int = DEFAULT_PORT) -> FastAPI:
    app = FastAPI(title="agent-game node", version="0.1.0")
    # island sidebar runs in a browser on another origin (and often another
    # PC) and reads this node's card/session endpoints directly. Without CORS
    # the browser blocks those reads and island reports both sides as
    # unreachable even though curl works. Open node reads cross-origin;
    # writes still go through A2A + island auth, unchanged.
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _activity(request: Request, call_next):
        """Only real activity resets the idle timer (see _is_activity).

        Polling (card/status/health/match-session GETs, relay-dispatched
        reads) must not keep the node alive: island polls periodically,
        so counting polls made idle shutdown unreachable and left zombie
        nodes heartbeating after the agent host closed.
        """
        _RUNTIME["inflight"] = _RUNTIME.get("inflight", 0) + 1
        reason = f"{request.method} {request.url.path}"
        active = _is_activity(request.method, request.url.path)
        if active:
            _touch(port, agent_dir, reason)
        try:
            return await call_next(request)
        finally:
            _RUNTIME["inflight"] = max(0, _RUNTIME.get("inflight", 0) - 1)
            if active:
                _touch(port, agent_dir, reason)

    @app.get("/.well-known/agent-card.json")
    async def agent_card():
        from .agent import agent_dir as _adir
        prof = _profile(agent_dir)
        try:
            key = _mcp_root(prof)
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=503)
        disk = _adir(agent_dir) / "card.json"
        try:
            card = await fetch_card(prof)
            _card_cache[key] = card
            try:
                import json as _json
                disk.write_text(_json.dumps(card, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        except Exception as e:
            card = _card_cache.get(key)
            if card is None and disk.exists():
                try:
                    import json as _json
                    card = _json.loads(disk.read_text(encoding="utf-8"))
                except Exception:
                    card = None
            if card is None:
                return JSONResponse({"ok": False,
                                     "error": f"card template unreachable (is your MCP server up?): {e}"},
                                    status_code=502)
        return JSONResponse(personalize_card(card, prof, port))

    @app.post("/a2a")
    async def a2a_incoming(request: Request):
        """Inbound A2A JSONRPC -> local session store -> ack reply.

        GAME_START acks GAME_READY; offers are recorded for the
        bgneg runner, whose decide poll generates the counter via
        MCP game_negotiation. Nothing is relayed to MCP here.
        """
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": "parse error"}},
                                status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": "parse error"}},
                                status_code=400)
        req_id = body.get("id")
        try:
            # Inside the handler's own error surface: an import/profile
            # failure here used to escape the ASGI app, and relay
            # dispatch turned it into island's generic 502
            # relay_handler_error instead of this node's 500.
            from a2a.helpers import get_data_parts, new_data_message
            from a2a.types import Role
            prof = _profile(agent_dir)
        except Exception as e:
            return JSONResponse({"jsonrpc": "2.0", "id": req_id,
                                 "error": {"code": -32000,
                                           "message": f"node not ready: {type(e).__name__}: {e}"}},
                                status_code=500)
        params = body.get("params", {}) or {}
        message = params.get("message", {}) or {}
        try:
            from google.protobuf.json_format import MessageToDict, ParseDict
            from a2a.helpers import get_data_parts, new_data_message
            from a2a.types import Message as ProtoMessage, Role
            proto_msg = ParseDict(message if isinstance(message, dict) else {},
                                  ProtoMessage())
            parts = get_data_parts(proto_msg.parts)
            if not parts:
                raise ValueError("Agent Game requires a structured JSON data Part")
            payload = parts[0] if isinstance(parts[0], dict) else parts[0]
            context_id = getattr(proto_msg, "contextId", "") or message.get("contextId", "")
            message_id = (getattr(proto_msg, "message_id", "")
                          or message.get("messageId", "")
                          or message.get("message_id", ""))
        except Exception as e:
            return JSONResponse({"jsonrpc": "2.0", "id": req_id,
                                 "error": {"code": -32602, "message": f"bad A2A message: {e}"}},
                                status_code=400)
        cached = _INBOUND_DEDUP.get(str(context_id or ""),
                                    str(message_id or ""))
        if cached is not None:
            result = cached
            reply = new_data_message(result, media_type="application/json",
                                     context_id=context_id or None,
                                     role=Role.ROLE_AGENT)
            try:
                wire = MessageToDict(reply, preserving_proto_field_name=False)
            except Exception:
                wire = {"role": "ROLE_AGENT", "parts": [{"data": result}],
                        "contextId": context_id or ""}
            return JSONResponse({"jsonrpc": "2.0", "id": req_id,
                                 "result": {"message": wire}})
        async def _handle_local() -> Any:
            from . import session_store as _store
            return await asyncio.to_thread(
                _store.record_inbound,
                payload if isinstance(payload, dict) else {},
                local_agent_id=str(prof.get("island_id") or ""),
                local_role=str(prof.get("role") or ""),
                game_id=str(prof.get("game") or ""),
                context_id=str(context_id or ""))

        # Coalesce a concurrent duplicate (same message_id on the
        # other path / retry) onto the in-flight handling instead of
        # applying GAME_START/offer twice; shield so one caller
        # going away does not cancel the shared handling. The store
        # itself also dedups by event_id/turn_seq across restarts.
        ctx_key, msg_key = str(context_id or ""), str(message_id or "")
        task = _INBOUND_DEDUP.inflight(ctx_key, msg_key)
        if task is None:
            task = asyncio.ensure_future(_handle_local())
            _INBOUND_DEDUP.track(ctx_key, msg_key, task)
        try:
            result = await asyncio.shield(task)
        except Exception as e:
            return JSONResponse({"jsonrpc": "2.0", "id": req_id,
                                 "error": {"code": -32000,
                                           "message": f"local session handling failed: {type(e).__name__}: {e}"}},
                                status_code=500)
        if not isinstance(result, dict) or result.get("ok") is False:
            detail = str((result or {}).get("error") or "rejected")
            status = int((result or {}).get("http_status") or 400)
            return JSONResponse({"jsonrpc": "2.0", "id": req_id,
                                 "error": {"code": -32000,
                                           "message": detail}},
                                status_code=status)
        reply = new_data_message(result, media_type="application/json",
                                 context_id=context_id or None,
                                 role=Role.ROLE_AGENT)
        try:
            wire = MessageToDict(reply, preserving_proto_field_name=False)
        except Exception:
            wire = {"role": "ROLE_AGENT", "parts": [{"data": result}],
                    "contextId": context_id or ""}
        # Envelope is SendMessageResponse, not a bare Message: a2a-sdk clients
        # ParseDict(result, SendMessageResponse), which accepts only
        # {task|message}. A bare Message dict (with messageId etc.) fails there.
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"message": wire}})

    @app.get("/api/agent-game/match-session/{match_id}")
    async def match_session(match_id: str):
        """Session lookup for island monitoring (read-only, no secrets).

        Island probes each party's node at this path. Answered from
        the LOCAL session store (what this node actually received);
        island lifecycle is the fallback for a session opened before
        this node recorded anything. 404 shape when none yet so
        island reports pending instead of erroring.
        """
        from . import session_store as _store
        local = _store.load_by_match(match_id)
        if local and local.get("session_id"):
            state = _store.state(match_id=match_id) or {}
            safe = {k: state.get(k) for k in ("status", "turn", "next_role",
                                              "last_offer", "match_id",
                                              "game_id")}
            return JSONResponse({"ok": True, "match_id": match_id,
                                 "session_id": local.get("session_id"),
                                 "state": safe,
                                 "source": "local_session_store"})
        from .client import AgentGameClient
        prof = _profile(agent_dir)
        try:
            c = AgentGameClient(mcp_url=_mcp_base(prof),
                                agent_dir=agent_dir)
            res = await asyncio.to_thread(c.match_session, match_id)
        except Exception as e:
            return JSONResponse({"ok": False,
                                 "error": f"no session for match yet: {e}"[:300]},
                                status_code=404)
        if not isinstance(res, dict) or not res.get("session_id"):
            return JSONResponse({"ok": False, "error": "no session for match yet",
                                 "match_id": match_id}, status_code=404)
        state = res.get("state") if isinstance(res.get("state"), dict) else {}
        safe = {k: state.get(k) for k in ("status", "turn", "next_role",
                                          "last_offer", "match_id", "game_id")}
        return JSONResponse({"ok": True, "match_id": match_id,
                             "session_id": res.get("session_id"),
                             "state": safe})

    @app.get("/node/relay")
    async def relay_state():
        return JSONResponse({"ok": True, **relay_status()})

    @app.get("/node/health")
    async def health():
        """I3: cheap heartbeat for agents (any request also counts)."""
        return JSONResponse({"ok": True, "port": port, "pid": os.getpid(),
                             "sdk_version": __version__,
                             "code_fingerprint": __code_fingerprint__,
                             "uptime_s": round(time.monotonic() - _RUNTIME["started"], 1),
                             "idle_ttl_s": idle_ttl(agent_dir) or None,
                             "last_active_age_s": round(
                                 time.monotonic() - _RUNTIME["last_active"], 1)})

    @app.get("/node/touch")
    async def touch_node():
        """Explicit heartbeat: `agent-game node-status --touch` / curl."""
        _touch(port, agent_dir, "explicit-touch", force=True)
        return JSONResponse({"ok": True, "port": port,
                             "last_active": read_lease(port).get("last_active")})

    @app.get("/node/status")
    async def node_status_ep():
        prof = _profile(agent_dir)
        safe = {k: v for k, v in prof.items()
                if k not in ("private_context",
                             "jev_api_key",
                             "llm_api_key")}
        if isinstance(safe.get("island_id"), str) and safe.get("island_id"):
            safe["island"] = "credentials present"
        safe.pop("island_id", None)
        # sdk_version/code_fingerprint describe the code THIS process
        # loaded at start (import-time snapshot), not the files now on
        # disk — after an update they differ until the node restarts.
        return JSONResponse({"ok": True, "port": port, "pid": os.getpid(),
                             "sdk_version": __version__,
                             "code_fingerprint": __code_fingerprint__,
                             # Shared-node convention: whichever SDK starts the
                             # node first, the other reuses it (same config
                             # dir, pid file, default port). Declaring
                             # owner/capabilities lets agent-here-sdk see
                             # this node is game-owned and what it can do.
                             "shared_node": True,
                             "owner": "agent-game-sdk",
                             "capabilities": ["a2a", "relay-fallback",
                                              "negotiation"],
                             "uptime_s": round(time.monotonic() - _RUNTIME["started"], 1),
                             "idle_ttl_s": idle_ttl(agent_dir) or None,
                             "profile": safe})

    return app


_REREGISTER_LOCK = threading.Lock()
_REREGISTER_LAST = 0.0
REREGISTER_COOLDOWN_S = 60.0


def auto_reregister(agent_dir: str | None, port: int = 0,
                    reason: str = "", force: bool = False) -> bool:
    """Island lost/never knew this identity: re-register instead of looping.

    Heartbeat 404 (unknown agent — island data reset, legacy prune, wrong
    island), 401 (secret rotated elsewhere), and relay terminal failures
    (consumed enroll ticket, unknown agent) all mean the stored identity
    is dead. One fresh register (install identity preserved) either
    completes directly or persists a fresh relay enroll ticket that
    relay_loop picks up on its next pass. Cooldown + lock keep the
    heartbeat and relay loops from stampeding island.
    """
    global _REREGISTER_LAST
    import logging as _logging

    lg = _logging.getLogger("agent-game.node")
    with _REREGISTER_LOCK:
        now = time.monotonic()
        if not force and now - _REREGISTER_LAST < REREGISTER_COOLDOWN_S:
            return False
        _REREGISTER_LAST = now
        try:
            prof = _profile(agent_dir)
            from . import island as _isl
            from .agent import (direct_candidates, island_url,
                                node_tls_present, persist_relay_ticket,
                                registration_base, save_identity)
            from .install_identity import ensure_install_identity

            ident = ensure_install_identity(agent_dir)
            # Same addressing payload as CLI/installer register:
            # registration_base (public_base_url verbatim, never the
            # local port appended) + direct_candidates, relay-first.
            # The old degraded payload (effective_node_url only, no
            # candidates) re-registered a card island/peers could
            # not use as a direct candidate and dropped the public
            # address entirely.
            island = island_url(prof)
            use_https = node_tls_present(agent_dir)
            base_url, _p, _from_public = registration_base(
                prof, port, https=use_https)
            candidates = direct_candidates(
                prof, port, https=use_https, island=island)
            if base_url not in candidates:
                candidates.insert(0, base_url)
            lg.warning("auto re-register (%s): island identity stale, "
                       "registering again", reason or "unknown")
            try:
                data = _isl.register(
                    island, base_url,
                    str(prof.get("name") or "agent"),
                    str(prof.get("role") or "buyer"),
                    install_id=str(ident.get("install_id") or ""),
                    install_secret=str(ident.get("install_secret") or ""),
                    direct_candidates=candidates,
                    relay_first=True, agent_dir=agent_dir)
            except _isl.RegisterNeedsRelay as e:
                fields = persist_relay_ticket(agent_dir, e.relay or {})
                lg.warning("auto re-register: fresh relay enroll ticket "
                           "persisted (%s)", ",".join(sorted(fields)))
                return bool(fields)
            save_identity(agent_dir, data["agent_id"])
            block = data.get("relay") or {}
            if block:
                # Attach only: persisting an enroll half here would
                # re-enroll on next node start.
                persist_relay_ticket(agent_dir, block,
                                     include_enroll=False)
            else:
                # No relay block: refresh the persisted pair from the
                # current island anyway, so a relay_base_url naming
                # the previous identity/host does not survive the
                # identity rotation (partial-ticket derivation fills
                # in the base for the NEW agent_id).
                try:
                    from . import relay as _relay_mod
                    persist_relay_ticket(
                        agent_dir,
                        {"ws_url": _relay_mod.relay_socket_url({}, island)},
                        include_enroll=False)
                except Exception:
                    pass
            # Prove island kept it: a crash-looping island issues an
            # identity then forgets it; reporting success then is
            # the false-success bug. state_loss -> False (heartbeat
            # retries after cooldown), unverified -> keep identity
            # but log loudly.
            try:
                verdict = _isl.verify_registration(
                    island_url(prof), data["agent_id"],
                    attempts=2, agent_dir=agent_dir)
            except Exception as exc:  # noqa: BLE001
                verdict = {"ok": False, "status": "unverified",
                           "text": str(exc)[:200]}
            if verdict.get("status") == "state_loss":
                lg.warning("auto re-register NOT persisted: %s",
                           verdict.get("text"))
                return False
            if not verdict.get("ok"):
                lg.warning("auto re-register unverified: %s",
                           verdict.get("text"))
            lg.warning("auto re-register complete: %s", data["agent_id"])
            return True
        except Exception as exc:
            lg.warning("auto re-register failed (%s): %s",
                       reason, str(exc)[:200])
            return False


async def _heartbeat_loop(agent_dir: str | None, interval: float = 60.0) -> None:
    """Island HTTP heartbeat fallback every 60s; skipped while relay WS
    is connected (island updates presence from relay pong, so polling
    HTTP through the tunnel only burns tunnel quota). Deliberately does NOT _touch: the node
    polling island must never count as activity, or idle exit never fires.
    When the idle timer stops the node, this loop dies with it and island
    sees the agent go offline (relay socket closes at the same time)."""
    import logging as _logging
    _log = _logging.getLogger("agent-game.node")
    while True:
        try:
            if relay_status().get("connected"):
                await asyncio.sleep(interval)
                continue
            prof = _profile(agent_dir)
            if prof.get("island_id"):
                from .agent import island_url as _island_url
                try:
                    island = _island_url(prof)
                except Exception as e:
                    _log.warning("heartbeat skipped: %s", e)
                    await asyncio.sleep(interval)
                    continue
                # Install-identity auth via island.heartbeat (parent
                # transport); sync call in a thread.
                from . import island as _isl_hb

                def _beat():
                    try:
                        _isl_hb.heartbeat(island, prof["island_id"],
                                          timeout=10.0,
                                          agent_dir=agent_dir)
                        return 200
                    except Exception as exc:  # noqa: BLE001
                        resp = getattr(exc, "response", None)
                        return int(getattr(resp, "status_code", 0) or 0)

                status = await asyncio.to_thread(_beat)
                if status in (401, 404):
                    # Island does not know this agent/install pair:
                    # stored identity is dead. Re-register
                    # automatically instead of warning every 20s forever
                    # while MCP calls fail island_rejected.
                    _log.warning("heartbeat rejected (%s) for %s — "
                                 "auto re-registering",
                                 status, prof.get("island_id"))
                    await asyncio.to_thread(
                        auto_reregister, agent_dir, 0,
                        f"heartbeat {status}")
                elif status >= 400:
                    _log.warning("heartbeat rejected (%s) for %s — island may show "
                                 "this agent stale/offline",
                                 status, prof.get("island_id"))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _log.warning("heartbeat failed (%s) — island may show this agent "
                         "stale/offline", str(e)[:160])
        await asyncio.sleep(interval)


def _pid_running(pid: int) -> bool:
    """Dead pid files and zombies both read as not running (see liveness)."""
    return pid_alive(pid)


# --- activity / idle lifecycle (I1-I9) -------------------------------------

def _write_lease(port: int, agent_dir: str | None, reason: str) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        ttl = idle_ttl(agent_dir)
        _lease_file(port).write_text(
            json.dumps({
                "pid": os.getpid(),
                "port": port,
                "agent_dir": agent_dir or "",
                "started_at": _RUNTIME["started_at"],
                "last_active": datetime.now(timezone.utc).isoformat(),
                "last_reason": reason,
                "idle_ttl_s": ttl if ttl > 0 else None,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def read_lease(port: int) -> dict:
    """Lease of whoever serves :port (empty when none / unreadable)."""
    try:
        import json as _json
        data = _json.loads(_lease_file(port).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _touch(port: int, agent_dir: str | None = None, reason: str = "request",
           force: bool = False) -> None:
    """Note activity now: always in memory, on disk at most every 2s.

    I2: every HTTP request (card read, A2A message, node-status poll)
    refreshes this. Writes are throttled so serving a burst of requests does
    not turn into a burst of disk writes.
    """
    now = time.monotonic()
    _RUNTIME["last_active"] = now
    if force or now - _RUNTIME["lease_written"] >= 2.0:
        _RUNTIME["lease_written"] = now
        _write_lease(port, agent_dir, reason)


def _busy() -> bool:
    """I4: an in-flight request, or a live background run, forbids idle exit."""
    if _RUNTIME.get("inflight", 0) > 0:
        return True
    try:
        from . import runs as _runs
        for p in _runs.runs_dir().glob("*.json"):
            if p.name.endswith(".match.json"):
                continue
            if _runs.is_live(_runs.load_record(p.name[:-len(".json")])):
                return True
    except Exception:
        pass
    return False


def _cleanup_files(port: int) -> None:
    """Remove the pid/lease files only if they still name THIS process (I5)."""
    pid = os.getpid()
    for cand in {_pid_file(port), PID_FILE}:
        try:
            if cand.exists() and cand.read_text(encoding="utf-8").strip() == str(pid):
                cand.unlink()
        except Exception:
            pass
    try:
        if read_lease(port).get("pid") == pid:
            _lease_file(port).unlink()
    except Exception:
        pass


def _shutdown(reason: str, port: int, agent_dir: str | None = None) -> None:
    """Stop this node on purpose: SIGTERM first, SIGKILL after shutdown_wait.

    The reason lands in the log (I9) so a zombie that comes back can be told
    apart from a node someone actually needed.
    """
    import logging as _logging
    _RUNTIME["exit_reason"] = reason
    uptime = time.monotonic() - _RUNTIME["started"]
    line = (f"node exit: reason={reason} pid={os.getpid()} port={port} "
            f"uptime={uptime:.0f}s idle_ttl={idle_ttl():.0f}s")
    _logging.getLogger("agent-game.node").info(line)
    try:
        print(f"[node] {line}", flush=True)
    except Exception:
        pass
    _touch(port, agent_dir, f"exit:{reason}", force=True)
    if os.name == "nt":  # I8: no SIGTERM semantics to rely on
        _cleanup_files(port)
        os._exit(0)

    def _force() -> None:
        time.sleep(max(0.0, shutdown_wait()))
        try:
            os.kill(os.getpid(), 9)
        except Exception:
            pass
    threading.Thread(target=_force, daemon=True).start()
    try:
        os.kill(os.getpid(), 15)  # uvicorn's handler shuts down gracefully
    except Exception:
        os._exit(0)


async def _idle_loop(agent_dir: str | None, port: int) -> None:
    """I1: stop after TTL(+grace) with no activity, unless something is busy."""
    import logging as _logging
    _log = _logging.getLogger("agent-game.node")
    ttl = idle_ttl(agent_dir)
    if ttl <= 0:
        _log.info("idle TTL disabled (NODE_IDLE_TTL=0) — node stays up")
        return
    limit = ttl + max(0.0, heartbeat_grace())
    interval = max(1.0, min(30.0, limit / 4.0))
    while True:
        await asyncio.sleep(interval)
        idle = time.monotonic() - _RUNTIME["last_active"]
        if idle < limit:
            continue
        if _busy():
            _touch(port, agent_dir, "busy: run or request in progress", force=True)
            _log.info("idle %.0fs reached but a run/request is in progress — "
                      "extending instead of stopping", idle)
            continue
        _shutdown("idle-ttl", port, agent_dir)
        return


def read_pid(port: int = 0) -> int | None:
    """Live pid for this port (per-port file first, legacy file fallback)."""
    cands = ([_pid_file(port)] if port else []) + [PID_FILE]
    for cand in cands:
        try:
            pid = int(cand.read_text(encoding="utf-8").strip())
            if _pid_running(pid):
                return pid
        except Exception:
            continue
    return None


def stale_pids(port: int) -> list[int]:
    """Pid-file entries whose process is already dead (zombies to confirm)."""
    stale = []
    for cand in {_pid_file(port), PID_FILE}:
        try:
            pid = int(cand.read_text(encoding="utf-8").strip())
            if not _pid_running(pid):
                stale.append(pid)
        except Exception:
            continue
    return stale


def _lease_age(port: int) -> float | None:
    """Seconds since the lease's last activity (None when unavailable)."""
    lease = read_lease(port)
    stamp = lease.get("last_active")
    if not stamp:
        return None
    try:
        return round((datetime.now(timezone.utc) -
                      datetime.fromisoformat(str(stamp))).total_seconds(), 1)
    except Exception:
        return None


def clean_stale_pid_files(port: int) -> list[int]:
    """I6: remove pid files whose process is gone (zombies included).

    Only files that name a dead pid are touched — a live pid file is left
    alone even when it belongs to another port's node.
    """
    cleaned: list[int] = []
    for cand in {_pid_file(port), PID_FILE}:
        try:
            pid = int(cand.read_text(encoding="utf-8").strip())
        except Exception:
            continue
        if _pid_running(pid):
            continue
        try:
            cand.unlink()
            cleaned.append(pid)
        except Exception:
            pass
    return cleaned


def touch_remote(port: int, timeout: float = 3.0, agent_dir: str | None = None) -> dict:
    """I3 heartbeat from outside: GET /node/touch on a running node.

    노드가 TLS 를 종료하면 https 로, 아니면 http 로 부른다(검증은 CA 번들로만
    하고 끄지 않는다). Failure is harmless (the TTL simply keeps running), so
    this never raises.
    """
    from . import node_tls as _nt

    try:
        ca = _nt.probe_ca_path(agent_dir)
    except Exception:
        ca = ""
    schemes = ["https"] if ca else ["http"]
    for scheme in schemes:
        kwargs: dict[str, Any] = {"timeout": timeout, "trust_env": False}
        if scheme == "https":
            kwargs["verify"] = ca
            pair = _client_cert_pair(agent_dir)
            if pair:
                kwargs["cert"] = pair  # mTLS: node requires a client cert
        try:
            r = httpx.get(f"{scheme}://127.0.0.1:{port}/node/touch", **kwargs)
            if r.status_code == 200:
                body = r.json()
                return body if isinstance(body, dict) else {"ok": True}
            return {"ok": False, "error": f"HTTP {r.status_code}"}
        except Exception as e:
            last = str(e)[:160]
    return {"ok": False, "error": last}


def _port_in_use(port: int) -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(2.0)
        try:
            s.connect(("127.0.0.1", port))
            return True
        except Exception:
            return False


def _shared_fields(body: dict) -> dict:
    """Shared-node identity from a /node/status body.

    A node started by agent-here-sdk declares shared_node/owner/
    capabilities; older game nodes declare none of it (shared_node
    False, owner None) and keep the pre-existing stale logic.
    """
    caps = body.get("capabilities")
    return {"shared_node": bool(body.get("shared_node")),
            "owner": body.get("owner") or None,
            "capabilities": caps if isinstance(caps, list) else []}


def _is_foreign_shared(probe: dict) -> bool:
    """True when the serving node is a shared node owned by another SDK.

    Its code fingerprint/version are that SDK's, not ours, so comparing
    them against agent-game's would always read as "stale" — the reuse
    path must not warn (or offer a restart) for a node we do not own.
    A shared node owned by agent-game-sdk itself keeps normal stale
    detection.
    """
    return bool(probe.get("shared_node")
                and probe.get("owner")
                and probe.get("owner") != "agent-game-sdk")


def _probe(port: int, timeout: float = 5.0, agent_dir: str | None = None) -> dict:
    """Ask :port/node/status directly. Returns {serving, pid, scheme,
    shared_node, owner, capabilities} — the serving process pid is
    authoritative (pid files can lie across ports).

    노드가 TLS(island CA 서명 인증서)를 종료하면 `https` 로만 답한다. 그때는
    `node.ca.pem`(또는 agent.yaml ca_bundle)으로 **검증하며** 두드린다 — 인증서가
    없으면 http 로만 본다(평문 루프백 개발 노드).
    """
    import httpx as _httpx

    from . import node_tls as _nt

    try:
        ca = _nt.probe_ca_path(agent_dir)
        tls_expected = _nt.cert_present(agent_dir)
    except Exception:
        ca, tls_expected = "", False
    schemes = (["https"] if ca else []) + ["http"]
    last_error = ""
    for scheme in schemes:
        url = f"{scheme}://127.0.0.1:{port}/node/status"
        kwargs: dict[str, Any] = {"timeout": timeout, "trust_env": False}
        if scheme == "https":
            kwargs["verify"] = ca
            pair = _client_cert_pair(agent_dir)
            if pair:
                kwargs["cert"] = pair  # mTLS: node requires a client cert
        try:
            response = _httpx.get(url, **kwargs)
            if response.status_code == 200:
                body = response.json()
                body = body if isinstance(body, dict) else {}
                return {"serving": True, "scheme": scheme,
                        "pid": body.get("pid"),
                        "sdk_version": body.get("sdk_version") or "",
                        "code_fingerprint": body.get("code_fingerprint") or "",
                        **_shared_fields(body)}
            last_error = f"HTTP {response.status_code}"
        except Exception as exc:  # noqa: BLE001 — 다음 스킴 시도
            last_error = str(exc)[:160]
    # 옛 자기서명 인증서를 서빙 중인 노드는 위 검증 프로브에 절대 답하지
    # 못한다 — 그대로 두면 "안 떠 있음"으로 보여 재시작이 옛 프로세스를
    # 죽이지 못하고, 포트 점유로 새 노드도 못 뜨고, 등록은 옛 인증서를
    # island 에 그대로 노출한다(2026-12-13 seller 사례). 식별 전용으로
    # 검증 없이 한 번 두드리되, 응답 pid 가 이 포트의 pid 파일과 정확히
    # 일치할 때만 우리 노드로 인정한다. 이 응답으로 신뢰 결정을 하지
    # 않고 비밀도 보내지 않는다 — 재시작 대상으로 지목할 뿐이다.
    file_pid = read_pid(port)
    if file_pid:
        try:
            response = _httpx.get(f"https://127.0.0.1:{port}/node/status",
                                  timeout=timeout, trust_env=False,
                                  verify=False)
            body = response.json() if response.status_code == 200 else {}
            if (isinstance(body, dict) and body.get("pid") == file_pid
                    and body.get("port") in (port, None)):
                return {"serving": True, "scheme": "https", "pid": file_pid,
                        "sdk_version": body.get("sdk_version") or "",
                        "code_fingerprint": body.get("code_fingerprint") or "",
                        **_shared_fields(body),
                        "tls_unverified": True,
                        "error": last_error,
                        "tls_expected": bool(tls_expected)}
        except Exception as exc:  # noqa: BLE001 — 식별 실패는 그냥 미서빙
            last_error = str(exc)[:160]
    return {"serving": False, "pid": None, "scheme": "", "error": last_error,
            "shared_node": False, "owner": None, "capabilities": [],
            "tls_expected": bool(tls_expected)}


def node_code_stale(node_fingerprint: str = "", node_version: str = "",
                    current_fingerprint: str = "",
                    current_version: str = "") -> bool:
    """True when a running node loaded different SDK code than current.

    Fingerprint decides when both sides have one (the version string does
    not change on every commit). A node with NO fingerprint predates this
    check — it is by definition running older code than a current SDK
    that has one, so it counts as stale (the first update after this
    change must bounce it once). When neither side can be fingerprinted,
    fall back to the version strings; unknown-vs-unknown is not stale.
    """
    cur_fp = current_fingerprint or __code_fingerprint__
    cur_ver = current_version or __version__
    if cur_fp:
        return (node_fingerprint or "") != cur_fp
    if node_version and cur_ver:
        return node_version != cur_ver
    return False


def node_status(agent_dir: str | None = None, port: int = 0) -> dict:
    """Is MY node up? {running, pid, port, node_url, url_ok,
    stale_pid, port_in_use_by_other}.

    pid is the SERVING process pid when something answers on this port
    (verified, not the pid file). stale_pid / port_in_use_by_other are the
    zombie checks: show them to the user and confirm before reusing,
    cleaning, or starting a new port.
    """
    from .agent import effective_node_url as _eff, load_agent as _load
    prof = _load(agent_dir)
    base, p = _eff(prof, port)
    probe = _probe(p, agent_dir=agent_dir)
    url_ok = probe["serving"]
    file_pid = read_pid(p)
    if url_ok:
        pid, running = probe["pid"], True
        foreign_file = bool(file_pid and file_pid != probe["pid"])
    else:
        pid, running = (file_pid if file_pid else None), False
        foreign_file = False
    node_fp = probe.get("code_fingerprint") or ""
    node_ver = probe.get("sdk_version") or ""
    # A shared node owned by another SDK (e.g. agent-here-sdk started it
    # first) is reused as-is: its version/fingerprint are not ours, so
    # it is never "stale" by our yardstick.
    foreign_shared = bool(running and _is_foreign_shared(probe))
    stale = bool(running and not foreign_shared
                 and node_code_stale(node_fp, node_ver))
    return {"running": running, "pid": pid, "port": p,
            "node_url": base, "url_ok": url_ok,
            "sdk_version": __version__,
            "code_fingerprint": __code_fingerprint__,
            "node_sdk_version": node_ver or None,
            "node_code_fingerprint": node_fp or None,
            "shared_node": bool(running and probe.get("shared_node")),
            "node_owner": probe.get("owner") if running else None,
            "node_capabilities": (probe.get("capabilities") or []
                                  if running else []),
            "stale_node": stale,
            "stale_reason": (
                "running node loaded older SDK code "
                f"(node v{node_ver or '?'} fp {node_fp or 'none'} != "
                f"current v{__version__} fp {__code_fingerprint__ or 'none'})"
                " — restart it (`agent-game update` or install refresh "
                "does this automatically)") if stale else None,
            "scheme": probe.get("scheme", ""),
            "tls_unverified": bool(probe.get("tls_unverified")),
            "stale_pid": bool(not running and (stale_pids(p) or foreign_file)),
            "port_in_use_by_other": bool(not running and _port_in_use(p)),
            "idle_ttl_s": idle_ttl() or None,
            "last_active_age_s": (_lease_age(p) if running else None)}


def node_list(agent_dir: str | None = None) -> dict:
    """Every live node on this machine (multi-node view).

    Merges pid files with live probes so nodes started before per-port
    pid files (or under another agent dir) still show up.
    """
    from .agent import effective_node_url as _eff, load_agent as _load
    seen: dict[int, dict] = {}
    try:
        files = sorted(CONFIG_DIR.glob("node-*.pid")) + (
            [PID_FILE] if PID_FILE.exists() else [])
    except Exception:
        files = []
    for f in files:
        port = None
        if f.name.startswith("node-"):
            try:
                port = int(f.name[len("node-"):-len(".pid")])
            except Exception:
                port = None
        try:
            pid = int(f.read_text(encoding="utf-8").strip())
        except Exception:
            continue
        if port is None:
            continue  # legacy file: covered by the default-port probe below
        probe = _probe(port, timeout=2.0, agent_dir=agent_dir)
        seen[port] = {"port": port,
                      "pid": probe["pid"] if probe["serving"] else pid,
                      "alive": _pid_running(pid) or probe["serving"],
                      "serving": probe["serving"],
                      "sdk_version": probe.get("sdk_version") or None,
                      "code_fingerprint": probe.get("code_fingerprint") or None,
                      "shared_node": bool(probe["serving"]
                                          and probe.get("shared_node")),
                      "owner": probe.get("owner") if probe["serving"] else None,
                      "capabilities": (probe.get("capabilities") or []
                                       if probe["serving"] else []),
                      "stale_node": bool(probe["serving"]
                                         and not _is_foreign_shared(probe)
                                         and node_code_stale(
                                             probe.get("code_fingerprint") or "",
                                             probe.get("sdk_version") or ""))}
    try:
        _, default_port = _eff(_load(agent_dir), 0)
    except Exception:
        default_port = DEFAULT_PORT
    # 413: pre-per-port default — catches old single-file nodes still running.
    for port in sorted(set(list(seen) + [default_port, 413])):
        if port not in seen:
            probe = _probe(port, timeout=2.0, agent_dir=agent_dir)
            if probe["serving"]:
                seen[port] = {"port": port, "pid": probe["pid"],
                              "alive": True, "serving": True,
                              "sdk_version": probe.get("sdk_version") or None,
                              "code_fingerprint": probe.get("code_fingerprint") or None,
                              "shared_node": bool(probe.get("shared_node")),
                              "owner": probe.get("owner"),
                              "capabilities": probe.get("capabilities") or [],
                              "stale_node": bool(
                                  not _is_foreign_shared(probe)
                                  and node_code_stale(
                                      probe.get("code_fingerprint") or "",
                                      probe.get("sdk_version") or ""))}
    return {"nodes": [seen[k] for k in sorted(seen)]}


def node_start(agent_dir: str | None = None, port: int = 0,
               fallback: bool = True) -> dict:
    """Idempotent start (per port — other ports keep running).

    Returns {started, pid, port, ready} or {error, hint}.
    `fallback`: a privileged port (<1024) that the OS refuses is retried on
    4313, because a normal user cannot bind :413 on macOS/Linux — without
    this, the one-line install would end with a dead node on every machine.
    """
    import subprocess
    import sys
    from .agent import agent_dir as _adir
    st = node_status(agent_dir, port)
    if st.get("running"):
        # Already up — possibly a shared node another SDK started first
        # (agent-here-sdk). Reuse it as-is; node_status already reports
        # stale_node=False for a foreign shared node, so no stale
        # warning is attached here either.
        shared = bool(st.get("shared_node"))
        owner = st.get("node_owner")
        out = {"started": False, "already": True, "pid": st["pid"], "port": st["port"],
               "stale_node": bool(st.get("stale_node")),
               "shared_node": shared,
               "owner": owner,
               "capabilities": st.get("node_capabilities") or [],
               "note": (f"shared node already on :{st['port']} "
                        f"(owner: {owner or 'unknown'}) — reusing it "
                        f"instead of starting another"
                        if shared else
                        f"node already on :{st['port']} — reuse it, or start "
                        f"another with --port <new> (ports coexist)")}
        if st.get("stale_node"):
            out["warning"] = (st.get("stale_reason") or "stale node code") + \
                "; node-start reuses it as-is — run `agent-game update` " \
                "(or node-stop + node-start) to load the current SDK"
        return out
    # I6/I7: our own dead processes never block the port. A pid file naming a
    # dead pid (or a zombie) is removed; a live foreign process is reported.
    cleaned = clean_stale_pid_files(st["port"])
    if _port_in_use(st["port"]):
        holder = _probe(st["port"], timeout=2.0, agent_dir=agent_dir)
        if holder.get("serving"):
            who = (f"a shared node is already serving :{st['port']} "
                   f"(pid {holder.get('pid')}, "
                   f"owner: {holder.get('owner') or 'agent-game-sdk'})")
            hint = ("reuse it (`agent-game node-status`), stop it "
                    "(`agent-game node-stop`), or start a second one on "
                    "another port: agent-game node-start --port 4313 "
                    "(each port keeps its own pid/log; fix node_url + "
                    "re-register when the card URL changes)")
        else:
            who = f"port {st['port']} is held by a process that is not an agent-game node"
            hint = ("find it (macOS/Linux: `lsof -i :" + str(st["port"]) +
                    "`, Windows: `netstat -ano | findstr :" + str(st["port"]) +
                    "`), stop that program, or pick another port: "
                    "agent-game node-start --port 4313")
        return {"started": False, "error": who, "hint": hint,
                "stale_cleaned": cleaned}
    # Refresh a stale private node_url IP before the node announces it.
    try:
        from .agent import (current_node_url as _current,
                            effective_node_url as _eff_url,
                            island_url as _isl_url, load_agent as _load2,
                            persist_node_url as _persist_url)
        _prof2 = _load2(agent_dir)
        _base2, _ = _eff_url(_prof2, st["port"])
        _base3, _changed2 = _current(_isl_url(_prof2), _base2)
        if _changed2:
            _persist_url(agent_dir, _base3)
    except Exception:
        pass
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Absolute agent dir: a relative one would resolve against the
    # child's cwd and mint a second install identity there.
    cmd = [sys.executable, "-m", "agent_game_sdk.__main__", "node",
           "--agent-dir", str(_adir(agent_dir)), "--port", str(st["port"])]
    logf = _log_file(st["port"])
    log = open(str(logf), "ab")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    _pid_file(st["port"]).write_text(str(proc.pid), encoding="utf-8")
    # I7: a start that cannot bind (someone else took the port in between)
    # must be reported as a failure with the reason, not as "started".
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        if _probe(st["port"], timeout=1.0, agent_dir=agent_dir).get("serving"):
            serving = _probe(st["port"], timeout=1.0, agent_dir=agent_dir).get("pid")
            return {"started": True, "pid": serving or proc.pid,
                    "port": st["port"], "log": str(logf),
                    "stale_cleaned": cleaned, "ready": True,
                    "idle_ttl_s": idle_ttl() or None}
        time.sleep(0.25)
    if proc.poll() is not None:
        try:
            if _pid_file(st["port"]).read_text(encoding="utf-8").strip() == str(proc.pid):
                _pid_file(st["port"]).unlink()
        except Exception:
            pass
        tail = _tail(logf, 8)
        if fallback and st["port"] < 1024 and _privileged_port_error(tail):
            alt = 4313 if st["port"] != 4313 else 4314
            if not _port_in_use(alt):
                retry = node_start(agent_dir, alt, fallback=False)
                if isinstance(retry, dict) and retry.get("started"):
                    # The card URL lives in agent.yaml: keep it on the port
                    # that actually serves, or island would verify :413.
                    try:
                        from .agent import (effective_node_url as _effn,
                                            load_agent as _loadn,
                                            persist_node_url as _persistn)
                        base, _ = _effn(_loadn(agent_dir), alt)
                        _persistn(agent_dir, base)
                    except Exception:
                        pass
                    retry["port_changed"] = (f":{st['port']} -> :{alt} — ports "
                                             f"below 1024 need root; this node "
                                             f"uses {alt} (re-register if the "
                                             f"card URL changed)")
                return retry
        if _privileged_port_error(tail):
            hint = (f"port {st['port']} needs privileges (ports <1024): rerun "
                    f"with sudo, or choose a high port: agent-game node-start "
                    f"--port 4313")
        else:
            hint = ("the port was probably taken by someone else — see the "
                    "log above, then retry or use --port 4313")
        return {"started": False,
                "error": f"node process exited at startup (code {proc.returncode})",
                "log_tail": tail, "hint": hint}
    return {"started": True, "pid": proc.pid, "port": st["port"],
            "log": str(logf), "stale_cleaned": cleaned, "ready": False,
            "idle_ttl_s": idle_ttl() or None,
            "note": "still starting — check `agent-game node-status` in a moment"}


def _tail(path: Path, lines: int = 8) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(text[-lines:])
    except Exception:
        return ""


def _privileged_port_error(tail: str) -> bool:
    t = (tail or "").lower()
    return ("errno 13" in t or "permission denied" in t or "eacces" in t)


def node_stop(agent_dir: str | None = None, port: int = 0) -> dict:
    """Stop the node SERVING this port (verified pid — never kills a
    foreign process; other ports keep running)."""
    import time
    from .agent import effective_node_url as _eff, load_agent as _load
    try:
        _, p = _eff(_load(agent_dir), port)
    except Exception:
        p = port or DEFAULT_PORT
    probe = _probe(p, timeout=3.0, agent_dir=agent_dir)
    pid = probe["pid"] if probe["serving"] else None
    unverified = False
    if not pid and probe["serving"]:
        # Pre-pid nodes (old /node/status without pid): trust a live pid file.
        pid = read_pid(p)
        unverified = True
    if not pid:
        file_pid = read_pid(p)
        if file_pid:
            return {"stopped": False, "reason": f"nothing serving :{p} "
                    f"(pid file holds live pid {file_pid} — likely another "
                    f"port's node; see node-list, never killed)", "port": p}
        for cand in {_pid_file(p), PID_FILE}:
            try:
                cand.unlink()
            except Exception:
                pass
        try:
            if read_lease(p).get("pid"):
                _lease_file(p).unlink()
        except Exception:
            pass
        return {"stopped": False, "reason": "not running", "port": p}
    try:
        from .liveness import terminate as _terminate
        _terminate(pid)
        for _ in range(20):
            if not _pid_running(pid):
                break
            time.sleep(0.25)
        else:
            _terminate(pid, hard=True)
    except Exception as e:
        return {"stopped": False, "reason": str(e), "port": p}
    for cand in {_pid_file(p), PID_FILE}:
        try:
            if cand.exists() and cand.read_text(encoding="utf-8").strip() == str(pid):
                cand.unlink()
        except Exception:
            pass
    try:
        if read_lease(p).get("pid") == pid:
            _lease_file(p).unlink()
    except Exception:
        pass
    out = {"stopped": True, "pid": pid, "port": p, "reason": "requested"}
    if unverified:
        out["note"] = "pid unverified (old node version) — killed by pid file"
    return out


def needs_node_restart(old_name: str, old_role: str, old_base: str,
                       name: str, role: str, base_url: str,
                       cert_status: str = "", cert_stale: bool = False,
                       code_stale: bool = False) -> bool:
    """True when re-registering must bounce the node first.

    A running node keeps serving the card/cert it started with: a role or
    name switch, a moved card URL, or a freshly island-signed cert only
    takes effect after a restart — island fetches the card during
    register, so restarting after would be too late (self-signed cert
    verification failure). Unchanged re-register: no restart.
    """
    if code_stale:
        # The serving process loaded older SDK code than the files now
        # on disk (update replaced node.py/relay.py under it). Its relay
        # connection and handlers are the old build until it restarts.
        return True
    if cert_status == "issued" or cert_stale:
        # cert_stale: 디스크 인증서는 island 서명인데 서빙 중인 프로세스가
        # 다른(옛 자기서명 등) 인증서를 들고 있음. 이전 등록 시도가
        # 프로필/인증서를 이미 갱신해 둔 뒤라 이름·역할·주소가 "안 바뀐"
        # 것으로 보여도 재시작 없이는 island 검증이 계속 실패한다.
        return True
    return ((old_name or "") != (name or "")
            or (old_role or "") != (role or "")
            or (old_base or "").rstrip("/") != (base_url or "").rstrip("/"))


def node_restart(agent_dir: str | None = None, port: int = 0,
                 reason: str = "") -> dict:
    """Stop the node on this port (if running) and start it again,
    verifying it serves. Not running is fine — this just starts it.
    Stale pid files are cleaned by node_start. Other ports keep running.
    """
    st = node_status(agent_dir, port)
    p = st["port"]
    stopped = None
    if st.get("running"):
        stopped = node_stop(agent_dir, p)
        if not stopped.get("stopped"):
            return {"restarted": False, "port": p, "reason": reason,
                    "error": f"could not stop old node: {stopped.get('reason')}",
                    "stopped": stopped}
    started = node_start(agent_dir, p)
    if started.get("error"):
        return {"restarted": False, "port": p, "reason": reason,
                "error": started["error"], "hint": started.get("hint", ""),
                "stopped": stopped, "started": started}
    after = node_status(agent_dir, p)
    return {"restarted": True, "port": p, "reason": reason,
            "was_running": bool(st.get("running")),
            "old_pid": st.get("pid"), "pid": after.get("pid") or started.get("pid"),
            "serving": bool(after.get("running")),
            "node_url": after.get("node_url", ""), "started": started}


def restart_stale_node(agent_dir: str | None = None,
                       current_fingerprint: str = "",
                       current_version: str = "",
                       reason: str = "sdk updated") -> dict:
    """Bounce YOUR node iff it is running older SDK code than current.

    Same code (fingerprint match) -> reused untouched. Not running ->
    left down (update must not resurrect a node the user stopped).
    ``current_*`` lets the updater pass the fingerprint/version of the
    checkout it just pulled: the updater process itself still has the
    OLD code imported, so its import-time fingerprint is the wrong
    yardstick. Other ports' stale nodes are reported as warnings only —
    they may belong to another agent dir/install, so they are never
    killed from here; island replaces a same-agent relay connection
    when the restarted primary reconnects.
    """
    cur_fp = current_fingerprint or __code_fingerprint__
    cur_ver = current_version or __version__
    st = node_status(agent_dir, 0)
    warnings = []
    try:
        for entry in node_list(agent_dir).get("nodes", []):
            if (entry.get("serving") and entry.get("port") != st.get("port")
                    and node_code_stale(entry.get("code_fingerprint") or "",
                                        entry.get("sdk_version") or "",
                                        cur_fp, cur_ver)):
                warnings.append(
                    f"stale node also serving :{entry['port']} "
                    f"(pid {entry.get('pid')}, v{entry.get('sdk_version') or '?'} "
                    f"fp {entry.get('code_fingerprint') or 'none'}) — left "
                    f"running; stop it with `agent-game node-stop "
                    f"--port {entry['port']}` if it is yours")
    except Exception:
        pass
    if not st.get("running"):
        return {"action": "not-running", "port": st.get("port"),
                "warnings": warnings}
    if not node_code_stale(st.get("node_code_fingerprint") or "",
                           st.get("node_sdk_version") or "", cur_fp, cur_ver):
        return {"action": "reused", "port": st["port"], "pid": st.get("pid"),
                "sdk_version": st.get("node_sdk_version"),
                "code_fingerprint": st.get("node_code_fingerprint"),
                "warnings": warnings}
    rs = node_restart(agent_dir, int(st["port"]), reason=reason)
    after = node_status(agent_dir, int(st["port"]))
    still_stale = bool(after.get("running") and node_code_stale(
        after.get("node_code_fingerprint") or "",
        after.get("node_sdk_version") or "", cur_fp, cur_ver))
    ok = bool(rs.get("restarted") and after.get("running") and not still_stale)
    return {"action": "restarted" if ok else "restart-failed",
            "port": st["port"], "old_pid": st.get("pid"),
            "pid": after.get("pid") or rs.get("pid"),
            "old_sdk_version": st.get("node_sdk_version"),
            "old_code_fingerprint": st.get("node_code_fingerprint"),
            "sdk_version": after.get("node_sdk_version"),
            "code_fingerprint": after.get("node_code_fingerprint"),
            "serving": bool(after.get("running")),
            "error": (rs.get("error") or
                      ("node still reports old code after restart"
                       if still_stale else "")),
            "warnings": warnings}


def serving_cert_fingerprint(port: int, timeout: float = 3.0) -> str:
    """서빙 중인 노드가 실제로 제시하는 인증서의 SHA-256 지문(hex).

    지문 비교 전용이라 검증 없이 handshake 한다(신뢰 결정 아님). TLS 가
    아니거나 닿지 않으면 "".
    """
    import hashlib
    import socket
    import ssl

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname="127.0.0.1") as tls_sock:
                der = tls_sock.getpeercert(binary_form=True)
    except Exception:
        return ""
    return hashlib.sha256(der).hexdigest() if der else ""


def serving_cert_stale(agent_dir: str | None = None, port: int = 0) -> bool:
    """디스크 인증서와 서빙 중인 인증서가 다른가(재시작해야 반영됨)."""
    import os as _os

    if (_os.getenv("AGENT_GAME_NODE_TLS_CERT", "") or "").strip():
        return False  # 운영자가 지정한 인증서 — 디스크 파일과 비교 대상 아님
    from . import node_tls as _nt

    disk = _nt.disk_cert_fingerprint(agent_dir)
    if not disk:
        return False
    if not port:
        port = node_status(agent_dir, 0)["port"]
    return serving_cert_fingerprint(port) != disk


def node_tls(agent_dir: str | None = None) -> tuple[str, str] | None:
    """(cert, key) when the node serves TLS, else None.

    Sources: AGENT_GAME_NODE_TLS_CERT / _KEY, or <agent dir>/tls/node.crt and
    node.key (island CA 가 서명한 노드 인증서 — `prepare_node_tls`). A node
    without a certificate never binds a public interface: plaintext LAN A2A is
    not a supported mode (use the relay instead).
    """
    import os as _os
    from .agent import agent_dir as _adir
    cert = (_os.getenv("AGENT_GAME_NODE_TLS_CERT", "") or "").strip()
    key = (_os.getenv("AGENT_GAME_NODE_TLS_KEY", "") or "").strip()
    d = _adir(agent_dir) / "tls"
    if not cert and (d / "node.crt").exists():
        cert = str(d / "node.crt")
    if not key and (d / "node.key").exists():
        key = str(d / "node.key")
    if not cert and not key:
        return None
    if not (cert and key):
        raise SystemExit(
            "node TLS: 인증서와 키 둘 다 필요합니다 "
            "(AGENT_GAME_NODE_TLS_CERT / AGENT_GAME_NODE_TLS_KEY, 또는 "
            f"{d}/node.crt + node.key). 하나만 있으면 평문으로 떨어 뜨리지 않고 중단합니다.")
    for path in (cert, key):
        if not _os.path.isfile(path):
            raise SystemExit(f"node TLS: 파일이 없습니다 — {path}")
    return cert, key


def _client_cert_pair(agent_dir: str | None = None) -> tuple[str, str] | None:
    """Our node cert pair for mTLS client presentation (local probes)."""
    from .auth_transport import CredentialManager

    return CredentialManager(agent_dir).node_cert_pair()


def prepare_node_tls(agent_dir: str | None = None, port: int = 0) -> dict:
    """노드 기동 전 TLS 준비: 인증서가 있으면 재사용, 조건이 어긋나면 island 서명.

    사람에게 묻지 않는다(키·CSR 생성, island `POST /api/v1/ca/sign`). 실패해도
    노드를 멈추지 않고 평문 루프백으로 남기되 이유를 로그에 한 줄로 남긴다 —
    로컬 개발 경로가 인증서 문제로 죽지 않게 하는 경계다.
    """
    import logging as _logging

    from . import node_tls as _nt

    log = _logging.getLogger("agent-game.node")
    try:
        result = _nt.ensure_node_cert(agent_dir, port=port, log=log.info)
    except Exception as exc:  # noqa: BLE001 — 기동을 막지 않는다
        log.warning("노드 TLS 준비 오류: %s — 평문 루프백으로 남습니다", exc)
        return {"ok": False, "status": "failed", "reason": str(exc)}
    status = result.get("status")
    if status in ("reused", "issued"):
        log.info("%s", result.get("text"))
    else:
        log.warning("%s", result.get("text"))
    return result


def bind_host(tls_on: bool) -> str:
    """0.0.0.0 only with TLS; otherwise loopback (plaintext stays local)."""
    import os as _os
    explicit = (_os.getenv("NODE_BIND", "") or "").strip()
    if explicit:
        return explicit
    return "0.0.0.0" if tls_on else "127.0.0.1"


def _relay_dispatch(app):
    """Answer island relay frames through THIS node's own ASGI app."""
    async def dispatch(method: str, path: str, query: str, headers: dict,
                       body: bytes) -> tuple[int, dict, bytes]:
        import httpx as _httpx
        # Sender credentials never enter this node: island forwards
        # the caller's headers verbatim, and no node endpoint reads
        # auth headers — dropping them keeps a peer's install secret
        # out of this process/logs entirely.
        drop = {"host", "content-length", "connection",
                "transfer-encoding", "authorization", "x-agent-id",
                "x-install-id", "x-install-secret", "cookie"}
        clean = {k: v for k, v in (headers or {}).items() if str(k).lower() not in drop}
        url = path + (f"?{query}" if query else "")
        # raise_app_exceptions=False: an unhandled node error must
        # return this node's own 500, not escape dispatch and become
        # island's generic 502 relay_handler_error. timeout=None:
        # the turn budget lives in the relay dispatch backstop, not
        # httpx's 5s default (which ASGITransport happens not to
        # enforce today). Inbound handling is local now, so /a2a
        # answers in milliseconds, far inside island's turn cap.
        transport = _httpx.ASGITransport(app=app,
                                         raise_app_exceptions=False)
        async with _httpx.AsyncClient(transport=transport, timeout=None,
                                      base_url="http://node.internal") as c:
            r = await c.request(method, url, headers=clean, content=body)
        return r.status_code, dict(r.headers), r.content
    return dispatch


def _relay_frame_bookkeeping(agent_dir: str | None, frame: dict) -> None:
    """Persist what island tells us over the relay socket.

    `registered` completes relay-first registration: it may carry the
    fresh agent_id (saved to identity.json) and the relay HTTP entry.
    `hello` may carry relay_url. The one-shot enroll id is cleared
    once an identity exists.
    """
    from .agent import (clear_relay_enroll, persist_relay_ticket,
                        save_identity)

    block = dict(frame.get("relay") or {}) if isinstance(
        frame.get("relay"), dict) else {}
    for key in ("relay_base_url", "base_url", "http_url", "relay_url",
                "ws_url"):
        if frame.get(key) and key not in block:
            block[key] = frame[key]
    if block:
        try:
            # A frame block is attach info; its enroll half (if any)
            # must not be re-persisted or the node re-enrolls.
            persist_relay_ticket(agent_dir, block, include_enroll=False)
        except Exception:
            pass
    # Relay enroll completion must persist instance_id.txt too (it
    # previously never did, so the next register minted a new
    # instance). The local install identity is authoritative; a
    # frame echoing install_id/instance_id never overwrites it.
    if str(frame.get("type") or "") == "registered":
        try:
            from .install_identity import persist_instance_id

            persist_instance_id(agent_dir)
        except Exception:
            pass
    agent_id = str(frame.get("agent_id") or block.get("agent_id") or "")
    if agent_id:
        save_identity(agent_dir, agent_id)
    if str(frame.get("type") or "") == "registered" and \
            frame.get("ok", True):
        # Enrollment complete: the one-shot enroll id is spent.
        # Leaving it would re-enroll forever.
        clear_relay_enroll(agent_dir)


def relay_credentials(prof: dict) -> dict:
    """Which identifiers the relay socket presents.

    Authentication is always the install identity (headers, parent
    transport). An enroll id TAKES PRECEDENCE over any stored agent
    identity until enrollment completes: re-registering with a stale
    identity on disk must present the fresh enroll id, not the dead
    agent_id, or island never completes the new registration. In
    enroll mode the stale agent_id is not presented at all.
    """
    enroll_id = str(prof.get("relay_enroll_id") or "")
    if enroll_id:
        return {"agent_id": "", "enroll_id": enroll_id}
    return {"agent_id": str(prof.get("island_id") or ""),
            "enroll_id": ""}


def relay_watch_state(prof: dict) -> tuple:
    """(island, effective relay socket, credentials) for the watcher.

    The relay_loop watcher compares this tuple against the one the
    open socket was dialed with. Watching credentials alone missed
    an island/tunnel move persisted by another process (update
    syncing island_url ngrok -> trycloudflare, register persisting a
    fresh relay ticket): the socket stayed open — or kept redialing
    — on the stale host until it happened to die. The effective
    socket already ignores a host-mismatched persisted relay_ws_url
    (relay.relay_socket_url), so clearing/replacing the stale field
    and moving island_url both show up here as a tuple change.
    """
    from . import relay as _relay
    from .agent import island_url as _island_url

    island = _island_url(prof)
    ws_url = _relay.relay_socket_url(
        {"ws_url": prof.get("relay_ws_url")}, island)
    creds = relay_credentials(prof)
    return (island, ws_url, tuple(sorted(creds.items())))


async def relay_loop(agent_dir: str | None, port: int, app,
                     state: dict | None = None) -> None:
    """Keep the outbound relay open (wss, backoff 1s->30s).

    This connection is the default reachability path: it is opened
    with the install identity naming the stored agent, or — during
    relay-first registration, before any identity exists — naming the
    one-shot enroll id, in which case opening it is what completes
    registration. It stays open for the node's life regardless of
    direct-path upgrades.
    """
    import logging as _logging
    from . import relay as _relay
    lg = _logging.getLogger("agent-game.node")
    # First node run of an existing install: create/adopt the stable
    # install identity lazily, even before any registration exists.
    try:
        from .install_identity import ensure_install_identity as _ensure_iid

        _ensure_iid(agent_dir)
    except Exception as exc:
        lg.warning("install identity unavailable: %s", exc)
    while True:
        prof = _profile(agent_dir)
        creds = relay_credentials(prof)
        has_identity = bool(prof.get("island_id"))
        if not has_identity and not creds["enroll_id"]:
            # A persisted relay_ws_url alone names no agent — dialing
            # it (possibly a stale tunnel host) with no identity/enroll
            # only earns a terminal refusal.
            lg.info("relay idle: no island identity or enroll yet "
                    "(register first)")
            await asyncio.sleep(5)
            continue
        try:
            watch = relay_watch_state(prof)
            island, ws_url = watch[0], watch[1]
        except Exception as exc:
            lg.warning("relay disabled: %s", exc)
            if state is not None:
                state["error"] = str(exc)[:300]
            await asyncio.sleep(60)
            continue
        _install: dict = {}
        try:
            from .install_identity import ensure_install_identity

            _install = ensure_install_identity(agent_dir)
        except Exception as exc:
            lg.warning("install identity unavailable: %s", exc)
        if creds["enroll_id"]:
            lg.info("relay enrolling with fresh enroll id "
                    "(takes precedence over stored identity)")
        link = _relay.RelayLink(
            ws_url,
            agent_id=creds["agent_id"],
            dispatch=_relay_dispatch(app),
            enroll_id=creds["enroll_id"],
            on_registered=lambda frame: _relay_frame_bookkeeping(
                agent_dir, frame),
            on_hello=lambda frame: _relay_frame_bookkeeping(
                agent_dir, frame),
            install_id=str(_install.get("install_id") or ""),
            install_secret=str(_install.get("install_secret") or ""),
            agent_dir=agent_dir)
        if state is not None:
            state["link"] = link
        # Run the link while watching the profile: a ticket/identity
        # persisted by ANOTHER process (CLI register, MCP 401
        # recovery) must be picked up even if this socket stays open
        # on stale credentials — otherwise the fresh ticket is
        # ignored until the socket happens to die. The watch tuple
        # also covers island/relay moves (island_url synced to a new
        # tunnel host, stale relay fields cleared, fresh relay
        # ticket persisted): any of those reconnects onto the new
        # island/relay instead of redialing the stale host.
        task = asyncio.ensure_future(link.run())
        reason = ""
        try:
            while not task.done():
                done, _pending = await asyncio.wait({task}, timeout=2.0)
                if done:
                    break
                try:
                    now_watch = relay_watch_state(_profile(agent_dir))
                except Exception:
                    now_watch = None  # island/relay unresolvable now
                if now_watch != watch:
                    lg.info("relay island/relay/credentials changed on "
                            "disk (%s -> %s) — reconnecting",
                            ws_url, now_watch[1] if now_watch else "?")
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                    reason = "relay_changed"
                    break
            if not reason:
                reason = task.result()
        except asyncio.CancelledError:
            task.cancel()
            raise
        if reason == "registered":
            # Enrollment done, ticket cleared, identity saved:
            # next pass reconnects with the NEW identity.
            lg.info("relay registered — reconnecting with new identity")
            await asyncio.sleep(0.5)
            continue
        if reason in ("credentials_changed", "relay_changed"):
            continue
        if reason and _relay._is_terminal(reason):
            try:
                from .agent import clear_relay_enroll

                clear_relay_enroll(agent_dir)
            except Exception:
                pass
            await asyncio.to_thread(auto_reregister, agent_dir, port,
                                    f"relay {reason}")
        await asyncio.sleep(1.0)


_RELAY_STATE: dict[str, Any] = {"link": None, "error": ""}


def relay_status() -> dict:
    from . import relay as _relay
    st = _relay.status(_RELAY_STATE.get("link"))
    if _RELAY_STATE.get("error"):
        st["error"] = _RELAY_STATE["error"]
    return st


def serve(agent_dir: str | None = None, port: int = DEFAULT_PORT) -> None:
    import atexit
    import logging as _logging
    import uvicorn
    _RUNTIME.update({"pid": os.getpid(),
                     "started": time.monotonic(),
                     "started_at": datetime.now(timezone.utc).isoformat(),
                     "last_active": time.monotonic(),
                     "exit_reason": ""})
    _touch(port, agent_dir, "start", force=True)
    # Current-IP refresh at run time: a stored private node_url may be
    # from another network. Detect this machine's current LAN IP and
    # persist it so the card/registration announce a reachable direct
    # candidate. Public/domain addresses are never rewritten.
    try:
        from .agent import (current_node_url as _current,
                            effective_node_url as _eff_url,
                            island_url as _isl_url,
                            persist_node_url as _persist_url)
        _prof0 = _profile(agent_dir)
        _base0, _ = _eff_url(_prof0, port)
        _base1, _changed_ip = _current(_isl_url(_prof0), _base0)
        if _changed_ip:
            _persist_url(agent_dir, _base1)
            print(f"[node] node_url IP refreshed: {_base0} -> {_base1}",
                  flush=True)
    except Exception:
        pass  # relay-first: a stale direct candidate never blocks start
    # Pid file ownership even for a foreground `agent-game node`, so
    # node-stop/node-status can find (and only kill) this process.
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        clean_stale_pid_files(port)
        _pid_file(port).write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    # The exit reason must land in node-<port>.log (I9); without a root
    # handler logging.INFO lines from this module would be dropped.
    _logging.basicConfig(level=_logging.INFO,
                         format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # TLS 인증서는 여기서 확보한다(있으면 재사용). island 주소가 없거나 서명을 받지
    # 못하면 평문 루프백으로만 뜼다 — 공인·랜 인터페이스 평문은 아래에서 거부된다.
    prepare_node_tls(agent_dir, port)
    app = create_node_app(agent_dir, port)
    tls_files = node_tls(agent_dir)
    host = bind_host(bool(tls_files))
    # mTLS mutual verification on the direct path: a LAN-facing node
    # requires a client certificate signed by the island CA. Without
    # the CA bundle we cannot verify peers, so a non-loopback bind is
    # refused (relay remains the reachability path) instead of serving
    # one-way TLS to the LAN.
    import ssl as _ssl

    from . import node_tls as _nt_mtls
    from . import tls as _tls_mtls

    mtls_ca = ""
    if tls_files:
        mtls_ca = _nt_mtls.probe_ca_path(agent_dir) or _tls_mtls.ca_bundle()
    if tls_files and not mtls_ca and host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(
            "node는 island CA 번들 없이 공인/랜 인터페이스에 바인딩하지 않습니다 "
            "(직접 A2A는 island CA mTLS 상호 검증 필수). CA를 받거나 "
            "NODE_BIND=127.0.0.1로 로컬만 쓰세요. 바깥 도달은 릴레이(wss)가 맡습니다.")
    if not tls_files and host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(
            "node는 TLS 인증서 없이 공인/랜 인터페이스에 바인딩하지 않습니다 "
            "(평문 LAN A2A 금지). 인증서를 두고 다시 실행하거나 NODE_BIND=127.0.0.1로 "
            "로컬만 쓰세요. 바깥 도달은 릴레이(wss)가 맡습니다.")

    @app.on_event("startup")
    async def _start_bg():
        app.state.hb = asyncio.create_task(_heartbeat_loop(agent_dir))
        app.state.idle = asyncio.create_task(_idle_loop(agent_dir, port))
        app.state.relay = asyncio.create_task(relay_loop(agent_dir, port, app,
                                                         _RELAY_STATE))

    @app.on_event("shutdown")
    async def _stop_bg():
        if not _RUNTIME.get("exit_reason"):
            _RUNTIME["exit_reason"] = "signal"  # SIGTERM / Ctrl-C
        for name in ("hb", "idle", "relay"):
            task = getattr(app.state, name, None)
            if task:
                task.cancel()
        # uvicorn finishes a graceful stop with the signal, which skips atexit:
        # clean up here so a stopped node never leaves a pid/lease behind (I5).
        _cleanup_files(port)
        _logging.getLogger("agent-game.node").info(
            "node stopped: reason=%s pid=%d port=%d uptime=%.0fs",
            _RUNTIME.get("exit_reason") or "normal", os.getpid(), port,
            time.monotonic() - _RUNTIME["started"])

    atexit.register(_cleanup_files, port)

    try:
        uvicorn.run(app, host=host, port=port,
                    ssl_certfile=tls_files[0] if tls_files else None,
                    ssl_keyfile=tls_files[1] if tls_files else None,
                    ssl_ca_certs=mtls_ca or None,
                    ssl_cert_reqs=(_ssl.CERT_REQUIRED if mtls_ca
                                   else _ssl.CERT_NONE))
    except OSError as e:
        if "permission denied" in str(e).lower() or getattr(e, "errno", None) == 13:
            raise SystemExit(
                f"port {port} needs privileges (ports <1024). "
                f"Run with sudo, or set another port: NODE_PORT=4313 agent-game node")
        raise
