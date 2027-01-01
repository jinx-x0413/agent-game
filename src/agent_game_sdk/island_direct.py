"""Direct island replacements for the deleted MCP proxy tools.

MCP exposes exactly two tools now -- `game_negotiation` (stateless
proposal generation) and `game_schema`. Everything else the SDK used
to ask MCP to proxy is island's own HTTP API, called directly here:

  island_deal        -> GET  /api/v1/matches/{id}/deal
  game_abort/stop    -> POST /api/v1/matches/{id}/abort
  game_match_session -> GET  /api/v1/matches/{id}        (lifecycle)
  game_state/events  -> GET  /api/v1/matches/{id}/ledger (turn record)
  combination_step   -> GET/POST /api/v1/exchange/matches/{id}[/turns]
  game_discover      -> GET  {peer}/.well-known/agent-card.json

Single responsibility, low dependency: functions take a `request`
callable (method, path, body) -> dict -- the client's authenticated
island transport -- plus plain values. No profile, no MCP, no engine
imports, so each piece is unit-testable against a fake island.
Proposal computation is injected as a callback where needed
(combination_step), keeping this module free of the MCP client.
"""
from __future__ import annotations

import json
from typing import Any, Callable
from urllib.parse import quote

Request = Callable[..., dict]

TERMINAL_KINDS = {"accept": "AGREED", "reject": "REJECTED",
                  "withdraw": "WITHDRAWN"}


def _q(value: Any) -> str:
    return quote(str(value), safe="")


def deal_status(request: Request, match_id: str) -> dict:
    """Island deal finalization, wrapped as the old island_deal tool:
    {ok, deal: {ok, deal, match_status, aborted?}, match_id}."""
    mid = str(match_id or "").strip()
    if not mid:
        return {"ok": False, "error": "match_id required"}
    out = request("GET", f"/api/v1/matches/{_q(mid)}/deal",
                  error_state="island_unreachable")
    if out.get("ok") is False:
        return {"ok": False,
                "error": f"island deal query failed: "
                         f"{out.get('error') or out.get('http_status')}",
                "match_id": mid}
    data = {k: v for k, v in out.items() if k != "http_status"}
    data["match_id"] = mid
    return {"ok": True, "deal": data, "match_id": mid,
            "source": "island_direct"}


def abort_match(request: Request, match_id: str, *, agent_id: str = "",
                reason: str = "") -> dict:
    """POST island abort (idempotent): peer stops, no deal recorded."""
    mid = str(match_id or "").strip()
    if not mid:
        return {"ok": False, "status": "error",
                "error": "match_id required to abort on island"}
    out = request("POST", f"/api/v1/matches/{_q(mid)}/abort",
                  body={"agent_id": agent_id, "reason": reason},
                  error_state="island_unreachable")
    if out.get("ok") is False:
        return {"ok": False, "status": "error", "match_id": mid,
                "error": str(out.get("error") or out.get("http_status")),
                "match_closed": False}
    return {"ok": True, "status": "ABORTED", "match_id": mid,
            "match_closed": True, "resumable": False,
            "island": out, "source": "island_direct"}


def match_session(request: Request, match_id: str) -> dict:
    """Live session for a match from island lifecycle (read-only)."""
    mid = str(match_id or "").strip()
    if not mid:
        return {"ok": False, "error": "match_id required"}
    out = request("GET", f"/api/v1/matches/{_q(mid)}",
                  error_state="island_unreachable")
    if out.get("ok") is False:
        return {"ok": False, "match_id": mid,
                "error": str(out.get("error") or out.get("http_status"))}
    match = out.get("match") if isinstance(out.get("match"), dict) else {}
    life = out.get("lifecycle") if isinstance(out.get("lifecycle"), dict) \
        else (match.get("lifecycle")
              if isinstance(match.get("lifecycle"), dict) else {})
    session_id = (out.get("session_id") or match.get("session_id")
                  or life.get("session_id") or "")
    if not session_id:
        return {"ok": False, "match_id": mid,
                "error": "no session for match yet",
                "state": life.get("state") or match.get("lifecycle_state")}
    return {"ok": True, "match_id": mid, "session_id": session_id,
            "state": life.get("state") or match.get("lifecycle_state"),
            "phase": life.get("phase"), "match": match,
            "source": "island_direct"}


def ledger(request: Request, match_id: str) -> dict:
    """Island negotiation ledger (install-identity auth via request)."""
    mid = str(match_id or "").strip()
    if not mid:
        return {"ok": False, "error": "match_id required"}
    return request("GET", f"/api/v1/matches/{_q(mid)}/ledger",
                   error_state="island_unreachable")


def _timeline(led: dict) -> list[dict]:
    receipt = led.get("receipt") if isinstance(led.get("receipt"), dict) \
        else {}
    turns = receipt.get("timeline")
    return [t for t in turns if isinstance(t, dict)] \
        if isinstance(turns, list) else []


def _terms_of(turn: dict) -> Any:
    body = turn.get("terms")
    if isinstance(body, dict) and isinstance(body.get("terms"), dict):
        return body["terms"]
    return body


def events_from_ledger(led: dict, *, session_id: str = "",
                       after_seq: int = 0, limit: int = 50) -> dict:
    """game_events shape from the island ledger timeline."""
    evs = []
    for t in _timeline(led):
        seq = int(t.get("seq") or t.get("turn") or 0)
        if seq <= int(after_seq or 0):
            continue
        evs.append({"seq": seq,
                    "event_type": str(t.get("action") or "").upper(),
                    "by": t.get("actor_role") or t.get("from_agent") or "",
                    "from_agent": t.get("from_agent") or "",
                    "terms": _terms_of(t), "ts": t.get("ts") or ""})
        if len(evs) >= max(1, int(limit or 50)):
            break
    last = max([int(after_seq or 0)]
               + [int(t.get("seq") or t.get("turn") or 0)
                  for t in _timeline(led)])
    return {"ok": True, "session_id": session_id, "events": evs,
            "last_seq": last, "source": "island_direct"}


def state_from_ledger(led: dict, *, session_id: str = "",
                      match_id: str = "", role: str = "") -> dict:
    """game_state shape: {ok, state:{status, match_id, last_offer,...}}."""
    receipt = led.get("receipt") if isinstance(led.get("receipt"), dict) \
        else {}
    turns = _timeline(led)
    last = turns[-1] if turns else {}
    kind = str(last.get("action") or "").strip().lower()
    status = TERMINAL_KINDS.get(kind, "")
    if not status:
        rstatus = str(receipt.get("status") or "").upper()
        status = rstatus if rstatus in ("AGREED", "REJECTED", "WITHDRAWN",
                                        "EXHAUSTED") else "OPEN"
    match = led.get("match") if isinstance(led.get("match"), dict) else {}
    state = {
        "status": status,
        "session_id": session_id or led.get("session_id"),
        "match_id": match_id or match.get("match_id"),
        "game_id": match.get("game_id")
        or (receipt.get("game") or {}).get("name"),
        "role": role or None,
        "turn": len(turns),
        "last_offer": _terms_of(last) if last else None,
        "last_kind": kind or None,
        "last_from_agent": last.get("from_agent") or None,
    }
    return {"ok": True, "session_id": session_id, "state": state,
            "history": events_from_ledger(led, session_id=session_id,
                                          limit=500)["events"],
            "source": "island_direct"}


def history_for_negotiation(led: dict) -> list[dict]:
    """Ledger timeline -> game_negotiation `history` entries."""
    out = []
    for t in _timeline(led):
        out.append({"seq": int(t.get("seq") or t.get("turn") or 0),
                    "role": t.get("actor_role") or "",
                    "kind": str(t.get("action") or "").strip().lower(),
                    "terms": _terms_of(t) or {},
                    "from_agent": t.get("from_agent") or ""})
    return out


def report_deal(request: Request, match_id: str, *, agent_id: str,
                verdict: str, reason: str = "") -> dict:
    """Confirm/reject verdict straight to island (deal finalization)."""
    mid = str(match_id or "").strip()
    out = request("POST", f"/api/v1/matches/{_q(mid)}/deal",
                  body={"agent_id": agent_id, "verdict": verdict,
                        "reason": reason},
                  error_state="island_unreachable")
    return out


def discover_card(remote_agent_url: str, *, timeout: float = 10.0,
                  agent_dir=None) -> dict:
    """game_discover replacement: fetch the peer's A2A card.

    Path-authenticated like every peer call: relay entry = install
    identity, direct LAN = island-CA mTLS (no secret to the peer).
    """
    base = str(remote_agent_url or "").strip().rstrip("/")
    if base.lower().endswith("/a2a"):
        base = base[: -len("/a2a")].rstrip("/")
    if not base:
        return {"ok": False, "error": "remote_agent_url required"}
    try:
        from .auth_transport import CredentialManager, HttpTransport
        from .transport import _secure, _target_kind

        base = _secure(base)
        transport = HttpTransport(CredentialManager(agent_dir))
        r = transport.request(
            _target_kind(base), "GET",
            base + "/.well-known/agent-card.json", timeout=timeout,
            ca_base_url=base)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"card fetch failed: {exc}"[:300]}
    if r.status_code >= 400:
        return {"ok": False, "error": f"card fetch HTTP {r.status_code}"}
    try:
        card = r.json()
    except Exception:
        return {"ok": False, "error": "card is not JSON"}
    return {"ok": True, "card": card, "remote_agent_url": base,
            "source": "direct"}


def exchange_step(request: Request, *, match_id: str, agent_id: str,
                  compute: Callable[..., dict], game: str = "",
                  role: str = "", dry_run: bool = False) -> dict:
    """combination_step replacement over island exchange endpoints.

    Reads the async match from island, and when it is our turn asks
    `compute` (game_negotiation, injected) for one move and submits
    it to island. dry_run computes only.
    """
    mid = str(match_id or "").strip()
    if not mid:
        return {"ok": False, "error": "match_id required"}
    out = request("GET", f"/api/v1/exchange/matches/{_q(mid)}",
                  error_state="island_unreachable")
    if out.get("ok") is False:
        return {"ok": False, "match_id": mid,
                "error": str(out.get("error") or out.get("http_status"))}
    match = out.get("match") if isinstance(out.get("match"), dict) else out
    turns = out.get("turns") or match.get("turns") or []
    turns = [t for t in turns if isinstance(t, dict)] \
        if isinstance(turns, list) else []
    status = str(match.get("status") or out.get("status") or "")
    if status.lower() in ("agreed", "rejected", "withdrawn", "completed",
                          "expired", "aborted"):
        return {"ok": True, "match_id": mid, "status": status.upper(),
                "turns": turns, "source": "island_direct"}
    next_agent = str(match.get("next_agent_id")
                     or match.get("turn_agent_id")
                     or out.get("next_agent_id") or "")
    last = turns[-1] if turns else {}
    if next_agent and agent_id and next_agent != agent_id:
        return {"ok": True, "match_id": mid,
                "status": "waiting_for_opponent", "turns": turns,
                "source": "island_direct"}
    if last and str(last.get("from_agent") or "") == agent_id and turns:
        return {"ok": True, "match_id": mid,
                "status": "waiting_for_opponent", "turns": turns,
                "source": "island_direct"}
    history = [{"seq": int(t.get("seq") or i + 1),
                "role": t.get("role") or "",
                "kind": str(t.get("kind") or t.get("action") or "").lower(),
                "terms": (t.get("body") or {}).get("terms")
                if isinstance(t.get("body"), dict) else t.get("terms"),
                "from_agent": t.get("from_agent") or ""}
               for i, t in enumerate(turns)]
    move = compute(action="start" if not turns else "turn",
                   game=game or str(match.get("game_id") or ""),
                   role=role, match_id=mid,
                   turn_seq=len(turns) + 1, history=history,
                   last_offer=(history[-1]["terms"] if history else None))
    if not isinstance(move, dict) or move.get("ok") is False:
        return {"ok": False, "match_id": mid,
                "error": str((move or {}).get("error") or "compute failed")}
    result = {"ok": True, "match_id": mid, "kind": move.get("kind"),
              "terms": move.get("terms"), "turn_seq": len(turns) + 1,
              "dry_run": bool(dry_run), "source": "island_direct"}
    if dry_run:
        return result
    posted = request(
        "POST", f"/api/v1/exchange/matches/{_q(mid)}/turns",
        body={"seq": len(turns) + 1, "from_agent": agent_id,
              "role": role, "kind": move.get("kind"),
              "body": {"terms": move.get("terms") or {}}},
        error_state="island_unreachable")
    if posted.get("ok") is False:
        return {"ok": False, "match_id": mid,
                "error": str(posted.get("error")
                             or posted.get("http_status"))}
    result["posted"] = posted
    return result


def parse_json_maybe(value: Any) -> Any:
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except Exception:
            return value
    return value
