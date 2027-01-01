"""SDK-driven multi-turn negotiation loop (the Hermes path).

One call = one whole game. Each move is computed by MCP
game_negotiation inside client.decide (the only MCP proposal path;
inbound offers arrive via the node's local session store / island
ledger, never via an MCP relay), THIS side delivers it over A2A
(transport) and records the delivery locally.
Progress prints per turn — the user sees the negotiation advancing instead
of a silent long wait. No user reply happens inside this loop; the caller
(Hermes/CLI) reports only the terminal result.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

TERMINAL = {"AGREED", "REJECTED", "WITHDRAWN", "EXHAUSTED"}

_RESET = "\033[0m"
_CYAN = "\033[96m"
_BLUE = "\033[94m"
_RED = "\033[91m"
_GREEN = "\033[92m"
_YELLOW = "\033[93m"
_MAGENTA = "\033[95m"
_WHITE = "\033[97m"
_GRAY = "\033[90m"


def _fit(value: Any, width: int = 48) -> str:
    return str(value)[:width].ljust(width)


def _role_color(role: Any) -> str:
    name = str(role).lower()
    if name == "buyer":
        return _BLUE
    return _RED if name == "seller" else _WHITE


def _action_color(action: Any) -> str:
    return {"OFFER": _CYAN, "COUNTER_OFFER": _YELLOW, "ACCEPT": _GREEN,
            "REJECT": _RED, "WITHDRAW": _MAGENTA}.get(str(action), _WHITE)


def format_turn_box(game: Any = "-", role: Any = "-", action: Any = "?",
                    terms: Any = None, turn: int = 0,
                    max_turns: int | None = None) -> str:
    turn_text = f"{turn} / {max_turns}" if max_turns else str(turn)
    rows = [
        f"{_GRAY}╔{'═' * 60}╗{_RESET}",
        f"{_GRAY}║{_RESET} {_CYAN}AGENT GAME{_RESET}  "
        f"{_WHITE}{_fit(f'TURN {turn_text}', 43)}{_GRAY}║{_RESET}",
        f"{_GRAY}╠{'═' * 60}╣{_RESET}",
        f"{_GRAY}║{_RESET} GAME   : {_CYAN}{_fit(game if game else '-')}{_GRAY}║{_RESET}",
        f"{_GRAY}║{_RESET} ROLE   : {_role_color(role)}"
        f"{_fit(str(role or '-').upper())}{_GRAY}║{_RESET}",
        f"{_GRAY}║{_RESET} ACTION : {_action_color(action)}"
        f"{_fit(action if action else '?')}{_GRAY}║{_RESET}",
    ]
    if isinstance(terms, dict) and terms:
        for key, value in terms.items():
            label = str(key).replace("_", " ").strip().title()
            val = "-" if value is None else str(value)
            rows.append(f"{_GRAY}║{_RESET} {_fit(label, 7)}: {_WHITE}{_fit(val)}"
                        f"{_GRAY}║{_RESET}")
    else:
        val = "-" if terms is None or terms == "" else str(terms)
        rows.append(f"{_GRAY}║{_RESET} TERMS  : {_WHITE}{_fit(val)}{_GRAY}║{_RESET}")
    rows.append(f"{_GRAY}╚{'═' * 60}╝{_RESET}")
    return "\n".join(rows)


def emit_turn_box(emit: Callable[[str], None], *, game: Any = "-",
                  role: Any = "-", action: Any = "?", terms: Any = None,
                  turn: int = 0, max_turns: int | None = None) -> None:
    emit(format_turn_box(game=game, role=role, action=action, terms=terms,
                         turn=turn, max_turns=max_turns))


def _box(box_emit: Callable[[str], None] | None, payload: Any, *,
         action: Any = None, terms: Any = None, turn: int = 0,
         max_turns: int | None = None) -> None:
    if box_emit is None:
        return
    st = payload.get("state") if isinstance(payload, dict) else None
    st = st if isinstance(st, dict) else {}
    game = st.get("game_id") or "-"
    role = st.get("role") or st.get("next_role") or "-"
    act = action
    if act is None and isinstance(payload, dict):
        act = payload.get("action")
    act = act or "?"
    t = terms
    if t is None and isinstance(payload, dict):
        t = payload.get("terms_summary")
    if t is None:
        t = st.get("last_offer")
    emit_turn_box(box_emit, game=game, role=role, action=act, terms=t,
                  turn=turn, max_turns=max_turns)


def _deal_final(d: dict) -> str | None:
    deal = d.get("deal") if isinstance(d, dict) else None
    if isinstance(deal, dict) and deal.get("final"):
        return str(deal["final"])
    return None


def resolve_dest(engine_dest: Any, opponent_url: str = "") -> str:
    """Where THIS driver delivers a decided wire.

    Design: the engine only computes the move; addressing belongs to the
    driver, which knows its peer from island matching (opponent_base_url).
    Engine deliver_to has pointed at loopback/MCP-self addresses, which
    works on one PC and breaks across PCs — so an explicitly given
    opponent URL always wins. Without it, engine deliver_to is used as-is.
    """
    from .agent import normalize_a2a_base as _norm

    eng = str(engine_dest or "").strip()
    opp = _norm(opponent_url)
    if opp:
        return opp
    return eng


def make_route(session_id: str = "", opponent_url: str = "",
               opponent_direct_url: str = "",
               opponent_relay_url: str = "", engine_dest: Any = "",
               emit: Callable[[str], None] | None = None,
               agent_dir=None):
    """PeerChannel for a session (see routes.PeerChannel).

    Addresses come from explicit flags / the stored match record; the
    engine's deliver_to is only a last-resort candidate and is
    classified by shape (relay-shaped = relay, else direct). A LAN
    candidate is probed (mTLS) at first send: same network goes
    direct first with relay fallback; no candidate means relay only.
    """
    from . import runs as _runs
    from .routes import PeerChannel, peer_addresses

    addrs = _runs.opponent_addresses_for(
        session_id, opponent_url, opponent_direct_url,
        opponent_relay_url) if session_id or opponent_url \
        or opponent_direct_url or opponent_relay_url else \
        peer_addresses({})
    relay = addrs["relay_base_url"]
    candidates = list(addrs["direct_candidates"])
    eng = str(engine_dest or "").strip()
    if eng:
        eng_addrs = peer_addresses({"base_url": eng})
        if eng_addrs["relay_base_url"] and not relay:
            relay = eng_addrs["relay_base_url"]
        for cand in eng_addrs["direct_candidates"]:
            if cand not in candidates:
                candidates.append(cand)
    return PeerChannel(relay, candidates, emit=emit,
                       agent_dir=agent_dir)


def _watch(client: Any, url: Any) -> Any:
    """Display URL for a watch link: swap engine-stamped loopback for the
    MCP's LAN host so every PC in the game can open it."""
    from .agent import public_host_for as _pub

    prof = getattr(client, "profile", None) or {}
    mcp = prof.get("mcp_url", "") if isinstance(prof, dict) else ""
    try:
        return _pub(str(url or ""), str(mcp or ""))
    except Exception:
        return url


def _file_match_end(client: Any, state: Any,
                      emit: Callable[[str], None] | None = None) -> None:
    """File a naturally terminated match to island (best effort).

    Only for engine-terminal outcomes (REJECTED / WITHDRAWN / EXHAUSTED, or
    AGREED once island shows a final). Never for local driver states
    (cap reached, waiting_for_opponent, error, stale, stopped): the session
    may resume, and filing anything would lie about the negotiation.
    AGREED without an island final stays open — the peer may still confirm.
    """
    try:
        st = state if isinstance(state, dict) else {}
        mid = st.get("match_id")
        if not mid:
            return
        if st.get("status") == "AGREED":
            try:
                deal = client.deal_status(str(mid))
                dd = (deal.get("deal") or {}).get("deal", {}) \
                    if isinstance(deal, dict) else {}
                if not dd.get("final"):
                    return
            except Exception:
                return
        prof = getattr(client, "profile", None) or {}
        try:
            from .agent import island_url as _island_url
            base = _island_url(prof)
        except Exception:
            return  # no island configured: nothing to file, nothing to say
        from . import island as _isl
        if str(st.get("status") or "").upper() == "WITHDRAWN":
            # 철회는 합의가 아니다: complete 가 아니라 abort 로 남긴다(시도 기록 없음).
            r = _isl.abort_match(base, str(mid),
                                 agent_id=str(prof.get("island_id") or ""),
                                 reason="withdrawn", timeout=3.0,
                                 agent_dir=getattr(client, "agent_dir", None))
            label = "aborted (withdrawn)"
        else:
            r = _isl.complete_match(
                base, str(mid),
                agent_id=str(prof.get("island_id") or ""),
                agent_dir=getattr(client, "agent_dir", None))
            label = "complete"
        if emit is not None:
            if r.get("ok"):
                emit(f"[island] match {mid} filed as {label}")
            else:
                emit(f"[island] {label} failed ({r.get('error', '?')}) — "
                     f"match stays listed; harmless, re-run files again")
    except Exception:
        pass


def _short_terms(summary: Any) -> str:
    try:
        text = summary if isinstance(summary, str) else json.dumps(
            summary, ensure_ascii=False, default=str)
    except Exception:
        text = str(summary)
    return (text[:220] + "…") if len(text) > 220 else text


def _island_match_status(client: Any, match_id: str) -> str:
    """island match status as this side sees it ("aborted"/"stale"...).

    Read-only, short timeout, never raises: used by the waiting loop to stop
    immediately when the peer aborted the match instead of timing out blind.
    """
    if not match_id:
        return ""
    try:
        out = client.deal_status(match_id)
    except Exception:
        return ""
    try:
        body = out.get("deal") if isinstance(out, dict) else None
        if not isinstance(body, dict):
            return ""
        # island answers {deal, match_status, aborted}; MCP wraps it under "deal".
        ms = body.get("match_status")
        if not ms and isinstance(body.get("deal"), dict):
            ms = body["deal"].get("match_status")
        return str(ms or "").lower()
    except Exception:
        return ""


def abort_run(client: Any, session_id: str, reason: str = "interrupted",
              emit: Callable[[str], None] | None = None,
              notify_island: bool = True) -> dict[str, Any]:
    """Best-effort abnormal stop: no ghost match, no resumable run.

    1. MCP `game_abort` closes the session there (staged wire dropped, `match_id`
       binding closed) and tells island with the party identity.
    2. island is called directly too (same abort endpoint, idempotent) so the
       peer stops even when the MCP server is unreachable.
    3. The local run record becomes `stopped` with `resumable: false` — a
       stopped/aborted run is NEVER rejoined; the next match starts fresh.

    Never raises and takes at most a few seconds (2.5s MCP + 3s island), so
    Ctrl+C still exits promptly.
    """
    from . import runs as _runs

    log = emit or (lambda m: print(m, flush=True))
    out: dict[str, Any] = {"ok": True, "status": "stopped",
                           "session_id": session_id, "resumable": False,
                           "match_closed": False}
    mid = ""
    try:
        mid = str(_runs.load_match(session_id).get("match_id") or "")
    except Exception:
        pass
    mcp: dict[str, Any] = {}
    try:
        res = client.abort(session_id=session_id, match_id=mid, reason=reason,
                           timeout=2.5)
        mcp = res if isinstance(res, dict) else {"result": res}
        mid = str(mcp.get("match_id") or mid or "")
        out["match_closed"] = bool(mcp.get("match_closed"))
    except BaseException as e:  # noqa: BLE001 — a second Ctrl+C must not stop cleanup
        mcp = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    out["mcp"] = ({k: mcp.get(k) for k in ("ok", "status", "match_closed", "island")}
                  if isinstance(mcp, dict) else mcp)
    if notify_island and mid:
        try:
            from .agent import island_url as _island_url
            prof = getattr(client, "profile", None) or {}
            base = _island_url(prof)
            if base:
                from . import island as _isl
                out["island"] = _isl.abort_match(
                    base, mid, agent_id=str(prof.get("island_id") or ""),
                    reason=reason, timeout=3.0,
                    agent_dir=getattr(client, "agent_dir", None))
        except BaseException as e:  # noqa: BLE001
            out["island"] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    try:
        _runs.finish(session_id, state="stopped", terminal="ABORTED",
                     error=(reason or "")[:300],
                     extra={"aborted": True, "resumable": False,
                            "match_id": mid or None})
    except Exception:
        pass
    out["match_id"] = mid or None
    log(f"[run] match {mid or '?'} marked ABORTED — not completed, not resumable")
    return out


def run_session(client: Any, session_id: str,
                wait_seconds: int = 300, poll_seconds: float = 3.0,
                max_rounds: int = 40,
                emit: Callable[[str], None] | None = None,
                box_emit: Callable[[str], None] | None = None,
                opponent_url: str = "", opponent_direct_url: str = "",
                opponent_relay_url: str = "",
                match_id: str = "") -> dict[str, Any]:
    """Drive session_id to terminal; Ctrl+C aborts cleanly instead of ghosting.

    A stopped/error/stale run record is NOT resumed (the match is over or
    unknown): start a fresh match instead. Raises RuntimeError on
    transport-level failures only.
    """
    from . import runs as _runs

    log = emit or (lambda m: print(m, flush=True))
    rec = _runs.load_record(session_id)
    if _runs.is_dead(rec):
        state = (rec or {}).get("state") or "stale"
        log(f"[run] previous run is {state} — not resuming a finished/dead run."
            " Match again for a fresh session.")
        return {"ok": False, "status": state, "session_id": session_id,
                "resumable": False,
                "hint": ("이전 실행이 중단·오류로 끝났습니다(재개 불가). 새 매치로 "
                         "시작하세요.")}
    try:
        return _drive_loop(client, session_id, wait_seconds=wait_seconds,
                           poll_seconds=poll_seconds, max_rounds=max_rounds,
                           emit=emit, box_emit=box_emit,
                           opponent_url=opponent_url,
                           opponent_direct_url=opponent_direct_url,
                           opponent_relay_url=opponent_relay_url,
                           match_id=match_id)
    except KeyboardInterrupt:
        log("[run] interrupted (Ctrl+C) — closing the match instead of leaving a ghost…")
        return abort_run(client, session_id, reason="interrupted (SIGINT)",
                         emit=log)


def _drive_loop(client: Any, session_id: str,
                wait_seconds: int = 300, poll_seconds: float = 3.0,
                max_rounds: int = 40,
                emit: Callable[[str], None] | None = None,
                box_emit: Callable[[str], None] | None = None,
                opponent_url: str = "", opponent_direct_url: str = "",
                opponent_relay_url: str = "",
                match_id: str = "") -> dict[str, Any]:
    from . import runs as _runs
    """Drive session_id to terminal. Returns the terminal game_record/decide
    payload. Raises RuntimeError on transport-level failures only."""
    log = emit or (lambda m: print(m, flush=True))
    from . import transport as _t

    # One PeerChannel for the whole session: same-network direct
    # first (mTLS probe at first send), relay fallback/other-network.
    # Rebuilt only if it has no path and the engine later reveals an
    # address.
    _agent_dir = getattr(client, "agent_dir", None)
    route = make_route(session_id, opponent_url, opponent_direct_url,
                       opponent_relay_url, emit=log,
                       agent_dir=_agent_dir)
    if route.current_path != "none":
        log(f"[route] peer channel: start={route.current_path} "
            f"relay={route.relay_base_url or '-'} "
            f"direct_candidates={route.direct_candidates or '-'}")
    rounds = 0
    waited = 0.0
    last_seq = 0
    deliver_failures = 0
    max_delivery_failures = 5
    mid_seen = ""
    last_island_check = -1
    t0 = time.monotonic()
    while True:
        if rounds >= max(1, max_rounds):
            log(f"[run] cap reached ({max_rounds} rounds) — stopping. "
                f"Re-run with the same session to continue.")
            return {"ok": True, "status": "cap_reached", "session_id": session_id}
        try:
            # match_id scopes decide to this match (seller side: the
            # session was opened by the opener; local store + ledger
            # are keyed by it). Fake/legacy clients may not accept it.
            try:
                d = client.decide(session_id, match_id=match_id)
            except TypeError:
                d = client.decide(session_id)
        except Exception as e:
            raise RuntimeError(f"game_decide failed: {e}")
        if not isinstance(d, dict) or not d.get("ok", True):
            log(f"[run] decide error: {(d or {}).get('error', d) if isinstance(d, dict) else d}")
            return d if isinstance(d, dict) else {"ok": False, "error": str(d)}
        status = d.get("status", "")
        if status == "AGREED" and not _deal_final(d):
            # Agreed terms are NOT the end: the deal still needs YOUR verdict
            # (confirm, or reject with a reason) or island stays pending.
            log(f"[deal] AGREED :: {_short_terms(d.get('state', {}).get('last_offer') if isinstance(d.get('state'), dict) else None)}")
            _box(box_emit, d, action="AGREED", turn=rounds + 1, max_turns=max_rounds)
            mid = (d.get("state") or {}).get("match_id") if isinstance(d.get("state"), dict) else None
            log("[deal] island is pending YOUR verdict — ask the user: confirm the deal, "
                "or reject with a reason. Then run:")
            log(f"[deal]   agent-game deal {session_id} --confirm")
            log(f"[deal]   agent-game deal {session_id} --reject --reason \"...\"")
            if mid:
                log(f"[deal]   agent-game deal-status {mid}   # verify island finalized")
            if d.get("watch_url"):
                log(f"[watch] {_watch(client, d['watch_url'])}")
            d = dict(d)
            d["deal_pending"] = True
            log_recap(client, session_id, log)
            return d
        if status in TERMINAL:
            _box(box_emit, d, action=status, turn=rounds + 1, max_turns=max_rounds)
            _print_terminal(log, d, client)
            log_recap(client, session_id, log)
            return d
        if status == "pending_send":
            wire = d.get("wire") or {}
            engine_dest = d.get("deliver_to", "")
            if route.current_path == "none" and engine_dest:
                route = make_route(session_id, opponent_url,
                                   opponent_direct_url,
                                   opponent_relay_url,
                                   engine_dest=engine_dest, emit=log,
                                   agent_dir=_agent_dir)
            action = d.get("action", "?")
            log(f"[round] {action} → {route.current_path} "
                f"({route.relay_base_url if route.current_path == 'relay' else route.direct_base_url or '?'})"
                f" :: {_short_terms(d.get('terms_summary'))}")
            _box(box_emit, d, turn=rounds + 1, max_turns=max_rounds)
            try:
                reply = route.send(
                    wire, session_id,
                    lambda *a, **kw: _t.sync_send_payload(
                        *a, agent_dir=_agent_dir, **kw))
            except Exception as e:
                deliver_failures += 1
                log(f"[round] A2A delivery failed ({e}) — rolling back, recompute next.")
                try:
                    rec = client.record(session_id, delivered=False, error=str(e)[:300])
                    log(f"[run] rollback: {(rec or {}).get('ok')}")
                except Exception as rec_err:  # 서버까지 죽은 경우: 기록 실패는 삼킨다
                    log(f"[run] rollback report failed ({str(rec_err)[:120]})")
                if deliver_failures >= max_delivery_failures:
                    # 429 같은 연속 실패: 3ms 간격 무한 루프 대신 백오프 중단.
                    log(f"[run] delivery failed {deliver_failures} times in a row — "
                        "aborting the match cleanly (no ghost, not resumable).")
                    out = abort_run(
                        client, session_id,
                        reason=f"delivery failed {deliver_failures}x: {str(e)[:160]}",
                        emit=log)
                    out.update(ok=False, status="error", error=str(e)[:300],
                               previous_status=out.get("status"))
                    try:
                        _runs.finish(session_id, state="error", terminal="ABORTED",
                                     error=str(e)[:300])
                    except Exception:
                        pass
                    return out
                backoff = min(3.0, 1.0 * deliver_failures)  # 1s, 2s, 3s, 3s …
                log(f"[run] retrying in {backoff:.0f}s "
                    f"(attempt {deliver_failures}/{max_delivery_failures})")
                time.sleep(backoff)
                continue
            deliver_failures = 0
            try:
                rec = client.record(session_id, delivered=True,
                                    remote_response=json.dumps(reply, ensure_ascii=False,
                                                               default=str))
            except Exception as e:
                raise RuntimeError(f"game_record failed: {e}")
            rounds += 1
            if isinstance(rec, dict) and not rec.get("ok", True):
                log(f"[round] record rejected ({rec.get('error')})"
                    + (" — rolled back, recompute next." if rec.get("rolled_back") else ""))
            if isinstance(rec, dict):
                for ev in (rec.get("recent") or [])[-1:]:
                    if isinstance(ev, dict) and ev.get("by"):
                        log(f"[round] … {ev.get('event_type')} ← {ev.get('by')} :: "
                            f"{_short_terms(ev.get('terms'))}")
                        _box(box_emit, rec, action=ev.get("event_type"),
                             terms=ev.get("terms"), turn=rounds,
                             max_turns=max_rounds)
                st = (rec.get("state") or {}) if isinstance(rec.get("state"), dict) else None
                if st and st.get("status") in TERMINAL:
                    if st.get("status") == "AGREED" and not _deal_final(rec):
                        mid = st.get("match_id")
                        log(f"[deal] AGREED — island is pending YOUR verdict. Ask the user: "
                            f"confirm, or reject with a reason. Then run:")
                        log(f"[deal]   agent-game deal {session_id} --confirm")
                        log(f"[deal]   agent-game deal {session_id} --reject --reason \"...\"")
                        if mid:
                            log(f"[deal]   agent-game deal-status {mid}   # verify island finalized")
                        _box(box_emit, rec, action="AGREED", turn=rounds,
                             max_turns=max_rounds)
                        if rec.get("watch_url"):
                            log(f"[watch] {_watch(client, rec['watch_url'])}")
                        rec = dict(rec)
                        rec["deal_pending"] = True
                        log_recap(client, session_id, log)
                        return rec
                    _print_terminal(log, {"status": st["status"], "state": st,
                                          "watch_url": rec.get("watch_url")}, client)
                    _box(box_emit, rec, action=st["status"], turn=rounds,
                         max_turns=max_rounds)
                    _file_match_end(client, st, log)
                    return rec
            waited = 0.0
            continue
        # waiting_for_opponent (or unknown non-terminal): poll events, show life
        _st = d.get("state") if isinstance(d.get("state"), dict) else {}
        if _st.get("match_id"):
            mid_seen = str(_st["match_id"])
        if mid_seen and (time.monotonic() - t0) // 15 > last_island_check:
            last_island_check = int((time.monotonic() - t0) // 15)
            # 상대가 중단했으면 island 가 매치를 aborted 로 갖고 있다: 기다리지 말고 멈춘다.
            _ms = _island_match_status(client, mid_seen)
            if _ms in ("aborted", "canceled", "stale"):
                log(f"[run] match {mid_seen} is {_ms} (peer stopped) — closing here too.")
                out = abort_run(client, session_id,
                                reason=f"peer/{_ms} (seen at island)",
                                emit=log, notify_island=False)
                out.update(status="aborted", peer_aborted=True)
                return out
        if time.monotonic() - t0 > max(5.0, float(wait_seconds or 300)):
            log(f"[run] still waiting after {int(time.monotonic() - t0)}s — stopping. "
                f"Re-run with the same session to continue.")
            return {"ok": True, "status": "waiting_for_opponent",
                    "session_id": session_id, "waited_s": round(time.monotonic() - t0)}
        try:
            ev = client.events(session_id, after_seq=last_seq)
        except Exception:
            ev = None
        if isinstance(ev, dict):
                for e in ev.get("events", []) or []:
                    if isinstance(e, dict):
                        log(f"[round] … {e.get('event_type')} ← {e.get('by')} :: "
                            f"{_short_terms(e.get('terms'))}")
                        _box(box_emit, {"action": e.get("event_type"),
                                        "terms_summary": e.get("terms"),
                                        "state": {}},
                             turn=rounds, max_turns=max_rounds)
                        last_seq = max(last_seq, int(e.get("seq") or 0))
        else:
            waited += poll_seconds
            if int(waited) % 15 < poll_seconds:
                log(f"[run] waiting for opponent… ({int(time.monotonic() - t0)}s)")
        time.sleep(poll_seconds)


def _print_terminal(log: Callable[[str], None], d: dict[str, Any],
                    client: Any = None) -> None:
    status = d.get("status", "?")
    state = d.get("state") or {}
    last = state.get("last_offer") if isinstance(state, dict) else None
    log(f"[terminal] {status}" + (f" :: {_short_terms(last)}" if last else ""))
    if d.get("watch_url"):
        log(f"[watch] {_watch(client, d['watch_url'])}")


def wait_for_final(client: Any, match_id: str, timeout: int = 0,
                     poll_seconds: float = 5.0,
                     emit: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Block until island files the deal final (both sides decided) or the
    budget runs out. Replaces manual deal-status re-polling: one call waits
    for the counterpart instead of the user hammering the command.
    timeout=0 means a single check (today's deal-status behavior).
    """
    import time as _time

    log = emit or (lambda m: print(m, flush=True))
    if timeout <= 0:
        try:
            return client.deal_status(match_id)
        except Exception as e:
            return {"ok": False, "match_id": match_id, "error": str(e)[:200]}
    t0 = _time.monotonic()
    last: Any = None
    while True:
        try:
            last = client.deal_status(match_id)
            dd = (last.get("deal") or {}).get("deal", {}) \
                if isinstance(last, dict) else {}
            if dd.get("final"):
                log(f"[deal] final: {dd.get('final')} "
                    f"(by {dd.get('by_role') or '?'})")
                return last
        except Exception as e:
            last = {"ok": False, "match_id": match_id,
                    "error": str(e)[:200]}
        if _time.monotonic() - t0 >= timeout:
            log(f"[deal] still pending after {round(_time.monotonic() - t0)}s — "
                f"counterpart has not decided yet. Re-run to keep waiting.")
            return last if isinstance(last, dict) else {
                "ok": False, "match_id": match_id, "error": "no data"}
        _time.sleep(poll_seconds)


def watch_session(client: Any, session_id: str,
                  wait_seconds: int = 300, poll_seconds: float = 3.0,
                  emit: Callable[[str], None] | None = None,
                  box_emit: Callable[[str], None] | None = None,
                  match_id: str = "") -> dict[str, Any]:
    """Monitor-only view for the non-driving side (e.g. the counterpart PC).

    Never calls decide/send: it only tails events, prints live turn boxes,
    and reports back when YOUR verdict is needed (AGREED deal_pending) or
    the session ends. Safe to run while the other side's driver is active —
    watching cannot double-drive. Returns a summary JSON like run_session.
    """
    log = emit or (lambda m: print(m, flush=True))
    last_seq = 0
    t0 = time.monotonic()
    mid = match_id
    last_island_check = -1
    while True:
        try:
            ev = client.events(session_id, after_seq=last_seq)
        except Exception as e:
            return {"ok": False, "status": "events_failed",
                    "session_id": session_id, "error": str(e)[:300]}
        if isinstance(ev, dict):
            for e in ev.get("events", []) or []:
                if not isinstance(e, dict):
                    continue
                log(f"[round] … {e.get('event_type')} ← {e.get('by')} :: "
                    f"{_short_terms(e.get('terms'))}")
                _box(box_emit, {"action": e.get("event_type"),
                                "terms_summary": e.get("terms"),
                                "state": {}},
                     turn=0, max_turns=0)
                last_seq = max(last_seq, int(e.get("seq") or 0))
        try:
            st = client.state(session_id)
        except Exception as e:
            return {"ok": False, "status": "state_failed",
                    "session_id": session_id, "error": str(e)[:300]}
        if not isinstance(st, dict) or not st.get("ok", True):
            detail = st if isinstance(st, str) else (st or {}).get("error", st)
            return {"ok": False, "status": "session_unknown",
                    "session_id": session_id,
                    "error": f"{detail} — this MCP server has no such session "
                             f"(it likely restarted and dropped in-memory "
                             f"sessions; re-match to start a new one)."}
        state = st.get("state") if isinstance(st, dict) else {}
        status = (state.get("status") if isinstance(state, dict) else "") or ""
        if not mid and isinstance(state, dict):
            mid = str(state.get("match_id") or "")
        if mid and (time.monotonic() - t0) // 15 > last_island_check:
            last_island_check = int((time.monotonic() - t0) // 15)
            _ms = _island_match_status(client, mid)
            if _ms in ("aborted", "canceled", "stale"):
                log(f"[watch] match {mid} is {_ms} — the negotiation is over, stop watching.")
                return {"ok": True, "status": "ABORTED", "aborted": True,
                        "match_id": mid, "session_id": session_id,
                        "resumable": False}
        if status == "AGREED":
            terms = state.get("last_offer") if isinstance(state, dict) else None
            final = None
            try:
                if mid:
                    deal = client.deal_status(mid)
                    dd = (deal.get("deal") or {}).get("deal", {}) \
                        if isinstance(deal, dict) else {}
                    final = dd.get("final")
            except Exception:
                final = None
            if not final:
                log("[deal] AGREED — island is pending YOUR verdict. Ask the user: "
                    "confirm, or reject with a reason. Then run:")
                log(f"[deal]   agent-game deal {session_id} --confirm "
                    f"--opponent-url <match opponent_base_url>")
                log(f"[deal]   agent-game deal {session_id} --reject --reason \"...\" "
                    f"--opponent-url <match opponent_base_url>")
                if mid:
                    log(f"[deal]   agent-game deal-status {mid}   # verify island finalized")
                log_recap(client, session_id, log)
                return {"ok": True, "status": "AGREED", "session_id": session_id,
                        "deal_pending": True, "terms": terms, "match_id": mid,
                        "watch_url": _watch(client, st.get("watch_url") if isinstance(st, dict) else None)}
            return {"ok": True, "status": "AGREED", "session_id": session_id,
                    "deal_pending": False, "terms": terms, "match_id": mid}
        if status in TERMINAL:
            _box(box_emit, {"action": status,
                            "terms_summary": (state.get("last_offer")
                                              if isinstance(state, dict) else None),
                            "state": {}}, turn=0, max_turns=0)
            return {"ok": True, "status": status, "session_id": session_id,
                    "terms": (state.get("last_offer")
                              if isinstance(state, dict) else None),
                    "match_id": mid}
        if time.monotonic() - t0 > max(5.0, float(wait_seconds or 300)):
            return {"ok": True, "status": "watching",
                    "session_id": session_id, "waited_s": round(time.monotonic() - t0)}
        time.sleep(poll_seconds)


def _as_terms(terms: Any) -> dict | None:
    if terms is None:
        return None
    if isinstance(terms, dict):
        return terms
    if isinstance(terms, str):
        try:
            import json as _json
            v = _json.loads(terms)
            return v if isinstance(v, dict) else None
        except Exception:
            return None
    return None


def _fmt_val(v: Any) -> str:
    s = str(v)
    return s if len(s) <= 24 else s[:21] + "..."


def recap_session(client: Any, session_id: str, match_id: str = "",
                  emit: Callable[[str], None] | None = None,
                  max_events: int = 500) -> dict[str, Any]:
    """One-glance negotiation recap: per-turn deltas + final result.

    Pulls events/state/deal from the server (works from either side, any
    machine) and prints a compact table: first proposal in full, later turns
    only show what changed (old→new), then the agreed/rejected terms and the
    island deal status. No driver, no sends — read-only.
    """
    log = emit or (lambda m: print(m, flush=True))
    seen: list = []
    after = 0
    while len(seen) < max_events:
        try:
            page = client.events(session_id, after_seq=after, limit=200)
        except Exception as e:
            return {"ok": False, "session_id": session_id,
                    "error": f"events failed: {e}"}
        evs = (page or {}).get("events", []) if isinstance(page, dict) else []
        if not evs:
            break
        seen.extend(evs)
        after = max([after] + [int(e.get("seq") or 0) for e in evs
                               if isinstance(e, dict)])
        if len(evs) < 200:
            break
    try:
        st_raw = client.state(session_id)
    except Exception as e:
        return {"ok": False, "session_id": session_id,
                "error": f"state failed: {e}"}
    st = (st_raw.get("state") if isinstance(st_raw, dict) else {}) or {}
    status = st.get("status", "?") if isinstance(st, dict) else "?"
    mid = match_id or (st.get("match_id") if isinstance(st, dict) else "") or ""
    game = (st.get("game_id") if isinstance(st, dict) else "") or "?"
    log(f"== {game} | session {session_id} | match {mid or '?'} | {status} ==")
    prev: dict = {}
    shown_first = False
    for e in seen:
        if not isinstance(e, dict):
            continue
        typ = str(e.get("event_type", "?"))
        by = str(e.get("by", "?"))
        if typ in ("GAME_START", "GAME_READY"):
            log(f"-- {typ} <- {by}")
            continue
        terms = _as_terms(e.get("terms"))
        if terms is None:
            log(f"turn {e.get('seq', '?')}: {by} {typ}")
            continue
        if not shown_first:
            log(f"turn {e.get('seq', '?')}: {by} {typ} :: " +
                ", ".join(f"{k}={_fmt_val(v)}" for k, v in terms.items()))
            shown_first = True
        else:
            changes = [f"{k} {_fmt_val(prev.get(k, '-'))}->{_fmt_val(v)}"
                       for k, v in terms.items() if prev.get(k) != v]
            if changes:
                log(f"turn {e.get('seq', '?')}: {by} {typ} :: " +
                    ", ".join(changes))
            else:
                log(f"turn {e.get('seq', '?')}: {by} {typ} :: (no change)")
        prev = terms
    final = None
    if mid:
        try:
            deal = client.deal_status(mid)
            dd = (deal.get("deal") or {}).get("deal", {}) \
                if isinstance(deal, dict) else {}
            final = dd.get("final")
            confs = dd.get("confirmations", {}) or {}
            log(f"-- island deal: final={final} "
                f"confirmed={sorted(confs.keys()) or 'none'} "
                f"reason={dd.get('reason') or '-'}")
        except Exception as e:
            log(f"-- island deal: lookup failed ({str(e)[:120]})")
    last = _as_terms(st.get("last_offer") if isinstance(st, dict) else None)
    if status == "AGREED" and last:
        log("-- final terms: " +
            ", ".join(f"{k}={_fmt_val(v)}" for k, v in last.items()))
    return {"ok": True, "session_id": session_id, "status": status,
            "match_id": mid or None, "turns": len(seen),
            "final": final, "terms": last}


def log_recap(client: Any, session_id: str,
              emit: Callable[[str], None] | None = None) -> None:
    """Compact turn-by-turn timeline, printed exactly when it is needed:
    while the AGREED verdict is pending, or at a terminal end.
    Never raises — a missing recap must not hide the verdict itself."""
    log = emit or (lambda m: print(m, flush=True))
    try:
        log("--- recap (turn-by-turn) ---")
        recap_session(client, session_id, emit=log)
    except Exception as e:
        log(f"[recap] unavailable ({str(e)[:120]})")


def run_background_child(client: Any, session_id: str,
                         wait_seconds: int = 300, poll_seconds: float = 3.0,
                         max_rounds: int = 40,
                         opponent_url: str = "",
                         opponent_direct_url: str = "",
                         opponent_relay_url: str = "") -> dict[str, Any]:
    """Foreground loop whose progress lands in runs/<session_id>.log.

    The detached parent spawns this via the same CLI. Every line goes to
    the log file, the record is touched per line and finalized at the end.
    """
    from . import runs as _runs
    logf = open(str(_runs.log_path(session_id)), "a", encoding="utf-8")

    def emit(line: str) -> None:
        logf.write(line + "\n")
        logf.flush()
        _runs.touch(session_id)

    try:
        out = run_session(client, session_id, wait_seconds=wait_seconds,
                          poll_seconds=poll_seconds, max_rounds=max_rounds,
                          emit=emit, box_emit=emit, opponent_url=opponent_url,
                          opponent_direct_url=opponent_direct_url,
                          opponent_relay_url=opponent_relay_url)
    except Exception as e:
        import traceback as _tb
        try:
            logf.write(f"[run] background run failed: {e}\n{_tb.format_exc()}")
            logf.flush()
        except Exception:
            pass
        _runs.finish(session_id, state="error", error=str(e)[:500])
        try:
            logf.close()
        except Exception:
            pass
        raise
    status = out.get("status", "") if isinstance(out, dict) else ""
    emit(f"[run] background run finished: {status or 'done'}")
    if isinstance(out, dict) and out.get("resumable") is False:
        # 중단·오류로 끝난 실행: 로컬 기록을 다시 "done" 으로 되살리지 않는다.
        _runs.finish(session_id,
                     state=("error" if out.get("status") == "error" else "stopped"),
                     terminal="ABORTED",
                     error=str(out.get("error") or "aborted")[:500],
                     extra={"aborted": True, "resumable": False,
                            "match_id": out.get("match_id")})
        try:
            logf.close()
        except Exception:
            pass
        return out
    extra: dict[str, Any] = {}
    if isinstance(out, dict) and out.get("deal_pending"):
        # AGREED but island waits for YOUR verdict — persist everything the
        # verdict question needs so agents don't have to scrape the log.
        st = out.get("state") if isinstance(out.get("state"), dict) else {}
        extra = {"deal_pending": True,
                 "terms": (st.get("last_offer")
                           if isinstance(st, dict) else None),
                 "watch_url": _watch(client, out.get("watch_url")),
                 "match_id": (st.get("match_id")
                              if isinstance(st, dict) else None)}
        emit(f"[deal] needs YOUR verdict: confirm or reject "
             f"(agent-game deal {session_id} --confirm | --reject --reason ...)")
    if (isinstance(out, dict) and not out.get("ok", True)
            and not out.get("deal_pending") and status not in TERMINAL):
        _runs.finish(session_id, state="error", terminal=status or "error",
                     error=str(out.get("error", out))[:500], extra=extra or None)
    else:
        _runs.finish(session_id, state="done", terminal=status or "done",
                     extra=extra or None)
    try:
        logf.close()
    except Exception:
        pass
    return out
