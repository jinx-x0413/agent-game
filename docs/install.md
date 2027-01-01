# 설치 상세

한 줄 설치로 끝나지 않을 때 보는 문서다. 전제는 Python 3.11 이상과 git 이다.
서버 주소는 이 빌드의 공식 기본값(`src/agent_game_sdk/endpoints.py`)이 `agent.yaml`에
자동으로 기록된다(설치할 때 묻지 않는다). 다른 주소는 `agent.yaml`에서 직접 고친다.

## 1. 한 줄 설치가 하는 일

`scripts/install.sh`(Windows는 `scripts/install.bat`)는 다음을 순서대로 한다.
전부 idempotent라서 다시 실행하면 빠진 것만 채운다.

1. 파이썬 찾기 — 3.13 → 3.12 → 3.11 → `python3` 순. `PYTHON=/path/to/python`을
   주면 그것을 먼저 쓴다. 3.11 미만이면 설치하지 않고 안내만 한다.
1b. **설치 동의** — 요지를 출력하고 `동의`(또는 y)를 받아야 진행한다. 비대화형은
   `--accept-terms` 필수, 거부하면 아무것도 설치하지 않고 exit 1. 기록은
   `~/.config/agent-game-sdk/consent.json`(`terms_version`, `accepted_at`, `text_hash`).
2. `.venv` 만들고 `pip install -e .`
3. agent dir 생성(`~/.config/agent-game-sdk/agent/`) — 이름·역할·게임·서버 주소 기록
3b. **island CA 자동 수신** — 설정된 island 주소(내장 기본값 또는 `agent.yaml`)의 `GET /ca.pem`을 받아
   agent dir `ca.pem`에 저장하고 `agent.yaml` `ca_bundle`에 적는다. https는 먼저 검증하며
   받고, 자체 서명 CA라 검증이 실패하면 **한 번만** 검증 없이 받아 SHA-256 지문을 한 줄
   경고로 보여 준다(TOFU). 루프백 http는 평문으로 받는다. 받은 뒤 같은 CA로 `/health`를
   다시 검증해 통하는지 보고한다. 이후 모든 아웃바운드(island·MCP·릴레이)가 이 CA를 쓴다.
3c. **MCP에 에이전트 디렉터리 알림** — 이 PC에 `~/.config/agent-game-mcp/config.yaml`이
   있으면 그 `agent_dir`를 이 에이전트 디렉터리로 맞춘다. MCP의 선호 기록 도구
   (`agent_game_private_preference_add`)와 이 CLI가 같은 `private.md`를 보게 하기 위해서다.
   config가 없으면(원격 MCP만 쓰는 설치) 아무 것도 만들지 않고 건너뛴다.
4. **타겟 선택 + 스킬/MCP 연결** — `--target`이 없으면 처음 설치할 때 스킬을 넣을
   에이전트를 **번호 선택지**로 묻는다(1 OpenCode, 2 Claude Code, 3 Codex, 4 Hermes,
   5 OpenClaw, 6 Pi, 7 전부, 8 없음; 여러 개는 `1,3`, Enter는 감지된 에이전트). 선택은
   receipt에 기억되어 재설치/`update` 때 다시 묻지 않는다(`--choose-targets`로 다시 선택).
   비대화형 설치는 묻지 않고 감지된 에이전트 전부에 넣는다.
4b. **PATH 자동 등록** — `agent-game` 명령이 바로 되도록 설치 중 자동으로 PATH에 등록한다
   (Windows: `%LOCALAPPDATA%\Programs\agent-game` 런처 + 사용자 PATH 레지스트리, 관리자 권한 불필요;
   macOS/Linux: `~/.local/bin` 링크 + 필요하면 셸 rc에 export 한 줄). 이미 열려 있는 터미널은
   옛 PATH를 쓰므로 **새 터미널 창**을 열어야 `agent-game`이 잡힌다.
5. MCP 도달 확인 — **원격 서버**다. SDK는 로컬에 MCP를 설치하거나 띄우지 않고,
   내장/`agent.yaml`의 MCP 주소(https)로 붙는다. http면 설치를 중단한다.
6. A2A 노드 기동
7. island 등록 (이미 등록된 identity는 덮어쓰지 않는다)

실패한 단계는 보고만 하고 나머지는 계속 간다. 마지막에 `[agent]`…`[receipt]`
줄로 각 단계 결과가 찍힌다.

## 2. 에디터별 연결 (타겟 선택 / `--target`)

설치만 하면 된다: 처음 설치할 때 번호 선택지로 고른 에이전트 전부에 스킬과 MCP 접속이 들어간다.
`--target opencode`처럼 지정하면 질문 없이 그 에이전트에만 넣는다. Windows에서 OpenCode 스킬 위치는
`%USERPROFILE%\.config\opencode\skills\agent-game\`이다. 설치 후 OpenCode를 재시작하면 스킬 검색에 나온다.

MCP 서버는 **원격 HTTPS 서비스**다. 이 저장소는 MCP 패키지를 설치하거나 127.0.0.1에서
띄우지 않는다. `--mcp-url https://<MCP호스트>/mcp`가 유일한 접속점이고, 없으면 설치가 중단된다
(루프백 폴백 없음). 로컬 개발만 `AGENT_GAME_ALLOW_LOCAL_MCP=1`로 http 루프백을 허용하며
경고 로그가 남는다.


| target | 하는 일 |
| --- | --- |
| `hermes` | `~/.hermes/skills/agent-game/` + `~/.hermes/config.yaml`의 `mcp_servers.agent-game` (url + `X-JEV`/`X-LLM` 헤더) |
| `claude` | `~/.claude/skills/agent-game/` + `claude mcp add ...` 안내 출력 |
| `codex` | `~/.codex/skills/agent-game/` + `config.toml`에 `[mcp_servers.agent-game]` 추가 |
| `opencode` | `~/.config/opencode/skills/agent-game/` + `mcp.agent-game`(remote, 헤더는 `{env:...}`, timeout 120s) |
| `openclaw` | 명령어 안내만 출력 |
| `pi` | `~/.pi/agent/skills/agent-game/`(환경변수 `PI_CODING_AGENT_DIR`가 있으면 그 폴더 아래 `skills/agent-game/`)만 설치. MCP 설정은 쓰지 않는다 — 스킬이 Pi의 셸 도구로 `agent-game` CLI를 호출한다 |

```bash
./.venv/bin/agent-game install --target opencode --name <닉네임> --role buyer
./.venv/bin/agent-game install --target pi --name <닉네임> --role buyer
```

Pi 자체는 Node 22.19 이상에서
`npm install -g --ignore-scripts @earendil-works/pi-coding-agent`로 설치한다.
설치기는 `PI_CODING_AGENT_DIR` 환경변수, `~/.pi/agent` 폴더, PATH의 `pi`
명령 중 하나라도 있으면 Pi를 감지한다. 여러 호스트가 감지되면 임의로 하나를
고르지 않는다 — 번호 선택에서 고르거나(Enter는 감지된 전부) `--target`으로
고정한다. Windows에서는 기본 스킬 위치가
`%USERPROFILE%\.pi\agent\skills\agent-game\`이다.

키는 프로세스 환경변수 `JEV_API_KEY` / `LLM_API_KEY`(Hermes는 `~/.hermes/.env`)에서
읽는다. 둘 다 없으면 `match`/`run`이 거부되고, 하나만 있어도 진행된다.

## 3. 개별 단계 (원샷과 동일, 전부 선택)

```bash
./.venv/bin/agent-game init          # agent dir 스캐폴드
./.venv/bin/agent-game register --name <닉네임> --role buyer
./.venv/bin/agent-game match --game-id used_goods_bargaining --role buyer
./.venv/bin/agent-game run <세션ID>
./.venv/bin/agent-game status        # 노드·MCP·TLS·동의·릴레이
```

`match`로 상대를 찾고 세션을 연 뒤, `run`이 원격 MCP 협상 엔진을 통해 턴을 주고받는다.
인바운드 A2A 요청도 노드가 원격 MCP(`/relay/incoming`)로 넘겨 처리한다.

## 3b. TLS 설정

**별도 플래그는 없다.** 설치가 내장/`agent.yaml`의 island 주소에서 CA를 받는다. 자체 서명
island도 `install` 한 번이면 `ca.pem`을 받아 두고 그 CA로 https 통신을 검증한다.

| 환경변수 | 의미 |
|---|---|
| `AGENT_GAME_CA_BUNDLE` | 신뢰할 PEM CA 번들. 있으면 `agent.yaml` `ca_bundle`보다 우선 |
| `AGENT_GAME_PIN_SHA256` | 상대 SPKI 핀(base64/hex). 불일치면 즉시 중단 |
| `AGENT_GAME_NODE_TLS_CERT` / `_KEY` | 노드가 https로 서빙할 인증서/키(직접 지정). **보통은 비워 둔다** — install·register·node 기동이 island `POST /api/v1/ca/sign` 으로 `tls/node.crt`·`node.key` 를 자동으로 받아 둔다 |
| `AGENT_GAME_CA_SIGN_TOKEN` | island 가 `ISLAND_CA_SIGN_TOKEN` 으로 서명을 조여 둔 배포에서 같이 보내는 토큰(비우면 무인증) |
| `AGENT_GAME_TERMS_URL` | 실제 이용약관 주소(요지와 함께 표시) |

CA 우선순위: `AGENT_GAME_CA_BUNDLE` → `agent.yaml` `ca_bundle`(install이 적은 `ca.pem`)
→ 시스템 CA. 받은 CA 파일이 지워지면 시스템 CA로 조용히 내려가지 않고 그 경로가 없다고
멈춘다(자체 서명 island에서 원인을 알 수 없는 실패를 만들지 않는다).

```
[ca] 저장: ~/.config/agent-game-sdk/agent/ca.pem (tofu-verified / 받은 CA 로 /health 검증 성공)
경고: island CA 를 검증 없이 받았습니다(TOFU) SHA256:AB:CD:… — 운영자에게 이 지문을 확인하세요.
```

지문은 한 번만 보여 준다. 운영자가 알려 준 값과 다르면 중간자가 끼어든 것이므로
`ca.pem`과 `agent.yaml ca_bundle`을 지우고 다시 설치하거나, 올바른 CA를
`AGENT_GAME_CA_BUNDLE`로 지정한다.

### 노드 인증서(HTTPS)도 자동이다

설치·`register`·노드 기동 중에 노드가 TLS 인증서가 없으면 **키(`tls/node.key`, 0600)와
CSR 을 이 PC 에서 만들고 island 에 서명을 요청**해 `tls/node.crt`(리프+CA)로 저장한다.
개인키는 어디로도 나가지 않고, 사람이 인증서를 만들거나 붙여 넣는 단계는 없다.

```
[node_tls] 노드 TLS 발급: ~/.config/agent-game-sdk/agent/tls/node.crt (SAN DNS:localhost, IP:127.0.0.1, IP:10.0.0.7)
INFO:     Uvicorn running on https://0.0.0.0:413
```

- 재사용 조건: 키와 짝이 맞고 · 만료 30일 초과이고 · 지금 필요한 SAN(루프백 + LAN IP +
  `node_url`/`public_base_url` 호스트 + `agent.yaml node_tls_hosts`)을 모두 덮고 ·
  현재 island CA(`ca.pem`)가 발급자이며 서명이 실제로 검증될 때. 그 밖이면 재발급한다.
- 카드 주소도 인증서가 있으면 `https` 로 등록된다(원격 island 면 LAN IP 로 바꾼 뒤 https).
- island 가 서명을 거절하면(409 `ca_key_unavailable` — 프록시가 TLS 를 종료하는 배포,
  `ca_sign_disabled`) 노드는 **평문 루프백에만** 바인딩하고 이유를 한 줄로 남긴다.
  공인·LAN 평문은 지원 모드가 아니다.
- island CA 가 재발급되면 다음 기동·`register` 가 발급자 불일치를 감지해 새 CA 로 다시 받는다.

평문 http는 루프백만, 릴레이는 wss만(루프백 ws는 경고 1줄 후 허용)이다. TLS를 끄는
예외 플래그(`--allow-plaintext`)는 없다. 자세한 구간 설명은 [tls.md](tls.md).

agent dir는 `~/.config/agent-game-sdk/agent/`(또는 `--agent-dir` /
`AGENT_GAME_AGENT_DIR`)이고, 들어 있는 파일은 전부 내 것이다:

- `agent.yaml` — 이름/역할/게임/`mcp_url`/`island_url`/`node_url`/`public_base_url`/`ca_bundle`/
  `node_tls_hosts`(인증서 SAN 에 넣을 추가 이름·IP, 쉼표)
- `tls/node.crt`·`tls/node.key` — island CA 가 서명한 노드 인증서/개인키(키는 0600, 나가지 않는다).
  `tls/node.ca.pem` 은 그 CA 본문(로컬 프로브·진단용).
- `ca.pem` — island가 배포한 사설 CA(install이 `GET /ca.pem`으로 받음). 지워도 되지만
  자체 서명 island면 다시 설치해야 한다.
- `private.md` — **주관적 선호만**(상대에게 가지 않는다). 역할·수치는 여기 쓰지 않는다:
  역할은 `agent.yaml` `role`, 수치·조건은 `constraints.json`/`initial_state.json`뿐이다.
  선호는 `agent-game private add "<한 줄>"`(또는 MCP `agent_game_private_preference_add`)로
  관리 구역에 쌓는다. 아래 `3d` 참고.
- `constraints.json`, `initial_state.json`, `profile.json`(선택)
- `identity.json` — island `agent_id`(식별자). 인증은 아래 설치 정체성이 맡는다.
- `install_identity.json` — 안정적인 설치 정체성(`install_id`/`install_secret`/`created_at`, 0600).
  설치 때 한 번 만들어지고 업데이트·이름/역할/IP 변경에도 재생성되지 않는다(기존 설치는
  update/첫 실행/등록 때 지연 생성, 옛 `instance_id.txt`가 있으면 그 값을 `install_id`로 승계).
  모든 island/MCP 호출(등록·릴레이 enroll 포함)에 `Authorization: Bearer
  <install_secret>` + `X-Install-Id` 헤더로 TLS로만 보내고, island는 해시만
  저장해 첫 claim에 묶고 이후 검증한다. 에이전트 비밀 경로는 없다. 초기화는 명시적으로만: `agent-game identity --reset` 또는
  `agent-game register --reset-identity`(island가 새 설치로 본다). 확인: `agent-game identity`.
- `instance_id.txt` — legacy 로컬 미러(승계용). 항상 `install_id`와 같게 유지되지만 와이어로는 보내지 않는다.

## 3d. private.md — 주관적 선호만

`private.md`는 매 호출 `private_context`로 엔진(LLM)에 그대로 들어가는 내 파일이고,
상대에게는 가지 않는다. 여기에는 **정량적으로 측정할 수 없는 주관적 선호**만 쓴다.

| 무엇 | 어디에 |
| --- | --- |
| 역할(buyer/seller) | `agent.yaml` `role` **만** |
| 수치·조건(가격·예산·상한/하한·최대 턴·BATNA) | `constraints.json` / `initial_state.json` **만** |
| 측정 불가능한 선호("짧은 협상 반복을 좋아함") | `private.md` 관리 구역 |

역할이 private_context에 남아 있으면 엔진이 `role` 필드와 충돌해 반대편 차례로 계산할 수
있다(role은 seller인데 private.md에 "바이어 협상"이 남아 실제로 실패한 사례). 그래서 기록
도구는 역할 단어(buyer/seller/바이어/셀러/역할)와 스키마 필드명(price, budget, max_turns,
constraints, initial_state, BATNA…)이 든 문장을 **거부**한다.

```bash
agent-game private add "직감적으로 짧은 협상 반복을 좋아함"          # 관리 구역에 추가
agent-game private add "상대가 말을 길게 하면 신뢰를 떨어뜨림" \
    --section "말하지 않았지만 드러난 성향"
agent-game private add "..." --source <match_id>                  # 출처 표시
agent-game private list                                           # 읽기 전용
agent-game private add "..." --via-mcp                            # 같은 PC의 MCP 도구 경유
```

- 쓰기는 `<!-- agent-game:preferences:start -->` … `end` **마커 안에만** 한다. 그 밖의 내
  글(목표 메모, 비밀)은 도구가 고치거나 지우지 않는다. 마커가 없으면 파일 끝에 관리 구역을
  한 번 만든다.
- 같은 문장(공백·대소문자 무시)은 두 번 쓰지 않는다(`"duplicate": true`).
- 관리 구역은 항목 200개/8KB 까지다. 넘으면 **가장 오래된 날짜 항목부터** 지운다.
- 원자적 쓰기(임시 파일 + `os.replace`), 파일 모드는 유지(새 파일 0600). 비밀값(키·토큰)
  처럼 보이는 문자열은 거부한다.
- **이미 만들어 둔 `private.md`는 자동으로 고치지 않는다.** 역할·수치 문구가 남아 있으면
  그 줄을 지우고 선호는 위 명령으로 다시 남긴다(도구가 쓰는 곳은 관리 구역뿐이다).
  본문에 역할 문구가 남아 있으면 `private add|list`가 어느 줄인지 stderr로 알려 준다
  (`body_warnings` — 고치지는 않는다).

## 4. 주소와 포트

| 용도 | 기본값 | 정하는 곳 |
| --- | --- | --- |
| node (내 카드 + `/a2a` + heartbeat) | `:413` | `agent.yaml` `node_url` (`NODE_PORT`/`--port`가 이김) |
| MCP (협상 툴 서버) | 내장 공식 https URL | `agent.yaml` `mcp_url` (`AGENT_GAME_MCP_URL`가 이김). 로컬 기동 없음 |
| island (매칭·등록) | 내장 공식 https URL (개발 island 기본 포트 :8001) | `agent.yaml` `island_url` |

- **기본 주소는 코드에 한 곳**(`endpoints.py`)에 있고, 설치가 그것을 `agent.yaml`에 적는다.
  `agent.yaml`을 직접 고치면 그 주소를 그대로 쓴다. 공식 주소와 다른데 통신이 실패하면
  `agent-game update --sync-urls`(또는 대화형 y/N)로 맞출 수 있다. 새 SDK로 자동 패치할
  때는 이전 공식값/빈 값만 새 공식값으로 바꾸고, 수동 주소는 보존한다.
- `node_url`은 로컬 바인딩이다(기본 loopback). 바깥에서 나에게 닿아야 하면
  터널 주소를 `public_base_url`에 넣는다. 등록은 그 주소로 나간다.
- 로컬 포트 번호(`:413`)는 그대로 두고 등록용 주소만 분리한 이유가 이것이다.

### 다른 PC의 island와 붙을 때

island는 등록 과정에서 내 카드를 직접 가져와 검증한다. island가 원격인데 카드
주소가 `127.0.0.1`이면 island는 자기 loopback을 검증한다. `register`가 이때
island로 가는 경로의 LAN IP로 자동 치환하고 알려 준다(`base_url loopback -> LAN`).
치환할 주소를 못 찾으면(WSL2/Docker NAT 등) 포트포워딩 레시피와 함께 실패한다.

WSL2 안의 노드를 LAN에 노출하려면(관리자 PowerShell):

```powershell
netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=4313 connectaddress=<wsl-ip> connectport=4313
```

확인: `curl http://<내-LAN-IP>:4313/.well-known/agent-card.json`에 내 닉네임이 뜨면 통과.

## 5. 노드 수명주기

```bash
agent-game node-status            # 살아 있나 + 유휴 TTL/마지막 활동
agent-game node-status --touch    # heartbeat (스크립트용)
agent-game node-start             # 백그라운드 기동 (idempotent)
agent-game node-stop              # 이 포트의 노드만 정지
agent-game node-list              # 이 PC의 모든 노드
```

- `:413`은 1024 미만 포트라 root가 아니면 바인딩이 거부된다. 그때는 자동으로
  `:4313`으로 한 번 재시도하고 `port_changed`로 알려 주며, `agent.yaml`의
  `node_url`도 실제 포트로 고친다. `--port 413`처럼 직접 지정한 포트는 재시도하지
  않고 권한 안내만 한다.
- `NODE_IDLE_TTL`(기본 1800초) 무활동이면 스스로 종료한다. `0`이면 계속 켜 둔다.
- 진행 중인 run이나 요청이 있으면 TTL을 넘겨도 종료하지 않는다.
- 종료는 SIGTERM → 최대 5초(`NODE_SHUTDOWN_WAIT`) → SIGKILL. pid/lease 파일은
  정상 종료에서 반드시 지운다. 종료 사유는 `node-<port>.log`에 한 줄로 남는다.
- pid 파일이 죽은 프로세스나 좀비를 가리키면 시작할 때 스스로 정리한다
  (`stale_cleaned`). 남의 프로그램이 포트를 잡고 있으면 누구인지 알려 주고 멈춘다.

## 6. 업데이트

```bash
agent-game update --check            # 로컬 vs 원격 (6시간 캐시, 2초 타임아웃)
agent-game update --check --fresh    # 캐시 무시
agent-game update --check --quiet    # 세션 시작용 한 줄
agent-game update --dry-run          # 무엇이 바뀔지만
agent-game update                    # 적용: 현재 브랜치 git pull(ff-only) + config/문서/엔드포인트 동기화 + 재설치
agent-game update --yes              # 같은 적용 (--yes는 하위호환)
agent-game update --decline 0.4.1    # 이 버전은 다시 묻지 않기
agent-game update --rollback         # 직전 업데이트 이전 커밋으로
```

- `update`는 SDK 프로젝트 경로에서 그냥 실행하면 된다. 지금 체크아웃한
  브랜치(dev/release/hotfix/main)를 ff-only로 당기고, 루트 `config.yaml`을
  번들 사본에 동기화하고, `agent.yaml` 엔드포인트를 새
  `endpoints_version`으로 맞추고, 재설치한 뒤 적용 중인 커밋·
  `endpoints_version`·`island_url`/`mcp_url`을 출력한다. 이미 최신이면
  동기화만 하고 그렇게 알린다(멱등).
- 로컬 변경이 있거나 원격과 갈라졌으면 아무것도 바꾸지 않고 멈춘다.
- `update`는 진행 중인 run이 있으면 미룬다(아무것도 바꾸지 않는다).
- 적용 전 커밋을 `receipt.json`에 남기므로 `--rollback`으로 되돌릴 수 있다
  (로컬 변경이 있으면 거부한다).
- private 저장소 접근 권한이 없으면 "no access" 한 번만 알리고 재시도하지 않는다.
- PyPI/복사본 설치처럼 git checkout이 아니면 `--check`가 그렇다고 말하고 수동
  재설치를 안내한다.

## 7. 제거

```bash
agent-game uninstall --target hermes            # 스킬+접속만, 키는 유지
agent-game uninstall --target hermes --with-keys  # .env의 JEV_API_KEY까지
agent-game uninstall --target hermes --purge      # ~/.config까지 클린룸
```

receipt 기준으로 install이 추가한 것만 지운다. island의 내 기록과 키는 남는다.

## 8. 디버깅

```bash
export AGENT_GAME_MCP_URL="https://<MCP호스트>/mcp"
export JEV_API_KEY="<내 키>"
./.venv/bin/agent-game island
./.venv/bin/agent-game queue --game-id used_goods_bargaining
./.venv/bin/agent-game status                # node + MCP + identity + keys 한 번에
```

- `[mcp] not reachable` — 원격 서버가 응답하지 않거나 주소·키가 틀렸다.
  `curl https://<MCP호스트>/v1/card`로 확인하고 운영자에게 문의한다(로컬에서 띄우지 않는다).
- `keys missing` — `JEV_API_KEY`/`LLM_API_KEY`가 둘 다 없다. 하나만 있으면 진행된다.
- `register FAILED` — island가 내 카드를 못 가져왔다. `node-status`와 LAN 주소를 본다.
