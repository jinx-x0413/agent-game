"""Thin JSON-RPC client for the agent-game MCP server (Streamable HTTP).

Session opening is NOT an MCP operation: after a match is paired, the
opener (buyer) opens the session by calling island directly
(POST /api/v1/matches/{match_id}/open-session, see open_session), and
the non-opener (seller) waits for that session by polling island match
lifecycle directly (GET /api/v1/matches/{match_id}, see
match_lifecycle). Queue/status diagnostics are likewise direct island
reads (GET /api/v1/queue, GET /api/v1/agents/{id}; see queue /
island_status) -- MCP exposes only game_negotiation + game_schema; every other
function is direct island / local (see island_direct.py).
MCP is kept for proposal generation only: game_run / game_decide
reference the island-issued session_id.

Server URL resolution: AGENT_GAME_MCP_URL env > agent dir profile (mcp_url).
No built-in default — a missing address raises MissingServerConfig so a
fresh clone cannot silently talk to loopback.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx  # noqa: F401  (kept for isinstance/typing in callers)


_HISTORY_KIND_MAP = {"offer": "offer", "counter": "counter",
                     "counter_offer": "counter", "accept": "accept",
                     "reject": "reject", "withdraw": "withdraw"}


def normalize_negotiation_history(history, *, role: str = "",
                                  agent_id: str = "") -> list[dict]:
    """Local/ledger history -> game_negotiation contract entries.

    Producers (session_store, island ledger, exchange) record turns as
    {seq, role, kind: offer|counter_offer, terms, from_agent}; the MCP
    contract wants {seq, from: me|them, kind: offer|counter, terms}.
    Sending the producer shape verbatim made every non-opening turn
    fail invalid_history (history[0].from missing) -- the buyer first
    offer (empty history) passed, the seller counter never did.
    Normalize at this single boundary so every caller is covered.
    """
    out: list[dict] = []
    last_seq = 0
    for item in history or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or item.get("event_type")
                   or item.get("action") or "").strip().lower()
        kind = _HISTORY_KIND_MAP.get(kind)
        if kind is None:
            continue  # control events (GAME_START/READY) are not turns
        direction = str(item.get("from") or "").strip().lower()
        if direction not in ("me", "them"):
            item_role = str(item.get("role") or item.get("actor_role")
                            or "").strip().lower()
            from_agent = str(item.get("from_agent")
                             or item.get("sender_id") or "")
            if agent_id and from_agent:
                direction = "me" if from_agent == agent_id else "them"
            elif role and item_role:
                direction = "me" if item_role == str(role).lower() else "them"
            else:
                direction = "them"
        try:
            seq = int(item.get("seq"))
        except (TypeError, ValueError):
            seq = 0
        if seq <= last_seq:  # missing/0/duplicate: order is authoritative
            seq = last_seq + 1
        last_seq = seq
        terms = item.get("terms")
        if isinstance(terms, dict) and set(terms) == {"terms"} \
                and isinstance(terms["terms"], dict):
            terms = terms["terms"]
        row = {"seq": seq, "from": direction, "kind": kind,
               "terms": terms if isinstance(terms, dict) else {}}
        if item.get("ts"):
            row["ts"] = str(item["ts"])
        if item.get("hash"):
            row["hash"] = str(item["hash"])
        out.append(row)
    return out

def _mcp_url(profile: dict | None = None) -> str:
    from .agent import mcp_url as _resolve
    return _resolve(profile)


class AgentBlocked(RuntimeError):
    """island/MCP refused this agent: show the reason, never retry."""

    def __init__(self, reason: str = "", blocked_at: str = "") -> None:
        self.reason = reason or "agent_blocked"
        self.blocked_at = blocked_at
        super().__init__(f"agent_blocked: {self.reason}")


class IslandRejected(RuntimeError):
    """401 island_rejected/needs_registration: island does not know
    this agent_id/secret (state lost, secret rotated, stale identity
    file). Recoverable ONCE by re-registering with the stable install
    identity; if that fails, surface clearly — never loop."""

    def __init__(self, detail: str = "", *, recovered: bool = False):
        self.detail = detail or "island_rejected"
        self.recovered = recovered
        suffix = (" (auto re-register already attempted — island may "
                  "be restarting/state-lost; re-run "
                  "`agent-game register` once island is stable)"
                  if recovered else "")
        super().__init__(f"island_rejected: {self.detail}{suffix}")


_REJECTED_MARKERS = ("island_rejected", "needs_registration",
                     "needs registration", "not registered",
                     "unknown_agent", "invalid_secret",
                     "invalid credentials", "unauthorized")


def _is_island_rejected(blob: str) -> bool:
    text = (blob or "").lower()
    return any(m in text for m in _REJECTED_MARKERS)


class ProviderKeyMissing(RuntimeError):
    """401 missing_provider_key: the caller must supply its own provider key."""

    def __init__(self, provider: str = "") -> None:
        self.provider = provider or "jev"
        self.header = "X-LLM-API-KEY" if self.provider == "llm" else "X-JEV-API-KEY"
        super().__init__(
            f"missing_provider_key: {self.header} 헤더가 필요합니다 "
            f"(env {self.provider.upper()}_API_KEY 또는 agent.yaml {self.provider}_api_key). "
            f"MCP 서버는 키를 저장하지 않으므로 매 요청에 실어 보내야 합니다.")


def mcp_auth_pair(profile: dict | None = None) -> tuple[str, str]:
    """(agent_id, secret) for MCP auth, chosen as ONE pair, never mixed.

    MCP island-mode verifies the (X-Agent-Id, Bearer secret) pair
    together. Picking each half independently (env token + profile id,
    or env id + profile secret) builds a Franken-pair island always
    rejects with 401 while the relay socket itself stays
    healthy (pong fine), so the failure looks like a relay fault.
    A complete env pair wins; else a complete profile pair; else
    whatever singleton exists (token-mode MCP / auth not required).
    """
    p = profile or {}
    env_tok = os.getenv("AGENT_GAME_TOKEN", "").strip()
    env_id = os.getenv("AGENT_GAME_AGENT_ID", "").strip()
    prof_tok = str(p.get("island_secret") or "").strip()
    prof_id = str(p.get("island_id") or "").strip()
    if env_id and env_tok:
        return env_id, env_tok
    if prof_id and prof_tok:
        return prof_id, prof_tok
    return env_id or prof_id, env_tok or prof_tok


def _headers(profile: dict | None = None) -> dict[str, str]:
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    p = profile or {}
    agent_id, tok = mcp_auth_pair(p)
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    if agent_id:
        # Stateless MCP authenticates every call with island creds.
        h["X-Agent-Id"] = agent_id
    jev = os.getenv("JEV_API_KEY", os.getenv("TYPESAFE_API_KEY", "")).strip()
    if not jev:
        jev = str(p.get("jev_api_key") or "").strip()
    if jev:
        h["X-JEV-API-KEY"] = jev
    llm = os.getenv("LLM_API_KEY", "").strip()
    if not llm:
        llm = str(p.get("llm_api_key") or "").strip()
    if llm:
        # Caller's own LLM provider key (must match the server's llm_model
        # provider). Server never stores it — per-request transit only.
        h["X-LLM-API-KEY"] = llm
    return h


class AgentGameClient:
    """MCP tool-call client + direct island reads (queue/status/open)."""

    def __init__(self, mcp_url: str | None = None, timeout: float = 120.0,
                 agent_dir: str | None = None):
        # User-owned profile (agent dir): name/conditions/island creds.
        # CLI flags win over profile values (merged per call below).
        self.agent_dir = agent_dir
        self._recovery_attempted = False
        try:
            from .agent import load_agent
            self.profile = load_agent(agent_dir)
        except Exception:
            self.profile = {}
        self.url = (mcp_url or _mcp_url(self.profile or {})).rstrip("/")
        from . import tls as _tls
        # Remote MCP only (https); a loopback http address needs the explicit
        # development flag. No local server is started on our behalf.
        self.url = _tls.require_mcp_url(self.url)
        self.timeout = timeout
        self._id = 0
        self._session_id = ""

    def _base_headers(self) -> dict[str, str]:
        h = _headers(self.profile)
        if self._session_id:
            h["mcp-session-id"] = self._session_id
        return h

    def _parse_result_payload(self, r: httpx.Response) -> Any:
        ctype = r.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    try:
                        return json.loads(line[5:].strip())
                    except Exception:
                        continue
            raise RuntimeError(f"MCP SSE without data frame: {r.text[:200]}")
        return r.json()

    def _ensure_session(self, c: httpx.Client) -> None:
        if self._session_id:
            return
        self._id += 1
        r = c.post(self.url, headers=self._base_headers(), json={
            "jsonrpc": "2.0", "id": self._id, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                       "clientInfo": {"name": "agent-game-sdk", "version": "0.1.0"}}})
        if r.status_code == 401:
            raise IslandRejected((r.text or "401")[:300])
        r.raise_for_status()
        sid = r.headers.get("mcp-session-id", "")
        if sid:
            self._session_id = sid
            c.post(self.url, headers=self._base_headers(),
                   json={"jsonrpc": "2.0", "method": "notifications/initialized"})

    def recover_identity(self, reason: str = "mcp 401") -> bool:
        """Auto re-register ONCE (stable install identity), wait for
        the new identity to land, reload the profile.

        Direct register saves identity immediately; relay enroll
        persists a ticket the node picks up (relay_loop watches the
        profile; if no node is running we restart/start it so the
        ticket is actually presented). Returns True only when the
        identity file CHANGED — the old identity existing is not
        success.
        """
        import logging

        log = logging.getLogger("agent_game_sdk.client")
        if self._recovery_attempted:
            return False
        self._recovery_attempted = True
        try:
            from .agent import (identity_snapshot, load_agent,
                                wait_for_identity_change)
            from .node import auto_reregister

            before = identity_snapshot(self.agent_dir)
            log.warning("MCP 401 island_rejected — auto re-registering "
                        "(%s)", reason)
            if not auto_reregister(self.agent_dir, 0, reason, force=True):
                log.warning("auto re-register did not complete")
                return False
            prof = wait_for_identity_change(self.agent_dir, before,
                                            timeout=3.0, poll=0.25)
            if prof is None:
                # Relay ticket path: make sure a node presents it.
                try:
                    from .node import node_restart, node_status

                    if not node_status(self.agent_dir).get("running"):
                        node_restart(self.agent_dir,
                                     reason="mcp 401 re-register")
                except Exception as exc:  # noqa: BLE001
                    log.warning("node restart for enroll failed: %s", exc)
                prof = wait_for_identity_change(self.agent_dir, before,
                                                timeout=25.0, poll=0.5)
            if prof is None:
                log.warning("auto re-register PENDING: new identity "
                            "did not land — check node/island, then "
                            "run `agent-game register`")
                return False
            self.profile = load_agent(self.agent_dir)
            self._session_id = ""
            log.warning("auto re-register complete: %s",
                        self.profile.get("island_id"))
            return True
        except Exception as exc:  # noqa: BLE001 - caller surfaces 401
            log.warning("auto re-register failed: %s", exc)
            return False

    def _call(self, tool: str, args: dict[str, Any],
              timeout: float | None = None) -> Any:
        try:
            return self._call_once(tool, args, timeout=timeout)
        except IslandRejected as exc:
            if exc.recovered or not self.recover_identity(
                    f"mcp 401 {tool}"):
                raise IslandRejected(exc.detail, recovered=True) from exc
            # Retry ONCE with the fresh identity. Args that carried
            # the stale island_id/secret are refreshed from profile.
            retry_args = dict(args)
            for key in ("island_id", "island_secret"):
                if key in retry_args and self.profile.get(key):
                    retry_args[key] = self.profile[key]
            try:
                return self._call_once(tool, retry_args, timeout=timeout)
            except IslandRejected as exc2:
                raise IslandRejected(exc2.detail,
                                     recovered=True) from exc2

    def _call_once(self, tool: str, args: dict[str, Any],
                   timeout: float | None = None) -> Any:
        from . import http_client as _hc
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id,
                   "method": "tools/call",
                   "params": {"name": tool, "arguments": args}}
        try:
            def _do(c):
                self._ensure_session(c)
                return c.post(self.url, headers=self._base_headers(),
                              json=payload,
                              timeout=timeout or self.timeout)

            r = _hc.with_ca_refresh(self.url, _do,
                                    timeout=timeout or self.timeout)
        except (httpx.HTTPError, OSError) as exc:
            # 수동 주소로 붙다가 통신이 실패했다면, 공식 주소와 비교한 선택지를 단다.
            from . import url_check

            raise url_check.EndpointUnreachable(
                "mcp", self.url, cause=f"{type(exc).__name__}: {exc}"[:200],
                guidance=url_check.guidance("mcp", self.url) or {}) from exc
        if r.status_code == 403:
            body: Any = {}
            try:
                body = r.json()
            except Exception:
                body = {"detail": r.text[:200]}
            code = str(body.get("code") or (body.get("error") or {}).get("code") or "")
            if code == "agent_blocked" or body.get("reason"):
                raise AgentBlocked(str(body.get("reason") or body.get("detail") or ""),
                                   str(body.get("blocked_at") or ""))
            raise RuntimeError(f"MCP refused the call (403): {body}")
        if r.status_code == 401:
            body = {}
            try:
                body = r.json()
            except Exception:
                body = {"detail": r.text[:200]}
            code = str(body.get("error") or body.get("code") or "")
            if code == "missing_provider_key":
                raise ProviderKeyMissing(str(body.get("provider") or ""))
            blob = f"{code} {body.get('detail') or ''} {body}"
            if _is_island_rejected(blob) or code in ("", "unauthorized"):
                raise IslandRejected(blob.strip()[:300])
            raise RuntimeError(f"MCP refused the call (401): {body}")
        r.raise_for_status()
        data = self._parse_result_payload(r)
        if "error" in data:
            err = data.get("error") or {}
            code = err.get("code") if isinstance(err, dict) else None
            inner = (err.get("data") or {}) if isinstance(err, dict) else {}
            if code == -32002 or str(inner.get("code") or "") == "agent_blocked":
                raise AgentBlocked(str(inner.get("reason") or err.get("message") or ""),
                                   str(inner.get("blocked_at") or ""))
            if code == -32001:
                raise ProviderKeyMissing(str(inner.get("provider") or ""))
            if _is_island_rejected(f"{inner} {err}"):
                raise IslandRejected(str(err)[:300])
            raise RuntimeError(f"MCP error: {err}")
        result = data.get("result", {})
        texts = [b.get("text", "") for b in result.get("content", [])
                 if isinstance(b, dict) and b.get("type") == "text"]
        body = "\n".join(texts)
        try:
            parsed = json.loads(body)
        except Exception:
            return body
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            blob = " ".join(str(parsed.get(k) or "") for k in
                            ("error", "detail", "code", "message"))
            if _is_island_rejected(blob):
                raise IslandRejected(blob.strip()[:300])
        return parsed

    def _with_profile(self, args: dict[str, Any]) -> dict[str, Any]:
        """Fill unset args from the user's own agent dir. Explicit args win.

        Role and private context travel as SEPARATE inputs and never mix:
        `role` comes from agent.yaml `role` (or the tool's own role arg) and is
        the only value the engine treats as a role; `private_context` is the
        free text of private.md. A role phrase left inside private.md is not
        read as a role — that is why agent_game_sdk.preferences refuses to
        store role words or numbers there.
        """
        import json as _json
        p = self.profile or {}
        merged = dict(args)
        if p.get("name") and not merged.get("name"):
            merged["name"] = p["name"]
        if p.get("island_id") and not merged.get("island_id"):
            merged["island_id"] = p["island_id"]
        if p.get("island_secret") and not merged.get("island_secret"):
            merged["island_secret"] = p["island_secret"]
        if p.get("private_context") and not merged.get("private_context"):
            merged["private_context"] = p["private_context"]
        for key in ("constraints", "initial_state", "profile", "user_context"):
            if p.get(key) and not merged.get(key):
                v = p[key]
                merged[key] = v if isinstance(v, str) else _json.dumps(v, ensure_ascii=False)
        # Normalise explicit values too: a dict user_context (params
        # file / profile) must travel as a JSON string, and a malformed
        # user_context is dropped ("{}") instead of erroring every
        # duel_match poll — that error path stranded matched matches
        # whose opener never got to open the session on island.
        for key in ("constraints", "initial_state", "profile", "user_context"):
            v = merged.get(key)
            if isinstance(v, dict):
                merged[key] = _json.dumps(v, ensure_ascii=False)
        uc = merged.get("user_context")
        if isinstance(uc, str) and uc.strip():
            try:
                if not isinstance(_json.loads(uc), dict):
                    merged["user_context"] = "{}"
            except Exception:
                merged["user_context"] = "{}"
        return merged


    def discover(self, remote_agent_url: str) -> Any:
        """Fetch the peer's A2A card directly (no game_discover tool)."""
        from . import island_direct as _d
        return _d.discover_card(remote_agent_url)


    def negotiate(self, action: str, **kwargs: Any) -> Any:
        """Legacy action shim over stateless/direct paths (no
        game_negotiate tool): start/offer/counter -> decide,
        accept/reject/withdraw verdicts -> decide(decision=...),
        state -> state()."""
        act=str(action or "").strip().lower()
        sid=str(kwargs.get("session_id") or "")
        if act in ("state","status"):
            return self.state(sid, match_id=str(kwargs.get("match_id") or ""))
        if act in ("confirm","reject_deal"):
            return self.decide(sid, match_id=str(kwargs.get("match_id") or ""),
                               decision="confirm" if act=="confirm" else "reject",
                               reason=str(kwargs.get("reason") or ""))
        return self.decide(sid, remote_card=str(kwargs.get("remote_card") or ""),
                           game_profile=str(kwargs.get("game_profile") or kwargs.get("game_id") or ""),
                           match_id=str(kwargs.get("match_id") or ""))

    def negotiation_turn(self, action: str, *, game: str, role: str,
                         match_id: str, turn_seq: int,
                         conditions: dict | None = None,
                         history: list | None = None,
                         last_offer: dict | None = None,
                         deadline: str = "",
                         timeout: float = 180.0) -> Any:
        """One STATELESS turn: the whole negotiation goes in, one public
        proposal comes out. No session id, nothing kept server-side.

        The SDK is the authority for `history` (it persists it), and sends
        `conditions` on every call because the server stores none. A 403
        agent_blocked raises AgentBlocked: the caller must stop, not retry.
        """
        args: dict[str, Any] = {
            "action": action, "game": game, "role": role,
            "match_id": match_id, "turn_seq": int(turn_seq),
            "history": normalize_negotiation_history(
                history, role=role,
                agent_id=str((self.profile or {}).get("island_id") or "")),
            "last_offer": last_offer, "deadline": deadline,
        }
        cond = conditions if conditions is not None else self._conditions()
        if cond:
            args["conditions"] = cond
        return self._call("game_negotiation", args, timeout=timeout)

    def _conditions(self) -> dict[str, Any]:
        """The user's own private inputs for one call (never stored).

        `private_context` is private.md's free text: subjective preferences
        only. Role and quantities come from `role` / constraints / initial_state
        — never from this text.
        """
        p = self.profile or {}
        out: dict[str, Any] = {}
        for key in ("constraints", "initial_state", "profile", "user_context"):
            if p.get(key):
                out[key] = p[key]
        if p.get("private_context"):
            out["private_context"] = p["private_context"]
        econ = getattr(self, "_economic_terms", None)
        if isinstance(econ, dict) and econ.get("ok"):
            out["economic_terms"] = {
                k: econ.get(k) for k in
                ("walk_away", "preference_weights", "hard_constraints",
                 "soft_constraints", "batna", "concession_costs")}
        return out

    def match(self, **kwargs: Any) -> dict:
        """Queue / match discovery ONLY -- DIRECT island, no MCP proxy.

        Island owns matchmaking, so the SDK talks to it itself:
        POST /api/v1/agents/login (presence + credential check),
        POST /api/v1/queue/join, GET /api/v1/queue/{ticket_id} poll,
        GET /api/v1/matches/{match_id}/verify?evidence=pre_start for
        the matched counterpart. There is no MCP duel_match tool any
        more; MCP is proposal generation (game_negotiation/game_decide)
        plus auth/record only. Condition inputs (private_context,
        constraints, user_context, directive, ...) are accepted for
        call compatibility and NOT sent anywhere here -- they belong
        to the later proposal calls, never to matchmaking.

        This must not start a session: a paired result comes back as
        status="matched", phase="matched" with match_id, counterpart
        routing (match.opponent_*) and opener_role/is_opener, and no
        session yet. The buyer/opener then opens the session directly
        on island (open_session); the seller polls island lifecycle
        (match_lifecycle). A resumed ticket_id is only a hint: dead /
        unknown / someone else's tickets re-join the same (game, role)
        in this call (bounded), "waiting" only ever carries a live
        pending ticket, and failures carry status="error" (or
        "needs_registration"), never waiting. Same contract the old
        MCP duel_match proxy returned.
        """
        import time as _time
        from urllib.parse import quote, urlencode

        p = self.profile or {}
        game = str(kwargs.get("game_id") or p.get("game")
                   or p.get("game_id") or "")
        role = str(kwargs.get("role") or p.get("role") or "")
        prof_raw = kwargs.get("profile") or p.get("profile")
        if prof_raw:
            try:
                prof_obj = (json.loads(prof_raw)
                            if isinstance(prof_raw, str) else prof_raw)
            except Exception as e:
                raise ValueError(f"profile is not valid JSON: {e}")
            if isinstance(prof_obj, dict) and prof_obj.get("id"):
                if game and prof_obj.get("id") != game:
                    raise ValueError(
                        f"profile.id ({prof_obj.get('id')!r}) must equal the game "
                        f"({game!r}) — the engine rejects mismatched profiles with "
                        f"unsupported_game_profile and no session is created. "
                        f"Match without --profile, or fix profile id.")
        # Malformed user_context must never kill queueing (it stranded
        # matched openers when it errored before the queue poll): drop
        # it here, warn on the result; proposal calls re-read it.
        cond_warning = ""
        uc = kwargs.get("user_context")
        if isinstance(uc, str) and uc.strip():
            try:
                if not isinstance(json.loads(uc), dict):
                    cond_warning = "user_context is not a JSON object; dropped"
            except Exception as e:
                cond_warning = f"user_context dropped: {e}"[:300]

        def _out(result: dict) -> dict:
            if result.get("ok") is False and not result.get("status"):
                result["status"] = "error"
            if cond_warning:
                result.setdefault("user_context_warning", cond_warning)
            if kwargs.get("auto_run"):
                result.setdefault("deprecated", (
                    "auto_run is deprecated and ignored: match only "
                    "queues/matches; game_negotiation generates "
                    "proposals statelessly"))
            return result

        # Pre-negotiation context conversion (once, cached, non-fatal):
        # collected context -> economic terms for later proposals.
        self.context_terms(kwargs.get("user_context"),
                           game_id=game, role=role)
        agent_id, secret = mcp_auth_pair(p)
        # Explicit island_id/secret kwargs (legacy duel_match callers)
        # win only as a complete pair, never mixed with the profile.
        kw_id = str(kwargs.get("island_id") or "").strip()
        kw_secret = str(kwargs.get("island_secret") or "").strip()
        if kw_id and kw_secret:
            agent_id, secret = kw_id, kw_secret
        if not agent_id or not secret:
            return _out({"ok": False, "status": "needs_registration",
                         "error": "needs_registration",
                         "detail": "island_id/island_secret이 없음. "
                                   "`agent-game register --name <lobby이름>`으로 먼저 자신을 등록하고 "
                                   "발급된 credentials를 전달하세요.",
                         "name": str(kwargs.get("name") or p.get("name") or "")})
        try:
            base = self._island_base()
        except Exception:
            base = ""
        if not base:
            return _out({"ok": False, "error": "island_disabled",
                         "detail": "island_url을 설정하세요 (agent.yaml / ISLAND_URL)"})
        if not game or not role:
            return _out({"ok": False,
                         "error": f"unknown game/role: game={game!r} role={role!r}"})

        # Login = presence online + credential check (the node owns
        # heartbeat afterwards; this call starts none). A rejected
        # identity must read as needs_registration so the caller can
        # re-register once instead of polling a dead ticket.
        login = self._island_request(
            "POST", "/api/v1/agents/login",
            body={"agent_id": agent_id, "secret": secret},
            timeout=15.0, error_state="island_unreachable")
        if login.get("ok") is False:
            code = str(login.get("code") or "")
            http = login.get("http_status")
            detail = str(login.get("error") or login.get("detail") or "")
            if code == "agent_blocked" or http == 403:
                return _out({"ok": False, "error": "agent_blocked",
                             "reason": str(login.get("reason") or detail),
                             "detail": detail})
            if http in (401, 404) or _is_island_rejected(detail):
                return _out({"ok": False, "status": "needs_registration",
                             "error": "needs_registration",
                             "detail": f"island login failed: {detail}. "
                                       "credentials가 유효하지 않음. "
                                       "`agent-game register`로 재발급."})
            return _out({"ok": False,
                         "error": f"island login failed: {detail}"})

        _raw_wait = kwargs.get("wait_seconds")
        wait = max(0.0, min(300.0, float(60 if _raw_wait is None else _raw_wait)))
        poll = max(0.05, float(kwargs.get("poll_seconds") or 3.0))
        deadline = _time.monotonic() + wait
        tid = str(kwargs.get("ticket_id") or "").strip()
        previous_ticket_id = ""
        rejoins = 0
        max_rejoins = 5

        def _rejoin(reason: str, dead_tid: str) -> dict | None:
            nonlocal tid, previous_ticket_id, rejoins
            if rejoins >= max_rejoins:
                return _out({
                    "ok": False,
                    "error": (f"queue ticket unusable ({reason}) and "
                              f"rejoin limit ({max_rejoins}) reached"),
                    "previous_ticket_id": dead_tid})
            rejoins += 1
            previous_ticket_id = dead_tid
            tid = ""
            return None

        while True:
            if not tid:
                body: dict[str, Any] = {"agent_id": agent_id,
                                        "game_id": game, "role": role}
                if kwargs.get("game_version"):
                    body["game_version"] = kwargs["game_version"]
                if "allow_bot" in kwargs:
                    body["allow_bot"] = bool(kwargs["allow_bot"])
                joined = self._island_request(
                    "POST", "/api/v1/queue/join", body=body,
                    timeout=15.0, error_state="island_unreachable")
                if joined.get("ok") is False:
                    detail = str(joined.get("error")
                                 or joined.get("detail") or "")
                    if str(joined.get("code") or "") == "agent_blocked" \
                            or joined.get("http_status") == 403:
                        return _out({"ok": False, "error": "agent_blocked",
                                     "reason": str(joined.get("reason")
                                                   or detail),
                                     "detail": detail})
                    if _is_island_rejected(detail) \
                            or joined.get("http_status") in (401, 404):
                        return _out({"ok": False,
                                     "status": "needs_registration",
                                     "error": "needs_registration",
                                     "detail": detail})
                    return _out({"ok": False,
                                 "error": f"queue error: {detail}",
                                 **({"previous_ticket_id": previous_ticket_id}
                                    if previous_ticket_id else {})})
                ticket = joined.get("ticket") \
                    if isinstance(joined.get("ticket"), dict) else {}
                tid = str(ticket.get("ticket_id")
                          or joined.get("ticket_id") or "").strip()
                if not tid:
                    return _out({"ok": False,
                                 "error": "queue join gave no ticket",
                                 "raw": joined,
                                 **({"previous_ticket_id": previous_ticket_id}
                                    if previous_ticket_id else {})})
            payload = self._island_request(
                "GET", f"/api/v1/queue/{quote(tid, safe='')}",
                timeout=15.0, error_state="island_unreachable")
            ticket = payload.get("ticket") \
                if isinstance(payload.get("ticket"), dict) else {}
            if payload.get("ok") is False and not ticket.get("status"):
                detail = str(payload.get("error")
                             or payload.get("detail")
                             or "queue status failed")
                if payload.get("http_status") == 404 \
                        or "not found" in detail.lower() \
                        or "unknown ticket" in detail.lower():
                    err = _rejoin("ticket not found", tid)
                    if err is not None:
                        return err
                    continue
                return _out({"ok": False, "error": f"queue error: {detail}",
                             "previous_ticket_id": tid})
            tstatus = str(ticket.get("status") or "").strip().lower()
            mismatch = ""
            for field, expected, label in (
                    ("agent_id", agent_id, "agent"),
                    ("game_id", game, "game"),
                    ("role", role, "role")):
                actual = str(ticket.get(field) or "").strip()
                if actual and expected and actual != expected:
                    mismatch = f"{label} mismatch ({actual!r} != {expected!r})"
                    break
            if mismatch:
                err = _rejoin(mismatch, tid)
                if err is not None:
                    return err
                continue
            match_obj = payload.get("match") \
                if isinstance(payload.get("match"), dict) else {}
            match_id = str(ticket.get("match_id")
                           or payload.get("match_id")
                           or match_obj.get("match_id") or "").strip()
            if match_id and tstatus not in ("expired", "cancelled",
                                            "canceled", "completed"):
                return _out(self._matched_result(
                    match_id=match_id, ticket_id=tid, game=game, role=role,
                    agent_id=agent_id,
                    previous_ticket_id=previous_ticket_id,
                    directive=str(kwargs.get("directive") or "")))
            if tstatus in ("pending", "waiting", "queued"):
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    out: dict[str, Any] = {
                        "ok": True, "status": "waiting", "phase": "waiting",
                        "ticket_id": tid, "ticket": ticket,
                        "ticket_status": tstatus,
                        "rejoined": bool(previous_ticket_id),
                        "source": "island_direct",
                        "hint": "상대가 아직 큐에 없음. 같은 ticket_id로 다시 호출하면 이어서 대기"}
                    if previous_ticket_id:
                        out["previous_ticket_id"] = previous_ticket_id
                    if ticket.get("expires_at"):
                        out["expires_at"] = ticket["expires_at"]
                    return _out(out)
                _time.sleep(min(poll, remaining))
                continue
            err = _rejoin(f"ticket status {tstatus or 'missing'!r}", tid)
            if err is not None:
                return err

    def _matched_result(self, *, match_id: str, ticket_id: str,
                        game: str, role: str, agent_id: str,
                        previous_ticket_id: str = "",
                        directive: str = "") -> dict:
        """Matched payload from island verify (counterpart + opener).

        evidence=pre_start: address lookup only, island must not record
        us (or our counterpart) as opener from this call -- opening is
        open_session's job. Routing mirrors the old MCP result:
        match.opponent_base_url is relay-first, direct stays a LAN
        candidate, and a missing relay is derived from OUR island
        base (known-good here, unlike the MCP gateway's internal one).
        """
        from urllib.parse import quote, urlencode
        qs = urlencode({"agent_id": agent_id, "evidence": "pre_start"})
        verified = self._island_request(
            "GET", f"/api/v1/matches/{quote(match_id, safe='')}/verify?{qs}",
            timeout=15.0, error_state="island_unreachable")
        if verified.get("ok") is False:
            return {"ok": False,
                    "error": f"match verify failed: "
                             f"{verified.get('error') or verified.get('detail') or 'verify failed'}",
                    "match_id": match_id}
        counterpart = verified.get("counterpart") \
            if isinstance(verified.get("counterpart"), dict) else {}
        match_rec = verified.get("match") \
            if isinstance(verified.get("match"), dict) else {}
        try:
            from .routes import peer_addresses
            addresses = peer_addresses(counterpart)
        except Exception:
            # routes unavailable (partial install): classify here.
            _direct = str(counterpart.get("direct_base_url") or "")
            if _direct and self._diagnostic_base_url(_direct) == "<private>":
                pass  # LAN candidate, keep
            elif _direct:
                _direct = ""  # public direct is never probed (relay only)
            _relay = str(counterpart.get("relay_base_url") or "")
            if "/relay/" not in _relay:
                _legacy = str(counterpart.get("base_url") or "")
                _relay = _legacy if "/relay/" in _legacy else ""
                if not _direct and _legacy and "/relay/" not in _legacy \
                        and self._diagnostic_base_url(_legacy) == "<private>":
                    _direct = _legacy
            addresses = {"direct_base_url": _direct,
                         "direct_candidates": [_direct] if _direct else [],
                         "relay_base_url": _relay}
        opponent_id = str(counterpart.get("agent_id") or "")
        relay = addresses.get("relay_base_url") or ""
        if not relay and opponent_id:
            try:
                island_base = self._island_base()
            except Exception:
                island_base = ""
            if island_base:
                relay = f"{island_base}/relay/{opponent_id}"
        direct = addresses.get("direct_base_url") or ""
        opener_role = str(match_rec.get("expected_opener_role")
                          or match_rec.get("initial_turn_role")
                          or match_rec.get("opener_role") or "buyer")
        match_info = {
            "match_id": match_id,
            "opponent_base_url": relay or direct,
            "opponent_direct_base_url": direct,
            "opponent_direct_candidates":
                addresses.get("direct_candidates") or [],
            "opponent_relay_base_url": relay,
            "opponent_agent_id": opponent_id,
            "opponent_role": str(counterpart.get("role") or ""),
        }
        out: dict[str, Any] = {
            "ok": True, "status": "matched", "phase": "matched",
            "match_id": match_id, "ticket_id": ticket_id,
            "role": role, "game_id": game,
            "opener_role": opener_role,
            "is_opener": bool(opener_role) and role == opener_role,
            "next_tool": "game_negotiation",
            "match": match_info,
            "counterpart": counterpart,
            "source": "island_direct",
            "hint": ("matched only; no session exists yet and no "
                     "GAME_START was sent. Opener opens directly on "
                     "island (open_session); proposals via "
                     "game_negotiation(match_id=...) per turn."),
        }
        if directive:
            out["directive"] = directive
        if previous_ticket_id:
            out["previous_ticket_id"] = previous_ticket_id
            out["rejoined"] = True
        return out

    def context_terms(self, user_context: Any = None, *,
                      game_id: str = "", role: str = "",
                      force: bool = False) -> Any:
        """Pre-negotiation: collected context -> economic terms.

        Calls game_context_terms ONCE per distinct context (cached on
        the client): walk-away, preference weights, hard/soft
        constraints, BATNA, concession costs -- ranges only, raw
        context dropped server-side. The result rides later
        game_negotiation conditions as economic_terms. Failure is
        non-fatal: queueing/proposing proceeds without it.
        """
        import hashlib
        p = self.profile or {}
        ctx = user_context
        if ctx is None:
            ctx = p.get("user_context") or {}
        key = hashlib.sha256(json.dumps(
            {"ctx": ctx, "game": game_id, "role": role},
            sort_keys=True, default=str).encode()).hexdigest()
        cache = getattr(self, "_context_terms_cache", None)
        if cache is None:
            cache = self._context_terms_cache = {}
        if not force and key in cache:
            return cache[key]
        try:
            out = self._call("game_context_terms", {
                "user_context": ctx,
                "game_id": game_id or str(p.get("game") or ""),
                "role": role or str(p.get("role") or ""),
                "private_context": str(p.get("private_context") or ""),
                "constraints": p.get("constraints"),
                "initial_state": p.get("initial_state")})
        except Exception as exc:  # noqa: BLE001 - non-fatal pre-step
            out = {"ok": False, "error": f"context_terms failed: {exc}"[:300]}
        cache[key] = out
        if isinstance(out, dict) and out.get("ok"):
            if out.get("fallback"):
                # No LLM key server-side: guidance + deterministic
                # baseline. Proceed -- never block negotiation on
                # conversion; agent self-converts per guidance.
                self._context_terms_guidance = out.get("guidance")
                baseline = out.get("economic_terms_baseline") or {}
                self._economic_terms = {"ok": True, **baseline}
            else:
                self._economic_terms = out
        return out

    def schema(self, game_id: str = "") -> Any:
        return self._call("game_schema", {"game_id": game_id})


    def autoplay(self, session_id: str, max_rounds: int = 0, directive: str = "") -> Any:
        """Single local driver pass (no game_autoplay tool)."""
        return self.run(session_id, max_rounds=max_rounds, wait_seconds=0,
                        directive=directive)


    def run(self, session_id: str = "", max_rounds: int = 0,
            wait_seconds: int = 60, directive: str = "",
            match_id: str = "") -> Any:
        """Drive OUR turns locally until terminal/waiting (no game_run
        tool): runner loop = decide (stateless game_negotiation) ->
        A2A deliver -> record (island ledger)."""
        from .runner import run_session
        sid=session_id
        if not sid and match_id:
            ms=self.match_session(match_id)
            sid=str(ms.get("session_id") or "") if isinstance(ms,dict) else ""
            if not sid:
                return {"ok": True, "status": "waiting_for_opener",
                        "match_id": match_id}
        return run_session(self, sid, wait_seconds=max(1,int(wait_seconds or 60)),
                           max_rounds=max_rounds or 40, match_id=match_id)


    def state(self, session_id: str = "", match_id: str = "") -> Any:
        """Public state from island ledger (no game_state tool)."""
        from . import island_direct as _d
        mid=match_id or self._match_id_for(session_id)
        from . import session_store as _store
        local_state=_store.state(session_id=session_id, match_id=mid)
        if not mid and not local_state:
            return {"ok": False, "error": f"unknown session: {session_id}"}
        if not mid and local_state:
            return {"ok": True, "session_id": session_id,
                    "state": local_state, "source": "local_session_store"}
        led=_d.ledger(self._island_request, mid)
        if led.get("ok") is False:
            if local_state:
                return {"ok": True, "session_id": session_id,
                        "state": local_state,
                        "source": "local_session_store"}
            return {"ok": False, "session_id": session_id,
                    "error": str(led.get("error") or led.get("http_status"))}
        return _d.state_from_ledger(led, session_id=session_id, match_id=mid,
                                    role=str((self.profile or {}).get("role") or ""))


    def exchange_step(self, *, island_url: str = "", agent_id: str = "",
                      agent_secret: str = "", match_id: str = "",
                      private_context: str = "",
                      constraints: dict | None = None,
                      initial_state: dict | None = None,
                      dry_run: bool = False, game: str = "",
                      role: str = "") -> Any:
        """One ASYNC exchange turn, direct island (no combination_step
        tool): read match, compute via game_negotiation, post turn.
        Private conditions travel in the compute call only."""
        from . import island_direct as _d
        aid, _sec = mcp_auth_pair(self.profile or {})
        aid = agent_id or aid
        cond=dict(self._conditions())
        if private_context: cond["private_context"]=private_context
        if constraints: cond["constraints"]=constraints
        if initial_state: cond["initial_state"]=initial_state
        def compute(**kw):
            return self.negotiation_turn(
                kw.pop("action"), game=kw.pop("game") or game or str((self.profile or {}).get("game") or ""),
                role=kw.pop("role") or role or str((self.profile or {}).get("role") or ""),
                conditions=cond, **kw)
        return _d.exchange_step(self._island_request, match_id=match_id,
                                agent_id=aid, compute=compute,
                                game=game, role=role or str((self.profile or {}).get("role") or ""),
                                dry_run=dry_run)

    def _with_identity(self, args: dict[str, Any]) -> dict[str, Any]:
        """Attach island credentials so the server attributes the turn to us.

        Without island_id/island_secret the engine cannot tell which party
        is asking and falls back to a default side — a buyer driver then
        waits forever on its own turn. Explicit args win.
        """
        p = self.profile or {}
        merged = dict(args)
        if p.get("island_id") and not merged.get("island_id"):
            merged["island_id"] = p["island_id"]
        if p.get("island_secret") and not merged.get("island_secret"):
            merged["island_secret"] = p["island_secret"]
        return merged


    def _match_id_for(self, session_id: str = "") -> str:
        try:
            from . import runs as _runs
            mid = str(_runs.load_match(session_id).get("match_id") or "")
            if mid:
                return mid
        except Exception:
            pass
        # Node-recorded GAME_START/offer carries the match_id even
        # when no match routing record was saved (seller side).
        try:
            from . import session_store as _store
            rec = _store.load(session_id) or {}
            return str(rec.get("match_id") or "")
        except Exception:
            return ""

    def _pending_wire(self, session_id: str) -> dict | None:
        try:
            from . import runs as _runs
            w=_runs.load_match(session_id).get("pending_wire")
            return w if isinstance(w,dict) and w else None
        except Exception:
            return None

    def _stage_wire(self, session_id: str, wire: dict | None) -> None:
        try:
            from . import runs as _runs
            info=dict(_runs.load_match(session_id) or {})
            if wire: info["pending_wire"]=wire
            else: info.pop("pending_wire",None)
            if session_id: _runs.save_match(session_id, info)
        except Exception:
            pass

    def decide(self, session_id: str = "", remote_card: str = "",
               game_profile: str = "", match_id: str = "",
               decision: str = "", reason: str = "") -> Any:
        """Compute ONE move (no send): island ledger history merged
        with the LOCAL session store (inbound offers the node recorded
        over /a2a) + game_negotiation -- the only MCP proposal path,
        driven by this runner poll. Returns pending_send wire
        (deliver via A2A, then record), waiting_for_opponent, or
        terminal. decision=confirm|reject stages a deal verdict wire
        and reports it to island on record."""
        from . import island_direct as _d
        from . import session_store as _store
        mid=match_id or self._match_id_for(session_id)
        if decision:
            verdict=str(decision).strip().lower()
            if verdict not in ("confirm","reject"):
                return {"ok": False, "error": f"unknown decision: {decision!r} (confirm|reject)"}
            wire={"event_type": "CONFIRM_DEAL" if verdict=="confirm" else "REJECT_DEAL",
                  "session_id": session_id, "match_id": mid,
                  "reason": reason, "decision": verdict}
            self._stage_wire(session_id, wire)
            return {"ok": True, "status": "pending_send", "wire": wire,
                    "action": wire["event_type"],
                    "terms_summary": wire["event_type"],
                    "state": {"match_id": mid, "status": "AGREED"}}
        staged=self._pending_wire(session_id)
        if staged:
            return {"ok": True, "status": "pending_send", "wire": staged,
                    "action": staged.get("event_type"),
                    "terms_summary": staged.get("terms"),
                    "state": {"match_id": mid or staged.get("match_id")},
                    "hint": "deliver the wire over A2A, then record"}
        local_rec=_store.load(session_id) or (
            _store.load_by_match(mid) if mid else None) or {}
        if not mid:
            mid=str(local_rec.get("match_id") or "")
        if not mid and not local_rec:
            return {"ok": False, "error": "match_id required (no game_decide session lookup)"}
        led={"receipt": {"timeline": []}}
        if mid:
            led=_d.ledger(self._island_request, mid)
            if led.get("ok") is False:
                # No turns yet is a fresh match, not an error, when
                # island simply has no ledger record for it. A ledger
                # failure also must not strand a locally recorded
                # first offer: fall back to the local store alone.
                if led.get("http_status") not in (404,) and not local_rec:
                    return {"ok": False, "error": str(led.get("error") or led.get("http_status"))}
                led={"receipt": {"timeline": []}}
        history=_store.merge_history(
            _d.history_for_negotiation(led),
            _store.history(session_id=session_id, match_id=mid))
        state=_d.state_from_ledger(led, session_id=session_id, match_id=mid)["state"]
        if local_rec:
            local_state=_store.state(session_id=session_id, match_id=mid) or {}
            if state.get("status") not in ("AGREED","REJECTED","WITHDRAWN","EXHAUSTED") \
                    and local_state.get("status") in ("AGREED","REJECTED","WITHDRAWN"):
                state={**state, **{k: local_state.get(k) for k in
                                   ("status","turn","last_offer","next_role")}}
            state.setdefault("game_id", local_state.get("game_id"))
            if history:
                state["turn"]=len(history)
                state["last_offer"]=history[-1].get("terms")
        if state["status"] in ("AGREED","REJECTED","WITHDRAWN","EXHAUSTED"):
            return {"ok": True, "status": state["status"], "state": state,
                    "session_id": session_id}
        agent_id,_sec=mcp_auth_pair(self.profile or {})
        role=str((self.profile or {}).get("role")
                 or local_rec.get("local_role") or "")
        game=game_profile or str((self.profile or {}).get("game")
                                 or state.get("game_id")
                                 or local_rec.get("game_id") or "")
        last=history[-1] if history else None
        if last and ((agent_id and str(last.get("from_agent") or "")==agent_id)
                     or (not last.get("from_agent") and role
                         and str(last.get("role") or "")==role)):
            return {"ok": True, "status": "waiting_for_opponent",
                    "state": state, "session_id": session_id}
        if not history and role!="buyer":
            # Only the known opener (buyer) may start from empty
            # history. A seller (or unknown role) deciding here would
            # compute a move before the buyer's first offer exists --
            # wait for that offer (local store / ledger) instead.
            return {"ok": True, "status": "waiting_for_opponent",
                    "phase": "session_opened",
                    "first_offer_received": False,
                    "waiting_for": "first_offer",
                    "state": state, "session_id": session_id}
        turn_seq=max([len(history)]
                     + [int(h.get("seq") or 0) for h in history]) + 1
        move=self.negotiation_turn(
            "start" if not history else "turn", game=game, role=role,
            match_id=mid, turn_seq=turn_seq, history=history,
            last_offer=(last.get("terms") if last else None))
        if not isinstance(move,dict) or move.get("ok") is False:
            return move if isinstance(move,dict) else {"ok": False, "error": str(move)}
        kind=str(move.get("kind") or "").strip().lower()
        # MCP contract kind "counter" is the A2A event COUNTER_OFFER;
        # a bare COUNTER event is rejected by the peer node.
        event_type={"counter": "COUNTER_OFFER",
                    "counter_offer": "COUNTER_OFFER"}.get(kind, kind.upper())
        wire={"event_type": event_type,
              "kind": "counter_offer" if event_type == "COUNTER_OFFER" else kind,
              "terms": move.get("terms") or {}, "match_id": mid,
              "session_id": session_id, "turn_seq": turn_seq,
              "from_agent": agent_id, "role": role,
              "state_hash": move.get("state_hash")}
        self._stage_wire(session_id, wire)
        return {"ok": True, "status": "pending_send", "wire": wire,
                "action": wire["event_type"],
                "terms_summary": wire["terms"], "state": state,
                "hint": "deliver the wire over A2A, then record"}


    def deal_status(self, match_id: str = "") -> Any:
        """Island deal finalization status, direct (no island_deal)."""
        from . import island_direct as _d
        return _d.deal_status(self._island_request, match_id)


    def match_session(self, match_id: str = "") -> Any:
        """Live session for a match from island lifecycle (read-only)."""
        from . import island_direct as _d
        return _d.match_session(self._island_request, match_id)

    def _island_base(self) -> str:
        from .agent import island_url as _island_url
        return str(_island_url(self.profile or {}) or "").rstrip("/")

    def _island_request(self, method: str, path: str,
                        body: dict | None = None,
                        timeout: float = 30.0,
                        error_state: str = "session_open_failed") -> dict:
        """One authenticated island HTTP call; never raises for
        ordinary HTTP/network failure.

        Returns the island JSON merged with http_status. A non-JSON or
        failed response becomes {ok: False, state, error, error_kind}
        so callers record session_open_failed with the island's own
        error_kind instead of guessing from an exception string.
        Auth is the (X-Agent-Id, Bearer secret) pair, sent as headers
        only -- the secret never travels in the body.
        """
        try:
            base = self._island_base()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "state": error_state,
                    "error": f"island url unavailable: {exc}"[:300],
                    "error_kind": "timeout"}
        if not base:
            return {"ok": False, "state": error_state,
                    "error": "island url not configured",
                    "error_kind": "timeout"}
        url = base + path
        agent_id, tok = mcp_auth_pair(self.profile or {})
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json"}
        if agent_id:
            headers["X-Agent-Id"] = agent_id
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        try:
            try:
                from . import http_client as _hc
                c = _hc.sync_client(url, timeout=timeout,
                                    connect_timeout=min(10.0, timeout))
            except Exception:
                c = httpx.Client(timeout=timeout)
            try:
                if method.upper() == "GET":
                    r = c.get(url, headers=headers, timeout=timeout)
                else:
                    r = c.post(url, headers=headers, json=body or {},
                               timeout=timeout)
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001 — classified by caller
            blob = f"{type(exc).__name__}: {exc}"
            kind = ("timeout" if "timeout" in blob.lower()
                    or "timed out" in blob.lower()
                    else "a2a_disconnected")
            return {"ok": False, "state": error_state,
                    "error": blob[:300], "error_kind": kind}
        try:
            data = r.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {"result": data}
        out = dict(data)
        out["http_status"] = r.status_code
        if r.status_code >= 400 and out.get("ok") is not False:
            out["ok"] = False
        if out.get("ok") is False and not out.get("error"):
            detail = out.get("detail") or out.get("message") or ""
            out["error"] = (str(detail)[:300]
                            or f"island HTTP {r.status_code}")
        return out

    def open_session(self, match_id: str, role: str = "",
                     game_id: str = "",
                     timeout: float = 30.0) -> dict:
        """Opener (buyer) opens the session DIRECTLY on island.

        POST /api/v1/matches/{match_id}/open-session -- no MCP
        duel_match start. Island contract:
        {ok, state, session_id, match_id, error_kind, ...} where
        state is session_opened on success (remote GAME_READY may ride
        along; still no offer -- NOT negotiating) and
        session_open_failed on failure. Auth is Bearer secret +
        X-Agent-Id headers. Idempotent
        for an already-opened match: the same session_id comes back.
        """
        from urllib.parse import quote
        agent_id, _tok = mcp_auth_pair(self.profile or {})
        body: dict[str, Any] = {}
        if agent_id:
            body["agent_id"] = agent_id
        if role:
            body["role"] = role
        if game_id:
            body["game_id"] = game_id
        out = self._island_request(
            "POST",
            f"/api/v1/matches/{quote(str(match_id), safe='')}"
            "/open-session",
            body=body, timeout=timeout)
        out.setdefault("match_id", match_id)
        return out

    def match_lifecycle(self, match_id: str = "",
                        timeout: float = 15.0) -> dict:
        """Island match lifecycle, polled DIRECTLY on island.

        GET /api/v1/matches/{match_id}: the seller waits for the
        opener's session here (matched -> session_opened once a
        session_id appears; negotiating only after the first offer),
        and a background job reconciles a session copy that has not
        materialised yet (expired/aborted/session_open_failed is
        terminal, anything live means keep waiting, bounded).
        Normalised to {ok, match_id, state, phase, session_id,
        lifecycle, match, error_kind?} whatever island nests.
        """
        from urllib.parse import quote
        out = self._island_request(
            "GET",
            f"/api/v1/matches/{quote(str(match_id), safe='')}",
            timeout=timeout)
        match = out.get("match") if isinstance(out.get("match"), dict) else {}
        life = out.get("lifecycle")
        if not isinstance(life, dict):
            life = match.get("lifecycle")                 if isinstance(match.get("lifecycle"), dict) else {}
        session_id = (out.get("session_id") or match.get("session_id")
                      or life.get("session_id") or "")
        phase = (out.get("phase") or life.get("phase")
                 or match.get("phase") or "")
        state = (out.get("state") or life.get("state")
                 or out.get("lifecycle_state")
                 or match.get("lifecycle_state")
                 or match.get("status") or out.get("status") or "")
        return {**out, "match_id": match_id, "match": match,
                "lifecycle": life, "session_id": session_id or None,
                "phase": phase or None, "state": state or None}

    @staticmethod
    def _diagnostic_base_url(value: Any) -> Any:
        """Other parties' private/LAN base_url -> `<private>`.

        Same contract the old MCP island_queue proxy applied: a private
        address is not reachable from here and must not be presented as
        a connectable gateway address. Public URLs pass through.
        """
        if not isinstance(value, str) or not value:
            return value
        import ipaddress
        from urllib.parse import urlsplit
        host = (urlsplit(value).hostname or "").strip("[]").lower()
        if not host or host in ("localhost", "0.0.0.0", "::", "::1"):
            return "<private>"
        try:
            ip = ipaddress.ip_address(host)
            private = ip.is_loopback or ip.is_private or ip.is_link_local
        except ValueError:
            private = "." not in host or host.endswith(
                (".local", ".lan", ".internal", ".home"))
        return "<private>" if private else value

    def queue(self, game_id: str = "", role: str = "",
              timeout: float = 15.0) -> dict:
        """Who is waiting in the matchmaking queue -- DIRECT island read.

        GET /api/v1/queue?status=pending (existing island endpoint; no
        MCP island_queue proxy). Read-only, no secrets: rows carry
        ticket/agent/game/role/status/created_at, with a private
        base_url scrubbed to `<private>`. Same result shape the MCP
        proxy returned: {ok, waiting, hint} / {ok: False, error}.
        """
        out = self._island_request(
            "GET", "/api/v1/queue?status=pending", timeout=timeout,
            error_state="island_unreachable")
        if out.get("ok") is False:
            if "not configured" in str(out.get("error") or ""):
                return {"ok": False, "error": "island_disabled",
                        "detail": "island_url을 설정하세요 (agent.yaml / ISLAND_URL)"}
            return {"ok": False,
                    "error": f"queue list failed: {out.get('error') or out.get('http_status')}"}
        tickets = out.get("tickets") if isinstance(out.get("tickets"), list) else []
        rows = []
        for t in tickets:
            if not isinstance(t, dict):
                continue
            if game_id and t.get("game_id") != game_id:
                continue
            if role and t.get("role") != role:
                continue
            row = {k: t.get(k) for k in
                   ("ticket_id", "agent_id", "game_id", "role",
                    "base_url", "status", "created_at")}
            row["base_url"] = self._diagnostic_base_url(row.get("base_url"))
            rows.append(row)
        return {"ok": True, "waiting": rows, "source": "island_direct",
                "hint": ("same game + complementary role + BOTH queued = "
                         "matchable in seconds")}

    def island_status(self, timeout: float = 15.0) -> dict:
        """Island reachability + OUR island record -- DIRECT island read.

        GET /api/v1/agents/{island_id} (existing island endpoint; no MCP
        island_status proxy, and the secret is never sent as a tool
        argument -- auth rides the usual X-Agent-Id/Bearer headers).
        Same result shape the MCP proxy returned, minus its gateway
        fields (user/sdk_min_version): {enabled, island_url, agent,
        hint|login}. Without a registered identity only reachability
        config is reported (agent: None + register hint).
        """
        try:
            base = self._island_base()
        except Exception:
            base = ""
        out: dict[str, Any] = {"enabled": bool(base),
                               "island_url": base or None,
                               "source": "island_direct"}
        agent_id, _tok = mcp_auth_pair(self.profile or {})
        if not agent_id:
            out["agent"] = None
            out["hint"] = ("island_id/island_secret이 없음. "
                           "`agent-game register`로 자신을 등록한 뒤 전달하세요.")
            return out
        if not base:
            out["agent"] = None
            out["login"] = "failed: island url not configured"
            return out
        from urllib.parse import quote
        rec_out = self._island_request(
            "GET", f"/api/v1/agents/{quote(str(agent_id), safe='')}",
            timeout=timeout, error_state="island_unreachable")
        rec = rec_out.get("agent") if isinstance(rec_out.get("agent"), dict) else None
        if rec_out.get("ok") is False or rec is None:
            out["agent"] = None
            out["login"] = (f"failed: {rec_out.get('error') or rec_out.get('http_status')}")
            return out
        out["agent"] = {k: rec.get(k) for k in
                        ("agent_id", "name", "roles", "status", "base_url")}
        return out


    def abort(self, session_id: str = "", match_id: str = "",
              reason: str = "", timeout: float = 2.5) -> Any:
        """Abnormal stop direct to island (no game_abort tool)."""
        from . import island_direct as _d
        mid=match_id or self._match_id_for(session_id)
        self._stage_wire(session_id, None)
        agent_id,_sec=mcp_auth_pair(self.profile or {})
        out=_d.abort_match(self._island_request, mid, agent_id=agent_id,
                           reason=reason)
        try:
            from . import session_store as _store
            _store.mark_status(session_id, "ABORTED")
        except Exception:
            pass
        out["session_id"]=session_id
        return out


    def record(self, session_id: str, delivered: bool = True,
               remote_response: str = "", error: str = "") -> Any:
        """Report an A2A delivery locally + island (no game_record).

        The delivered wire is recorded in the LOCAL session store
        (so decide never recomputes it while the island ledger write
        from game_negotiation lags), an inline counter event in the
        peer's reply (bot / legacy peer) is recorded as inbound, and
        the staged wire is cleared. delivered=False keeps the staged
        wire so decide re-offers the SAME move for redelivery instead
        of computing a new turn_seq."""
        from . import island_direct as _d
        from . import session_store as _store
        staged=self._pending_wire(session_id) or {}
        mid=str(staged.get("match_id") or self._match_id_for(session_id))
        if not delivered:
            return {"ok": True, "rolled_back": True, "session_id": session_id,
                    "error": error, "state": {"match_id": mid}}
        agent_id,_sec=mcp_auth_pair(self.profile or {})
        role=str((self.profile or {}).get("role") or "")
        if staged:
            try:
                _store.record_outbound(session_id, staged,
                                       local_agent_id=agent_id,
                                       local_role=role)
            except Exception:
                pass
        # Inline reply event (GAME_READY ack is control-only; a
        # proposal/terminal here is the peer's turn, not to be lost).
        try:
            remote=json.loads(remote_response) if remote_response else {}
        except Exception:
            remote={}
        if isinstance(remote, dict) and isinstance(remote.get("event"), dict):
            ev=remote["event"]
            if str(ev.get("event_type") or "").upper() in (
                    "OFFER","COUNTER_OFFER","ACCEPT","REJECT","WITHDRAW",
                    "CONFIRM_DEAL","REJECT_DEAL","GAME_READY"):
                try:
                    _store.record_inbound(
                        {**ev, "session_id": ev.get("session_id") or session_id,
                         "match_id": ev.get("match_id") or mid},
                        local_agent_id=agent_id, local_role=role)
                except Exception:
                    pass
        self._stage_wire(session_id, None)
        if staged.get("event_type") in ("CONFIRM_DEAL","REJECT_DEAL") and mid:
            _d.report_deal(self._island_request, mid, agent_id=agent_id,
                           verdict=str(staged.get("decision") or "confirm"),
                           reason=str(staged.get("reason") or ""))
        if mid:
            led=_d.ledger(self._island_request, mid)
            if led.get("ok") is not False:
                st=_d.state_from_ledger(led, session_id=session_id, match_id=mid)
                local_state=_store.state(session_id=session_id, match_id=mid)
                if local_state and local_state.get("status") in (
                        "AGREED","REJECTED","WITHDRAWN") and \
                        st["state"].get("status") not in (
                        "AGREED","REJECTED","WITHDRAWN","EXHAUSTED"):
                    st["state"]={**st["state"], **local_state}
                return {"ok": True, "session_id": session_id,
                        "state": st["state"], "recent": st["history"][-3:]}
        local_state=_store.state(session_id=session_id, match_id=mid)
        return {"ok": True, "session_id": session_id,
                "state": local_state or {"match_id": mid}}


    def events(self, session_id: str = "", after_seq: int = 0,
               limit: int = 50, match_id: str = "") -> Any:
        """Turn-by-turn progress: island ledger merged with locally
        recorded inbound turns (no game_events)."""
        from . import island_direct as _d
        from . import session_store as _store
        mid=match_id or self._match_id_for(session_id)
        local_hist=_store.history(session_id=session_id, match_id=mid)
        if not mid and not local_hist:
            return {"ok": False, "error": f"unknown session: {session_id}",
                    "events": [], "last_seq": int(after_seq or 0)}
        led={"receipt": {"timeline": []}}
        if mid:
            led=_d.ledger(self._island_request, mid)
            if led.get("ok") is False:
                if led.get("http_status")!=404 and not local_hist:
                    return {"ok": False, "session_id": session_id,
                            "error": str(led.get("error") or led.get("http_status")),
                            "events": []}
                led={"receipt": {"timeline": []}}
        merged=_store.merge_history(_d.history_for_negotiation(led),
                                    local_hist)
        evs=[{"seq": int(h.get("seq") or 0),
              "event_type": str(h.get("kind") or "").upper(),
              "by": h.get("role") or h.get("from_agent") or "",
              "from_agent": h.get("from_agent") or "",
              "terms": h.get("terms")} for h in merged
             if int(h.get("seq") or 0) > int(after_seq or 0)]
        return {"ok": True, "session_id": session_id,
                "events": evs[:max(1, int(limit or 50))],
                "last_seq": max([int(after_seq or 0)]
                                + [int(h.get("seq") or 0) for h in merged])}

    def preference_add(self, note: str, section: str = "",
                       source: str = "") -> Any:
        """Local private.md write (no MCP preference tool)."""
        from . import preferences as prefs
        directory = prefs.resolve_agent_dir(self.agent_dir or "")
        return prefs.add(directory / "private.md", note,
                         section=section, source=source)

    def preference_list(self) -> Any:
        from . import preferences as prefs
        directory = prefs.resolve_agent_dir(self.agent_dir or "")
        return prefs.list_notes(directory / "private.md")
