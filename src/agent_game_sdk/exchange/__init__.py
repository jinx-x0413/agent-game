"""교환소(exchange): 노드를 켜 두지 않는 비동기 협상 클라이언트.

기존 SDK 는 A2A 노드(node.py)·A2A 릴레이(runner.py)를 상시 띄워 협상한다.
이 패키지는 그 코드를 건드리지 않고, island 중앙 거래소에 매치를 열고
"내 차례일 때 한 수"만 계산해 제출한 뒤 종료하는 경로를 더한다.

  client.py   island /api/v1/exchange/* (TLS·CA 규칙은 tls/http_client 재사용)
  runner.py   open / inbox / step / poll (poll = cron·스케줄러 1회 호출용)

계산(한 수)은 사용자가 설치한 원격 MCP 서버의 combination_step 도구가 맡는다
(SDK 에는 협상 엔진이 없다 — 기존 구조 그대로). SDK 는 매치 상태·턴 이력의
권위가 아니고, 권위는 island 다.
"""
from __future__ import annotations

from .client import ExchangeClientError, IslandExchangeClient
from .runner import group_open, group_status, inbox, open_match, poll, step

__all__ = [
    "ExchangeClientError",
    "IslandExchangeClient",
    "group_open",
    "group_status",
    "inbox",
    "open_match",
    "poll",
    "step",
]
