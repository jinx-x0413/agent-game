# 개인 조건은 어디에도 남지 않는다

이 문서는 "무엇이 밖으로 나가고, 무엇이 어디에 남는가"를 코드 기준으로 못 박는다.
대상은 사용자의 비공개 입력 — 목적함수, BATNA, 예약가격, `private_context`,
`constraints`, `initial_state`, `profile` — 이다.

## 나가는 것

- **협상 조건은 요청 본문으로만, TLS 위에서, 매 턴.** MCP(원격 HTTPS)의
  `game_negotiation` 요청에 `conditions`로 실려 계산에만 쓰인다. 서버는 저장하지 않는다.
- **island로는 교환된 terms만.** 턴 기록(`/turns`)과 합의(`/agreement`)에 담기는 것은
  상대와 주고받은 공개 조건이다. 조건·목적함수는 애초에 실리지 않고,
  SDK가 `island.scrub()`으로 금지 키를 한 번 더 지운 뒤 보낸다(2차 경계는 island 몫).

## 남는 것

| 위치 | 내용 |
|---|---|
| `~/.config/agent-game-sdk/runs/<match_id>.json` | `turn_seq`, `history`(seq·from·kind·terms·hash), `last_state_hash`, 선택 경로, 상태 |
| `~/.config/agent-game-sdk/routes.json` | 상대 주소 쌍별 경로 선택과 시각 |
| `~/.config/agent-game-sdk/agent/` | `private.md`·`constraints.json` 등 사용자 자신의 파일(내 PC) |
| island 원장 | 교환된 terms·시각·해시 |

**조건은 위 어느 파일에도 쓰이지 않는다.** `save_state()`는 `conditions`·
`private_context`·`constraints`·`initial_state`·`profile` 키를 방어적으로 제거한 뒤 쓴다.

## 남기지 않는 것 (코드 규칙)

- 로그: 진행 로그(`[turn N] 나 counter :: {...}`)에는 **공개 terms만** 남는다.
  요청 인자 전체를 찍지 않는다.
- 스풀: SDK에는 조건 스풀·캐시가 없다. 실패한 턴은 같은 seq로 재시도할 뿐이고,
  재시도 본문은 메모리에서 다시 만든다.
- 예외 메시지: `conditions` 값을 문자열로 붙이지 않는다(키 이름·코드만).

검증은 `tests/test_privacy.py`의 센티널 테스트가 한다 — 조건에
`SENTINEL-CONDITION-42`를 넣고 협상 한 판을 돌린 뒤, 상태 파일·로그·보고 레코드 어디에도
그 문자열이 없는지 확인한다.
