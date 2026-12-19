"""수동 URL 통신 실패 → 공식 주소와 비교해 선택지를 안내한다.

상황: 사용자가 `agent.yaml` 의 island/MCP 주소를 손으로 바꿔 쓰다가 연결이
안 되거나 응답이 이상하다. SDK 는 그 주소를 임의로 바꾸지 않는다. 대신 공식
배포 주소(내장값)와 비교해 "공식으로 맞출지 / 수동으로 유지할지"를 고를 수
있게 메시지·선택지·명령을 돌려준다.

  - `agent-game update --sync-urls` : 공식 주소로 강제 동기화
  - 대화형(TTY)이면 즉시 물어보고, 'y' 면 그 자리에서 맞춘다(다음 요청부터 적용).
"""
from __future__ import annotations

import sys
from typing import Any, Callable

KIND_LABEL = {"island": "island", "mcp": "MCP"}


class EndpointUnreachable(RuntimeError):
    """MCP/island 요청이 통신 단계에서 실패(주소 불일치 안내 포함)."""

    def __init__(self, kind: str, url: str, cause: str = "",
                 guidance: dict[str, Any] | None = None) -> None:
        self.kind = kind
        self.url = url
        self.cause = cause
        self.guidance = guidance or {}
        text = f"{KIND_LABEL.get(kind, kind)} 연결 실패: {url}"
        if cause:
            text += f" ({cause})"
        if self.guidance:
            text += "\n" + str(self.guidance.get("message") or "")
            for option in self.guidance.get("options") or []:
                text += f"\n  - {option.get('label')}: {option.get('command')}"
        super().__init__(text)


def guidance(kind: str, url: str) -> dict[str, Any] | None:
    """수동 주소면 선택지 안내. 공식 주소면 None."""
    from . import endpoints

    if not url:
        return None
    if endpoints.is_official(kind, url):
        return None
    try:
        official_url = endpoints.official(kind)
    except Exception:
        return None
    label = KIND_LABEL.get(kind, kind)
    placeholder = endpoints.is_placeholder(official_url)
    message = (
        f"현재 agent.yaml의 {label} URL({url})이 공식 배포된 {label} 주소"
        f"({official_url})와 다릅니다. 공식 주소로 맞출까요, 아니면 수동으로 넣은 "
        f"URL로 그대로 통신할까요?"
    )
    if placeholder:
        message += (" (이 SDK 빌드의 공식 주소는 아직 배포 전 placeholder 입니다 — "
                    "수동 주소를 유지하려면 '유지'를 고르세요.)")
    return {
        "code": "url_mismatch",
        "kind": kind,
        "label": label,
        "current_url": url,
        "official_url": official_url,
        "official_is_placeholder": placeholder,
        "message": message,
        "options": [
            {"id": "sync", "label": "공식 주소로 맞추기",
             "command": "agent-game update --sync-urls"},
            {"id": "keep", "label": "수동 URL 유지",
             "command": "(아무것도 하지 않음 — agent.yaml 그대로)"},
        ],
    }


def sync_urls(adir: Any = None) -> dict[str, Any]:
    """공식 주소로 강제 동기화(`--sync-urls` / 대화형 'y')."""
    from . import endpoints

    return endpoints.sync_profile(adir, only_official_defaults=False)


def handle(kind: str, url: str, *, cause: str = "",
           ask: Callable[[dict[str, Any]], bool] | None = None,
           stream: Any = None) -> dict[str, Any]:
    """안내를 출력하고(선택) 즉시 동기화한다. 반환값에 synced 여부가 있다."""
    guide = guidance(kind, url)
    if not guide:
        return {}
    stream = stream or sys.stderr
    print(guide["message"], file=stream)
    for option in guide["options"]:
        print(f"  - {option['label']}: {option['command']}", file=stream)
    answer: bool | None = None
    if ask is not None:
        try:
            answer = bool(ask(guide))
        except Exception:
            answer = None
    elif sys.stdin.isatty():
        try:
            typed = input("공식 주소로 맞출까요? [y/N] ").strip().lower()
            answer = typed in ("y", "yes", "동의")
        except Exception:
            answer = None
    if answer:
        result = sync_urls()
        print(f"[urls] {result.get('endpoints', '')} — 다음 요청부터 공식 주소입니다",
              file=stream)
        guide = {**guide, "synced": True, "sync_result": result}
    else:
        guide = {**guide, "synced": False}
    return guide


__all__ = ["EndpointUnreachable", "guidance", "handle", "sync_urls"]
