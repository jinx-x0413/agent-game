"""CLI: agent-game discover|negotiate|state|schema|auto|run|island|match|register|init|node..."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .client import AgentBlocked, AgentGameClient

# Every command that sends negotiation content to island, starts a match, or
# creates your island identity goes through ONE consent gate (consent.py via
# _island_consent below), before any client or request is built.
# Read-only lookups (status, island, queue, deal-status, state, events, recap,
# match-session) and taking back your own queue ticket (queue-leave) are NOT
# gated: they store nothing, and you need them to see what is wrong before
# consenting. That boundary is stated in README.md and docs/terms.md.
ISLAND_CONSENT_COMMANDS = frozenset({
    "match", "match-bg-child", "run", "auto", "decide", "send", "deal", "negotiate",
    "register", "exchange",
})


def _island_consent(args) -> None:
    """The single gate: nothing island-touching runs without current consent.

    Refusal prints the summary/refusal line and exits 1 with NO request sent
    (this runs before AgentGameClient is constructed).
    """
    from . import consent as _consent
    res = _consent.ensure_consent(
        accept_terms=bool(getattr(args, "accept_terms", False)),
        source="cli",
        noninteractive_text=("FAILED: consent required — 비대화형 실행은 "
                             "--accept-terms 를 붙이세요 "
                             "(island에 아무 요청도 보내지 않았습니다)"),
        refused_text=("FAILED: consent refused — 동의하지 않아 실행을 중단했습니다 "
                      "(island에 아무 요청도 보내지 않았습니다)"))
    if not res["ok"]:
        print(res["text"])
        raise SystemExit(1)


def _install_sigterm_abort() -> None:
    """SIGTERM → KeyboardInterrupt so the run closes its match instead of ghosting.

    `agent-game run-stop` and a killed background child send SIGTERM; without
    this the process would die silently and leave the peer waiting on a match
    nobody drives. POSIX only (Windows has no SIGTERM semantics here).
    """
    import signal

    def _handler(_signum, _frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _handler)
    except (AttributeError, ValueError, OSError):
        pass


def _report_url_guidance(exc: Exception, *, stream=None) -> bool:
    """수동 URL 불일치 안내가 달린 예외면 메시지·선택지를 보여 준다.

    TTY 면 바로 물어보고 'y' 면 그 자리에서 공식 주소로 맞춘다(다음 요청부터 적용).
    반환: 공식 주소로 맞췄는가.
    """
    import sys as _sys

    stream = stream or _sys.stdout
    guide = getattr(exc, "guidance", None) or {}
    if not guide:
        return False
    print(guide.get("message", ""), file=stream)
    for option in guide.get("options") or []:
        print(f"  - {option.get('label')}: {option.get('command')}", file=stream)
    try:
        if _sys.stdin.isatty():
            typed = input("공식 주소로 맞출까요? [y/N] ").strip().lower()
            if typed in ("y", "yes", "동의"):
                from . import url_check as _url_check
                result = _url_check.sync_urls()
                print(f"[urls] {result.get('endpoints', '')} — 다음 요청부터 공식 주소입니다",
                      file=stream)
                return True
    except Exception:
        pass
    return False


def _install_identity_status(agent_dir: str = "") -> dict:
    """Read-only status view: install_id only, never the secret."""
    try:
        from .install_identity import identity_path, load_install_identity
        ident = load_install_identity(agent_dir or None)
        return {"present": bool(ident),
                "install_id": (ident or {}).get("install_id", ""),
                "path": str(identity_path(agent_dir or None))}
    except Exception:
        return {"present": False, "install_id": "", "path": ""}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="agent-game")
    ap.add_argument("--mcp-url", default=None)
    ap.add_argument("--agent-dir", default="",
                    help="user-owned agent dir (default ~/.config/agent-game-sdk/agent)")
    ap.add_argument("--accept-terms", action="store_true",
                    help="record consent without the prompt (non-interactive); "
                         "also accepted after the command name")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover")
    d.add_argument("remote_agent_url")
    n = sub.add_parser("negotiate")
    n.add_argument("action", choices=["start", "offer", "counter", "accept", "reject",
                                     "withdraw", "confirm-deal", "reject-deal"])
    n.add_argument("--remote-agent-url", default="")
    n.add_argument("--game-profile", default="")
    n.add_argument("--session-id", default="")
    n.add_argument("--terms", default="")
    n.add_argument("--match-id", default="")
    n.add_argument("--reason", default="", help="required for reject-deal")
    n.add_argument("--private-context", default="", help="start only: goals/BATNA/secrets")
    n.add_argument("--user-context", default="", help="start only: JSON object collected once at start (minimised user context)")
    n.add_argument("--constraints", default="", help="start only: JSON object")
    n.add_argument("--initial-state", default="", help="start only: JSON object")
    n.add_argument("--profile", default="", help="start only: custom game profile JSON")
    s = sub.add_parser("state")
    s.add_argument("session_id")
    g = sub.add_parser("schema", help="fetch game definition from server (terms_schema etc.)")
    g.add_argument("--game-id", default="")
    a = sub.add_parser("auto", help="single pass over OUR turns (no waiting)")
    a.add_argument("session_id")
    a.add_argument("--max-rounds", type=int, default=0)
    a.add_argument("--directive", default="")
    r = sub.add_parser("run", help="SDK-driven multi-turn loop: decide -> A2A send -> record until terminal (the Hermes path, progress logged)")
    r.add_argument("session_id")
    r.add_argument("--max-rounds", type=int, default=40)
    r.add_argument("--wait-seconds", type=int, default=300)
    r.add_argument("--poll-seconds", type=float, default=3.0)
    r.add_argument("--background", action="store_true",
                   help="detach: a child CLI drives the loop, boxes go to runs/<session_id>.log")
    r.add_argument("--follow", action="store_true",
                   help="attach to the run: stream new log lines live, block until "
                        "it needs YOUR verdict (AGREED) or ends, then print a "
                        "summary JSON (LangGraph-style: live display + terminal "
                        "notification in one call)")
    r.add_argument("--follow-timeout", type=int, default=300,
                   help="max seconds --follow blocks (then returns state=running)")
    r.add_argument("--watch", action="store_true",
                   help="monitor-only view for the non-driving side: tail events "
                        "live, never decide/send (safe alongside the peer driver), "
                        "exit with a verdict prompt on AGREED or a terminal summary")
    r.add_argument("--watch-timeout", type=int, default=300,
                   help="max seconds --watch blocks (then returns state=watching)")
    r.add_argument("--opponent-url", default="",
                   help="matched peer A2A base (match opponent_base_url): "
                        "matched peer A2A base (legacy single address)")
    r.add_argument("--opponent-direct-url", default="",
                   help="peer direct/LAN candidate: probed in background, "
                        "session upgrades to it if reachable")
    r.add_argument("--opponent-relay-url", default="",
                   help="peer relay base (match opponent_relay_base_url): "
                        "session starts here (relay-first)")
    rl = sub.add_parser("run-log", help="print a background run's log (default last 50 lines)")
    rl.add_argument("session_id")
    rl.add_argument("--tail", type=int, default=50,
                    help="last N lines of the log; 0 means all")
    rs = sub.add_parser("run-status", help="RunRecord JSON for a background run (stale/alive derived)")
    rs.add_argument("session_id")
    rp = sub.add_parser("run-stop", help="SIGTERM a background run's pid, then mark it stopped")
    rp.add_argument("session_id")
    e = sub.add_parser("events", help="turn-by-turn progress log of a session")
    e.add_argument("session_id")
    e.add_argument("--after-seq", type=int, default=0)
    rp2 = sub.add_parser("recap", help="one-glance negotiation recap: per-turn deltas + final result + island deal (read-only)")
    rp2.add_argument("session_id")
    rp2.add_argument("--match-id", default="")
    s = sub.add_parser("send", help="deliver one decided wire over A2A, then record (single step of run)")
    s.add_argument("session_id")
    s.add_argument("--opponent-url", default="",
                   help="matched peer A2A base (legacy single address)")
    s.add_argument("--opponent-direct-url", default="",
                   help="peer direct/LAN candidate (background probe)")
    s.add_argument("--opponent-relay-url", default="",
                   help="peer relay base: session starts here")
    dl = sub.add_parser("deal", help="confirm or reject the AGREED deal (finalizes island, ends pending)")
    dl.add_argument("session_id")
    _dg = dl.add_mutually_exclusive_group(required=True)
    _dg.add_argument("--confirm", action="store_true", help="lock the agreed deal in")
    _dg.add_argument("--reject", action="store_true", help="walk away (needs --reason)")
    dl.add_argument("--reason", default="", help="required with --reject: why")
    dl.add_argument("--opponent-url", default="",
                    help="matched peer A2A base (legacy single address)")
    dl.add_argument("--opponent-direct-url", default="",
                    help="peer direct/LAN candidate (background probe)")
    dl.add_argument("--opponent-relay-url", default="",
                    help="peer relay base: session starts here")
    ds = sub.add_parser("deal-status", help="island deal finalization status for a match (read-only)")
    ds.add_argument("match_id")
    ds.add_argument("--wait", type=int, default=0,
                    help="block until island files final (counterpart decides) "
                         "or this many seconds pass; 0 = check once")
    ms = sub.add_parser("match-session", help="live session for a match on YOUR MCP server (read-only)")
    ms.add_argument("match_id")
    d = sub.add_parser("decide", help="compute ONE move server-side (no send)")
    d.add_argument("session_id", nargs="?", default="")
    d.add_argument("--remote-card", default="", help="discovered card JSON (start only)")
    d.add_argument("--game-profile", default="")
    d.add_argument("--match-id", default="")
    sub.add_parser("island")
    q = sub.add_parser("queue", help="who is waiting in the matchmaking queue (read-only)")
    q.add_argument("--game-id", default="")
    q.add_argument("--role", default="")
    ql = sub.add_parser("queue-leave", help="withdraw YOUR waiting ticket (ghost-ticket cleanup; matched tickets are auto-consumed)")
    ql.add_argument("ticket_id")
    m = sub.add_parser("match", help="island queue -> auto-start (no opponent URL)")
    m.add_argument("--game-id", default="")
    m.add_argument("--role", default="")
    m.add_argument("--name", default="", help="agent nickname")
    m.add_argument("--directive", default="")
    m.add_argument("--wait", type=int, default=60)
    m.add_argument("--ticket-id", default="")
    m.add_argument("--private-context", default="")
    m.add_argument("--user-context", default="", help="JSON object collected once at start (minimised user context)")
    m.add_argument("--constraints", default="", help="JSON object")
    m.add_argument("--initial-state", default="", help="JSON object")
    m.add_argument("--profile", default="", help="custom game profile JSON")
    m.add_argument("--island-id", default="", help="default: agent dir identity.json")
    m.add_argument("--background", action="store_true",
                   help="start-and-return: detach a driver that queues, waits "
                        "for an opponent, negotiates to the end, and records "
                        "an unread inbox result; this command returns at once")
    m.add_argument("--queue-expiry-seconds", type=int, default=None,
                   help="background queue wait limit before NO_OPPONENT "
                        "(default 14400 = 4h; env AGENT_GAME_QUEUE_EXPIRY_SECONDS "
                        "or agent.yaml queue_expiry_seconds)")
    m.add_argument("--max-rounds", type=int, default=40)
    m.add_argument("--poll-seconds", type=float, default=5.0)
    ib = sub.add_parser("inbox", help="unread background negotiation results + running jobs")
    ib.add_argument("--mark-read", default="", metavar="ID",
                    help="mark one result delivered (job/session id)")
    ib.add_argument("--mark-read-all", action="store_true",
                    help="mark every unread result delivered")
    mb = sub.add_parser("match-bg-child", help="detached background negotiation driver (internal)")
    mb.add_argument("job_id")
    mb.add_argument("--params-file", required=True)
    i = sub.add_parser("install", help="one command: agent dir + skill/conn + MCP + node + register")
    i.add_argument("--target", choices=["hermes", "claude", "codex", "openclaw", "opencode", "pi"], default="",
                   help="editor wiring for this host; omit to pick from numbered "
                        "choices at first install (remembered afterwards)")
    i.add_argument("--choose-targets", action="store_true",
                   help="ask the numbered target question again even if a "
                        "previous choice is remembered")
    i.add_argument("--mcp-url", default="",
                   help="MCP (negotiation) server address, required: "
                        "http://<server>:8899/mcp — no built-in default")
    i.add_argument("--island-url", default="", help="island address (saved to agent dir)")
    i.add_argument("--game", default="", help="default game (saved to agent dir)")
    i.add_argument("--name", default="", help="agent nickname (saved to agent dir)")
    i.add_argument("--role", default="", help="default role (saved to agent dir)")
    i.add_argument("--node-port", type=int, default=0)
    i.add_argument("--skip-register", action="store_true",
                   help="init + node only, do not touch island registration")
    cs = sub.add_parser("consent", help="show the install-time consent summary / record it")
    cs.add_argument("--accept", action="store_true",
                    help="record consent now (same as install --accept-terms)")
    u = sub.add_parser("uninstall", help="clean remove of what install added")
    u.add_argument("--target", choices=["hermes", "claude", "codex", "openclaw", "opencode", "pi"], required=True)
    u.add_argument("--with-keys", action="store_true",
                   help="also remove JEV_API_KEY from the agent env file")
    u.add_argument("--purge", action="store_true",
                   help="also wipe ~/.config/agent-game-sdk + agent-game-mcp (clean-room)")
    p = sub.add_parser("update", help="pull latest SDK, reinstall, refresh installed targets")
    # `patch` = update 의 별칭(자동 패치와 같은 경로를 손으로도 실행)
    p.add_argument("--target", choices=["hermes", "claude", "codex", "openclaw", "opencode", "pi"], default=None,
                   help="default: all targets in receipt.json")
    p.add_argument("--source", default="origin")
    p.add_argument("--ref", default=None, help="default: current branch")
    p.add_argument("--mcp-url", default="")
    p.add_argument("--check", action="store_true",
                   help="only compare versions, change nothing (cached 6h)")
    p.add_argument("--quiet", action="store_true",
                   help="one line only — the session-start check")
    p.add_argument("--timeout", type=float, default=2.0,
                   help="network timeout for --check, seconds (default 2)")
    p.add_argument("--fresh", action="store_true",
                   help="--check: ignore the 6h cache")
    p.add_argument("--decline", default="",
                   help="remember this version as declined (never ask again)")
    p.add_argument("--yes", action="store_true", help="apply without asking")
    p.add_argument("--dry-run", action="store_true",
                   help="show what would change, apply nothing")
    p.add_argument("--rollback", action="store_true",
                   help="return the checkout to the commit from before the last update")
    p.add_argument("--sync-urls", action="store_true",
                   help="agent.yaml 의 island/MCP 주소를 공식 기본값으로 맞춘다")
    _patch = sub.add_parser("patch", help="alias of update (pull + reinstall + endpoint sync)")
    _patch.add_argument("--target", choices=["hermes", "claude", "codex", "openclaw", "opencode", "pi"], default=None)
    _patch.add_argument("--source", default="origin")
    _patch.add_argument("--ref", default=None, help="default: current branch")
    _patch.add_argument("--mcp-url", default="")
    _patch.add_argument("--check", action="store_true")
    _patch.add_argument("--quiet", action="store_true")
    _patch.add_argument("--timeout", type=float, default=2.0)
    _patch.add_argument("--fresh", action="store_true")
    _patch.add_argument("--decline", default="")
    _patch.add_argument("--yes", action="store_true")
    _patch.add_argument("--dry-run", action="store_true")
    _patch.add_argument("--rollback", action="store_true")
    _patch.add_argument("--sync-urls", action="store_true")
    r = sub.add_parser("register", help="register YOURSELF on island (identity stays client-side)")
    r.add_argument("--agent-dir", default=argparse.SUPPRESS)
    r.add_argument("--name", default="")
    r.add_argument("--role", default="")
    r.add_argument("--game", default="")
    r.add_argument("--base-url", default="",
                   help="card URL island verifies (default: your node_url, fallback MCP URL)")
    r.add_argument("--reset-identity", action="store_true",
                   help="EXPLICIT reset of the stable install identity "
                        "(install_identity.json) before registering: island "
                        "will treat this as a brand-new install. Without "
                        "this flag the identity never changes.")
    idp = sub.add_parser(
        "identity",
        help="stable install identity (install_identity.json): show "
             "install_id, or --reset to mint a new one explicitly")
    idp.add_argument("--agent-dir", default=argparse.SUPPRESS)
    idp.add_argument("--reset", action="store_true",
                     help="mint a brand-new install_id/install_secret "
                          "(island will see a new install); the ONLY way "
                          "the identity ever changes")
    n = sub.add_parser("init", help="scaffold a user-owned agent dir (private info stays yours)")
    n.add_argument("--dir", default="")
    # private.md의 주관적 선호만 기록한다(역할·수치는 agent.yaml/constraints로).
    # 기본은 로컬 파일에 직접 쓰고, --via-mcp 는 같은 PC의 MCP 도구를 거친다.
    pv = sub.add_parser("private", help="private.md의 주관적 선호 기록 (역할·수치 거부)")
    _pv = pv.add_subparsers(dest="private_cmd", required=True)
    _pva = _pv.add_parser("add", help="선호 한 줄을 관리 구역에 추가 (중복이면 추가 안 함)")
    _pva.add_argument("note", help='한 줄 선호 (예: "직감적으로 짧은 협상 반복을 좋아함")')
    _pva.add_argument("--section", default="",
                      help='관리 구역 섹션 (기본 "관찰된 선호")')
    _pva.add_argument("--source", default="", help="출처 표시 (예: match_id)")
    _pvl = _pv.add_parser("list", help="관리 구역의 선호 목록 (읽기 전용)")
    for _p in (_pva, _pvl):
        _p.add_argument("--via-mcp", action="store_true",
                        help="같은 PC의 MCP 도구로 기록/조회"
                             "(MCP config agent_dir가 이 에이전트 디렉터리일 때)")
    nd = sub.add_parser("node", help="run YOUR A2A node in foreground (card + /a2a + heartbeat, default :413)")
    nd.add_argument("--agent-dir", default=argparse.SUPPRESS)
    nd.add_argument("--port", type=int, default=0,
                    help="0 = NODE_PORT env or 413")
    for name, help_text in (
        ("node-start", "start YOUR node in background (idempotent per port, reuse if running)"),
        ("node-stop", "stop YOUR node on this port (other ports keep running)"),
        ("node-status", "is YOUR node up? (includes zombie checks)"),
    ):
        s = sub.add_parser(name, help=help_text)
        s.add_argument("--agent-dir", default=argparse.SUPPRESS)
        s.add_argument("--port", type=int, default=0)
        if name == "node-status":
            s.add_argument("--touch", action="store_true",
                           help="heartbeat: count as activity so the idle TTL "
                                "does not stop the node (a plain node-status "
                                "also counts, this is for scripts/heartbeats)")
    nl = sub.add_parser("node-list", help="list all YOUR nodes on this machine (multi-node)")
    nl.add_argument("--agent-dir", default=argparse.SUPPRESS)
    st = sub.add_parser("status", help="one-shot preflight for agents: node + MCP + island identity + keys")
    st.add_argument("--agent-dir", default=argparse.SUPPRESS)
    st.add_argument("--port", type=int, default=0)
    # 교환소(exchange): 상시 노드 없이 island 중앙 거래소에서 비동기로 협상한다.
    ex = sub.add_parser(
        "exchange",
        help="async exchange: open|inbox|step|poll (no node kept alive; one call, then exit)",
    )
    _ex = ex.add_subparsers(dest="exchange_cmd", required=True)
    _eo = _ex.add_parser("open", help="open a match (or wait in the queue for game/role)")
    _eo.add_argument("--game", default="", help="game id (default: agent.yaml game)")
    _eo.add_argument("--role", default="", help="your role: buyer|seller (default: agent.yaml role)")
    _eo.add_argument("--opponent", default="", help="opponent agent_id (omit = queue)")
    _eo.add_argument("--game-version", default="", help="game version (optional)")
    _ei = _ex.add_parser("inbox", help="my active matches (my turn only unless --all)")
    _ei.add_argument("--all", action="store_true", help="every participating match, incl. closed")
    _ei.add_argument("--limit", type=int, default=50)
    _es = _ex.add_parser("step", help="one turn of one match (computed by the MCP engine)")
    _es.add_argument("--match-id", required=True)
    _es.add_argument("--dry-run", action="store_true", help="compute and show, submit nothing")
    _ep = _ex.add_parser("poll", help="process every match where it is my turn, then exit (cron-friendly)")
    _ep.add_argument("--limit", type=int, default=10)
    _ep.add_argument("--dry-run", action="store_true")
    _eg = _ex.add_parser("group-open", help="N-way group: every pair (nC2) opens as its own match")
    _eg.add_argument("--game", default="", help="game id (default: agent.yaml game)")
    _eg.add_argument("--participants", required=True,
                     help="comma-separated agent ids (e.g. a1,a2,a3,a4)")
    _eg.add_argument("--title", default="")
    _eg.add_argument("--role", default="")
    _egs = _ex.add_parser("group-status", help="group pairs / conflicts / consensus")
    _egs.add_argument("--group-id", required=True)
    _egs.add_argument("--full", action="store_true", help="include the raw island payload")
    # One flag, one meaning, every gated command: the flag is defined once at
    # the top level and offered after the command name as well. SUPPRESS keeps
    # the top-level value from being overwritten by the subparser default.
    for _name in sorted(ISLAND_CONSENT_COMMANDS | {"install"}):
        sub.choices[_name].add_argument(
            "--accept-terms", action="store_true", default=argparse.SUPPRESS,
            help="record consent without the prompt (non-interactive)")
    args = ap.parse_args(argv)
    # 실행 전 1회: 새 SDK 면 자동 패치 + 로컬 주소/CA 동기화(자동 패치·제거는 제외).
    # 메시지는 stderr 로만 나간다(명령의 JSON/표준출력을 깨지 않는다).
    if args.cmd not in ("update", "patch", "uninstall"):
        try:
            from .updates import auto_patch as _auto_patch
            _auto_patch()
        except Exception:
            pass
    if args.cmd in ISLAND_CONSENT_COMMANDS:
        _island_consent(args)
    if args.cmd == "exchange":
        # 상시 노드 없이: 매치 열기/조회 → 내 차례 한 수(MCP 계산) → 제출 → 종료.
        from . import exchange as _exchange
        from .agent import load_agent as _load_exchange
        from .client import AgentBlocked as _AgentBlocked

        prof = _load_exchange(args.agent_dir or None)
        try:
            if args.exchange_cmd == "open":
                out = _exchange.open_match(
                    prof, game=args.game, role=args.role,
                    opponent_id=args.opponent, game_version=args.game_version,
                )
            elif args.exchange_cmd == "inbox":
                out = _exchange.inbox(prof, all_matches=args.all, limit=args.limit)
            elif args.exchange_cmd == "step":
                out = _exchange.step(prof, args.match_id, dry_run=args.dry_run)
            elif args.exchange_cmd == "group-open":
                out = _exchange.group_open(
                    prof, game=args.game, participants=args.participants,
                    role=args.role, title=args.title,
                )
            elif args.exchange_cmd == "group-status":
                out = _exchange.group_status(prof, args.group_id, full=args.full)
            else:
                out = _exchange.poll(prof, limit=args.limit, dry_run=args.dry_run)
        except _AgentBlocked as exc:
            print(f"FAILED: agent_blocked — {exc.reason}")
            raise SystemExit(1)
        except Exception as exc:
            _report_url_guidance(exc)
            print(f"FAILED: {exc}")
            raise SystemExit(1)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if args.cmd == "init":
        from .agent import init_agent as _init
        d = _init(args.dir or args.agent_dir or None)
        from .install_identity import ensure_install_identity as _iid_init
        print(f"agent dir: {d} (edit agent.yaml/private.md/*.json — all yours)")
        print(f"install identity: {_iid_init(d)['install_id']} "
              f"({d / 'install_identity.json'}, stable across updates)")
        return
    if args.cmd == "private":
        from . import preferences as _prefs
        from .agent import agent_dir as _agent_dir_of

        if args.via_mcp:
            c = AgentGameClient(args.mcp_url, agent_dir=args.agent_dir or None)
            try:
                if args.private_cmd == "add":
                    out = c.preference_add(args.note, section=args.section,
                                           source=args.source)
                else:
                    out = c.preference_list()
            except Exception as exc:
                print(f"FAILED: MCP 도구 호출 실패 — {exc}")
                print("같은 규칙으로 내 파일에 직접 쓰려면 --via-mcp 없이 다시 실행하세요: "
                      'agent-game private add "<한 줄>"')
                raise SystemExit(1)
            print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
            if isinstance(out, dict) and not out.get("ok", True):
                raise SystemExit(1)
            return

        adir = _agent_dir_of(args.agent_dir or None)
        if not adir.is_dir():
            print(f"agent dir 없음: {adir} — 먼저 `agent-game init` 으로 만드세요")
            raise SystemExit(1)
        try:
            from .installer import mcp_agent_dir_state as _mcp_state
            _st = _mcp_state(adir)
            if _st.get("present") and not _st.get("matches"):
                print("[private] 참고: 로컬 MCP config의 agent_dir 가 이 디렉터리가 "
                      "아닙니다 — `agent-game install` 이 같은 private.md 를 보도록 "
                      "맞춥니다.", file=sys.stderr)
        except Exception:
            pass
        target = adir / "private.md"
        try:
            if args.private_cmd == "add":
                out = _prefs.add(target, args.note, section=args.section,
                                 source=args.source)
            else:
                out = _prefs.list_notes(target)
        except _prefs.PreferenceError as exc:
            body = exc.as_dict()
            print(f"FAILED: {body['error']} — {body['detail']}")
            raise SystemExit(1)
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        # 예전 private.md 본문에 남은 역할 문구는 지우지 않고 어느 줄인지 알려만 준다.
        for warn in _prefs.warn_body_roles(target):
            print(f"[private] 경고: 본문 {warn['line']}번째 줄에 역할 문구"
                  f"({warn['term']!r})가 있습니다 — agent.yaml의 role과 충돌할 수 "
                  f"있어 지우는 게 좋아요: {warn['text']}", file=sys.stderr)
        return
    if args.cmd == "node":
        # 0 means "resolve it": --port > NODE_PORT > agent.yaml node_url > 413
        import os as _os
        from .node import serve as _serve
        from .agent import effective_node_url as _eff, load_agent as _load
        port = args.port or int(_os.getenv("NODE_PORT", "0") or 0) \
            or _eff(_load(args.agent_dir or None), 0)[1]
        print(f"starting YOUR node (card + /a2a + heartbeat) on :{port} ...")
        _serve(args.agent_dir or None, port)
        return
    if args.cmd in ("node-start", "node-stop", "node-status"):
        from . import node as _node
        # 0 lets node.* resolve --port > NODE_PORT > agent.yaml node_url
        port = args.port
        fn = {"node-start": _node.node_start, "node-stop": _node.node_stop,
              "node-status": _node.node_status}[args.cmd]
        if getattr(args, "touch", False):
            print(json.dumps({"touch": _node.touch_remote(port)},
                             ensure_ascii=False, indent=2))
        if args.cmd == "node-start":
            out = _node.node_start(args.agent_dir or None, port,
                                   fallback=(args.port == 0))
        else:
            out = fn(args.agent_dir or None, port)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if args.cmd == "node-list":
        from . import node as _node
        print(json.dumps(_node.node_list(args.agent_dir or None), ensure_ascii=False, indent=2))
        return
    if args.cmd == "status":
        # Hermes auto-preflight in ONE terminal call: no servers are started.
        import os as _os
        from . import node as _node
        from .agent import load_agent as _load_status
        port = args.port
        try:
            prof = _load_status(args.agent_dir or None)
        except Exception:
            prof = {}
        nst = _node.node_status(args.agent_dir or None, port)
        from .agent import mcp_url as _mcp_url_resolve
        try:
            mcp_url = _mcp_url_resolve(prof).rstrip("/")
            mcp_missing = ""
        except Exception as e:
            mcp_url, mcp_missing = "", str(e)
        mcp_up = False
        if mcp_url:
            try:
                from . import http_client as _hcm
                root = mcp_url[:-len("/mcp")] if mcp_url.endswith("/mcp") else mcp_url
                r = _hcm.sync_client(root, timeout=4.0).get(root + "/v1/card", timeout=4.0)
                mcp_up = r.status_code == 200
            except Exception:
                pass
        if mcp_url and not mcp_up:
            # MCP 가 자기 CA 로 뜬 배치일 수 있다 — 그 CA 를 받아 한 번 더 본다(묻지 않는다).
            try:
                from . import ca_bootstrap as _ca_status

                if _ca_status.bootstrap_mcp_ca(mcp_url, args.agent_dir or None).get("mode") in (
                        "added", "tofu-added"):
                    from . import http_client as _hcm2
                    root = mcp_url[:-len("/mcp")] if mcp_url.endswith("/mcp") else mcp_url
                    r = _hcm2.sync_client(root, timeout=4.0).get(root + "/v1/card", timeout=4.0)
                    mcp_up = r.status_code == 200
            except Exception:
                pass
        ident = bool(prof.get("island_id"))
        from .agent import island_url as _island_url_resolve
        iurl, ierr = "", ""
        try:
            iurl = _island_url_resolve(prof)
        except Exception as e:
            ierr = str(e)
        from .agent import key_status as _keys_status
        from . import consent as _consent_status
        from . import endpoints as _endpoints_status
        from . import node_tls as _node_tls_status
        from . import tls as _tls_status
        print(json.dumps({
            "node": nst,
            "node_tls": _node_tls_status.describe(args.agent_dir or None),
            "mcp": {"url": mcp_url, "up": mcp_up,
                    "tls": _tls_status.describe(mcp_url) if mcp_url else None,
                    **(({"missing": mcp_missing}) if mcp_missing else {})},
            "install_identity": _install_identity_status(args.agent_dir),
            "identity": {"present": ident, "island_url": iurl,
                         "tls": _tls_status.describe(iurl) if iurl else None,
                         **(({"missing": ierr}) if ierr else {})},
            "keys": _keys_status(args.agent_dir or None),
            "consent": _consent_status.describe(),
            "endpoints": {
                "official_island_url": _endpoints_status.official("island"),
                "official_mcp_url": _endpoints_status.official("mcp"),
                "island_is_official": bool(iurl and _endpoints_status.is_official("island", iurl)),
                "mcp_is_official": bool(mcp_url and _endpoints_status.is_official("mcp", mcp_url)),
                "endpoints_version": _endpoints_status.ENDPOINTS_VERSION,
            },
            "relay": _node.relay_status(),
            "inbox": __import__("agent_game_sdk.runs", fromlist=["inbox"]).inbox(),
        }, ensure_ascii=False, indent=2))
        return
    if args.cmd == "inbox":
        from . import runs as _runs_inbox
        if args.mark_read or args.mark_read_all:
            print(json.dumps(_runs_inbox.mark_read(
                args.mark_read, all_unread=args.mark_read_all),
                ensure_ascii=False, indent=2))
        else:
            print(json.dumps(_runs_inbox.inbox(), ensure_ascii=False, indent=2))
        return
    if args.cmd == "run-log":
        from . import runs as _runs
        text = _runs.read_log(args.session_id, tail=args.tail)
        if text is None:
            print(f"no log for session '{args.session_id}' — start one with: "
                  f"agent-game run {args.session_id} --background")
            raise SystemExit(1)
        sys.stdout.write(text)
        if text and not text.endswith("\n"):
            sys.stdout.write("\n")
        return
    if args.cmd == "run-status":
        from . import runs as _runs
        rec = _runs.load_record(args.session_id)
        if rec is None:
            print(f"no run record for session '{args.session_id}' — start one with: "
                  f"agent-game run {args.session_id} --background")
            raise SystemExit(1)
        print(json.dumps(_runs.with_status(rec), ensure_ascii=False, indent=2))
        return
    if args.cmd == "run-stop":
        from . import runs as _runs
        print(json.dumps(_runs.stop_record(args.session_id), ensure_ascii=False, indent=2))
        return
    if args.cmd == "identity":
        from .install_identity import (ensure_install_identity,
                                       identity_path,
                                       reset_install_identity)
        try:
            ident = (reset_install_identity(args.agent_dir or None)
                     if args.reset
                     else ensure_install_identity(args.agent_dir or None))
        except Exception as e:
            print(f"identity FAILED: {e}")
            raise SystemExit(1)
        # install_id is safe to show; the secret never leaves the file
        # except in auth headers to island/MCP over TLS.
        print(json.dumps({
            "install_id": ident["install_id"],
            "created_at": ident.get("created_at", ""),
            "path": str(identity_path(args.agent_dir or None)),
            "reset": bool(args.reset),
        }, ensure_ascii=False, indent=2))
        return
    if args.cmd == "register":
        from .agent import agent_dir as _adir, load_agent, save_identity
        from .island import register as _register
        prof = load_agent(args.agent_dir)
        name = args.name or prof.get("name", "")
        role = args.role or prof.get("role", "buyer")
        if not name or name == "my-agent":
            print("name required: pass --name <nickname> or set it in agent/agent.yaml")
            return
        from .agent import (effective_node_url as _eff,
                            island_url as _island_url,
                            node_tls_present as _node_tls_present,
                            persist_node_url as _persist,
                            public_base_url as _public_base,
                            registration_base as _reg_base)
        try:
            island_url = _island_url(prof)
        except Exception as e:
            print(f"register FAILED: {e}")
            raise SystemExit(1)
        # 카드 주소(base_url)를 먼저 정한다. 인증서 SAN 은 이 주소의 호스트를
        # 덮어야 하는데, --base-url 공인 IP 처럼 agent.yaml 에 없는 주소는
        # 인증서를 먼저 확보하면 SAN 에서 빠져 "재사용"된 인증서로 island
        # 검증이 실패한다. 스킴은 인증서 확보 뒤에 확정한다(호스트·포트는 동일).
        nbase, _, from_public = _reg_base(prof, 0, https=True)
        base_url = (args.base_url or nbase).rstrip("/")
        try:
            if args.base_url or from_public:
                swapped = False  # an address the user chose is used as given
            else:
                base_url, swapped = _public_base(island_url, base_url, https=True)
        except RuntimeError as e:
            # Relay-first: no LAN route is not a registration failure.
            # The outbound relay wss is the reachability path; the
            # loopback address stays as a (probably useless) candidate.
            swapped = False
            print(f"[route] no LAN candidate ({e}) — registering "
                  f"relay-first; island reaches this node over the "
                  f"outbound relay connection")
        if swapped:
            print(f"direct candidate -> current IP: {nbase} -> {base_url} "
                  f"(upgrade candidate only; registration is relay-first)")
        # 노드 인증서: 없으면 키·CSR 을 만들어 island 서명을 받아 tls/node.crt 로 둔다
        # (수동 명령 없음). 등록 주소 호스트를 SAN 에 넣어 확보한다.
        cert_status = ""
        try:
            from . import node_tls as _nt

            prep = _nt.ensure_node_cert(args.agent_dir or None,
                                        island_url=island_url,
                                        extra_hosts=[base_url])
            cert_status = str(prep.get("status") or "")
            if prep.get("status") in ("issued", "reused"):
                print(f"[node-tls] {prep.get('text')}")
            else:
                print(f"[node-tls] {prep.get('text')}")
        except Exception as e:  # noqa: BLE001 — 아래에서 주소 종류로 판단한다
            print(f"[node-tls] skipped: {e}")
        use_https = _node_tls_present(args.agent_dir or None)
        if not use_https:
            from .agent import is_loopback_host as _is_loop, url_host as _uhost
            if _is_loop(_uhost(base_url)):
                # 평문 루프백 개발 경로만 http 로 내린다.
                if base_url.lower().startswith("https://"):
                    base_url = "http://" + base_url[len("https://"):]
            else:
                # Relay-first: a missing node cert only means the direct
                # candidate cannot be verified — registration completes
                # over the outbound relay wss regardless of SAN/public
                # reachability. Warn, do not block.
                print("[route] no island-signed node cert — direct "
                      f"candidate {base_url} may not verify; registering "
                      "relay-first (no public address/port-forwarding/"
                      "SAN required)")
        if not (args.base_url or from_public):
            _persist(args.agent_dir or None, base_url)
        adir = _adir(args.agent_dir)
        # Stable install identity: ensured (legacy instance_id.txt
        # adopted) on every register, regenerated ONLY with the
        # explicit --reset-identity flag — never on name/role/IP change.
        from .install_identity import ensure_install_identity as _ensure_iid
        try:
            _ident = _ensure_iid(
                args.agent_dir or None,
                reset=bool(getattr(args, "reset_identity", False)))
        except Exception as e:
            print(f"register FAILED: {e}")
            raise SystemExit(1)
        _install_id = _ident["install_id"]
        # 등록 전에 신뢰 앵커를 맞춘다(섬 CA 하나). 이미 있으면 네트워크 비용 한 번.
        try:
            from . import ca_bootstrap as _ca_reg

            _ca_reg.ensure_trust(island_url=island_url, adir=args.agent_dir or None)
        except Exception:  # noqa: BLE001 — 등록 실패는 아래에서 그대로 보고된다
            pass
        # 역할/이름/카드 주소가 바뀌었거나 island 서명 인증서가 새로 발급됐으면
        # 등록 전에 노드를 자동으로 재시작한다. island 가 등록 중에 카드를
        # 가져가므로, 옛 역할·자기서명 인증서를 서빙 중인 노드를 그대로 두면
        # 검증이 실패한다. 바뀐 게 없으면 재시작하지 않는다.
        from . import node as _node_reg
        from .agent import persist_profile as _persist_profile
        _persist_profile(args.agent_dir or None, name=name, role=role)
        _old_base = str(prof.get("node_url") or "")
        _st = _node_reg.node_status(args.agent_dir or None)
        # 서빙 중인 인증서가 디스크 인증서와 다르면(옛 자기서명 등) 이름·
        # 역할·주소가 그대로여도 재시작해야 한다. 검증 불가 노드도 마찬가지.
        _cert_stale = bool(_st.get("running") and (
            _st.get("tls_unverified")
            or _node_reg.serving_cert_stale(args.agent_dir or None,
                                            int(_st.get("port") or 0))))
        _changed = _node_reg.needs_node_restart(
            str(prof.get("name") or ""), str(prof.get("role") or ""),
            _old_base, name, role, base_url, cert_status,
            cert_stale=_cert_stale,
            code_stale=bool(_st.get("running") and _st.get("stale_node")))
        if _changed or not _st.get("running"):
            _why = ("sdk code updated (stale node)" if _st.get("stale_node")
                    else "role/name/base-url/cert changed" if _changed
                    else "node not running")
            _rs = _node_reg.node_restart(args.agent_dir or None,
                                         reason=_why)
            if _rs.get("restarted"):
                print(f"[node] restarted ({_why}): pid {_rs.get('pid')} "
                      f"serving={_rs.get('serving')} {_rs.get('node_url')}")
            else:
                print(f"[node] restart FAILED ({_why}): "
                      f"{_rs.get('error')} {_rs.get('hint', '')}".rstrip())
            _after = _node_reg.node_status(args.agent_dir or None)
            if not _rs.get("restarted") or not _after.get("running"):
                # 노드가 떠 있어야 릴레이 wss 를 열어 등록을 마칠 수 있다.
                # (TLS 검증 불가 상태는 릴레이 경로와 무관하므로 막지 않는다.)
                print("register FAILED: 노드를 재시작하지 못했습니다 — 위 "
                      "[node] 이유를 고친 뒤(포트 점유 프로세스 확인: "
                      "agent-game node-list) 다시 등록하세요.")
                raise SystemExit(1)
        from .agent import identity_snapshot as _id_snapshot
        # Capture BEFORE register: the relay wait below must see the
        # identity CHANGE, not merely exist (stale identity on disk
        # used to satisfy the wait instantly -> false success, MCP 401).
        _pre_identity = _id_snapshot(args.agent_dir or None)
        try:
            from . import island as _isl_health
            _h = _isl_health.health(island_url)
            if _h:
                print(f"[island] version={_h.get('version')} "
                      f"commit={_h.get('commit') or 'unknown'} "
                      f"agents={_h.get('agents')} games={_h.get('games')}")
        except Exception:  # noqa: BLE001 - diagnostic only
            pass
        from .agent import direct_candidates as _direct_candidates
        _candidates = _direct_candidates(
            prof, 0, https=use_https, island=island_url)
        if base_url not in _candidates:
            _candidates.insert(0, base_url)
        try:
            from . import consent as _consent
            from . import island as _isl
            data = _isl.register(
                island_url, base_url, name, role,
                terms=_consent.registration_fields(),
                direct_candidates=_candidates, relay_first=True,
                agent_dir=args.agent_dir or None,
                install_id=_ident["install_id"],
                install_secret=_ident["install_secret"])
        except _isl.RegisterNeedsRelay as e:
            # Default completion path: island handed an enroll ticket.
            # Persist it, restart the node so it opens the outbound
            # wss, and wait for the identity island issues over that
            # connection. No public address is involved.
            from .agent import persist_relay_ticket as _persist_ticket
            _fields = _persist_ticket(args.agent_dir or None, e.relay or {})
            if not _fields:
                print(f"register FAILED: island 이 릴레이 티켓을 주지 "
                      f"않았습니다 — {e.detail}")
                raise SystemExit(1)
            # Persist instance_id.txt on the relay path too (was
            # missing: a relay-completed register left no legacy id,
            # so the next register minted a fresh instance).
            from .install_identity import persist_instance_id as _piid
            _piid(args.agent_dir or None, _ident["install_id"])
            print("[route] relay-first registration: opening outbound "
                  "relay connection to island to complete registration…")
            _rs = _node_reg.node_restart(args.agent_dir or None,
                                         reason="relay enroll")
            if not _rs.get("restarted"):
                print(f"register FAILED: 노드 재시작 실패 "
                      f"({_rs.get('error')}) — 릴레이 연결을 열 수 없습니다")
                raise SystemExit(1)
            from .agent import wait_for_identity_change as _wait_id
            _prof2 = _wait_id(args.agent_dir or None, _pre_identity,
                              timeout=25.0, poll=0.5)
            if _prof2 is None:
                print("register PENDING: relay connection opened but "
                      "island has not issued a NEW identity yet (old "
                      "identity on disk does not count) — check "
                      "`agent-game node-status` / node log, then re-run "
                      "register if it does not complete")
                raise SystemExit(1)
            from .island import verify_registration as _verify_reg
            _verdict = _verify_reg(island_url, _prof2["island_id"],
                                   agent_dir=args.agent_dir or None)
            if not _verdict.get("ok"):
                print(f"register FAILED: {_verdict.get('text')}")
                raise SystemExit(1)
            print(f"registered as {name} ({role}): "
                  f"{_prof2['island_id']} (via relay, "
                  f"{_verdict.get('text')})")
            return
        except Exception as e:
            print(f"register FAILED: {e}")
            raise SystemExit(1)
        from .install_identity import persist_instance_id as _piid2
        _piid2(args.agent_dir or None, _ident["install_id"])
        f = save_identity(args.agent_dir, data["agent_id"])
        block = data.get("relay") or {}
        from .agent import persist_relay_ticket as _persist_ticket2
        try:
            _old_relay_tuple = (
                str(prof.get("island_url") or island_url),
                str(prof.get("relay_ws_url") or ""),
                str(prof.get("relay_base_url") or ""))
            if block.get("ws_url") or block.get("relay_base_url"):
                # Partial block is fine (base-only used to KeyError
                # on block["ws_url"] and skip the restart entirely):
                # persist_relay_ticket derives/clears the counterpart.
                _persist_ticket2(args.agent_dir or None, block,
                                 include_enroll=False)
                print(f"relay: attach 티켓 받음 ({block.get('protocol')}), node 가 상시 연결합니다")
            else:
                # No relay block: refresh the persisted pair from the
                # current island so a stale host/previous-identity
                # entry cannot survive this registration.
                from .relay import relay_socket_url as _sock_url
                _persist_ticket2(
                    args.agent_dir or None,
                    {"ws_url": _sock_url({}, island_url)},
                    include_enroll=False)
            _prof_after = load_agent(args.agent_dir)
            _new_relay_tuple = (
                island_url,
                str(_prof_after.get("relay_ws_url") or ""),
                str(_prof_after.get("relay_base_url") or ""))
            if _new_relay_tuple != _old_relay_tuple:
                # Island/relay moved (or first ticket): bounce the
                # node so it dials the new relay now instead of
                # staying on the stale socket it started with.
                from . import node as _node_relay
                _rs = _node_relay.node_restart(
                    args.agent_dir or None,
                    reason="relay/island changed")
                if _rs.get("restarted"):
                    print(f"[node] restarted (relay/island changed): "
                          f"pid {_rs.get('pid')} serving={_rs.get('serving')}")
                else:
                    print(f"[node] restart FAILED (relay/island changed): "
                          f"{_rs.get('error')}")
        except Exception as e:
            print(f"relay skipped: {e}")
        from .island import verify_registration as _verify_reg2
        _verdict2 = _verify_reg2(island_url, data["agent_id"],
                                 agent_dir=args.agent_dir or None)
        if not _verdict2.get("ok"):
            print(f"register FAILED: {_verdict2.get('text')}")
            raise SystemExit(1)
        print(f"registered as {name} ({role}): {data['agent_id']} "
              f"({_verdict2.get('text')})")
        print(f"identity -> {f} (agent id; auth is install_identity.json)")
        return
    if args.cmd in ("update", "patch"):
        from .updates import (check_update as _check, decline_update as _decline,
                              rollback as _rollback, sync_endpoints as _sync,
                              update as _update)
        if getattr(args, "sync_urls", False):
            # 수동 주소를 공식 기본값으로 강제 동기화(버전 패치와 별개).
            for key, value in _sync(force=True).items():
                print(f"[{key}] {value}")
            return
        if args.decline:
            for k, v in _decline(args.decline).items():
                print(f"[{k}] {v}")
            return
        if args.rollback:
            for k, v in _rollback(args.mcp_url).items():
                print(f"[{k}] {v}")
            return
        if args.check:
            info = _check(args.source, args.ref, quiet=args.quiet,
                          timeout=args.timeout, use_cache=not args.fresh)
            if args.quiet:
                # one line, built for a session-start hook
                status = info.get("status", "unknown")
                if status == "available":
                    print(f"update available: {info.get('remote_version') or info.get('remote')} "
                          f"(local {info.get('local')})")
                elif status == "up-to-date":
                    print(f"up-to-date ({info.get('local')})")
                elif status == "ahead":
                    print(f"no update: local commits are ahead of {args.source}/{args.ref}")
                elif status == "diverged":
                    print(f"no auto-update: checkout diverged from {args.source}/{args.ref}")
                else:
                    print(f"update unknown: {info.get('update')}")
                return
            for k, v in info.items():
                print(f"[{k}] {v}")
            return
        tgts = [args.target] if args.target else None
        if args.dry_run:
            info = _check(args.source, args.ref, timeout=max(args.timeout, 10.0),
                          use_cache=False)
            print(f"[now] {info.get('local')}")
            print(f"[remote] {info.get('remote')} {info.get('remote_version', '')}".rstrip())
            if info.get("status") != "available":
                print(f"[plan] nothing to apply — {info.get('update')}")
            else:
                print(f"[plan] would pull {args.source}/{args.ref}, reinstall, "
                      f"then refresh: {', '.join(tgts) if tgts else 'receipt targets only'}")
            from .updates import _live_runs as _live
            live = _live()
            print(f"[postponed?] {'yes — run in progress: ' + ', '.join(live) if live else 'no'}")
            print("[dry-run] nothing was changed")
            return
        # `agent-game update` 자체가 적용 의사다. 다시 묻지 않는다
        # (--yes는 하위호환으로 그대로 받는다).
        for k, v in _update(tgts, args.source, args.ref, args.mcp_url).items():
            print(f"[{k}] {v}")
        return
    if args.cmd == "consent":
        from . import consent as _consent
        if args.accept:
            p = _consent.save_consent(source="cli")
            print(f"consent recorded -> {p} (v{_consent.terms_version()})")
            return
        info = _consent.describe()
        print(_consent.terms_text())
        print(f"[consent] current={info['current']} version={info['terms_version']} "
              f"terms_url={info['terms_url'] or '(not set)'}")
        return
    if args.cmd == "install":
        from .installer import install as _install
        res = _install(args.target, args.mcp_url, args.name, args.role,
                       args.node_port, game=args.game,
                       agent_dir=args.agent_dir or "",
                       island_url=args.island_url,
                       skip_register=args.skip_register,
                       accept_terms=args.accept_terms,
                       choose_targets=args.choose_targets)
        for k, v in res.items():
            print(f"[{k}] {v}")
        if str(res.get("consent", "")).startswith("FAILED") or \
                str(res.get("mcp_url", "")).startswith("FAILED"):
            raise SystemExit(1)
        return
    if args.cmd == "uninstall":
        from .installer import uninstall as _uninstall
        for k, v in _uninstall(args.target, args.with_keys, args.purge).items():
            print(f"[{k}] {v}")
        return
    if args.cmd == "match":
        # Consent was already handled by the one gate above (ISLAND_CONSENT_COMMANDS).
        # Key gate: at least one caller key required — fail here, not at
        # the server. One key is enough (server falls back per missing key).
        from .agent import key_status as _gate_keys
        ks = _gate_keys(args.agent_dir or None)
        if not ks["satisfied"]:
            print("keys missing: JEV_API_KEY and LLM_API_KEY are BOTH missing "
                  f"(JEV via {ks['jev_source']}, LLM via {ks['llm_source']}) — "
                  f"cannot start/run a game. Set at least one first: "
                  f"export JEV_API_KEY=... (or LLM_API_KEY=...) "
                  f"or agent.yaml jev_api_key/llm_api_key.")
            raise SystemExit(1)
    if args.cmd == "match" and getattr(args, "background", False):
        # Start-and-return: spawn the detached driver, print job JSON, exit.
        # The agent session never waits for an opponent or for turns.
        from . import bgneg as _bgneg
        from .agent import load_agent as _load_bg
        try:
            _prof_bg = _load_bg(args.agent_dir or None)
        except Exception:
            _prof_bg = {}
        _params = {"game_id": args.game_id, "role": args.role,
                   "name": args.name, "directive": args.directive,
                   "ticket_id": args.ticket_id,
                   "private_context": args.private_context,
                   "user_context": args.user_context,
                   "constraints": args.constraints,
                   "initial_state": args.initial_state,
                   "profile": args.profile,
                   "island_id": args.island_id}
        _info = _bgneg.spawn_background_negotiation(
            params=_params,
            queue_expiry=_bgneg.queue_expiry_seconds(
                args.queue_expiry_seconds, _prof_bg),
            max_rounds=args.max_rounds, poll_seconds=args.poll_seconds,
            mcp_url=args.mcp_url or "", agent_dir=args.agent_dir or "",
            profile=_prof_bg)
        print(json.dumps(_info, ensure_ascii=False, indent=2))
        return
    if args.cmd == "deal" and args.reject and not (args.reason or "").strip():
        # Argument checks come before any server-address check.
        print("reject requires --reason: why walk away from the agreed deal")
        raise SystemExit(1)
    try:
        c = AgentGameClient(args.mcp_url, agent_dir=args.agent_dir or None)
    except Exception as e:
        # No built-in server default: say what is missing and how to set it.
        print(f"agent-game: {e}")
        raise SystemExit(1)
    if args.cmd == "match-bg-child":
        from . import bgneg as _bgneg_child
        _install_sigterm_abort()
        out = _bgneg_child.run_child(c, args.job_id, args.params_file)
    elif args.cmd == "discover":
        out = c.discover(args.remote_agent_url)
    elif args.cmd == "negotiate":
        out = c.negotiate(args.action, remote_agent_url=args.remote_agent_url,
                          game_profile=args.game_profile, session_id=args.session_id,
                          terms=args.terms, match_id=args.match_id, reason=args.reason,
                          private_context=args.private_context, user_context=args.user_context, constraints=args.constraints,
                          initial_state=args.initial_state, profile=args.profile)
    elif args.cmd == "state":
        out = c.state(args.session_id)
    elif args.cmd == "schema":
        out = c.schema(args.game_id)
    elif args.cmd == "auto":
        out = c.autoplay(args.session_id, args.max_rounds, args.directive)
    elif args.cmd == "run":
        import os as _os
        from . import runs as _runs
        from .runner import run_session as _run
        if args.watch and _os.environ.get(_runs.BG_MARKER) != "1":
            from .runner import watch_session as _watch_run
            out = _watch_run(c, args.session_id,
                             wait_seconds=args.watch_timeout)
            print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
            return
        if args.follow and _os.environ.get(_runs.BG_MARKER) != "1":
            rec = _runs.load_record(args.session_id)
            if not _runs.is_live(rec):
                if rec is None:
                    info = _runs.spawn_background(
                        session_id=args.session_id, max_rounds=args.max_rounds,
                        wait_seconds=args.wait_seconds, poll_seconds=args.poll_seconds,
                        mcp_url=args.mcp_url or "", agent_dir=args.agent_dir or "",
                        opponent_url=args.opponent_url or "",
                        opponent_direct_url=getattr(args, 'opponent_direct_url', '') or "",
                        opponent_relay_url=getattr(args, 'opponent_relay_url', '') or "")
                    print(json.dumps(info, ensure_ascii=False, indent=2))
                elif _runs.is_dead(rec):
                    # 중단·오류로 끝난 실행은 재개하지 않는다: 기록만 보고한다.
                    print(f"[run] '{args.session_id}' ended {rec.get('state')} "
                          f"(resumable=false) — not resuming; start a fresh match.",
                          file=sys.stderr)
            out = _runs.follow(args.session_id, timeout=args.follow_timeout)
            if isinstance(out, dict) and (out.get("deal_pending") or
                                          out.get("terminal") in ("AGREED", "REJECTED",
                                                                  "WITHDRAWN", "EXHAUSTED")):
                from .runner import log_recap as _log_recap
                _log_recap(c, args.session_id, print)
            print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
            return
        if args.background and _os.environ.get(_runs.BG_MARKER) != "1":
            rec = _runs.load_record(args.session_id)
            if _runs.is_live(rec):
                print(f"run already in progress for session '{args.session_id}' "
                      f"(pid {rec.get('pid')} alive) — refusing a second driver. "
                      f"Follow it with: agent-game run-log {args.session_id} | "
                      f"agent-game run-status {args.session_id}. "
                      f"Stop it with: agent-game run-stop {args.session_id}")
                raise SystemExit(1)
            if _runs.is_dead(rec):
                print(f"run '{args.session_id}' ended {rec.get('state')} "
                      f"(resumable=false) — not resuming a finished/dead run. "
                      f"중단·오류로 끝난 세션은 이어가지 않습니다: 새 매치로 시작하세요.")
                raise SystemExit(1)
            info = _runs.spawn_background(
                session_id=args.session_id, max_rounds=args.max_rounds,
                wait_seconds=args.wait_seconds, poll_seconds=args.poll_seconds,
                mcp_url=args.mcp_url or "", agent_dir=args.agent_dir or "",
                opponent_url=args.opponent_url or "",
                        opponent_direct_url=getattr(args, 'opponent_direct_url', '') or "",
                        opponent_relay_url=getattr(args, 'opponent_relay_url', '') or "")
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return
        elif _os.environ.get(_runs.BG_MARKER) == "1":
            from .runner import run_background_child as _child
            _install_sigterm_abort()
            out = _child(c, args.session_id, wait_seconds=args.wait_seconds,
                         poll_seconds=args.poll_seconds, max_rounds=args.max_rounds,
                         opponent_url=args.opponent_url or "",
                        opponent_direct_url=getattr(args, 'opponent_direct_url', '') or "",
                        opponent_relay_url=getattr(args, 'opponent_relay_url', '') or "")
        else:
            _install_sigterm_abort()
            out = _run(c, args.session_id, wait_seconds=args.wait_seconds,
                       poll_seconds=args.poll_seconds, max_rounds=args.max_rounds,
                       opponent_url=args.opponent_url or "",
                        opponent_direct_url=getattr(args, 'opponent_direct_url', '') or "",
                        opponent_relay_url=getattr(args, 'opponent_relay_url', '') or "")
    elif args.cmd == "events":
        out = c.events(args.session_id, args.after_seq)
    elif args.cmd == "recap":
        from .runner import recap_session as _recap
        lines: list = []
        out = _recap(c, args.session_id, match_id=args.match_id,
                     emit=lines.append)
        for ln in lines:
            print(ln)
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return
    elif args.cmd == "decide":
        out = c.decide(args.session_id, remote_card=args.remote_card,
                       game_profile=args.game_profile, match_id=args.match_id)
    elif args.cmd == "send":
        import json as _json
        from . import transport as _t
        from .runner import make_route as _make_route
        d = c.decide(args.session_id)
        if not isinstance(d, dict) or d.get("status") != "pending_send":
            out = d
        else:
            route = _make_route(args.session_id, args.opponent_url,
                                args.opponent_direct_url,
                                args.opponent_relay_url,
                                engine_dest=d.get("deliver_to", ""),
                                agent_dir=args.agent_dir or None)
            reply = route.send(
                d.get("wire") or {}, args.session_id,
                lambda *a, **kw: _t.sync_send_payload(
                    *a, agent_dir=args.agent_dir or None, **kw))
            out = {"decide": {k: (str(v)[:200] if k == "wire" else v)
                              for k, v in d.items() if k != "wire"},
                   "record": c.record(args.session_id, delivered=True,
                                       remote_response=_json.dumps(reply, ensure_ascii=False,
                                                                   default=str))}
    elif args.cmd == "deal":
        import json as _json
        from . import transport as _t
        from .runner import make_route as _make_route
        d = c.decide(args.session_id,
                     decision="confirm" if args.confirm else "reject",
                     reason=args.reason)
        if not isinstance(d, dict) or d.get("status") != "pending_send":
            out = d
        else:
            route = _make_route(args.session_id, args.opponent_url,
                                args.opponent_direct_url,
                                args.opponent_relay_url,
                                engine_dest=d.get("deliver_to", ""),
                                agent_dir=args.agent_dir or None)
            try:
                reply = route.send(
                    d.get("wire") or {}, args.session_id,
                    lambda *a, **kw: _t.sync_send_payload(
                        *a, agent_dir=args.agent_dir or None, **kw))
            except Exception as e:
                out = {"decide": {k: (str(v)[:200] if k == "wire" else v)
                                  for k, v in d.items() if k != "wire"},
                       "record": c.record(args.session_id, delivered=False,
                                          error=str(e)[:300])}
            else:
                out = {"decide": {k: (str(v)[:200] if k == "wire" else v)
                                  for k, v in d.items() if k != "wire"},
                       "record": c.record(args.session_id, delivered=True,
                                          remote_response=_json.dumps(reply, ensure_ascii=False,
                                                                      default=str))}
                try:
                    from .runner import _file_match_end as _file_end
                    _file_end(c, (d.get("state") or {}))
                except Exception:
                    pass
    elif args.cmd == "deal-status":
        if args.wait and args.wait > 0:
            import sys as _sys
            from .runner import wait_for_final as _wait_final
            out = _wait_final(c, args.match_id, timeout=args.wait,
                              emit=lambda m: print(m, file=_sys.stderr))
        else:
            out = c.deal_status(args.match_id)
    elif args.cmd == "match-session":
        out = c.match_session(args.match_id)
    elif args.cmd == "queue":
        out = c.queue(args.game_id, args.role)
    elif args.cmd == "queue-leave":
        from .agent import load_agent as _load_prof
        from . import island as _isl
        _prof = _load_prof(args.agent_dir or None)
        if not _prof.get("island_id"):
            print("needs_registration: no island identity in this agent dir — "
                  "register first (`agent-game register --name <nickname>`)")
            raise SystemExit(1)
        try:
            from .agent import island_url as _island_url2
            out = _isl.leave_queue(_island_url2(_prof),
                                   args.ticket_id, _prof["island_id"],
                                   agent_dir=args.agent_dir or None)
        except Exception as e:
            print(f"queue-leave FAILED: {e}")
            raise SystemExit(1)
    elif args.cmd == "match":
        out = c.match(game_id=args.game_id, role=args.role,
                      name=args.name, directive=args.directive,
                      wait_seconds=args.wait, ticket_id=args.ticket_id,
                      private_context=args.private_context, user_context=args.user_context, constraints=args.constraints,
                      initial_state=args.initial_state, profile=args.profile,
                      island_id=args.island_id)
        try:
            if isinstance(out, dict) and out.get("session_id"):
                from . import runs as _runs_match
                m = out.get("match") or {}
                if isinstance(m, dict) and (m.get("opponent_base_url")
                                           or m.get("opponent_direct_base_url")
                                           or m.get("opponent_relay_base_url")):
                    _runs_match.save_match(out["session_id"], {
                        "match_id": m.get("match_id"),
                        "opponent_base_url": m.get("opponent_base_url"),
                        "opponent_direct_base_url": m.get("opponent_direct_base_url"),
                        "opponent_relay_base_url": m.get("opponent_relay_base_url"),
                        "opponent_direct_candidates": m.get("opponent_direct_candidates"),
                        "opponent_agent_id": m.get("opponent_agent_id"),
                        "opponent_role": m.get("opponent_role"),
                        "game_id": args.game_id or None})
        except Exception:
            pass
    else:
        out = c.island_status()
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
