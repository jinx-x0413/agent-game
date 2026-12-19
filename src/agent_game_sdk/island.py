"""Island registration and negotiation-record reporting, owned by the USER.

The MCP server only hosts the agent card and the stateless turn endpoint.
Registration, identity files and credentials live on the user's machine.

Flow (relay-first):
  1. `agent-game register` -> POST island /api/v1/agents/register
     (relay_first=true, direct candidates only; over https, or loopback http)
  2. the node opens an outbound wss to island; that connection is the
     reachability path (no public address / port forwarding / SAN),
     island verifies the card over it -> creds saved to agent/identity.json
  3. every MCP call carries island_id/island_secret (Authorization + X-Agent-Id)

Record reporting (island stores the exchanged proposals):
  POST /api/v1/matches/{match_id}/turns       one per exchanged turn
  POST /api/v1/matches/{match_id}/agreement   once the outcome is known

The SDK is the first boundary: private condition keys are stripped here
before anything is sent, not only by island's redact_private().
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from . import http_client as _hc
from . import tls as _tls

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


def _post_ca(island_url: str, url: str, *, timeout: float, **kw):
    """POST with one CA-refresh retry on cert-verify failure.

    Island CA rotates on redeploy; the pinned bundle going stale must
    self-heal (system-CA-verified /ca.pem fetch + atomic replace +
    retry once), not fail every call until a human reinstalls.
    """
    return _hc.with_ca_refresh(
        island_url, lambda c: c.post(url, timeout=timeout, **kw),
        timeout=timeout, ca_base_url=island_url)


def _trim_base(mcp_url: str) -> str:
    base = (mcp_url or "").rstrip("/")
    if base.endswith("/mcp"):
        base = base[: -len("/mcp")]
    return base.rstrip("/")


def register(island_url: str, base_url: str, name: str, role: str,
             instance_id: str = "", timeout: float = 15.0,
             terms: dict | None = None,
             direct_candidates: list[str] | None = None,
             relay_first: bool = True,
             install_id: str = "", install_secret: str = "") -> dict:
    """Register THIS user on island. Returns server payload (agent_id/secret).

    Relay-first (default): registration completes over the outbound
    relay wss the node opens to island — that open connection IS the
    reachability path, so no public base_url, port forwarding, or
    publicly valid SAN is required. `base_url` / `direct_candidates`
    are only direct/LAN upgrade candidates (loopback/LAN is fine);
    island must not gate registration on fetching the card there.
    When island instead answers 502 with a relay enroll ticket, that
    raises RegisterNeedsRelay and the caller finishes registration by
    opening the relay socket with the ticket (see relay.py / node.py).

    Stable install identity (install_identity.py): callers pass the
    persisted install_id/install_secret so island binds the secret
    hash on first claim and verifies it later, recognising the same
    install across name/role/IP changes and updates. Legacy
    instance_id always mirrors install_id. The secret travels only in
    this payload (TLS island, or loopback dev) and in the relay enroll
    connect headers — never in negotiation records. A secret is only
    sent when the caller supplies the persisted one; inventing an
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
    # Stable install identity; legacy instance_id mirrors install_id.
    resolved_install_id = (install_id or instance_id
                           or f"inst_{uuid.uuid4().hex}")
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
        "instance_id": resolved_install_id,
    }
    if install_secret:
        payload["install_secret"] = install_secret
    if terms:
        # island ignores unknown fields today; the consent trail is ours.
        payload["terms_version"] = str(terms.get("terms_version") or "")
        payload["accepted_at"] = str(terms.get("accepted_at") or "")
    r = _post_ca(island_url,
                 island_url.rstrip("/") + "/api/v1/agents/register",
                 timeout=timeout, json=payload)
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
        if relay.get("ws_url") or relay.get("enroll_id") \
                or relay.get("enroll_token"):
            # Enroll-ticket registration: identity arrives over the
            # relay socket once the node opens it.
            raise RegisterNeedsRelay(
                str(data.get("detail") or "relay enroll required"), relay)
        raise RuntimeError(f"island register failed: {data}")
    return data


def login(island_url: str, agent_id: str, secret: str, timeout: float = 15.0) -> dict:
    island_url = _tls.require_secure_base(island_url, "island")
    r = _post_ca(island_url, island_url.rstrip("/") + "/api/v1/agents/login",
                 timeout=timeout,
                 json={"agent_id": agent_id, "secret": secret})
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


def verify_registration(island_url: str, agent_id: str, secret: str,
                        timeout: float = 10.0, attempts: int = 3,
                        sleep=None) -> dict:
    """Prove island still knows this agent AFTER register reported ok.

    Register success used to be taken on faith: when island restarts
    and loses its DB (agents_total 0, CA rotated), the freshly issued
    identity is unknown seconds later and MCP 401s while the CLI had
    printed "registered". Heartbeat (Bearer secret) is the proof;
    login is the fallback when heartbeat 404s (endpoint vs agent).

    Returns {ok, status: verified|state_loss|unverified, http_status,
    detail, text}. state_loss = island answered 401/403/404 for this
    agent_id/secret: island state was lost/reset or the secret was
    rotated — re-register, do not trust the identity. unverified =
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
            r = _post_ca(island_url,
                         f"{base}/api/v1/agents/{agent_id}/heartbeat",
                         timeout=timeout, json={},
                         headers={"Authorization": f"Bearer {secret}"})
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
                r2 = _post_ca(island_url, f"{base}/api/v1/agents/login",
                              timeout=timeout,
                              json={"agent_id": agent_id,
                                    "secret": secret})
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
                         "(or the secret was rotated). The identity on "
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
                  timeout: float = 15.0) -> dict:
    """POST /matches/{id}/{complete|release}. Best-effort lifecycle hygiene:
    never raises — a local stop must not fail because island is unreachable."""
    try:
        island_url = _tls.require_secure_base(island_url, "island")
        c = _hc.sync_client(island_url, timeout=timeout)
        r = c.post(island_url.rstrip("/") + f"/api/v1/matches/{match_id}/{action}")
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


def complete_match(island_url: str, match_id: str, timeout: float = 15.0) -> dict:
    return _match_action(island_url, match_id, "complete", timeout)


def release_match(island_url: str, match_id: str, timeout: float = 15.0) -> dict:
    return _match_action(island_url, match_id, "release", timeout)


def abort_match(island_url: str, match_id: str, agent_id: str = "",
                reason: str = "", timeout: float = 3.0) -> dict:
    """Tell island a match stopped abnormally (Ctrl+C / SIGINT / peer gone).

    NOT a completion: island marks the match aborted (no deal recorded, both
    agents released) so the peer stops instead of waiting. Best-effort and
    short: an interrupt must exit promptly even when island is unreachable.
    """
    try:
        island_url = _tls.require_secure_base(island_url, "island")
        c = _hc.sync_client(island_url, timeout=timeout)
        r = c.post(island_url.rstrip("/") + f"/api/v1/matches/{match_id}/abort",
                   json={"agent_id": agent_id or "", "reason": (reason or "")[:200]})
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


def leave_queue(island_url: str, ticket_id: str, agent_id: str, secret: str,
                timeout: float = 15.0) -> dict:
    island_url = _tls.require_secure_base(island_url, "island")
    c = _hc.sync_client(island_url, timeout=timeout)
    r = c.delete(island_url.rstrip("/") + f"/api/v1/queue/{ticket_id}",
                 params={"agent_id": agent_id},
                 headers={"Authorization": f"Bearer {secret}"})
    r.raise_for_status()
    try:
        return r.json()
    except Exception:
        return {"ok": True, "ticket_id": ticket_id}


def heartbeat(island_url: str, agent_id: str, secret: str, timeout: float = 10.0) -> dict:
    island_url = _tls.require_secure_base(island_url, "island")
    r = _post_ca(island_url,
                 island_url.rstrip("/") + f"/api/v1/agents/{agent_id}/heartbeat",
                 timeout=timeout, json={},
                 headers={"Authorization": f"Bearer {secret}"})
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
          secret: str, *, timeout: float = 5.0, retries: int = 2) -> dict:
    island_url = _tls.require_secure_base(island_url, "island")
    url = island_url.rstrip("/") + path
    headers = {"X-Agent-Id": agent_id or ""}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    last = ""
    for attempt in range(max(0, retries) + 1):
        try:
            r = _post_ca(island_url, url, timeout=timeout, json=payload,
                         headers=headers)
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
              secret: str, *, timeout: float = 5.0, retries: int = 2) -> dict:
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
                 agent_id, secret, timeout=timeout, retries=retries)


def post_agreement(island_url: str, match_id: str, status: str,
                   final_terms: dict | None, reason: str, agent_id: str,
                   secret: str, *, timeout: float = 5.0, retries: int = 2) -> dict:
    allowed = {"agreed", "rejected", "withdrawn", "expired"}
    st = (status or "").strip().lower()
    if st not in allowed:
        raise ValueError(f"agreement status must be one of {sorted(allowed)}")
    payload = {"status": st, "final_terms": scrub(final_terms or {}),
               "reason": str(reason or "")[:500]}
    return _post(island_url, f"/api/v1/matches/{match_id}/agreement",
                 payload, agent_id, secret, timeout=timeout, retries=retries)


def ledger(island_url: str, match_id: str, timeout: float = 10.0) -> dict:
    """Stored record (no auth, island contract)."""
    island_url = _tls.require_secure_base(island_url, "island")
    c = _hc.sync_client(island_url, timeout=timeout)
    r = c.get(island_url.rstrip("/") + f"/api/v1/matches/{match_id}/ledger")
    r.raise_for_status()
    return r.json()


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
