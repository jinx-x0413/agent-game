"""교환소 러너 — 1회 실행 후 종료하는 CLI 경로 (상시 노드 없음).

  open   : 매치를 열거나 같은 게임·반대 역할의 대기열에 선다
  inbox  : 내가 참여 중인 활성 매치(기본: 내 차례인 것만)
  step   : 한 매치에서 내 차례면 한 수를 계산해 제출한다
           (계산은 원격 MCP의 combination_step 도구 — SDK에는 엔진이 없다)
  poll   : inbox(내 차례)를 훑어 매치마다 1턴씩 처리하고 즉시 종료한다
           (cron / 스케줄러 / 퍼스널 AI의 1회 호출에 맞춘 형태)

개인 조건(private.md / constraints.json / initial_state.json)은 MCP 호출의
인자로만 실려 계산에 쓰이고, island 로 나가지 않는다.
"""
from __future__ import annotations

from typing import Any, Callable

from ..agent import island_url as _island_url
from ..agent import load_agent
from ..client import AgentBlocked, AgentGameClient
from .client import ExchangeClientError, IslandExchangeClient


def _profile(agent_dir: str | None) -> dict[str, Any]:
    return load_agent(agent_dir or None)


def _island_base(prof: dict[str, Any]) -> str:
    return _island_url(prof)


def _client(prof: dict[str, Any]) -> IslandExchangeClient:
    return IslandExchangeClient(
        _island_base(prof),
        agent_id=str(prof.get("island_id") or ""),
        secret=str(prof.get("island_secret") or ""),
    )


def _summary(match: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "match_id", "game_id", "my_role", "opponent_id", "status",
        "is_my_turn", "turn_count", "next_turn_agent",
    )
    return {k: match.get(k) for k in keys if k in match}


# -- commands ---------------------------------------------------------
def open_match(
    prof: dict[str, Any],
    *,
    game: str = "",
    role: str = "",
    opponent_id: str = "",
    game_version: str = "",
) -> dict[str, Any]:
    game_id = (game or prof.get("game") or "").strip()
    my_role = (role or prof.get("role") or "").strip()
    if not game_id or not my_role:
        raise ExchangeClientError(
            "game_role_required", "--game/--role 또는 agent.yaml game/role 이 필요합니다"
        )
    out = _client(prof).open_match(
        game_id=game_id,
        role=my_role,
        opponent_id=(opponent_id or "").strip(),
        game_version=(game_version or "").strip(),
    )
    return {
        "ok": bool(out.get("ok")),
        "paired": bool(out.get("paired")),
        "created": bool(out.get("created")),
        "match": _summary(out.get("match") or {}),
        "hint": (out.get("match") or {}).get("hint", ""),
    }


def inbox(
    prof: dict[str, Any],
    *,
    all_matches: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    out = _client(prof).inbox(
        only_my_turn=not all_matches, include_closed=bool(all_matches), limit=int(limit)
    )
    matches = [_summary(m) for m in (out.get("matches") or [])]
    return {
        "ok": bool(out.get("ok")),
        "agent_id": out.get("agent_id", prof.get("island_id", "")),
        "count": len(matches),
        "matches": matches,
    }


def parse_participants(value: Any) -> list[str]:
    """"a,b,c" / ["a","b"] → ["a","b","c"] (순서 유지, 중복 제거는 island가 판단)."""
    if isinstance(value, (list, tuple)):
        items = [str(x) for x in value]
    else:
        text = str(value or "").strip()
        items = text.replace(";", ",").split(",")
    return [x.strip() for x in items if x and x.strip()]


def group_open(
    prof: dict[str, Any],
    *,
    game: str = "",
    participants: Any = "",
    role: str = "",
    title: str = "",
) -> dict[str, Any]:
    game_id = (game or prof.get("game") or "").strip()
    members = parse_participants(participants)
    if not game_id:
        raise ExchangeClientError("game_required", "--game 또는 agent.yaml game 이 필요합니다")
    if len(members) < 2:
        raise ExchangeClientError("participants_required",
                                  "--participants 에 2명 이상을 쉼표로 주세요")
    out = _client(prof).open_group(
        game_id=game_id, participants=members, title=(title or "").strip()
    )
    group = out.get("group") or {}
    return {
        "ok": bool(out.get("ok")),
        "group_id": group.get("group_id", ""),
        "pair_count": group.get("pair_count", 0),
        "participants": group.get("participants", members),
        "status": group.get("status", ""),
        "pair_match_ids": group.get("pair_match_ids", []),
        "consensus_reached": bool(out.get("consensus_reached")),
        "hint": group.get("hint", ""),
    }


def group_status(prof: dict[str, Any], group_id: str, *, full: bool = False) -> dict[str, Any]:
    if not (group_id or "").strip():
        raise ExchangeClientError("group_id_required", "--group-id 가 필요합니다")
    out = _client(prof).get_group(group_id.strip())
    group = out.get("group") or {}
    pairs = out.get("pairs") or []
    result: dict[str, Any] = {
        "ok": bool(out.get("ok")),
        "group_id": group.get("group_id", group_id),
        "status": group.get("status", ""),
        "title": group.get("title", ""),
        "participants": group.get("participants", []),
        "pair_count": group.get("pair_count", len(pairs)),
        "agreed_pairs": sum(1 for p in pairs if p.get("agreed")),
        "conflicts": out.get("conflicts") or [],
        "consensus_reached": bool(out.get("consensus_reached")),
        "agreed_terms": out.get("agreed_terms"),
        "pairs": [
            {
                "match_id": p.get("match_id"),
                "members": p.get("members"),
                "status": p.get("status"),
                "turn_count": p.get("turn_count"),
                "next_turn_agent": p.get("next_turn_agent"),
                "latest_terms": p.get("latest_terms"),
            }
            for p in pairs
        ],
    }
    if full:
        result["raw"] = out
    return result


def _default_decider(prof: dict[str, Any]) -> Callable[[str, bool], dict[str, Any]]:
    """원격 MCP 의 combination_step 을 부르는 계산기 (설치 때 받은 MCP 주소)."""
    client = AgentGameClient(agent_dir=prof.get("dir"))

    def call(match_id: str, dry_run: bool) -> dict[str, Any]:
        args: dict[str, Any] = {
            "island_url": _island_base(prof),
            "agent_id": str(prof.get("island_id") or ""),
            "agent_secret": str(prof.get("island_secret") or ""),
            "match_id": match_id,
            "dry_run": bool(dry_run),
        }
        if prof.get("private_context"):
            args["private_context"] = str(prof["private_context"])
        for key in ("constraints", "initial_state"):
            value = prof.get(key)
            if value:
                args[key] = value
        return client.exchange_step(**args)

    return call


def step(
    prof: dict[str, Any],
    match_id: str,
    *,
    dry_run: bool = False,
    decider: Callable[[str, bool], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not (match_id or "").strip():
        raise ExchangeClientError("match_id_required", "--match-id 가 필요합니다")
    decide = decider or _default_decider(prof)
    out = decide(match_id.strip(), bool(dry_run))
    if isinstance(out, str):
        raise ExchangeClientError("mcp_bad_response", out[:300])
    return out


def poll(
    prof: dict[str, Any],
    *,
    limit: int = 10,
    dry_run: bool = False,
    decider: Callable[[str, bool], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """내 차례가 온 매치(1:1 + 그룹 페어)를 각각 1턴 처리하고 끝난다.

    결과를 상태별로 나눠 돌려 준다. 스케줄러/퍼스널 AI 가 바로 행동할 수 있게:
      progressed       턴을 제출했고 계속 진행 중
      needs_user_input 중간 질문(escalation_question)이 있어 사용자 답이 필요
      consensus_reached 그룹 전원 만장일치(agreed_terms 포함)
      completed        1:1 매치가 끝남(agreement 포함)
    """
    bucket_names = ("progressed", "needs_user_input", "consensus_reached", "completed")
    listed = inbox(prof, all_matches=False, limit=max(1, int(limit)))
    buckets: dict[str, list[dict[str, Any]]] = {name: [] for name in bucket_names}
    results: list[dict[str, Any]] = []
    for item in listed["matches"]:
        if not item.get("is_my_turn"):
            continue
        if len(results) >= max(1, int(limit)):
            break
        try:
            out = step(prof, str(item["match_id"]), dry_run=dry_run, decider=decider)
        except AgentBlocked as exc:  # 차단은 재시도하지 않는다
            results.append({"match_id": item["match_id"], "error": "agent_blocked",
                            "reason": exc.reason})
            break
        except ExchangeClientError as exc:
            results.append({"match_id": item["match_id"], "error": exc.code,
                            "detail": exc.detail})
            continue
        entry = {
            "match_id": item["match_id"],
            "action": out.get("action"),
            "engine": out.get("engine"),
            "match_status": out.get("match_status"),
            "next_turn_agent": out.get("next_turn_agent"),
            "group_id": out.get("group_id"),
            "group_status": out.get("group_status"),
            "consensus_reached": out.get("consensus_reached"),
            "agreed_terms": out.get("agreed_terms"),
            "agreement": out.get("agreement"),
            "escalation_question": out.get("escalation_question"),
            "concessions": out.get("concessions"),
            "reason": out.get("reason"),
            "error": out.get("error"),
            "dry_run": bool(out.get("dry_run")),
        }
        bucket = str(out.get("poll_status") or out.get("status") or "progressed")
        if bucket not in buckets:
            bucket = "progressed"
        buckets[bucket].append(entry)
        results.append(entry)
    return {
        "ok": True,
        "agent_id": prof.get("island_id", ""),
        "inbox_count": listed["count"],
        "processed": len(results),
        "progressed": buckets["progressed"],
        "needs_user_input": buckets["needs_user_input"],
        "consensus_reached": buckets["consensus_reached"],
        "completed": buckets["completed"],
        "results": results,
    }
