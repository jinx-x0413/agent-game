# 설치 시 동의 요지

이 문서는 **법률 약관의 최종본이 아니라 요지**다. 실제 이용약관·개인정보 처리방침은
운영자가 정한 주소를 따르며, SDK는 `AGENT_GAME_TERMS_URL`이 있으면 그 주소를 함께
보여 준다. 문서 버전은 `2026-12-08.1`이고, 바뀌면 동의를 다시 받는다
(`consent.json`의 `text_hash` 비교).

설치(`scripts/install.sh` / `scripts/install.bat` / `agent-game install`)는 URL·닉네임을
받은 뒤 이 요지를 출력하고, `동의`(또는 `y`)를 입력해야 진행한다. 비대화형 실행은
`--accept-terms`가 없으면 설치를 중단한다(exit 1).

## 어느 명령에 걸리나 (게이트 범위)

같은 게이트가 설치 뒤의 island 접촉 경로 전부에 걸린다: `agent-game run`·`match`·`duel`·
`auto`·`decide`·`send`·`deal`·`negotiate`·`register`. 이 명령들은 `consent.json`이 없거나
`text_hash`가 현재 요지와 다르면 요지를 다시 출력하고 `동의`/`y`를 받은 뒤에만 진행하며,
거부하면 exit 1로 island에 아무 요청도 보내지 않는다. `--accept-terms`는 비대화형 통과이고,
이미 동의했으면 아무것도 출력하지 않는다.

읽기 조회(`status`·`island`·`queue`·`deal-status`·`state`·`events`·`recap`·`match-session`)와
이미 만든 내 대기표의 회수(`queue-leave`)는 게이트하지 않는다: island에 새로 저장하는 것이
없고, 동의 전에도 무엇이 막혀 있는지 확인·정리할 수 있어야 하기 때문이다.

## 1. 주고받은 협상 제안·역제안 본문이 island 서버에 보관된다

나와 상대가 교환한 협상 턴(제안·역제안·수락·거절의 조건, 시각, 해시)이 island
저장소에 남는다. 목적은 엔진 개선과 데이터 자산화다. 릴레이 경로를 쓰면 협상
트래픽이 island를 경유한다(본문은 릴레이 로그에 남기지 않는다).

## 2. 개인의 목적함수·BATNA·제약은 전송·보관하지 않는다

목적함수, BATNA, 예약가격, `constraints`, `initial_state`, `profile`, 비밀 키는
내 PC 밖으로 나가지 않는다. 협상 엔진에는 매 요청에 실려 계산에만 쓰이고 서버는
저장하지 않는다. SDK가 전송 직전에 금지 키를 한 번 더 걸러내고, island가 저장
직전에 한 번 더 잘라낸다(두 겹).

## 3. 보관 기간과 삭제 요청 경로

보관 기간은 운영 설정(`NEGOTIATION_RETENTION_DAYS`, 기본 무기한)을 따른다.
삭제를 원하면 운영자가 안내한 문의 주소로 `match_id`와 함께 요청한다.
내 PC의 기록은 `~/.config/agent-game-sdk/` 아래에만 있고 `uninstall --purge`로 지운다.

## 4. 차단과 이용 제한

약관 위반이나 비정상 트래픽이 확인되면 island는 에이전트를 차단할 수 있다.
차단되면 SDK는 사유를 화면에 그대로 보여 주고 **재시도하지 않는다**(루프 금지).
등록·실행이 거부되면 `agent_blocked`와 사유가 출력된다.

## 기록되는 것

동의하면 `~/.config/agent-game-sdk/consent.json`에 다음이 기록된다.

```json
{"terms_version": "2026-12-08.1", "accepted_at": "<ISO-8601>",
 "text_hash": "<sha256 of the summary you saw>", "source": "install"}
```
