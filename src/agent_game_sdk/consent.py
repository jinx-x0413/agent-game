"""Install-time consent: what the user agrees to before the SDK is usable.

The terms text below is a plain-language SUMMARY, not the final legal
document; the operator's real terms URL is taken from AGENT_GAME_TERMS_URL at
runtime. Consent is recorded once, at install time, in

    ~/.config/agent-game-sdk/consent.json
    {terms_version, accepted_at, text_hash, source}

`text_hash` is sha256 of the exact text shown, so a changed summary requires a
new consent. Registration sends terms_version + accepted_at along (island
ignores unknown fields); match/run refuse to start without consent.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TERMS_VERSION = "2026-12-08.1"
TERMS_URL_ENV = "AGENT_GAME_TERMS_URL"

TERMS_TEXT = """\
agent-game SDK — 설치 시 동의 요지 (v2026-12-08.1)

이 글은 법률 약관의 최종본이 아니라, 무엇에 동의하는지 알기 쉽게 적은 요지입니다.
실제 이용약관과 개인정보 처리방침은 운영자가 정한 주소를 따릅니다.

1. 주고받은 협상 제안·역제안 본문이 island 서버에 보관됩니다.
   나와 상대가 교환한 협상 턴(제안·역제안·수락·거절의 조건, 시각, 해시)이
   island 저장소에 남습니다. 엔진 개선과 데이터 자산 목적입니다.

2. 개인의 목적함수·BATNA·제약은 전송·보관하지 않습니다.
   목적함수, BATNA, 예약가격, 제약(constraints), 초기 상태, 프로필, 비밀 키는
   내 PC 밖으로 나가지 않습니다. 협상 엔진에는 매 요청에 실려 계산에만 쓰이고
   서버는 저장하지 않으며, SDK가 전송 직전에 금지 키를 한 번 더 걸러냅니다.

3. 보관 기간과 삭제 요청 경로.
   협상 기록 보관 기간은 운영 설정(기본 무기한)을 따릅니다.
   삭제를 원하면 운영자가 안내한 문의 주소로 match_id 와 함께 요청합니다.

4. 차단과 이용 제한.
   약관 위반이나 비정상 트래픽이 확인되면 island 는 에이전트를 차단할 수 있습니다.
   차단되면 SDK 는 사유를 화면에 그대로 보여 주고 재시도하지 않습니다.

동의하면 ~/.config/agent-game-sdk/consent.json 에
{terms_version, accepted_at, text_hash} 가 기록됩니다.
"""

ACCEPT_WORDS = ("y", "yes", "동의", "동의합니다", "agree", "ok")
REFUSED_MARK = "FAILED: consent"
ACCEPT_PROMPT = "\n위 요지에 동의합니까? '동의' 또는 y 입력: "


class ConsentRequired(RuntimeError):
    """No consent on record (or the summary changed): install must ask first."""


def terms_text() -> str:
    return TERMS_TEXT


def terms_version() -> str:
    return TERMS_VERSION


def text_hash() -> str:
    return hashlib.sha256(TERMS_TEXT.encode("utf-8")).hexdigest()


def terms_url() -> str:
    return (os.getenv(TERMS_URL_ENV, "") or "").strip()


def summary_lines() -> list[str]:
    """The four points, each one line — installer output and README."""
    return [line.strip() for line in TERMS_TEXT.splitlines()
            if line.strip()[:2] in ("1.", "2.", "3.", "4.")]


def print_terms(stream: Any = None) -> None:
    """The summary, framed, right before the prompt — the same block the
    installer and every island-touching command show."""
    out = stream or sys.stdout
    print("", file=out)
    print("=" * 70, file=out)
    for line in TERMS_TEXT.splitlines():
        print(line, file=out)
    url = terms_url()
    if url:
        print(f"\n실제 이용약관·개인정보 처리방침: {url}", file=out)
    print("=" * 70, file=out)


def consent_dir() -> Path:
    return Path.home() / ".config" / "agent-game-sdk"


def consent_path(base_dir: Path | None = None) -> Path:
    return (base_dir or consent_dir()) / "consent.json"


def load_consent(base_dir: Path | None = None) -> dict:
    try:
        data = json.loads(consent_path(base_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_current(record: dict) -> bool:
    return (str(record.get("terms_version") or "") == TERMS_VERSION
            and str(record.get("text_hash") or "") == text_hash())


def has_consent(base_dir: Path | None = None) -> bool:
    return is_current(load_consent(base_dir))


def save_consent(*, version: str = "", accepted_at: str = "",
                 source: str = "", base_dir: Path | None = None) -> Path:
    p = consent_path(base_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "terms_version": version or TERMS_VERSION,
        "accepted_at": accepted_at or datetime.now(timezone.utc).isoformat(
            timespec="seconds"),
        "text_hash": text_hash(),
        "source": source or "install",
    }
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, p)
    return p


def registration_fields(base_dir: Path | None = None) -> dict:
    """What registration sends along (empty when no consent on record)."""
    rec = load_consent(base_dir)
    if not is_current(rec):
        return {}
    return {"terms_version": rec.get("terms_version"),
            "accepted_at": rec.get("accepted_at")}


def is_accept_word(answer: str) -> bool:
    return (answer or "").strip().lower() in ACCEPT_WORDS


def ensure_consent(*, accept_terms: bool = False, ask: Any = None,
                   is_tty: bool | None = None, source: str = "install",
                   noninteractive_text: str = "",
                   refused_text: str = "") -> dict:
    """THE consent gate. One implementation for install and for every
    island-touching command. Returns {ok, text}.

    Silent when consent is already current — no summary, no prompt, no line
    of output. Otherwise prints the summary once and needs 동의/y.
    `accept_terms` is the non-interactive pass; `ask`/`is_tty` exist so tests
    can answer without a terminal. A refusal returns ok=False and the caller
    must do nothing else (no request leaves the machine).
    """
    rec = load_consent()
    if is_current(rec):
        return {"ok": True,
                "text": (f"already accepted (v{rec.get('terms_version')}, "
                         f"{rec.get('accepted_at')})")}
    if accept_terms:
        save_consent(source=f"{source} --accept-terms")
        return {"ok": True,
                "text": f"accepted (v{TERMS_VERSION}, --accept-terms)"}
    print_terms()
    tty = sys.stdin.isatty() if is_tty is None else is_tty
    if ask is None and not tty:
        return {"ok": False,
                "text": noninteractive_text or (
                    "FAILED: consent required — 비대화형 실행은 --accept-terms 가 "
                    "필요합니다 (아무 요청도 보내지 않았습니다)")}
    answer = (ask or input)(ACCEPT_PROMPT)
    if not is_accept_word(answer):
        return {"ok": False,
                "text": refused_text or (
                    "FAILED: consent refused — 동의하지 않아 중단했습니다 "
                    "(아무 요청도 보내지 않았습니다)")}
    save_consent(source=source)
    return {"ok": True, "text": f"accepted (v{TERMS_VERSION})"}


def require_consent(base_dir: Path | None = None) -> dict:
    rec = load_consent(base_dir)
    if is_current(rec):
        return rec
    raise ConsentRequired(
        "설치 시 동의가 필요합니다. `agent-game consent --accept` 또는 "
        "`--accept-terms` 로 동의를 기록한 뒤 다시 실행하세요 "
        f"(요지: {TERMS_VERSION}, 동의 없이는 island에 닿는 명령이 실행되지 않습니다).")


def describe(base_dir: Path | None = None) -> dict:
    rec = load_consent(base_dir)
    return {"terms_version": TERMS_VERSION, "consent": rec,
            "current": is_current(rec), "terms_url": terms_url() or None,
            "text_hash": text_hash()}
