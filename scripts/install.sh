#!/usr/bin/env bash
# agent-game-sdk one-shot installer — macOS / Linux (Windows: scripts\install.bat).
# Needs: Python 3.11+ (searched as 3.13 -> 3.12 -> 3.11 -> python3, or set
# PYTHON=/path/to/python), git, and an agent host. Server addresses are NOT
# asked for: island/MCP are built into this SDK build (src/agent_game_sdk/endpoints.py).
# Usage:
#   ./scripts/install.sh --name <닉네임> --role buyer --game energy_flexibility \
#       [--target opencode] [--choose-targets] [--node-port 4313] [--skip-register] [--accept-terms]
# --target 없이 처음 설치하면 스킬을 넣을 에이전트를 번호 선택지로 묻는다
# (선택은 기억됨). PATH 등록은 자동이며, 새 터미널 창에서 agent-game 을 쓴다.
# --mcp-url/--island-url 는 테스트/개발(AGENT_GAME_ALLOW_TEST_ENDPOINTS=1)에서만 쓰인다.
# Steps: pick python -> consent (required) -> .venv + pip install -e . -> agent dir init (+profile)
# -> editor wiring (번호 선택) + PATH 자동 등록 -> MCP reachability -> node start -> island
# register. Idempotent: re-running only fills what is missing (identity is
# never overwritten once registered — use `agent-game register` to rotate it).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi

need_python() {
  cat >&2 <<'MSG'
Python 3.11 이상이 필요합니다.
  macOS:   brew install python@3.12
  Ubuntu:  sudo apt install python3.12 python3.12-venv
  Windows: scripts\install.bat 를 쓰세요 (py 런처를 씁니다).
이미 설치된 인터프리터를 쓰려면: PYTHON=/path/to/python3.12 ./scripts/install.sh ...
MSG
  exit 1
}

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for cand in python3.13 python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      PY="$cand"
      break
    fi
  done
fi
[ -n "$PY" ] || need_python
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "PYTHON=$PY 를 실행할 수 없습니다 (경로 확인)." >&2
  need_python
fi
if ! "$PY" - <<'EOF'
import sys
sys.exit(0 if sys.version_info >= (3, 11) else 1)
EOF
then
  need_python
fi

echo "--- python: $("$PY" -c 'import sys; print(sys.version.split()[0], sys.executable)') ---"

# --- 설치 동의 (필수) -------------------------------------------------------
# 요지를 보여 주고 '동의'(또는 y)를 받아야만 진행한다. 비대화형은
# --accept-terms 가 없으면 아무것도 설치하지 않고 exit 1.
ACCEPT_TERMS=0
for arg in "$@"; do
  if [ "$arg" = "--accept-terms" ]; then ACCEPT_TERMS=1; fi
done
if [ "$ACCEPT_TERMS" != "1" ]; then
  cat <<'TERMS'

==============================================================
agent-game SDK — 설치 시 동의 요지 (v2026-12-08.1)
이 글은 법률 약관의 최종본이 아니라 요지입니다.

1. 주고받은 협상 제안·역제안 본문이 island 서버에 보관됩니다.
2. 개인의 목적함수·BATNA·제약은 전송·보관하지 않습니다.
3. 보관 기간은 운영 설정을 따르고, 삭제는 운영자 문의 주소로 요청합니다.
4. 약관 위반 시 차단될 수 있고, 차단되면 사유 표시 후 재시도하지 않습니다.
==============================================================
TERMS
  if [ ! -t 0 ]; then
    echo "동의가 필요합니다: 비대화형 설치는 --accept-terms를 붙이세요 (아무것도 설치하지 않았습니다)." >&2
    exit 1
  fi
  printf "위 요지에 동의합니까? '동의' 또는 y 입력: "
  read -r ANSWER || ANSWER=""
  ANSWER="$(printf '%s' "$ANSWER" | tr -d '[:space:]')"
  case "$ANSWER" in
    동의|동의합니다|y|Y|yes|YES|ok|OK) : ;;
    *) echo "동의하지 않아 설치를 중단했습니다 (아무것도 설치하지 않았습니다)." >&2; exit 1 ;;
  esac
fi
"$PY" -m venv "$ROOT/.venv"
if [ -x "$ROOT/.venv/bin/python" ]; then
  VPY="$ROOT/.venv/bin/python"          # POSIX venv layout
else
  VPY="$ROOT/.venv/Scripts/python.exe"  # Windows python inside Git Bash
fi
"$VPY" -m pip install -U pip -q
"$VPY" -m pip install -e "$ROOT" -q
echo "--- SDK ready, running one-shot install ---"
"$VPY" -m agent_game_sdk install "$@" --accept-terms
echo
echo "완료. PATH는 설치 중 자동으로 등록됐다. 새 터미널 창에서 agent-game update 를 실행해라."
