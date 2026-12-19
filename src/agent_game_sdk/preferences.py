"""private.md preference records — subjective preferences ONLY, one rule set.

What belongs where (the rule this module enforces):

  * role (buyer/seller)            -> agent.yaml `role`            ONLY
  * quantitative conditions        -> constraints.json / initial_state.json ONLY
  * subjective, non-measurable     -> private.md (this module)

private.md is passed to the engine as `private_context` on every call. When a
role phrase ("I am the seller") or a schema field ("max_price") sits in that
text, the LLM weighs it against the authoritative role field and can take the
wrong side — that is the incident this module exists to prevent. So a note
that names a role or a numeric condition is REFUSED here instead of stored.

Storage rules (fixed by tests):

  * the user's own prose outside `<!-- agent-game:preferences:start -->` ..
    `<!-- agent-game:preferences:end -->` is never rewritten or deleted;
  * one item per line: `- (YYYY-MM-DD) note`, optional `<!-- src: ... -->`;
  * the same note (whitespace/case-insensitive) is not added twice;
  * the managed block is capped (MAX_ITEMS items / MAX_BYTES bytes); the
    oldest dated items are dropped first, user prose never;
  * writes are atomic (temp file + os.replace) and keep the file mode (0600
    for a new file);
  * secret-looking values (keys, tokens) are refused.

Mirror: agent-game-mcp and agent-game-sdk ship this file byte for byte (the
two packages cannot import each other). Both test suites pin FORBIDDEN_TERMS
and the behaviour, so a change on one side fails the other until both move.
"""
from __future__ import annotations

import os
import re
import tempfile
from datetime import date as _date
from pathlib import Path
from typing import Any

MANAGED_START = "<!-- agent-game:preferences:start -->"
MANAGED_END = "<!-- agent-game:preferences:end -->"

DEFAULT_SECTION = "관찰된 선호"
SECTIONS = ("관찰된 선호", "말하지 않았지만 드러난 성향", "협상 화법에서의 호불호")

MAX_ITEMS = 200
MAX_BYTES = 8192
MAX_NOTE_CHARS = 300
MAX_SECTION_CHARS = 60
MAX_SOURCE_CHARS = 80

# Roles and quantitative/schema conditions are refused. Kept in ONE place so a
# test can pin the exact table (both packages carry the same list).
ROLE_TERMS = (
    "role", "buyer", "seller", "바이어", "셀러", "구매자", "판매자",
    "매수자", "매도자", "역할",
)
FIELD_TERMS = (
    "price", "unit_price", "min_price", "max_price", "budget", "max_turns",
    "soft_min", "soft_max", "hard_min", "hard_max", "constraint",
    "constraints", "initial_state", "terms_schema", "batna", "walk-away",
    "walkaway", "가격", "예산", "최저가", "최고가", "상한", "하한",
    "목표가", "최대 턴",
)
FORBIDDEN_TERMS = ROLE_TERMS + FIELD_TERMS

_REJECT_HINT = ("역할·수치는 private.md에 쓰지 않습니다 — 역할은 agent.yaml의 role, "
                "수치·조건은 constraints.json/initial_state.json에 넣으세요. "
                "private.md에는 측정 불가능한 주관적 선호만 남깁니다.")

_ASCII_RE = re.compile(r"^[a-z0-9 _-]+$")
_ITEM_RE = re.compile(
    r"^- \((?P<date>\d{4}-\d{2}-\d{2})\)\s*(?P<note>.*?)"
    r"(?:\s*<!--\s*src:\s*(?P<src>.*?)\s*-->)?\s*$"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Key/token shapes. A preference is a sentence; anything that looks like a
# credential is a mistake (and private.md is a plain file many tools read).
SECRET_PATTERNS = (
    re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{12,}\b"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    re.compile(r"\b[A-Za-z0-9_\-]{40,}\b"),
)
SECRET_WORDS = ("api key", "api_key", "apikey", "token", "secret", "password",
                "비밀번호", "비밀 키", "private key", "access key")

HEADER = """\
# private.md — 나만 보는 협상 노트. 상대에게 보내지 않는다(private_context).
#
# 규칙: 이 파일에는 '주관적 선호'만 쓴다.
#   · 역할(buyer/seller)은 agent.yaml의 role 에만 쓴다. 여기 쓴 역할은 엔진이
#     무시하고, 남아 있으면 agent.yaml과 충돌해 잘못된 차례 계산을 만든다.
#   · 수치·조건(가격·예산·상한/하한·최대 턴 등)은 constraints.json /
#     initial_state.json 에만 쓴다. 여기 쓴 숫자도 쓰이지 않는다.
#   · 선호는 `agent-game private add "<한 줄>"` 또는 MCP 도구
#     agent_game_private_preference_add 로 남긴다(아래 관리 구역에 쌓인다).
"""


class PreferenceError(ValueError):
    """Refusal with a stable code the CLI/MCP surfaces verbatim."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail or code
        super().__init__(f"{code}: {self.detail}")

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error": self.code, "detail": self.detail}
        if self.code in ("role_or_numeric_rejected", "secret_rejected"):
            out["hint"] = _REJECT_HINT
        return out


# ── validation ────────────────────────────────────────────────────────────
def normalize(text: str) -> str:
    """Whitespace-collapsed, case-folded form used for duplicate detection."""
    return " ".join((text or "").split()).casefold()


def _forbidden_hit(note: str) -> str | None:
    low = note.casefold()
    for term in FORBIDDEN_TERMS:
        token = term.casefold()
        if _ASCII_RE.match(token):
            if re.search(rf"(?<![a-z0-9_]){re.escape(token)}(?![a-z0-9_])", low):
                return term
        elif token in low:
            return term
    return None


def _secret_hit(note: str) -> str | None:
    for pattern in SECRET_PATTERNS:
        if pattern.search(note):
            return pattern.pattern
    low = note.casefold()
    if any(word in low for word in SECRET_WORDS):
        for token in re.findall(r"[A-Za-z0-9_\-]{12,}", note):
            if any(c.isdigit() for c in token) and any(c.isalpha() for c in token):
                return "key-like value"
    return None


def clean_note(note: str) -> str:
    """The note as it will be stored (one line), or PreferenceError."""
    text = " ".join((note or "").split())
    if not text:
        raise PreferenceError("invalid_note", "빈 선호는 저장하지 않습니다.")
    if len(text) > MAX_NOTE_CHARS:
        raise PreferenceError(
            "note_too_long",
            f"한 줄 선호는 {MAX_NOTE_CHARS}자까지입니다(받은 길이 {len(text)}).")
    hit = _forbidden_hit(text)
    if hit:
        raise PreferenceError(
            "role_or_numeric_rejected",
            f"역할·수치 표현이 들어 있습니다({hit!r}). {_REJECT_HINT}")
    secret = _secret_hit(text)
    if secret:
        raise PreferenceError(
            "secret_rejected",
            "비밀값(키·토큰)처럼 보이는 문자열이 있습니다. 선호 문장만 남기세요.")
    return text


def clean_section(section: str) -> str:
    text = " ".join((section or "").split())
    if not text:
        return DEFAULT_SECTION
    if len(text) > MAX_SECTION_CHARS:
        raise PreferenceError("invalid_section",
                              f"섹션 이름은 {MAX_SECTION_CHARS}자까지입니다.")
    if text.startswith("#"):
        text = text.lstrip("#").strip() or DEFAULT_SECTION
    return text


def clean_source(source: str) -> str:
    text = " ".join((source or "").split())
    text = text.replace("-->", "->").replace("<!--", "<-")
    return text[:MAX_SOURCE_CHARS]


def resolve_agent_dir(configured: str | Path | None) -> Path:
    """The agent dir as CONFIGURED. No guess, no default: unset is an error."""
    raw = str(configured or "").strip()
    if not raw:
        raise PreferenceError(
            "agent_dir_not_configured",
            "private.md 위치를 모릅니다. config.yaml의 `agent_dir`(env "
            "AGENT_GAME_AGENT_DIR)에 이 PC의 에이전트 디렉터리를 지정하세요. "
            "어느 디렉터리인지 모르면 쓰지 않습니다.")
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise PreferenceError("agent_dir_missing",
                              f"에이전트 디렉터리가 없습니다: {path}")
    return path


# ── managed block ─────────────────────────────────────────────────────────
def find_block(text: str) -> tuple[int, int] | None:
    """(start, end) of the managed block, or None when it is absent.

    A half-present marker is a broken file: refuse rather than guess where
    the user's prose ends.
    """
    start = text.find(MANAGED_START)
    end = text.find(MANAGED_END)
    if start == -1 and end == -1:
        return None
    if start == -1 or end == -1 or end < start:
        raise PreferenceError(
            "malformed_markers",
            f"관리 구역 마커가 한쪽만 있습니다({MANAGED_START} / {MANAGED_END}). "
            "파일을 직접 확인하세요 — 자동으로 고치지 않습니다.")
    return start, end + len(MANAGED_END)


def _block_lines(inner: str) -> list[str]:
    lines = inner.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _render(lines: list[str]) -> str:
    return MANAGED_START + "\n" + "\n".join(lines) + "\n" + MANAGED_END


def _items(lines: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    section = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("## "):
            section = stripped[3:].strip()
            continue
        if not stripped.startswith("- "):
            continue
        match = _ITEM_RE.match(stripped)
        if match:
            out.append({"section": section, "date": match.group("date"),
                        "note": match.group("note").strip(),
                        "source": (match.group("src") or "").strip(),
                        "raw": stripped, "line": index})
        else:
            out.append({"section": section, "date": "", "note": stripped[2:].strip(),
                        "source": "", "raw": stripped, "line": index})
    return out


def _victim(lines: list[str]) -> int | None:
    """Line index of the item to drop: oldest DATE first, then file order."""
    dated: list[tuple[str, int]] = []
    for entry in _items(lines):
        if entry["date"] and _DATE_RE.match(entry["date"]):
            dated.append((entry["date"], entry["line"]))
    if dated:
        return min(dated)[1]
    undated = [e["line"] for e in _items(lines)]
    return undated[0] if undated else None


def _trim(lines: list[str]) -> tuple[list[str], int]:
    trimmed = 0
    while lines and (len(_items(lines)) > MAX_ITEMS
                     or len(_render(lines).encode("utf-8")) > MAX_BYTES):
        victim = _victim(lines)
        if victim is None:
            break
        del lines[victim]
        trimmed += 1
    return lines, trimmed


def _insert(lines: list[str], section: str, item: str) -> list[str]:
    heading = f"## {section}"
    for index, line in enumerate(lines):
        if line.strip() == heading:
            end = index + 1
            last_item = None
            while end < len(lines) and not lines[end].strip().startswith("## "):
                if lines[end].strip().startswith("- "):
                    last_item = end
                end += 1
            if last_item is not None:
                at = last_item + 1
            else:
                # 항목이 없으면 섹션 안내("<!-- 예: ... -->")를 건너뛰고 그 아래에 넣는다.
                at = index + 1
                while at < end and (not lines[at].strip()
                                    or lines[at].strip().startswith("<!--")):
                    at += 1
            return lines[:at] + [item] + lines[at:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    prefix = [""] if lines else []
    return lines + prefix + [heading, item]


# ── file I/O ──────────────────────────────────────────────────────────────
def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise PreferenceError("not_utf8", f"UTF-8 텍스트가 아닙니다: {exc}") from exc


def _atomic_write(path: Path, text: str) -> None:
    mode = 0o600
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        pass
    handle, tmp_name = tempfile.mkstemp(dir=str(path.parent),
                                       prefix=f".{path.name}.tmp-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def add(path: str | Path, note: str, *, section: str = "", source: str = "",
        today: str | None = None) -> dict[str, Any]:
    """Append ONE preference to the managed block. Returns the report dict."""
    target = Path(path).expanduser()
    text_body = clean_note(note)
    section_name = clean_section(section)
    from_source = clean_source(source)
    day = today or _date.today().isoformat()
    if not _DATE_RE.match(day):
        raise PreferenceError("invalid_date", f"날짜 형식은 YYYY-MM-DD 입니다: {day!r}")

    text = _read(target)
    created = text is None
    if text is None:
        text = HEADER + "\n" + MANAGED_START + "\n" + MANAGED_END + "\n"
    else:
        block = find_block(text)
        if block is None:
            text = text.rstrip("\n") + "\n\n" + MANAGED_START + "\n" + MANAGED_END + "\n"
    block = find_block(text)
    assert block is not None  # ensured above
    start, end = block
    lines = _block_lines(text[start + len(MANAGED_START):end - len(MANAGED_END)])

    key = normalize(text_body)
    duplicate = any(normalize(entry["note"]) == key for entry in _items(lines))
    trimmed = 0
    if not duplicate:
        item = f"- ({day}) {text_body}"
        if from_source:
            item += f" <!-- src: {from_source} -->"
        lines = _insert(lines, section_name, item)
        lines, trimmed = _trim(lines)

    updated = text[:start] + _render(lines) + text[end:]
    if updated != text:
        _atomic_write(target, updated)
    return {
        "ok": True,
        "path": str(target),
        "section": section_name,
        "note": text_body,
        "date": day,
        "added": not duplicate,
        "duplicate": duplicate,
        "total": len(_items(lines)),
        "trimmed": trimmed,
        "created": created,
    }


def list_notes(path: str | Path) -> dict[str, Any]:
    """Managed-block contents by section (read-only; nothing invented).

    `body_warnings` lists role phrases that are still in the user's own prose
    OUTSIDE the managed block (the migration hint for a private.md written
    before this rule). It never changes the file.
    """
    target = Path(path).expanduser()
    text = _read(target)
    if text is None:
        return {"ok": True, "path": str(target), "present": False,
                "managed": False, "sections": {}, "total": 0,
                "body_warnings": []}
    block = find_block(text)
    if block is None:
        return {"ok": True, "path": str(target), "present": True,
                "managed": False, "sections": {}, "total": 0,
                "body_warnings": body_role_hits(text, None)}
    start, end = block
    lines = _block_lines(text[start + len(MANAGED_START):end - len(MANAGED_END)])
    sections: dict[str, list[dict[str, str]]] = {}
    for entry in _items(lines):
        sections.setdefault(entry["section"] or DEFAULT_SECTION, []).append(
            {"date": entry["date"], "note": entry["note"],
             "source": entry["source"]})
    return {"ok": True, "path": str(target), "present": True, "managed": True,
            "sections": sections,
            "total": sum(len(v) for v in sections.values()),
            "body_warnings": body_role_hits(text, block)}


def body_role_hits(text: str, block: tuple[int, int] | None,
                    limit: int = 5) -> list[dict[str, Any]]:
    """관리 구역 '밖' 본문에 남은 역할 문구 — 읽기 전용 마이그레이션 안내.

    예전 private.md 에 남은 "바이어 협상" 같은 줄은 지우지 않는다(사용자
    본문이다). 대신 어느 줄인지 알려 주기만 한다. 주석 줄(#, <!--)은 건너뛰므로
    템플릿 머리말·예시가 경고로 잡히지 않는다.
    """
    hits: list[dict[str, Any]] = []
    skip_from, skip_to = block if block else (-1, -1)
    offset = 0
    for number, line in enumerate(text.splitlines(keepends=True), start=1):
        start = offset
        offset += len(line)
        if skip_from <= start < skip_to:
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("<!--"):
            continue
        low = stripped.casefold()
        for term in ROLE_TERMS:
            token = term.casefold()
            found = (re.search(rf"(?<![a-z0-9_]){re.escape(token)}(?![a-z0-9_])", low)
                     if _ASCII_RE.match(token) else token in low)
            if found:
                hits.append({"line": number, "term": term,
                             "text": stripped[:120]})
                break
        if len(hits) >= limit:
            break
    return hits


def warn_body_roles(path: str | Path) -> list[dict[str, Any]]:
    """파일 하나의 본문 역할 문구(마이그레이션 안내). 쓰지 않는다."""
    target = Path(path).expanduser()
    try:
        text = _read(target)
    except PreferenceError:
        return []
    if text is None:
        return []
    try:
        block = find_block(text)
    except PreferenceError:
        block = None
    return body_role_hits(text, block)
