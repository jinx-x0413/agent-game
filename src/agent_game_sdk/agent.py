"""User-owned agent profile: private information lives with the user.

Layout of an agent dir (created by `agent-game init`):

  agent.yaml       name/role/game/mcp_url/island_url (+ optional user_id)
  private.md       subjective preferences ONLY -> private_context (never to
                   opponent). Role and numeric conditions belong to agent.yaml
                   `role` and constraints.json/initial_state.json: the engine
                   trusts `role` alone and ignores role/number text here.
  constraints.json hard rules merged over game defaults
  initial_state.json opening terms (keys must match terms_schema)
  profile.json     optional custom game definition (absent by default)
  identity.json    island agent_id/secret — filled after first duel_match.
                   This file IS you on island. Back it up.
  install_identity.json
                   stable install identity (install_id/install_secret,
                   0600) — created once at install, never regenerated on
                   update/name/role/IP change; explicit reset only
                   (`agent-game identity --reset`). See install_identity.py.
  instance_id.txt  legacy mirror of install_id, kept in sync on all paths.

Nothing here is ever uploaded except what the protocols require:
private_context/constraints/initial_state go to the engine per call,
agent_id/secret authenticate island calls. The MCP server keeps no
authoritative copy (overlays server-side are rebuildable cache).
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parent / "agent_template"
DEFAULT_DIR = Path.home() / ".config" / "agent-game-sdk" / "agent"


class MissingServerConfig(RuntimeError):
    """A server address was never configured.

    There is deliberately no built-in 127.0.0.1 fallback: the value the
    installer received (install --mcp-url / --island-url) is the single
    source, so a fresh clone cannot silently talk to some other machine's
    loopback or to a server that was never set up.
    """


def mcp_url(prof: dict | None = None) -> str:
    """MCP 주소: env `AGENT_GAME_MCP_URL` > agent.yaml `mcp_url` > **SDK 내장 공식 기본값**.

    사용자가 agent.yaml 을 직접 고치면 그 주소를 그대로 쓴다(막지 않는다).
    비어 있으면 `endpoints.py` 의 공식 기본값으로 떨어진다.
    단, run_mode=dev 에서는 로컬 game-mcp 주소가 위 전부보다 우선해
    강제 적용된다(낡은 배포 주소 방지; endpoints.py 참고).
    """
    from . import endpoints as _endpoints

    if _endpoints.dev_mode():
        return _endpoints.DEV_MCP_URL
    url = (os.getenv("AGENT_GAME_MCP_URL", "") or "").strip()
    if not url:
        url = str((prof or {}).get("mcp_url") or "").strip()
    if not url:
        url = _endpoints.official("mcp")
    return url.rstrip("/")


def island_url(prof: dict | None = None) -> str:
    """island 주소: agent.yaml `island_url` > **SDK 내장 공식 기본값**.

    사용자가 파일에서 고친 주소는 그대로 쓴다. 비어 있을 때만 내장값을 쓴다.
    (ISLAND_URL env 는 의도적으로 쓰지 않는다 — 섞이면 불일치가 생긴다.)
    단, run_mode=dev 에서는 로컬 island 주소가 강제 적용된다.
    """
    from . import endpoints as _endpoints

    if _endpoints.dev_mode():
        return _endpoints.DEV_ISLAND_URL
    url = str((prof or {}).get("island_url") or "").strip()
    if not url:
        url = _endpoints.official("island")
    return url.rstrip("/")


def agent_dir(path: str | Path | None = None) -> Path:
    """THE agent dir, always absolute.

    A relative --agent-dir / $AGENT_GAME_AGENT_DIR used to resolve
    against each process's cwd, so register, the node subprocess, and
    the MCP client could each see a DIFFERENT dir — minting a second
    install_identity.json (new install_secret island never bound) and
    writing identity.json where the MCP profile never reads it (the
    register-succeeds-but-401 regression). Resolve once, here, and
    every caller (incl. subprocess spawns, which pass this absolute
    path) agrees on one dir.
    """
    raw = str(path or "").strip() or os.getenv(
        "AGENT_GAME_AGENT_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return DEFAULT_DIR.resolve()


def is_loopback_host(host: str) -> bool:
    """True for localhost/127.x/::1 (not reachable from other machines)."""
    h = (host or "").strip().lower().rstrip(".")
    if h in ("localhost", "::1", "[::1]"):
        return True
    if h.startswith("127."):
        return True
    if h.startswith("[") and h.endswith("]"):
        inner = h[1:-1]
        if inner == "::1":
            return True
    return False


def url_host(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        return urlsplit((url or "").strip()).hostname or ""
    except Exception:
        return ""


def url_port(url: str, default: int = 80) -> int:
    from urllib.parse import urlsplit

    try:
        return urlsplit((url or "").strip()).port or default
    except Exception:
        return default


def lan_ip_for(remote_host: str, remote_port: int = 80) -> str | None:
    """Local IP this machine would use to reach remote_host.

    UDP connect sends no packets; it only selects the route interface.
    Returns None when no non-loopback source address can be determined.
    """
    import socket

    try:
        infos = socket.getaddrinfo(remote_host, remote_port,
                                   type=socket.SOCK_DGRAM)
    except OSError:
        return None
    for fam, st, proto, _canon, sockaddr in infos:
        s = None
        try:
            s = socket.socket(fam, st, proto)
            s.connect(sockaddr)
            ip = s.getsockname()[0]
            if ip and not is_loopback_host(str(ip)):
                return str(ip)
        except OSError:
            continue
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    return None


def public_host_for(url: str, mcp_url: str = "") -> str:
    """Display host for a URL the engine stamped with loopback.

    The engine writes its own self-view (127.0.0.1) into sender/watch URLs,
    which no other PC can open. When we know the MCP's LAN base (profile
    mcp_url), swap the loopback host so links work cross-PC. Server binds
    0.0.0.0, so the swapped URL stays valid locally too. Pure display aid —
    never used for auth or routing decisions.
    """
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit((url or "").strip())
    except Exception:
        return url
    if not parts.hostname or not is_loopback_host(parts.hostname):
        return url
    try:
        mhost = urlsplit((mcp_url or "").strip()).hostname or ""
    except Exception:
        mhost = ""
    if not mhost or is_loopback_host(mhost):
        return url
    netloc = mhost
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query,
                       parts.fragment))


def normalize_a2a_base(url: str) -> str:
    """A2A peer base in the form transport.create_client expects.

    Accepts the match's opponent_base_url as-is; a trailing /a2a (card
    interface URL form) is stripped because the transport appends paths.
    """
    u = (url or "").strip().rstrip("/")
    if u.lower().endswith("/a2a"):
        u = u[:-len("/a2a")].rstrip("/")
    return u


def with_lan_host(url: str, lan_ip: str) -> str:
    """Replace only the host part of url, preserving port/path and brackets."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit((url or "").strip())
    host = parts.hostname or ""
    if not host:
        return url
    if ":" in lan_ip and not lan_ip.startswith("["):
        lan_ip = f"[{lan_ip}]"
    netloc = lan_ip
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    if parts.username:
        auth = parts.username
        if parts.password:
            auth = f"{auth}:{parts.password}"
        netloc = f"{auth}@{netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query,
                       parts.fragment))



def is_private_lan_host(host: str) -> bool:
    """True for RFC1918 / link-local IP literals (a LAN address that can go
    stale when the machine changes network). Domains and public IPs are
    user-chosen addresses and are never rewritten."""
    import ipaddress

    h = (host or "").strip().strip("[]")
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    # Explicit RFC1918 + link-local only: ip.is_private also covers
    # documentation/CGNAT ranges that are not LAN addresses to rewrite.
    nets = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
            "169.254.0.0/16", "fe80::/10", "fc00::/7")
    return any(ip in ipaddress.ip_network(n) for n in nets
               if ip.version == ipaddress.ip_network(n).version)


def current_node_url(island_url: str, base_url: str, *,
                     https: bool = False) -> tuple[str, bool]:
    """Refresh a loopback/private-LAN node_url to THIS machine's current IP.

    Registration persists the LAN-swapped URL in agent.yaml, so on the next
    network (new DHCP lease, another Wi-Fi) the stored private IP is stale.
    The old code only swapped loopback hosts, so a stale private IP was
    re-registered verbatim and island/peers probed a dead address. Now:
    loopback OR private-LAN host + remote island -> re-detect the current
    LAN IP (the interface routing to island) at register/node-start time.
    Public IPs and domains are left exactly as the user set them.
    Returns (url, changed). Raises RuntimeError only when the host is
    loopback and no LAN IP can be found (existing recipe); a stale private
    IP with no detectable replacement is returned unchanged (relay-first
    registration does not depend on it).
    """
    ihost = url_host(island_url)
    bhost = url_host(base_url)
    if not ihost or is_loopback_host(ihost):
        return (as_https(base_url) if https else base_url), False
    if not (is_loopback_host(bhost) or is_private_lan_host(bhost)):
        return (as_https(base_url) if https else base_url), False
    lan = lan_ip_for(ihost, url_port(island_url))
    if not lan:
        if is_private_lan_host(bhost):
            return (as_https(base_url) if https else base_url), False
        raise RuntimeError(
            "cannot determine a LAN-reachable address for your node: "
            f"island is at {island_url} but your card URL is loopback "
            f"({base_url}). Island would verify the wrong machine. "
            "If you are inside WSL2/Docker (NAT), first expose your node "
            "port to the LAN, e.g. Windows admin PowerShell: "
            "netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 "
            "listenport=<port> connectaddress=<wsl-ip> connectport=<port> "
            "(+ firewall inbound allow), then re-run register with "
            "--base-url http://<your-lan-ip>:<port>."
        )
    if lan == bhost:
        return (as_https(base_url) if https else base_url), False
    swapped = with_lan_host(base_url, lan)
    return (as_https(swapped) if https else swapped), True


def public_base_url(island_url: str, base_url: str, *, https: bool = False) -> tuple[str, bool]:
    """Make the registered card URL reachable from island.

    Kept name for existing callers; behaviour is current_node_url:
    loopback and stale private-LAN hosts are refreshed to this
    machine's current LAN IP, public/domain addresses verbatim.
    """
    return current_node_url(island_url, base_url, https=https)


def node_tls_present(agent_dir: str | None = None) -> bool:
    """노드가 TLS(island CA 가 서명한 `tls/node.crt`)로 뜰 수 있는 상태인가."""
    try:
        from . import node_tls

        return node_tls.cert_present(agent_dir)
    except Exception:
        return False


def as_https(url: str) -> str:
    """http:// → https:// (스킴만). 이미 https 면 그대로."""
    text = (url or "").strip()
    if text.lower().startswith("http://"):
        return "https://" + text[len("http://"):]
    return text


def effective_node_url(prof: dict, port: int = 0) -> tuple[str, int]:
    """Single source of truth for the LOCAL serving port.

    Precedence: explicit port arg > NODE_PORT env > node_url in agent.yaml > 413.
    Returns (base_url, port). The port is rewritten in the netloc only —
    a path suffix on node_url is never mistaken for a port.
    """
    from urllib.parse import urlsplit, urlunsplit

    p = port or int(os.getenv("NODE_PORT", "0") or 0)
    base = str(prof.get("node_url") or "http://127.0.0.1:413").rstrip("/")
    parts = urlsplit(base)
    if not p:
        try:
            p = parts.port or 413
        except ValueError:
            p = 413
        return base, p
    host = parts.hostname or "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{p}"
    if parts.username:
        auth = parts.username
        if parts.password:
            auth = f"{auth}:{parts.password}"
        netloc = f"{auth}@{netloc}"
    return urlunsplit((parts.scheme or "http", netloc, parts.path,
                       parts.query, parts.fragment)).rstrip("/"), p


def registration_base(prof: dict, port: int = 0, *, https: bool = False) -> tuple[str, int, bool]:
    """Direct candidate announced to island: public_base_url > local node_url.

    Relay-first registration does not depend on this address being
    reachable — island reaches the node over the outbound relay wss,
    and this is only a direct/LAN upgrade candidate. A public address
    (tunnel, public host) is used VERBATIM: never append the local
    node port to it (an https tunnel URL like https://x.ngrok-free.app
    already terminates on 443; `...:413` would be a different, dead
    address) and never rewrite its scheme. Returns (base, port,
    from_public); `https=True` only upgrades the LOCAL node_url form.
    """
    base, p = effective_node_url(prof, port)
    pub = str(prof.get("public_base_url") or "").strip().rstrip("/")
    if pub:
        return pub, p, True
    return (as_https(base) if https else base), p, False


def _norm_host(url: str) -> str:
    return url_host(url).strip().lower().rstrip(".")


def stale_relay_fields(prof: dict, island: str = "") -> list[str]:
    """Persisted relay URL keys whose host no longer matches island.

    The relay is served from the island host (same tunnel/proxy entry).
    When the tunnel moves (e.g. an ngrok host replaced by a
    trycloudflare host) island_url is synced to the new host, but a
    relay_ws_url / relay_base_url persisted at the old registration
    still points at the dead host. Those fields are stale and must be
    ignored/cleared — never dialed, never advertised on the card.
    """
    try:
        island_host = _norm_host(island or island_url(prof))
    except Exception:
        return []
    if not island_host:
        return []
    stale = []
    for key in ("relay_ws_url", "relay_base_url"):
        host = _norm_host(str((prof or {}).get(key) or ""))
        if host and host != island_host:
            stale.append(key)
    return stale


def _relay_base_from_ws(ws_url: str, agent_id: str) -> str:
    """…/relay/ws -> …/relay/<agent_id> (island path prefix preserved)."""
    if not agent_id:
        return ""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit((ws_url or "").strip())
    scheme = {"wss": "https", "ws": "http"}.get(
        (parts.scheme or "").lower(), "")
    if not scheme or not parts.netloc:
        return ""
    path = (parts.path or "").rstrip("/")
    if path.endswith("/relay/ws"):
        path = path[: -len("/ws")]
    elif path.endswith("/ws"):
        path = path[: -len("/ws")] + "/relay"
    elif not path.endswith("/relay"):
        path = path + "/relay"
    return urlunsplit((scheme, parts.netloc, f"{path}/{agent_id}", "", ""))


def _relay_ws_from_base(base_url: str) -> str:
    """…/relay/<agent_id> (or …/relay) -> …/relay/ws on the same host."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit((base_url or "").strip().rstrip("/"))
    scheme = {"https": "wss", "http": "ws"}.get(
        (parts.scheme or "").lower(), "")
    if not scheme or not parts.netloc:
        return ""
    path = (parts.path or "").rstrip("/")
    if "/relay/" in path:
        path = path[: path.rindex("/relay/")] + "/relay/ws"
    elif path.endswith("/relay"):
        path = path + "/ws"
    else:
        return ""
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def _relay_id_in_base(base_url: str) -> str:
    """Agent id segment of a …/relay/<id> base ('' when absent)."""
    from urllib.parse import urlsplit

    path = (urlsplit((base_url or "").strip()).path or "").rstrip("/")
    if "/relay/" not in path:
        return ""
    return path.rsplit("/relay/", 1)[1].split("/", 1)[0]


def relay_base_url(prof: dict) -> str:
    """HTTP relay entry for THIS agent: island + /relay/<agent_id>.

    This is the default endpoint the card advertises and peers start
    on. Preference: an explicit relay_base_url island handed out at
    registration > derived from the relay wss URL (…/relay/ws ->
    …/relay/<id>, preserving any island path prefix) > island_url +
    /relay/<id>. Empty until the agent has an island identity.

    A persisted relay URL whose host does not match the current
    island host is STALE (the tunnel moved after it was persisted):
    it is ignored at every step so the card derives the entry from
    the current island instead of advertising the dead host. An
    explicit base naming a different agent_id (identity rotated
    since it was persisted) is stale the same way.
    """
    agent_id = str(prof.get("island_id") or "").strip()
    stale = set(stale_relay_fields(prof))
    explicit = str(prof.get("relay_base_url") or "").strip().rstrip("/")
    if explicit and "relay_base_url" not in stale:
        named = _relay_id_in_base(explicit)
        if not agent_id or not named or named == agent_id:
            return explicit
    if not agent_id:
        return ""
    ws = str(prof.get("relay_ws_url") or "").strip()
    if ws and "relay_ws_url" not in stale:
        derived = _relay_base_from_ws(ws, agent_id)
        if derived:
            return derived
    try:
        island = island_url(prof)
    except Exception:
        return ""
    return f"{island.rstrip('/')}/relay/{agent_id}" if island else ""


def direct_candidates(prof: dict, port: int = 0, *, https: bool = False,
                      island: str = "") -> list[str]:
    """Direct/LAN upgrade candidates for this node, best first.

    Public address (verbatim) > LAN-swapped node_url (when island is
    remote and the node binds loopback) > node_url as-is. These are
    candidates only: registration and the session start over relay
    whether or not any of them is reachable.
    """
    out: list[str] = []

    def _add(url: str) -> None:
        url = (url or "").strip().rstrip("/")
        if url and url not in out:
            out.append(url)

    base, _p, from_public = registration_base(prof, port, https=https)
    if island and not from_public:
        # Current IP first: a stored private IP may be from another
        # network. Detect now, at card/registration time, every time.
        try:
            current, _changed = current_node_url(island, base, https=https)
            _add(current)
        except Exception:
            pass  # no LAN route: relay is the path, candidates stay local
    _add(base)
    local, _ = effective_node_url(prof, port)
    _add(as_https(local) if https else local)
    return out


def persist_node_url(path: str | None, base_url: str) -> None:
    d = agent_dir(path)
    ay = d / "agent.yaml"
    if not ay.exists():
        return
    import yaml
    data = yaml.safe_load(ay.read_text(encoding="utf-8")) or {}
    if data.get("node_url") != base_url:
        data["node_url"] = base_url
        ay.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                      encoding="utf-8")


def persist_profile(path: str | None, name: str = "", role: str = "") -> None:
    """Remember the registered name/role in agent.yaml.

    The node card is personalized from agent.yaml, so a role switch that
    only lives in the register call would leave the serving node (and the
    next session) on the old role.
    """
    d = agent_dir(path)
    ay = d / "agent.yaml"
    if not ay.exists():
        return
    import yaml
    data = yaml.safe_load(ay.read_text(encoding="utf-8")) or {}
    changed = False
    for key, value in (("name", name), ("role", role)):
        if value and data.get(key) != value:
            data[key] = value
            changed = True
    if changed:
        ay.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                      encoding="utf-8")


def persist_relay_ws_url(path: str | None, ws_url: str) -> None:
    """Remember the relay socket island handed out (wss), for node startup.

    Goes through persist_relay_ticket so the relay_base_url
    counterpart is derived/cleared with it, never left stale.
    """
    if not (ws_url or "").strip():
        return
    persist_relay_ticket(path, {"ws_url": ws_url}, include_enroll=False)


def persist_relay_ticket(path: str | None, relay: dict | None,
                         *, include_enroll: bool = True) -> dict:
    """Remember everything island's relay block handed out.

    ws_url (outbound socket), relay_base_url (HTTP entry peers start
    on), and — during relay-first registration, before an identity
    exists — the one-shot enroll id/token the node presents when it
    opens the wss. That open connection is the reachability path that
    completes registration; no public address is involved.
    Returns the normalized fields that were present.

    Partial blocks never leave a stale counterpart behind: a ws-only
    ticket derives relay_base_url (when the agent id is known) or
    clears the persisted one; a base-only ticket derives the ws URL
    from it; an enroll-only ticket clears both persisted URLs so the
    socket derives from the current island_url. A block whose two
    URLs disagree on host keeps the ws side and re-derives/clears
    the base — the pair on disk always describes one relay.
    """
    block = relay if isinstance(relay, dict) else {}
    fields: dict[str, str] = {}
    clear: list[str] = []
    ws_url = str(block.get("ws_url") or "").strip()
    if ws_url:
        from . import tls as _tls
        fields["relay_ws_url"] = _tls.require_wss(ws_url)
    base = str(block.get("relay_base_url") or block.get("base_url")
               or block.get("http_url") or block.get("relay_url")
               or "").strip().rstrip("/")
    if base and "/relay/" not in base and not base.endswith("/relay"):
        base = ""  # not a relay entry; never persist it as one
    agent_id = str(block.get("agent_id") or block.get("id") or "").strip()
    if not agent_id:
        try:
            agent_id = str(load_agent(path).get("island_id") or "").strip()
        except Exception:
            agent_id = ""
    if base and _relay_id_in_base(base) and agent_id \
            and _relay_id_in_base(base) != agent_id:
        # Names a previous identity: keep only its host/prefix as a
        # hint for the ws URL; the base is re-derived with the
        # current id below instead of persisting the stale entry.
        hint_ws = _relay_ws_from_base(base)
        base = ""
        if hint_ws and not fields.get("relay_ws_url"):
            from . import tls as _tls
            fields["relay_ws_url"] = _tls.require_wss(hint_ws)
    if fields.get("relay_ws_url") and base \
            and _norm_host(fields["relay_ws_url"]) != _norm_host(base):
        base = ""  # pair disagrees: ws is the connection path, it wins
    if base:
        if base.endswith("/relay") and agent_id:
            base = f"{base}/{agent_id}"
        if "/relay/" in base:
            fields["relay_base_url"] = base
        else:
            # Bare …/relay with no id known: derive the socket from
            # it and clear any persisted base (it cannot be rebuilt
            # until an identity exists).
            hint_ws = _relay_ws_from_base(base)
            if hint_ws and not fields.get("relay_ws_url"):
                from . import tls as _tls
                fields["relay_ws_url"] = _tls.require_wss(hint_ws)
    if fields.get("relay_ws_url") and not fields.get("relay_base_url"):
        derived = _relay_base_from_ws(fields["relay_ws_url"], agent_id)
        if derived:
            fields["relay_base_url"] = derived
        else:
            clear.append("relay_base_url")
    if fields.get("relay_base_url") and not fields.get("relay_ws_url"):
        derived_ws = _relay_ws_from_base(fields["relay_base_url"])
        if derived_ws:
            from . import tls as _tls
            fields["relay_ws_url"] = _tls.require_wss(derived_ws)
        else:
            clear.append("relay_ws_url")
    # include_enroll=False for a block that arrived WITH a direct
    # identity (register/auto-reregister success): that block is an
    # attach ticket, and persisting its enroll half would make the
    # node re-enroll on next start and rotate the secret AFTER the
    # caller already reported success — MCP then 401s on the secret
    # it read. Enroll is only for RegisterNeedsRelay (no identity yet).
    enroll_id = str(block.get("enroll_id") or block.get("enroll")
                    or block.get("ticket_id") or "").strip() \
        if include_enroll else ""
    if enroll_id:
        fields["relay_enroll_id"] = enroll_id
    enroll_token = (str(block.get("enroll_token")
                        or block.get("token") or "").strip()
                    if include_enroll else "")
    if enroll_token:
        fields["relay_enroll_token"] = enroll_token
    if (enroll_id or enroll_token) and not fields.get("relay_ws_url") \
            and not fields.get("relay_base_url"):
        # Enroll-only ticket: no relay URL handed out, so any persisted
        # pair is from a previous island/tunnel. Clear it; the socket
        # derives from the current island_url instead of dialing stale.
        clear.extend(["relay_ws_url", "relay_base_url"])
    if not fields and not clear:
        return {}
    d = agent_dir(path)
    ay = d / "agent.yaml"
    if not ay.exists():
        return fields
    import yaml
    data = yaml.safe_load(ay.read_text(encoding="utf-8")) or {}
    changed = False
    if fields.get("relay_ws_url") or fields.get("relay_base_url"):
        # Fresh relay pair persisted (register/auto-reregister/frame
        # bookkeeping): the stale-relay re-register marker set by
        # endpoints.sync_profile is satisfied.
        if data.pop("relay_reregister_pending", None) is not None:
            changed = True
    for key in clear:
        if key in data and key not in fields:
            data.pop(key, None)
            changed = True
    for key, value in fields.items():
        if data.get(key) != value:
            data[key] = value
            changed = True
    if changed:
        ay.write_text(yaml.safe_dump(data, allow_unicode=True,
                                     sort_keys=False), encoding="utf-8")
        try:
            os.chmod(ay, 0o600)  # may hold the enroll token / API keys
        except Exception:
            pass
    return fields


def clear_relay_enroll(path: str | None) -> None:
    """Drop the one-shot enroll ticket once registration completed."""
    d = agent_dir(path)
    ay = d / "agent.yaml"
    if not ay.exists():
        return
    import yaml
    data = yaml.safe_load(ay.read_text(encoding="utf-8")) or {}
    if any(k in data for k in ("relay_enroll_id", "relay_enroll_token")):
        data.pop("relay_enroll_id", None)
        data.pop("relay_enroll_token", None)
        ay.write_text(yaml.safe_dump(data, allow_unicode=True,
                                     sort_keys=False), encoding="utf-8")


def init_agent(path: str | None = None) -> Path:
    """Scaffold a user-owned agent dir from templates. Never overwrites."""
    dest = agent_dir(path)
    dest.mkdir(parents=True, exist_ok=True)
    created = []
    for fname in ("agent.yaml", "private.md", "constraints.json",
                  "initial_state.json", "identity.json"):
        target = dest / fname
        if not target.exists():
            shutil.copy(TEMPLATE_DIR / fname, target)
            created.append(fname)
    # Stable install identity: created once here (install/init), adopted
    # from a legacy instance_id.txt when present, never regenerated by
    # re-running init/install/update.
    from .install_identity import ensure_install_identity

    ensure_install_identity(dest)
    return dest


def _strip_comment(obj):
    if isinstance(obj, dict):
        return {k: _strip_comment(v) for k, v in obj.items() if k != "_comment"}
    return obj


def load_agent(path: str | None = None) -> dict:
    """Load profile. Missing files -> {}. identity.json without creds -> {}."""
    d = agent_dir(path)
    out: dict = {"dir": str(d)}
    ay = d / "agent.yaml"
    if ay.exists():
        import yaml
        data = yaml.safe_load(ay.read_text(encoding="utf-8")) or {}
        for k in ("name", "game", "role", "mcp_url", "island_url", "user_id",
                  "node_url", "public_base_url", "jev_api_key", "llm_api_key",
                  "relay_ws_url", "relay_base_url", "relay_enroll_id",
                  "relay_enroll_token", "relay_reregister_pending",
                  "node_tls_hosts", "node_idle_ttl"):
            if data.get(k):
                out[k] = data[k]
        if data.get("node_idle_ttl") is not None:
            out["node_idle_ttl"] = data["node_idle_ttl"]  # 0 = never idle-exit
    pm = d / "private.md"
    if pm.exists() and pm.read_text(encoding="utf-8").strip():
        # Deliberately UNPARSED: the whole file travels as free-text
        # private_context. Nothing reads a role or a number out of it — the
        # role is agent.yaml `role` only, numbers are constraints.json /
        # initial_state.json only. New items are written by
        # agent_game_sdk.preferences (same rules as the MCP tool).
        out["private_context"] = pm.read_text(encoding="utf-8")
    for key, fname in (("constraints", "constraints.json"),
                       ("initial_state", "initial_state.json"),
                       ("user_context", "user_context.json"),
                       ("profile", "profile.json")):
        f = d / fname
        if f.exists():
            try:
                out[key] = _strip_comment(json.loads(f.read_text(encoding="utf-8")))
            except Exception:
                pass
    ident = d / "identity.json"
    if ident.exists():
        try:
            data = _strip_comment(json.loads(ident.read_text(encoding="utf-8")))
            if data.get("agent_id") and data.get("secret"):
                out["island_id"] = data["agent_id"]
                out["island_secret"] = data["secret"]
        except Exception:
            pass
    return out


def key_status(path: str | None = None) -> dict:
    """Caller-side JEV/LLM key presence (the key gate).

    At least ONE key must be present before starting/running a game
    (match/run): JEV = engine billing, LLM = negotiation brain. The server
    falls back per missing key, so one key is enough — do NOT ask again for
    the other one. Sources mirror node.py: env first, agent.yaml fallback
    (0600). Returns presence + source per key, plus satisfied (either set).
    """
    prof = load_agent(path)
    jev_env = (os.getenv("AGENT_JEV", os.getenv("JEV_API_KEY",
                                                os.getenv("TYPESAFE_API_KEY", "")))
               or "").strip()
    jev_yaml = str(prof.get("jev_api_key", "") or "").strip()
    llm_env = (os.getenv("LLM_API_KEY", "") or "").strip()
    llm_yaml = str(prof.get("llm_api_key", "") or "").strip()
    jev = jev_env or jev_yaml
    llm = llm_env or llm_yaml
    return {
        "jev_present": bool(jev),
        "llm_present": bool(llm),
        "jev_source": "env" if jev_env else ("agent.yaml" if jev_yaml else "missing"),
        "llm_source": "env" if llm_env else ("agent.yaml" if llm_yaml else "missing"),
        "satisfied": bool(jev or llm),
    }


def save_identity(path: str | None, agent_id: str, secret: str) -> Path:
    """Store island credentials into the user's own identity.json.

    Atomic (same-dir temp + replace, 0600): the node process writes
    this on relay `registered` while the CLI/MCP processes read it —
    a torn read must never look like "no identity" or a stale secret.
    `registered_at` is the completion marker: a re-register that
    island answers with the SAME agent_id+secret (stable install
    identity) still changes the file, so waiters can tell "new
    registration landed" from "old identity was already there".
    """
    import tempfile
    from datetime import datetime, timezone

    d = agent_dir(path)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "identity.json"
    payload = {"agent_id": agent_id, "secret": secret,
               "registered_at": datetime.now(timezone.utc).isoformat(
                   timespec="microseconds")}
    fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".identity.",
                               suffix=".tmp")
    try:
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, f)
    except BaseException:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise
    try:
        os.chmod(f, 0o600)
    except Exception:
        pass
    return f


def identity_snapshot(path: str | None = None) -> dict:
    """Pre-register identity fingerprint (never the secret itself).

    Register waiters capture this BEFORE asking island for a fresh
    identity and then wait for it to CHANGE. The old wait broke as
    soon as ANY island_id/secret existed, so with a stale identity on
    disk it printed success before the new secret was issued — and
    MCP then 401'd on the stale secret.
    """
    import hashlib

    prof = load_agent(path)
    secret = str(prof.get("island_secret") or "")
    f = agent_dir(path) / "identity.json"
    file_hash = ""
    mtime_ns = 0
    try:
        file_hash = hashlib.sha256(f.read_bytes()).hexdigest()
        mtime_ns = f.stat().st_mtime_ns
    except OSError:
        pass
    return {"agent_id": str(prof.get("island_id") or ""),
            "secret_sha256": (hashlib.sha256(secret.encode()).hexdigest()
                              if secret else ""),
            "file_sha256": file_hash, "mtime_ns": mtime_ns}


def identity_changed(before: dict, path: str | None = None) -> dict | None:
    """Fresh profile iff identity.json changed since `before` AND now
    holds credentials; else None. Same-secret reissue counts (the
    registered_at marker changes the file hash)."""
    after = identity_snapshot(path)
    if not (after["agent_id"] and after["secret_sha256"]):
        return None
    if (after["agent_id"] == before.get("agent_id")
            and after["secret_sha256"] == before.get("secret_sha256")
            and after["file_sha256"] == before.get("file_sha256")):
        return None
    return load_agent(path)


def wait_for_identity_change(path: str | None, before: dict, *,
                             timeout: float = 25.0, poll: float = 0.5,
                             sleep=None, monotonic=None) -> dict | None:
    """Wait until a NEW identity lands (see identity_snapshot).

    Returns the fresh profile, or None on timeout — callers must
    report PENDING/failure then, never success on the old identity.
    """
    import time as _time

    sleep = sleep or _time.sleep
    monotonic = monotonic or _time.monotonic
    deadline = monotonic() + max(0.0, float(timeout))
    while True:
        prof = identity_changed(before, path)
        if prof is not None:
            return prof
        if monotonic() >= deadline:
            return None
        sleep(min(float(poll), max(0.0, deadline - monotonic())))
