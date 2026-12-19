# TLS — 구간별로 무엇이 보호되는가

이 SDK는 **클라이언트를 만드는 시점에 한 번** TLS를 정하고, 그 세션을 재사용한다.
요청마다 래핑하거나 검증을 다시 결정하지 않는다.

## 구간

| 구간 | 무엇으로 | 비고 |
|---|---|---|
| SDK → island (등록·heartbeat·턴/합의 기록·매치) | https | 비루프백은 평문 거부 |
| SDK → MCP (협상 턴) | https | **원격 서버** — 로컬 설치·기동 경로 없음 |
| MCP → island (턴 ledger) | https | MCP 서버 쪽 설정(별도 작업) |
| 릴레이 (island ↔ 노드) | wss | **island가 TLS를 종료** — 종단간 아님 |
| 직접 경로 (노드 ↔ 노드) | https | **island CA 가 서명한 노드 인증서** + CA 번들/SPKI 핀 |

릴레이 구간은 island가 종료점이므로 island 운영자가 트래픽을 볼 수 있다는 뜻이다
(본문은 로그에 남기지 않지만, 암호학적 종단간 보장은 아니다). 직접 경로는 두 노드
사이의 TLS이고 island를 거치지 않는다.

## 규칙

- `https://`만 허용. **MCP는 원격 HTTPS 서버**이고, `http://127.0.0.1`은 개발 플래그
  `AGENT_GAME_ALLOW_LOCAL_MCP=1`로만 허용된다(경고 로그). SDK는 로컬 MCP를 설치하거나 띄우지 않는다.
  island·노드도 평문은 루프백만 예외다.
- 신뢰 저장소: `AGENT_GAME_CA_BUNDLE`(PEM 경로) → `agent.yaml`의 `ca_bundle`(install이
  island `GET /ca.pem`에서 받은 `ca.pem`) → 플랫폼 기본. 그 외 경로 없음. 환경변수가 있으면
  항상 그쪽이 이긴다.
- **island CA 자동 수신**: `install` 이 설정된 island 주소(내장 기본값 또는 `agent.yaml`)에서 https로 먼저 검증하며 받고, 자체 서명이라
  검증이 실패하면 같은 URL에서 **한 번만** 검증 없이 받아 SHA-256 지문을 한 줄 경고로 보여
  준다(TOFU). 받은 CA로 `/health`를 다시 검증해 통하는지 보고한다. 루프백 http는 평문으로
  받는다. 받은 뒤에는 모든 아웃바운드(island·MCP·릴레이·heartbeat)가 그 CA를 쓴다.
- `verify=False`, 프로세스 전역 SSLContext 무력화, `HTTPS_PROXY`/`SSL_CERT_FILE`로 조용히
  타는 경로 금지 — 모든 클라이언트는 `trust_env=False`로 만들고 리다이렉트도 따라가지 않는다.
  (예외는 CA 부트스트랩의 **한 번뿐인** TOFU 수신이며, 지문 경고를 반드시 남긴다.)
- 랜 직접 경로는 공인 인증서가 없으므로 **자체 CA 서명 인증서**를 쓴다.
  `AGENT_GAME_CA_BUNDLE`로 그 CA(또는 인증서)를 신뢰하거나,
  `AGENT_GAME_PIN_SHA256`으로 SPKI를 고정한다. 핀이 틀리면 즉시 중단하고
  `got sha256/...`를 보여 준다. 자동으로 검증을 끄는 폴백은 없다.
- 노드는 TLS 인증서가 있을 때만 공인 인터페이스(0.0.0.0)에 바인드한다. 없으면 루프백만
  서빙하고, 바깥 도달은 릴레이가 맡는다.
- **노드 인증서 자동 발급(CSR)**: 인증서가 없거나(만료 임박 · SAN 누락 · CA 교체 · 키 불일치)
  조건이 어긋나면 `node_tls.ensure_node_cert` 가 이 PC 에서 키(`tls/node.key`, 0600)와 CSR 을
  만들고 island `POST /api/v1/ca/sign` 에 서명을 요청해 `tls/node.crt`(리프+CA)를 저장한다.
  개인키는 나가지 않고 사람에게 묻지 않는다. install·`register`·노드 기동이 같은 경로를 쓴다.
  island 가 서명을 거절하면(409 `ca_key_unavailable`·`ca_sign_disabled`) 노드는 평문 루프백으로 남고
  이유를 한 줄로 남긴다. 서명을 조여 둔 island(`ISLAND_CA_SIGN_TOKEN`)에는
  `AGENT_GAME_CA_SIGN_TOKEN` 을 같이 보낸다. 재사용·재발급 조건은 [install.md](install.md) 3b절.
- 릴레이는 `wss://`만. **루프백 island만 `ws://` 예외**이며, 그때 로그에
  `평문 루프백 릴레이` 경고가 한 줄 남는다. 운영 배포는 wss만이다.

## 핀 만들기

```bash
openssl s_client -connect <호스트>:<포트> -servername <호스트> </dev/null \
  | openssl x509 -pubkey -noout \
  | openssl pkey -pubin -outform der \
  | openssl dgst -sha256 -binary | openssl base64
```

출력을 `AGENT_GAME_PIN_SHA256`에 넣는다. 인증서를 교체하면 핀도 갱신해야 하며,
그 전까지 연결은 의도적으로 실패한다.

## 상태 확인

`agent-game status`가 MCP·island 주소별 TLS 결정(`verify`, `ca_bundle`, `pin`, `loopback`)과
릴레이 연결 상태를 보여 준다. `ca_bundle`은 어느 파일이 쓰이는지(환경변수 또는
`agent.yaml`)를 그대로 보여 준다.

## CA 교체·IP 변경

- island의 IP가 바뀌면 island는 **서버 인증서만** 다시 만들고 CA는 그대로 둔다. 클라이언트는
  아무것도 하지 않는다(같은 CA로 새 SAN을 검증).
- island가 CA를 새로 발급하면(만료 30일 이내 등) 기존 `ca.pem`은 통하지 않는다.
  `install --island-url <같은 주소>`를 다시 돌리면 새 CA를 받아 덮어쓴다(오래된 파일은 쓰지 않음).
  노드 인증서도 발급자 불일치를 감지해 다음 기동·`register` 에서 새 CA 로 다시 받는다.
- 지문이 운영자가 알려 준 값과 다르면 `ca.pem`과 `agent.yaml ca_bundle`을 지우고 다시 설치하거나
  올바른 CA를 `AGENT_GAME_CA_BUNDLE`로 지정한다.
