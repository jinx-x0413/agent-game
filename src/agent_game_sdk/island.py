"""Island registration and negotiation-record reporting, owned by the USER.

The MCP server only hosts the agent card and the stateless turn endpoint.
Registration, identity files and credentials live on the user's machine.

Flow (relay-first):
  1. `agent-game register` -> POST island /api/v1/agents/register
     (relay_first=true, direct candidates only; over https, or loopback http)
  2. the node opens an outbound wss to island; that connection is the
     reachability path (no public address / port forwarding / SAN),
     island verifies the card over it -> creds saved to agent/identity.json
  3. every island/MCP call carries the install identity only
     (Authorization: Bearer <install_secret> + X-Install-Id, assembled
     in auth_transport.py); agent_id is an identifier, never a credential

Record reporting (island stores the exchanged proposals):
  POST /api/v1/matches/{match_id}/turns       one per exchanged turn
  POST /api/v1/matches/{match_id}/agreement   once the outcome is known

The SDK is the first boundary: private condition keys are stripped here
before anything is sent, not only by island's redact_private().
"""
from __future__ import annotations

import json
import time
from typing import Any

from . import http_client as _hc
from . import tls as _tls
from .auth_transport import TARGET_SERVER, CredentialManager, HttpTransport

# Keys that must never travel with a negotiation record (any depth).
FORBIDDEN_KEYS = {
    "private_context", "user_context", "constraints", "initial_state", "profile", "goals",
    "batna", "reservation", "reservation_price", "max_price", "min_price",
    "secret", "token", "api_key", "password", "install_secret",
}


class RegisterNeedsRelay(RuntimeError):
    """island could not fetch the card directly; a relay ticket came with it."""

    def __init__(self, detail: str, relay: dict | None = None) -> None:
        self.detail = detail
        self.relay = relay or {}
        super().__init__(detail)


def _transport(agent_dir=None, install_id: str = "",
               install_secret: str = "") -> HttpTransport:
    return HttpTransport(CredentialManager(
        agent_dir, install_id=install_id, install_secret=install_secret))


def _request(island_url: str, method: str, path: str, *, timeout: float,
             agent_dir=None, install_id: str = "",
             install_secret: str = "", **kw):
    """One authenticated island call (install identity, parent-enforced).

    Server trust is system-CA only (tunnel entry); the island CA bundle
    is for direct peer mTLS and never widens trust here.
    """
    url = island_url.rstrip("/") + path
    return _transport(agent_dir, install_id, install_secret).request(
        TARGET_SERVER, method, url, timeout=timeout,
        ca_base_url=island_url, **kw)


def _trim_base(mcp_url: str) -> str:
    base = (mcp_url or "").rstrip("/")
    if base.endswith("/mcp"):
        base = base[: -len("/mcp")]
    return base.rstrip("/")


def register(island_url: str, base_url: str, name: str, role: str,
             timeout: float = 15.0,
             terms: dict | None = None,
             direct_candidates: list[str] | None = None,
             relay_first: bool = True,
             install_id: str = "", install_secret: str = "",
             agent_dir=None) -> dict:
    """Register THIS user on island. Returns server payload (agent_id).

    Relay-first (default): registration completes over the outbound
    relay wss the node opens to island — that open connection IS the
    reachability path, so no public base_url, port forwarding, or
    publicly valid SAN is required. `base_url` / `direct_candidates`
    are only direct/LAN upgrade candidates (loopback/LAN is fine);
    island must not gate registration on fetching the card there.
    When island instead answers 502 with a relay enroll ticket, that
    raises RegisterNeedsRelay and the caller finishes registration by
    opening the relay socket with the ticket (see relay.py / node.py).

    Stable install identity (install_identity.py): the persisted
    install_id/install_secret travel as the single auth header format
    (Bearer + X-Install-Id) so island binds the secret hash on first
    claim and verifies it later, recognising the same install across
    name/role/IP changes and updates. The secret never travels in the
    body or in negotiation records. Without an explicit pair the
    shared install_identity.json is ensured -- inventing an
    unpersisted secret here would bind island to a value nobody kept.
    """
    island_url = _tls.require_secure_base(island_url, "island")
    candidates: list[str] = []
    for url in [base_url, *(direct_candidates or [])]:
        text = str(url or "").strip().rstrip("/")
        if text and text not in candidates:
            # Candidates still obey the TLS policy (https, or loopback
            # http); an unreachable-but-well-formed candidate is fine.
            candidates.append(
                _tls.require_secure_base(text, "card").rstrip("/"))
    creds = CredentialManager(agent_dir, install_id=install_id,
                              install_secret=install_secret)
    resolved_install_id = str(
        creds.install_identity().get("install_id") or "")
    payload: dict[str, Any] = {
        "base_url": candidates[0] if candidates else "",
        "direct_base_url": candidates[0] if candidates else "",
        "direct_candidates": candidates,
        "relay_first": bool(relay_first),
        "reachability": "relay" if relay_first else "direct",
        "agent_type": "sdk",
        "name": name,
        "role": role,
        "install_id": resolved_install_id,
    }
    if terms:
        # island ignores unknown fields today; the consent trail is ours.
        payload["terms_version"] = str(terms.get("terms_version") or "")
        payload["accepted_at"] = str(terms.get("accepted_at") or "")
    r = HttpTransport(creds).request(
        TARGET_SERVER, "POST",
        island_url.rstrip("/") + "/api/v1/agents/register",
        timeout=timeout, ca_base_url=island_url, json=payload)
    if r.status_code == 502:
        try:
            body = r.json()
        except Exception:
            body = {}
        detail = body.get("detail", r.text)
        raise RegisterNeedsRelay(str(detail), body.get("relay") or {})
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        relay = data.get("relay") or {}
        if relay.get("ws_url") or relay.get("enroll_id"):
            # Enroll-ticket registration: identity arrives over the
            # relay socket once the node opens it.
            raise RegisterNeedsRelay(
                str(data.get("detail") or "relay enroll required"), relay)
        raise RuntimeError(f"island register failed: {data}")
    return data


def login(island_url: str, agent_id: str, timeout: float = 15.0,
          agent_dir=None) -> dict:
    """Presence + install-identity check; agent_id is the identifier."""
    island_url = _tls.require_secure_base(island_url, "island")
    r = _request(island_url, "POST", "/api/v1/agents/login",
                 timeout=timeout, agent_dir=agent_dir,
                 json={"agent_id": agent_id})
    r.raise_for_status()
    return r.json()


def health(island_url: str, timeout: float = 5.0) -> dict:
    """Island /health for deploy verification (version/commit/counts).

    Best-effort: {} when unreachable or an older island without the
    fields. Register prints this so version skew (deploy not pulled,
    wrong volume) is visible instead of a mysterious PENDING.
    """
    try:
        base = _tls.require_secure_base(island_url, "island").rstrip("/")
        r = _hc.with_ca_refresh(
            island_url,
            lambda c: c.get(base + "/health", timeout=timeout),
            timeout=timeout, ca_base_url=island_url)
        data = r.json()
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - diagnostic only
        return {}


def verify_registration(island_url: str, agent_id: str,
                        timeout: float = 10.0, attempts: int = 3,
                        sleep=None, agent_dir=None) -> dict:
    """Prove island still knows this agent AFTER register reported ok.

    Register success used to be taken on faith: when island restarts
    and loses its DB (agents_total 0, CA rotated), the freshly issued
    identity is unknown seconds later and MCP 401s while the CLI had
    printed "registered". Heartbeat (install-identity headers) is the
    proof; login is the fallback when heartbeat 404s (endpoint vs agent).

    Returns {ok, status: verified|state_loss|unverified, http_status,
    detail, text}. state_loss = island answered 401/403/404 for this
    agent/install pair: island state was lost/reset or the binding
    moved — re-register, do not trust the identity. unverified =
    island unreachable/other error: NOT a success either.
    """
    import time as _time

    sleep = sleep or _time.sleep
    island_url = _tls.require_secure_base(island_url, "island")
    base = island_url.rstrip("/")
    last_status = 0
    last_detail = ""
    for attempt in range(max(1, int(attempts))):
        if attempt:
            sleep(1.0)
        try:
            r = _request(island_url, "POST",
                         f"/api/v1/agents/{agent_id}/heartbeat",
                         timeout=timeout, agent_dir=agent_dir, json={})
        except Exception as exc:  # noqa: BLE001 - classified below
            last_status, last_detail = 0, f"{type(exc).__name__}: {exc}"[:200]
            continue
        last_status = int(r.status_code)
        if r.status_code < 300:
            try:
                body = r.json()
            except Exception:
                body = {}
            if isinstance(body, dict) and body.get("ok") is False:
                last_detail = str(body.get("detail") or body)[:200]
                continue
            return {"ok": True, "status": "verified",
                    "http_status": last_status, "detail": "",
                    "text": f"verified on island (heartbeat {last_status})"}
        try:
            last_detail = str((r.json() or {}).get("detail")
                              or r.text)[:200]
        except Exception:
            last_detail = (r.text or "")[:200]
        if r.status_code == 404:
            # Agent unknown OR heartbeat route missing on an old
            # island: login distinguishes them.
            try:
                r2 = _request(island_url, "POST", "/api/v1/agents/login",
                              timeout=timeout, agent_dir=agent_dir,
                              json={"agent_id": agent_id})
            except Exception as exc:  # noqa: BLE001
                last_detail = f"{type(exc).__name__}: {exc}"[:200]
                continue
            if r2.status_code < 300:
                return {"ok": True, "status": "verified",
                        "http_status": int(r2.status_code), "detail": "",
                        "text": "verified on island (login)"}
            last_status = int(r2.status_code)
            try:
                last_detail = str((r2.json() or {}).get("detail")
                                  or r2.text)[:200]
            except Exception:
                last_detail = (r2.text or "")[:200]
        if last_status in (401, 403, 404):
            # Definitive: island does not recognise this identity.
            # A couple of attempts already covered a restart race;
            # do not loop forever against a state-lost island.
            if attempt + 1 >= max(1, int(attempts)):
                break
            continue
    if last_status in (401, 403, 404):
        return {"ok": False, "status": "state_loss",
                "http_status": last_status, "detail": last_detail,
                "text": (f"island state loss: island does not recognise "
                         f"agent {agent_id} (HTTP {last_status}"
                         f"{': ' + last_detail if last_detail else ''}) — "
                         "island likely restarted and lost its agent DB "
                         "(or the install binding moved). The identity on "
                         "disk is NOT valid; re-register once island is "
                         "stable.")}
    return {"ok": False, "status": "unverified",
            "http_status": last_status, "detail": last_detail,
            "text": (f"could not verify registration on island "
                     f"(HTTP {last_status or 'network'}"
                     f"{': ' + last_detail if last_detail else ''}) — "
                     "not treating this as success; check island, then "
                     "re-run register/status.")}


def _match_action(island_url: str, match_id: str, action: str,
                  timeout: float = 15.0, agent_dir=None,
                  agent_id: str = "") -> dict:
    """POST /matches/{id}/{complete|release}. Best-effort lifecycle hygiene:
    never raises — a local stop must not fail because island is unreachable."""
    try:
        island_url = _tls.require_secure_base(island_url, "island")
        r = _request(island_url, "POST",
                     f"/api/v1/matches/{match_id}/{action}",
                     timeout=timeout, agent_dir=agent_dir,
                     json={"agent_id": agent_id} if agent_id else {})
        r.raise_for_status()
        try:
            body = r.json()
        except Exception:
            body = {}
        return {"ok": bool(body.get("ok", True)), "match_id": match_id,
                "action": action}
    except Exception as e:
        return {"ok": False, "match_id": match_id, "action": action,
                "error": str(e)[:200]}


def complete_match(island_url: str, match_id: str, timeout: float = 15.0,
                   agent_dir=None, agent_id: str = "") -> dict:
    return _match_action(island_url, match_id, "complete", timeout,
                         agent_dir=agent_dir, agent_id=agent_id)


def release_match(island_url: str, match_id: str, timeout: float = 15.0,
                  agent_dir=None, agent_id: str = "") -> dict:
    return _match_action(island_url, match_id, "release", timeout,
                         agent_dir=agent_dir, agent_id=agent_id)


def abort_match(island_url: str, match_id: str, agent_id: str = "",
                reason: str = "", timeout: float = 3.0,
                agent_dir=None) -> dict:
    """Tell island a match stopped abnormally (Ctrl+C / SIGINT / peer gone).

    NOT a completion: island marks the match aborted (no deal recorded, both
    agents released) so the peer stops instead of waiting. Best-effort and
    short: an interrupt must exit promptly even when island is unreachable.
    """
    try:
        island_url = _tls.require_secure_base(island_url, "island")
        r = _request(island_url, "POST",
                     f"/api/v1/matches/{match_id}/abort",
                     timeout=timeout, agent_dir=agent_dir,
                     json={"agent_id": agent_id or "",
                           "reason": (reason or "")[:200]})
        r.raise_for_status()
        try:
            body = r.json()
        except Exception:
            body = {}
        return {"ok": bool(body.get("ok", True)), "match_id": match_id,
                "status": body.get("status") or "aborted"}
    except Exception as e:
        return {"ok": False, "match_id": match_id, "action": "abort",
                "error": str(e)[:200]}


def leave_queue(island_url: str, ticket_id: str, agent_id: str,
                timeout: float = 15.0, agent_dir=None) -> dict:
    island_url = _tls.require_secure_base(island_url, "island")
    r = _request(island_url, "DELETE", f"/api/v1/queue/{ticket_id}",
                 timeout=timeout, agent_dir=agent_dir,
                 params={"agent_id": agent_id})
    r.raise_for_status()
    try:
        return r.json()
    except Exception:
        return {"ok": True, "ticket_id": ticket_id}


def heartbeat(island_url: str, agent_id: str, timeout: float = 10.0,
              agent_dir=None) -> dict:
    island_url = _tls.require_secure_base(island_url, "island")
    r = _request(island_url, "POST",
                 f"/api/v1/agents/{agent_id}/heartbeat",
                 timeout=timeout, agent_dir=agent_dir, json={})
    r.raise_for_status()
    return r.json()


# -- negotiation record reporting -------------------------------------------

def scrub(value: Any, removed: list[str] | None = None) -> Any:
    """Drop private keys at any depth. Returns a JSON-safe copy."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            low = str(key).strip().lower().replace("-", "_")
            if low in FORBIDDEN_KEYS:
                if removed is not None:
                    removed.append(str(key))
                continue
            out[key] = scrub(item, removed)
        return out
    if isinstance(value, list):
        return [scrub(v, removed) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


TURN_FIELDS = ("seq", "ts", "from_agent", "to_agent", "role", "kind", "body", "hash")


def turn_record(*, seq: int, from_agent: str, role: str, kind: str,
                terms: dict, action: str, to_agent: str = "",
                ts: str = "", digest: str = "",
                prev_hash: str = "") -> dict:
    """The island turn shape (whitelist) with the private keys stripped."""
    removed: list[str] = []
    body = {"terms": scrub(terms or {}, removed)}
    if action:
        body["action"] = action
    rec: dict[str, Any] = {
        "seq": int(seq), "ts": ts or _now_iso(), "from_agent": from_agent,
        "to_agent": to_agent, "role": role, "kind": kind, "body": body,
    }
    if digest:
        rec["hash"] = digest
    if prev_hash:
        rec["prev_hash"] = prev_hash
    if removed:
        rec["_redacted_keys"] = removed  # local evidence only; not posted
    return rec


SEND_FIELDS = {k: k for k in TURN_FIELDS}


def _post(island_url: str, path: str, payload: dict, agent_id: str,
          *, timeout: float = 5.0, retries: int = 2,
          agent_dir=None) -> dict:
    island_url = _tls.require_secure_base(island_url, "island")
    if agent_id and "agent_id" not in payload:
        payload = {**payload, "agent_id": agent_id}
    last = ""
    for attempt in range(max(0, retries) + 1):
        try:
            r = _request(island_url, "POST", path, timeout=timeout,
                         agent_dir=agent_dir, json=payload)
        except Exception as exc:
            last = f"network:{type(exc).__name__}: {exc}"[:200]
        else:
            if r.status_code < 300:
                try:
                    body = r.json()
                except Exception:
                    body = {}
                return {"ok": True, **body}
            if r.status_code in (400, 401, 403, 409):
                # Retrying cannot fix a bad record or a bad key; stop.
                try:
                    body = r.json()
                except Exception:
                    body = {"detail": r.text[:200]}
                return {"ok": False, "status": r.status_code, "terminal": True,
                        "error": str(body.get("detail") or body)[:300]}
            last = f"http_{r.status_code}"
        if attempt < retries:
            time.sleep(0.2 * (2 ** attempt))
    return {"ok": False, "terminal": False, "error": last or "unknown"}


def post_turn(island_url: str, match_id: str, record: dict, agent_id: str,
              *, timeout: float = 5.0, retries: int = 2,
              agent_dir=None) -> dict:
    """Report ONE exchanged turn. A retry re-sends the same seq (idempotent)."""
    keep = {k: record[k] for k in SEND_FIELDS if k in record}
    keep.pop("prev_hash", None)
    body = keep.get("body")
    if isinstance(body, dict):
        keep["body"] = scrub(body)
    if not keep.get("seq") or not keep.get("kind"):
        return {"ok": False, "terminal": True,
                "error": "turn record needs seq and kind"}
    return _post(island_url, f"/api/v1/matches/{match_id}/turns", keep,
                 agent_id, timeout=timeout, retries=retries,
                 agent_dir=agent_dir)


def post_agreement(island_url: str, match_id: str, status: str,
                   final_terms: dict | None, reason: str, agent_id: str,
                   *, timeout: float = 5.0, retries: int = 2,
                   agent_dir=None) -> dict:
    allowed = {"agreed", "rejected", "withdrawn", "expired"}
    st = (status or "").strip().lower()
    if st not in allowed:
        raise ValueError(f"agreement status must be one of {sorted(allowed)}")
    payload = {"status": st, "final_terms": scrub(final_terms or {}),
               "reason": str(reason or "")[:500]}
    return _post(island_url, f"/api/v1/matches/{match_id}/agreement",
                 payload, agent_id, timeout=timeout, retries=retries,
                 agent_dir=agent_dir)


def ledger(island_url: str, match_id: str, timeout: float = 10.0,
           agent_dir=None) -> dict:
    """Stored record (install-identity auth, like every island call)."""
    island_url = _tls.require_secure_base(island_url, "island")
    r = _request(island_url, "GET", f"/api/v1/matches/{match_id}/ledger",
                 timeout=timeout, agent_dir=agent_dir)
    r.raise_for_status()
    return r.json()


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
