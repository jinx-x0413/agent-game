"""PeerChannel: A2A path decision for one negotiation session.

Route rule (auth is decided with the route, in auth_transport.py):

  * Direct candidates are LAN addresses only. A candidate that answers
    the card probe over island-CA mTLS (mutual: peer cert verified
    against the island CA, our node cert presented) IS the
    same-network path -- messages go direct first.
  * Direct probe/send failure (unreachable, CA verification failure,
    no node certificate) falls back to the island relay with the same
    A2A message_id, so a copy that landed before its reply was lost is
    deduped by the peer. The session continues on relay; a direct
    failure never kills it.
  * No direct candidate (different network) means relay only: island
    is the trusted intermediary, install-identity auth, no CA check.
    Public-IP/FQDN direct candidates are dropped, never probed.

`PeerChannel` is the session object; `RelayFirstRoute` remains as a
legacy import alias. The actual A2A send is injected (`send_fn`),
which keeps this testable and transport-agnostic. `choose()` answers
the same decision without probing.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import http_client as _hc
from . import tls as _tls

CACHE_TTL_S = 24 * 3600  # legacy: kept for import compatibility
PROBE_TIMEOUT_S = 0.6    # cheap probe budget: 300-800ms
PROBE_TIMEOUT_MIN_S = 0.3
PROBE_TIMEOUT_MAX_S = 0.8
CARD_PATH = "/.well-known/agent-card.json"

SendFn = Callable[..., dict]
ProbeFn = Callable[[str, float], tuple[bool, str]]


def cache_path() -> Path:
    return Path.home() / ".config" / "agent-game-sdk" / "routes.json"


def clamp_probe_timeout(timeout: float | None) -> float:
    """Probe budget is always short: 300-800ms, default 600ms."""
    try:
        value = float(timeout) if timeout is not None else PROBE_TIMEOUT_S
    except (TypeError, ValueError):
        value = PROBE_TIMEOUT_S
    return max(PROBE_TIMEOUT_MIN_S, min(PROBE_TIMEOUT_MAX_S, value))


def _clean(url: Any) -> str:
    text = str(url or "").strip().rstrip("/")
    if text.lower().endswith("/a2a"):
        text = text[: -len("/a2a")].rstrip("/")
    return text


def _relay_shaped(url: str) -> bool:
    """A URL that is island's relay entry (…/relay/<agent_id>), not a node."""
    try:
        return "/relay/" in (urlsplit(url).path or "")
    except Exception:
        return False


def _candidate_urls(value: Any) -> list[str]:
    """Normalize a candidate list: strings, or dicts with url/base_url."""
    out: list[str] = []
    if isinstance(value, (list, tuple)):
        items = list(value)
    elif value:
        items = [value]
    else:
        items = []
    for item in items:
        if isinstance(item, dict):
            kind = str(item.get("kind") or item.get("type") or "").lower()
            if kind == "relay":
                continue  # relay entries are handled separately
            url = _clean(item.get("url") or item.get("base_url") or "")
        else:
            url = _clean(item)
        if url and not _relay_shaped(url) and _tls.is_lan_url(url) \
                and url not in out:
            out.append(url)
    return out


def peer_addresses(source: dict | None) -> dict:
    """Relay + direct candidates for the peer, from a match payload/record.

    Accepts the island match fields (`opponent_*`), candidate lists
    (`opponent_direct_candidates` / `direct_candidates` / `candidates`),
    card-shaped `supportedInterfaces` (first relay-shaped interface is
    the relay default, the rest are direct candidates), and the legacy
    single `opponent_base_url`, where the server already chose a path —
    a relay-shaped legacy URL is classified as relay, never as direct.
    """
    src = source or {}
    direct_candidates: list[str] = []
    for key in ("opponent_direct_candidates", "direct_candidates",
                "candidates"):
        for url in _candidate_urls(src.get(key)):
            if url not in direct_candidates:
                direct_candidates.append(url)
    direct = _clean(src.get("opponent_direct_base_url")
                    or src.get("direct_base_url") or "")
    if direct and not _relay_shaped(direct) and _tls.is_lan_url(direct) \
            and direct not in direct_candidates:
        direct_candidates.insert(0, direct)
    relay = _clean(src.get("opponent_relay_base_url")
                   or src.get("relay_base_url") or "")
    legacy = _clean(src.get("opponent_base_url") or src.get("base_url") or "")
    if legacy and _relay_shaped(legacy):
        relay = relay or legacy
    elif legacy and _tls.is_lan_url(legacy) \
            and legacy not in direct_candidates:
        # Legacy single address: a LAN direct candidate, NOT the
        # starting path when a relay address is also known. A public
        # legacy address is dropped — relay only.
        direct_candidates.append(legacy)
    for iface in src.get("supportedInterfaces") or src.get(
            "supported_interfaces") or []:
        if not isinstance(iface, dict):
            continue
        url = _clean(iface.get("url") or "")
        if not url:
            continue
        if _relay_shaped(url):
            relay = relay or url
        elif _tls.is_lan_url(url) and url not in direct_candidates:
            direct_candidates.append(url)
    return {
        "direct_base_url": direct_candidates[0] if direct_candidates else "",
        "direct_candidates": direct_candidates,
        "relay_base_url": relay,
        "opponent_agent_id": str(src.get("opponent_agent_id")
                                 or src.get("opponent_id") or ""),
        "opponent_role": str(src.get("opponent_role") or ""),
    }


def pair_key(direct: str, relay: str) -> str:
    return f"{_tls.origin(direct)}|{_tls.origin(relay)}"


def load_cache(path: Path | None = None) -> dict:
    p = path or cache_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_cache(data: dict, path: Path | None = None) -> None:
    p = path or cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2,
                                  sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def probe_direct(base_url: str,
                 timeout: float = PROBE_TIMEOUT_S,
                 agent_dir=None) -> tuple[bool, str]:
    """One short mTLS GET of the peer's card. Never raises.

    Mutual island-CA verification: the peer's certificate must verify
    against the island CA bundle and our node certificate is presented
    for the peer to verify. No node certificate -> not a direct path
    (relay fallback), never a plaintext/unverified probe. The timeout
    is clamped to the cheap-probe budget (300-800ms).
    """
    base = _clean(base_url)
    if not base:
        return False, "no direct address"
    if _relay_shaped(base):
        return False, "relay address is not a direct candidate"
    if not _tls.is_lan_url(base):
        return False, "public address is not a direct candidate (relay only)"
    budget = clamp_probe_timeout(timeout)
    try:
        _tls.require_secure_base(base, "peer direct")
    except _tls.TlsError as exc:
        return False, f"insecure: {exc}"
    from .auth_transport import CredentialManager

    pair = CredentialManager(agent_dir).node_cert_pair()
    if pair is None:
        return False, "no island-CA node certificate for mTLS direct"
    try:
        c = _hc.sync_client(base, timeout=budget, connect_timeout=budget,
                            trust=_tls.TRUST_DIRECT, client_cert=pair)
        r = c.get(base + CARD_PATH, timeout=budget)
    except _tls.TlsError as exc:
        return False, f"tls: {exc}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:200]
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    try:
        body = r.json()
    except Exception:
        return False, "card is not JSON"
    if not isinstance(body, dict):
        return False, "card is not an object"
    return True, "card ok"


class PeerChannel:
    """One session's peer path: same-network direct, else relay.

    The session identity (context_id) is fixed by the caller and never
    changes across path switches. `send()` probes direct candidates
    once (bounded, mTLS card fetch), delivers direct when the probe
    proved the same-network path, and retries the same message over
    relay on any direct failure. `last_path` / `history` record what
    actually carried each message.
    """

    def __init__(self, relay_base_url: str = "",
                 direct_candidates: list[str] | tuple[str, ...] | None = None,
                 *, probe: ProbeFn | None = None,
                 probe_timeout: float = PROBE_TIMEOUT_S,
                 emit: Callable[[str], None] | None = None,
                 agent_dir=None) -> None:
        self.relay_base_url = _clean(relay_base_url)
        self.direct_candidates = [u for u in
                                  (_clean(c) for c in
                                   (direct_candidates or []))
                                  if u and not _relay_shaped(u)
                                  and _tls.is_lan_url(u)]
        seen: set[str] = set()
        self.direct_candidates = [u for u in self.direct_candidates
                                  if not (u in seen or seen.add(u))
                                  and u != self.relay_base_url]
        self.agent_dir = agent_dir
        self._probe = probe or (
            lambda url, timeout: probe_direct(url, timeout,
                                              agent_dir=agent_dir))
        self.probe_timeout = clamp_probe_timeout(probe_timeout)
        self._emit = emit or (lambda _msg: None)
        self._lock = threading.Lock()
        self.probe_state = "idle"  # idle|ok|failed|skipped
        self.probe_detail = ""
        self.direct_base_url = ""       # probe-proven direct path
        self._direct_dead = False       # a direct send failed: stop trying
        if self.direct_candidates:
            # Pending the probe: same-network direct is tried first.
            self.current_path = "direct"
        elif self.relay_base_url:
            self.current_path = "relay"
        else:
            self.current_path = "none"
        self.last_path = ""
        self.switches = 0
        self.history: list[dict[str, Any]] = []

    @classmethod
    def from_source(cls, source: dict | None, **kwargs: Any) -> "PeerChannel":
        addrs = peer_addresses(source)
        return cls(addrs["relay_base_url"], addrs["direct_candidates"],
                   **kwargs)

    # -- probe / route decision ------------------------------------------
    def start_probe(self) -> bool:
        """Probe direct candidates now (bounded). True if a probe ran.

        Kept under the old name for callers; the probe is synchronous
        because the route decision -- direct first on the same network,
        relay otherwise -- must be made before the first message.
        """
        return self._ensure_probe()

    def _ensure_probe(self) -> bool:
        with self._lock:
            if self.probe_state in ("ok", "failed"):
                return False
            if not self.direct_candidates or self._direct_dead:
                self.probe_state = "skipped"
                if self.relay_base_url:
                    self.current_path = "relay"
                return False
            candidates = list(self.direct_candidates)
        for candidate in candidates:
            try:
                ok, detail = self._probe(candidate, self.probe_timeout)
            except Exception as exc:  # probe must never take the session down
                ok, detail = False, f"{type(exc).__name__}: {exc}"[:200]
            if ok:
                with self._lock:
                    self.direct_base_url = candidate
                    self.probe_state = "ok"
                    self.probe_detail = detail
                    self.current_path = "direct"
                self._emit(f"[route] same-network direct verified "
                           f"({candidate}) — direct first, relay is "
                           f"the fallback")
                return True
            self.probe_detail = detail
        with self._lock:
            self.probe_state = "failed"
            if self.relay_base_url:
                self.current_path = "relay"
            elif candidates:
                # Direct-only legacy case: still attempt the candidate;
                # the send itself is the final verification.
                self.direct_base_url = candidates[0]
                self.current_path = "direct"
        self._emit(f"[route] direct probe failed ({self.probe_detail}) — "
                   f"{'relay path' if self.relay_base_url else 'direct-only attempt'}")
        return True

    def wait_probe(self, timeout: float | None = None) -> str:
        """Probe is synchronous; this just reports its state."""
        if self.probe_state == "idle":
            self._ensure_probe()
        return self.probe_state

    def choose_route(self) -> str:
        """direct | relay | none, after the bounded direct probe."""
        self._ensure_probe()
        if self.direct_base_url and not self._direct_dead:
            return "direct"
        if self.relay_base_url:
            return "relay"
        return "direct" if self.direct_candidates else "none"

    def _fall_back_to_relay(self, reason: str) -> bool:
        with self._lock:
            self._direct_dead = True
            if self.relay_base_url and self.current_path != "relay":
                self.current_path = "relay"
                self.switches += 1
                self._emit(f"[route] direct failed ({reason}) — "
                           f"falling back to relay, session continues")
                return True
            return bool(self.relay_base_url)

    # -- send -------------------------------------------------------------
    def _url_for(self, path: str) -> str:
        if path == "relay":
            return self.relay_base_url
        return self.direct_base_url or (
            self.direct_candidates[0] if self.direct_candidates else "")

    def send(self, payload: dict, context_id: str, send_fn: SendFn,
             *, timeout: float = 135.0,
             message_id: str | None = None) -> dict:
        """Deliver one payload; retry the same message on the other path.

        Same network (probe-proven direct) -> direct first, relay on
        failure. Different network / probe failure -> relay first.
        The message_id is stable across the retry so the peer can
        dedup a copy that landed before its response was lost. Raises
        only when every available path failed (or no path exists).
        """
        if not self.relay_base_url and not self.direct_candidates:
            raise RuntimeError(
                "no A2A path to peer: island gave neither a relay "
                "address nor a direct candidate (re-match needed)")
        first = self.choose_route()
        order = [first]
        other = "relay" if first == "direct" else "direct"
        if self._url_for(other) and not (other == "direct"
                                         and self._direct_dead):
            order.append(other)
        mid = message_id or str(uuid.uuid4())
        errors: dict[str, str] = {}
        for attempt, path in enumerate(order):
            url = self._url_for(path)
            try:
                reply = send_fn(url, payload, context_id,
                                timeout=timeout, message_id=mid)
            except Exception as exc:
                errors[path] = f"{type(exc).__name__}: {exc}"[:300]
                self.history.append({"path": path, "url": url, "ok": False,
                                     "message_id": mid,
                                     "error": errors[path]})
                if path == "direct":
                    self._fall_back_to_relay(errors[path])
                elif path == "relay" and self._url_for("direct") \
                        and not self._direct_dead:
                    with self._lock:
                        if self.current_path != "direct":
                            self.current_path = "direct"
                            self.switches += 1
                    self._emit(f"[route] relay failed ({errors[path]}) — "
                               f"retrying via direct path")
                continue
            self.last_path = path
            with self._lock:
                self.current_path = path
            self.history.append({"path": path, "url": url, "ok": True,
                                 "message_id": mid, "attempt": attempt})
            if attempt:
                self._emit(f"[route] message delivered via {path} after "
                           f"{order[0]} failure — no message lost")
            return reply
        raise RuntimeError(
            "A2A delivery failed on every path: "
            + "; ".join(f"{p}: {e}" for p, e in errors.items()))

    def status(self) -> dict[str, Any]:
        return {
            "current_path": self.current_path,
            "last_path": self.last_path,
            "relay_base_url": self.relay_base_url,
            "direct_base_url": self.direct_base_url,
            "direct_candidates": list(self.direct_candidates),
            "probe_state": self.probe_state,
            "probe_detail": self.probe_detail,
            "switches": self.switches,
        }


# Legacy import name; the route rule is PeerChannel's (direct first on
# the same network, relay otherwise/fallback).
RelayFirstRoute = PeerChannel


def choose(direct: str, relay: str, mode: str = "auto", *,
           cache: dict | None = None, ttl_s: int = CACHE_TTL_S,
           probe: ProbeFn | None = None,
           timeout: float = PROBE_TIMEOUT_S,
           now: float | None = None) -> dict:
    """Starting path for one negotiation (PeerChannel's rule, no probe).

    `auto`: a LAN direct candidate means same-network direct is tried
    first (the probe at send time verifies mTLS; failure falls back to
    relay). No candidate means a different network: relay only. A
    public direct address is dropped -- relay is canonical off-LAN.
    (`cache`/`ttl_s`/`probe`/`now` accepted for old callers, ignored.)
    """
    mode = (mode or "auto").strip().lower()
    if mode not in ("auto", "direct", "relay"):
        raise ValueError(f"path mode must be auto|direct|relay (got {mode})")
    direct = _clean(direct)
    relay = _clean(relay)
    if _relay_shaped(direct) and not relay:
        relay, direct = direct, ""
    if direct and not _tls.is_lan_url(direct):
        direct = ""  # public direct is never used; relay is canonical
    if mode == "relay":
        if not relay:
            return {"path": "none", "base_url": "", "probed": False,
                    "cached": False,
                    "reason": "no relay address (relay offline)",
                    "error": "relay_unavailable",
                    "direct_candidates": [direct] if direct else [],
                    "relay_base_url": ""}
        return {"path": "relay", "base_url": relay, "probed": False,
                "cached": False, "reason": "forced by --path relay",
                "error": "",
                "direct_candidates": [direct] if direct else [],
                "relay_base_url": relay}
    if direct:
        return {"path": "direct", "base_url": direct, "probed": False,
                "cached": False,
                "reason": ("forced by --path direct" if mode == "direct"
                           else "same-network candidate: direct first "
                                "(mTLS probe at send), relay fallback"),
                "error": "", "direct_candidates": [direct],
                "relay_base_url": relay}
    if mode == "direct":
        return {"path": "none", "base_url": "", "probed": False,
                "cached": False, "reason": "no direct address from island",
                "error": "direct_unavailable",
                "direct_candidates": [], "relay_base_url": relay}
    if relay:
        return {"path": "relay", "base_url": relay, "probed": False,
                "cached": False,
                "reason": "no same-network candidate — relay path",
                "error": "", "direct_candidates": [],
                "relay_base_url": relay}
    return {"path": "none", "base_url": "", "probed": False,
            "cached": False,
            "reason": ("릴레이 주소도 직접 주소도 없습니다 — 이 매치는 "
                       "성립하지 않습니다. 재매치가 필요합니다."),
            "error": "match_not_reachable", "direct_candidates": [],
            "relay_base_url": ""}
