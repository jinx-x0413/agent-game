"""island 교환소 호출 (SDK 쪽).

기존 A2A 보고 경로(`island.post_turn`)와 같은 보안 결정을 쓴다.
- 주소는 `tls.require_secure_base` 를 통과해야 한다(공인 호스트 https, 루프백만 http).
- HTTP 클라이언트는 `http_client.sync_client` (시스템/지정 CA, trust_env=False).
- 인증은 매 호출 `X-Agent-Id` + `Authorization: Bearer <island secret>`.

차단(403 agent_blocked)은 `client.AgentBlocked` 로 올려, CLI 가 사유를 그대로
보여 주고 재시도하지 않게 한다.
"""
from __future__ import annotations

from typing import Any

from .. import http_client as _hc
from .. import tls as _tls
from ..client import AgentBlocked


class ExchangeClientError(RuntimeError):
    """교환소 호출 실패. code 는 island 코드 또는 http_<상태>."""

    def __init__(self, code: str, detail: str = "", status: int = 0,
                 guidance: dict | None = None) -> None:
        self.code = code
        self.detail = detail or code
        self.status = int(status or 0)
        self.guidance = guidance or {}
        super().__init__(f"{code}: {self.detail}"[:400])


class IslandExchangeClient:
    def __init__(
        self,
        base_url: str,
        *,
        agent_id: str,
        secret: str,
        timeout: float = 20.0,
    ) -> None:
        self.base_url = _tls.require_secure_base(base_url, "island").rstrip("/")
        self.agent_id = (agent_id or "").strip()
        self.secret = secret or ""
        self.timeout = float(timeout)

    # -- request ----------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.agent_id or not self.secret:
            raise ExchangeClientError(
                "identity_missing",
                "island 자격이 없습니다. `agent-game register`로 identity.json을 만드세요.",
            )
        headers = {
            "X-Agent-Id": self.agent_id,
            "Authorization": f"Bearer {self.secret}",
            "Content-Type": "application/json",
        }
        client = _hc.sync_client(self.base_url, timeout=self.timeout)
        try:
            response = client.request(
                method, self.base_url + path, json=json, params=params,
                headers=headers, timeout=self.timeout,
            )
        except Exception as exc:
            from .. import url_check

            raise ExchangeClientError(
                "network", f"{type(exc).__name__}: {exc}"[:200],
                guidance=url_check.guidance("island", self.base_url) or {},
            ) from exc
        try:
            body = response.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if response.status_code < 300:
            return body
        code = str(body.get("code") or body.get("error") or f"http_{response.status_code}")
        detail = str(body.get("detail") or body.get("message") or response.text[:300])
        if response.status_code == 403 and code == "agent_blocked":
            raise AgentBlocked(str(body.get("reason") or detail), str(body.get("blocked_at") or ""))
        raise ExchangeClientError(code, detail, status=response.status_code)

    # -- endpoints --------------------------------------------------
    def open_match(
        self,
        *,
        game_id: str,
        role: str,
        opponent_id: str = "",
        game_version: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"game_id": game_id, "role": role}
        if opponent_id:
            payload["opponent_id"] = opponent_id
        if game_version:
            payload["game_version"] = game_version
        return self._request("POST", "/api/v1/exchange/matches", json=payload)

    def inbox(
        self,
        *,
        only_my_turn: bool = True,
        include_closed: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/exchange/inbox",
            params={
                "only_my_turn": "true" if only_my_turn else "false",
                "include_closed": "true" if include_closed else "false",
                "limit": int(limit),
            },
        )

    def get_match(self, match_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/exchange/matches/{match_id}")

    def open_group(
        self,
        *,
        game_id: str,
        participants: list[str],
        game_version: str = "",
        title: str = "",
        initial_terms: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"game_id": game_id, "participants": list(participants)}
        if game_version:
            payload["game_version"] = game_version
        if title:
            payload["title"] = title
        if initial_terms:
            payload["initial_terms"] = initial_terms
        return self._request("POST", "/api/v1/exchange/groups", json=payload)

    def get_group(self, group_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/exchange/groups/{group_id}")

    def ledger(self, match_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/exchange/matches/{match_id}/ledger")
