"""Outbound relay (WebSocket) link: the second path, kept open.

island's relay contract (`island-relay/1`):

  node -> island  GET {ws_url}?agent_id=<id>   Authorization: Bearer <secret>
                  X-Agent-Id: <id>
  island -> node  {"type":"hello",...}
  island -> node  {"type":"request","id":..,"method":..,"path":..,"query":..,
                    "headers":{..},"body":"<base64>"}
  node -> island  {"type":"response","id":..,"status":200,"headers":{..},
                    "body":"<base64>"}
  node -> island  {"type":"error","id":..,"code":..,"detail":..}
  island -> node  {"type":"ping","at":..}   ->  {"type":"pong","at":..}
  node -> island  {"type":"heartbeat","status":"online"}

Install identity on enroll: the connect also carries X-Install-Id /
X-Install-Secret headers (stable install identity, install_identity.py)
so island can bind/verify the install on the relay path too — headers,
never query params, so the secret stays out of URLs/logs. instance_id
legacy semantics: X-Install-Id IS the instance_id value.

Reconnect uses the stored agent_id + secret (the enroll ticket is one-shot),
with 1s -> 2s -> 4s ... capped at 30s. Relay traffic over wss; ws:// is only
accepted for a loopback island (logged once as a dev-only exception).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from . import tls as _tls

BACKOFF_START = 1.0
BACKOFF_CAP = 30.0
PING_MISS_LIMIT = 3
HEARTBEAT_S = 30.0
# Backstop for one dispatched request, inside island's 120s
# relay_turn_timeout: the node's own MCP budget is 110s, so a
# dispatch still running at 115s is wedged — answer with a distinct
# relay_handler_timeout before island gives up with relay_timeout
# and the sender retries into a still-running turn.
DISPATCH_TIMEOUT_S = 115.0

log = logging.getLogger("agent_game_sdk.relay")

Dispatch = Callable[[str, str, str, dict, bytes], Awaitable[tuple[int, dict, bytes]]]


class RelayUnavailable(RuntimeError):
    """The relay cannot be used (no websockets lib, bad URL, refused scheme)."""


_TERMINAL_PREFIXES = (
    "registered_failed:",
    "error:invalid_enrollment",
    "error:unknown_agent",
    "error:invalid_secret",
    "error:missing_credentials",
    "error:agent_blocked",
    "closed:4401",
    "closed:4403",
    "closed:4404",
    "closed:401",
    "closed:403",
    "closed:404",
)


def _is_terminal(reason: str) -> bool:
    return str(reason or "").startswith(_TERMINAL_PREFIXES)


def backoff_delays(start: float = BACKOFF_START, cap: float = BACKOFF_CAP):
    """1, 2, 4, 8, 16, 30, 30, ..."""
    delay = float(start)
    while True:
        yield min(delay, cap)
        delay = min(delay * 2, cap)


def relay_socket_url(payload: dict | None = None, island_url: str = "") -> str:
    """Relay WS URL from a register/attach payload, else derived from island.

    Only wss:// is accepted for a public host; ws:// survives for a loopback
    island (local development) and is warned about once.

    A ws_url whose host does not match the current island host is
    stale (persisted under a previous tunnel, e.g. ngrok, after
    island_url moved to trycloudflare): it is ignored and the socket
    is derived from island_url instead of dialing the dead host.
    """
    block = (payload or {}).get("relay") if isinstance(payload, dict) else None
    block = block if isinstance(block, dict) else {}
    url = str(block.get("ws_url") or (payload or {}).get("ws_url") or "").strip()
    if not url:
        hint = (payload or {}).get("relay_hint") or {}
        url = str(hint.get("ws_url") or "").strip()
    if url and island_url:
        island_host = _tls.host_of(island_url).rstrip(".")
        ws_host = _tls.host_of(url).rstrip(".")
        if island_host and ws_host and ws_host != island_host:
            log.warning(
                "ignoring stale relay ws_url host %s (island is %s) — "
                "deriving relay socket from island_url",
                ws_host, island_host)
            url = ""
    if not url and island_url:
        url = _tls.ws_url_for_http(island_url)
    if not url:
        raise RelayUnavailable("island did not give a relay ws_url")
    return _tls.require_wss(url)


def _connect_factory(ws_url: str, *, agent_id: str = "", secret: str = "",
                     enroll_id: str = "", enroll_token: str = "",
                     install_id: str = "", install_secret: str = ""):
    try:
        import websockets
    except Exception as exc:  # pragma: no cover - dependency guard
        raise RelayUnavailable(
            "websockets가 설치되어 있지 않습니다: pip install 'websockets>=12'") from exc
    headers = {"X-Agent-Id": agent_id or ""}
    if install_id:
        headers["X-Install-Id"] = install_id
        headers["X-Instance-Id"] = install_id  # legacy mirror
    if install_secret:
        # Only over wss (require_wss enforces it; plain ws survives
        # solely for a loopback island, the SDK's dev exception).
        headers["X-Install-Secret"] = install_secret
    token = enroll_token or secret
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = ws_url
    if enroll_id:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}enroll={enroll_id}"
    elif agent_id:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}agent_id={agent_id}"
    ssl_ctx = None
    if (urlsplit(ws_url).scheme or "").lower() == "wss":
        # Tunnel wss: system CAs only (public cert at the entry point).
        # The island CA bundle is for direct LAN A2A peer verification.
        ssl_ctx = _tls.build_context(ws_url, trust=_tls.TRUST_SYSTEM)
        pin = _tls.pin_value()
        if pin:
            _tls.handshake(ws_url.replace("wss://", "https://", 1), pin=pin)

    async def _connect():
        try:
            return await websockets.connect(url, additional_headers=headers,
                                            ssl=ssl_ctx, ping_interval=None,
                                            max_size=2 * 1024 * 1024)
        except TypeError:  # websockets < 13
            return await websockets.connect(url, extra_headers=headers,
                                            ssl=ssl_ctx, ping_interval=None,
                                            max_size=2 * 1024 * 1024)
    return _connect


async def serve_connection(conn, *, dispatch: Dispatch,
                           on_registered: Callable[[dict], None] | None = None,
                           on_hello: Callable[[dict], None] | None = None,
                           log_: Any = None,
                           stop_after_registered: bool = False,
                           dispatch_timeout: float | None = DISPATCH_TIMEOUT_S) -> str:
    """One relay socket: answer ping, serve requests, return an exit reason.

    Requests dispatch concurrently, never inline in the read loop: a
    A slow GAME_START dispatch used to
    block the loop, so island pings queued behind it (last_pong_at never
    landed, idle-close at 90s) and a card GET queued behind the POST.
    Sends are serialised with a lock; responses may complete out of
    order, which island already handles by request id.
    """
    lg = log_ or log
    send_lock = asyncio.Lock()
    tasks: set[asyncio.Task] = set()

    async def _send(payload: dict) -> None:
        async with send_lock:
            await conn.send(json.dumps(payload))

    async def _serve_request(frame: dict) -> None:
        req_id = frame.get("id")
        method = str(frame.get("method") or "GET")
        path = str(frame.get("path") or "/")
        try:
            body = base64.b64decode(frame.get("body") or "")
            call = dispatch(method, path,
                            str(frame.get("query") or ""),
                            frame.get("headers") or {}, body)
            if dispatch_timeout:
                status, headers, out = await asyncio.wait_for(
                    call, timeout=dispatch_timeout)
            else:
                status, headers, out = await call
            await _send({
                "type": "response", "id": req_id, "status": int(status),
                "headers": headers or {},
                "body": base64.b64encode(out or b"").decode("ascii")})
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            # Distinct from relay_handler_error and from island's
            # relay_timeout; logged locally (was silent, so a wedged
            # GAME_START left pong healthy and no node-side trace).
            lg.warning("relay dispatch timeout %s %s id=%s after %ss",
                       method, path, req_id, dispatch_timeout)
            try:
                await _send({
                    "type": "error", "id": req_id,
                    "code": "relay_handler_timeout",
                    "detail": f"dispatch {method} {path} did not "
                              f"answer within {dispatch_timeout:g}s"})
            except Exception:
                pass
        except Exception as exc:
            lg.warning("relay dispatch error %s %s id=%s: %s: %s",
                       method, path, req_id, type(exc).__name__, exc)
            try:
                await _send({
                    "type": "error", "id": req_id,
                    "code": "relay_handler_error",
                    "detail": f"{type(exc).__name__}: {exc}"[:300]})
            except Exception:
                pass

    try:
        return await _serve_frames(
            conn, lg=lg, send=_send, serve_request=_serve_request,
            tasks=tasks, on_registered=on_registered, on_hello=on_hello,
            stop_after_registered=stop_after_registered)
    finally:
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _serve_frames(conn, *, lg, send, serve_request, tasks,
                        on_registered, on_hello,
                        stop_after_registered) -> str:
    async for raw in conn:
        try:
            frame = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(frame, dict):
            continue
        ftype = str(frame.get("type") or "")
        if ftype == "ping":
            await send({"type": "pong", "at": frame.get("at")})
            continue
        if ftype == "hello":
            lg.info("relay hello: %s", frame.get("relay_url") or "")
            if on_hello is not None:
                try:
                    on_hello(frame)
                except Exception:
                    pass  # bookkeeping must not drop the socket
            continue
        if ftype == "error":
            # island-side refusal (invalid_enrollment, unknown_agent, ...).
            # Retrying the same one-shot ticket / stale credentials can
            # never succeed — surface it so the caller re-registers.
            return f"error:{frame.get('code') or 'unknown'}"
        if ftype == "registered":
            if on_registered is not None:
                try:
                    on_registered(frame)
                except Exception:
                    pass  # identity persistence retries on next register
            if not frame.get("ok", True):
                return f"registered_failed:{frame.get('cause') or 'unknown'}"
            if stop_after_registered:
                # Enroll socket: registration just completed and the
                # fresh identity is persisted (on_registered). Close
                # and reconnect as that identity — staying on the
                # one-shot ticket socket, or reconnecting with the
                # stale pre-register secret, is the 401 bug.
                return "registered"
            continue
        if ftype == "request":
            task = asyncio.create_task(serve_request(frame))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            continue
    return "closed"


class RelayLink:
    """Keeps one relay socket open; reconnects with exponential backoff."""

    def __init__(self, ws_url: str, *, agent_id: str = "", secret: str = "",
                 dispatch: Dispatch | None = None,
                 connect: Callable[[], Awaitable[Any]] | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 on_registered: Callable[[dict], None] | None = None,
                 on_hello: Callable[[dict], None] | None = None,
                 enroll_id: str = "", enroll_token: str = "",
                 install_id: str = "", install_secret: str = "") -> None:
        self.ws_url = _tls.require_wss(ws_url)
        self.agent_id = agent_id
        self.secret = secret
        self.dispatch = dispatch
        # Relay-first registration: with no identity yet, the one-shot
        # enroll ticket authenticates this outbound socket and island
        # completes registration over it (`registered` frame).
        self.install_id = install_id
        self.enroll_id = enroll_id
        self._creds = {"agent_id": agent_id, "secret": secret,
                       "enroll_id": enroll_id,
                       "enroll_token": enroll_token,
                       "install_id": install_id,
                       "install_secret": install_secret}
        self._custom_connect = connect is not None
        self.connect = connect or _connect_factory(
            ws_url, agent_id=agent_id, secret=secret,
            enroll_id=enroll_id, enroll_token=enroll_token,
            install_id=install_id, install_secret=install_secret)
        self.sleep = sleep
        self.on_registered = on_registered
        self.on_hello = on_hello
        self.connected = False
        self.attempts = 0
        self.last_error = ""
        self.delays: list[float] = []


    async def run(self, max_attempts: int = 0) -> str:
        delays = backoff_delays()
        while True:
            if self.attempts:
                delay = next(delays)
                self.delays.append(delay)
                await self.sleep(delay)
            self.attempts += 1
            try:
                conn = await self.connect()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("relay connect failed (attempt %d): %s",
                            self.attempts, self.last_error)
                # No CA-refresh retry here: relay wss verifies with
                # system CAs (tunnel public cert); island CA rotation
                # cannot break it. Backoff loop retries as-is.
                status = getattr(getattr(exc, "response", None),
                                 "status_code", None)
                if status in (401, 403, 404):
                    return f"closed:{status}"
                if max_attempts and self.attempts >= max_attempts:
                    return "connect_failed"
                continue
            self.connected = True
            try:
                reason = await serve_connection(
                    conn, dispatch=self.dispatch or _no_dispatch,
                    on_registered=self.on_registered,
                    on_hello=self.on_hello,
                    stop_after_registered=bool(
                        self._creds.get("enroll_id")
                        or self._creds.get("enroll_token")))
            except Exception as exc:
                # WS close codes: 4401 auth, 4403 blocked, 4404 unknown
                # agent. Same credentials/ticket will fail identically.
                code = getattr(exc, "code", None) or getattr(
                    getattr(exc, "rcvd", None), "code", None)
                reason = f"closed:{code}" if code else f"error:{type(exc).__name__}"
                self.last_error = str(exc)[:300]
            finally:
                self.connected = False
                try:
                    await conn.close()
                except Exception:
                    pass
            if reason == "registered":
                # Enrollment completed; node relay_loop re-reads the
                # profile and reconnects with the NEW identity (ticket
                # already cleared by bookkeeping).
                log.info("relay enrollment complete — reconnecting "
                         "with the new identity")
                return reason
            if _is_terminal(reason):
                # One-shot enroll ticket consumed/invalid, or island does
                # not know this agent_id/secret. Looping here is the
                # PENDING-forever bug: return so node re-registers and
                # gets a fresh ticket/identity.
                log.warning("relay terminal (%s) — re-registration needed",
                            reason)
                return reason
            log.warning("relay disconnected (%s) — reconnecting", reason)
            if max_attempts and self.attempts >= max_attempts:
                return reason


async def _no_dispatch(method: str, path: str, query: str, headers: dict,
                       body: bytes) -> tuple[int, dict, bytes]:
    return 503, {"content-type": "application/json"}, b'{"ok":false,"error":"no dispatch"}'


def status(link: RelayLink | None) -> dict:
    if link is None:
        return {"enabled": False}
    return {"enabled": True, "connected": link.connected,
            "attempts": link.attempts, "ws_url": link.ws_url,
            "last_error": link.last_error}
