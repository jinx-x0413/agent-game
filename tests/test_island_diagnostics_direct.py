"""Queue/status diagnostics are DIRECT island reads, not MCP tools.

The MCP server no longer exposes island_queue/island_status proxies;
AgentGameClient.queue()/island_status() (behind `agent-game queue` /
`agent-game island`) call the existing island endpoints themselves:
GET /api/v1/queue?status=pending and GET /api/v1/agents/{id}.
Result shapes match what the old MCP proxies returned.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from agent_game_sdk.client import AgentGameClient


def _client(monkeypatch, payloads, profile=None):
    client = object.__new__(AgentGameClient)
    client.profile = profile if profile is not None else {"island_id": "agent-1",
                                  "island_secret": "sek",
                                  "island_url": "https://island.example"}
    client._call = lambda *a, **k: pytest.fail(
        "diagnostics must not go through MCP")
    seen = []

    class Resp:
        def __init__(self, payload, status=200):
            self._payload = payload
            self.status_code = status

        def json(self):
            return self._payload

    class FakeHTTP:
        def get(self, url, headers=None, timeout=None):
            seen.append((url, headers))
            payload, status = payloads.pop(0)
            return Resp(payload, status)

        def close(self):
            pass

    monkeypatch.setattr(client, "_island_base",
                        lambda: "https://island.example")
    import agent_game_sdk.client as client_mod
    monkeypatch.setattr(client_mod.httpx, "Client",
                        lambda timeout=None: FakeHTTP())
    try:
        import agent_game_sdk.http_client as hc
        monkeypatch.setattr(hc, "sync_client",
                            lambda *a, **k: FakeHTTP())
    except Exception:
        pass
    return client, seen


def test_queue_reads_island_directly_and_scrubs_private(monkeypatch):
    client, seen = _client(monkeypatch, [({"ok": True, "tickets": [
        {"ticket_id": "t1", "agent_id": "a1", "game_id": "g",
         "role": "seller", "base_url": "http://192.168.0.9:4313",
         "status": "pending", "created_at": "2026-12-14T00:00:00Z",
         "secret": "never"},
        {"ticket_id": "t2", "agent_id": "a2", "game_id": "other",
         "role": "seller", "base_url": "https://node.example",
         "status": "pending", "created_at": "2026-12-14T00:01:00Z"},
    ]}, 200)])
    out = client.queue(game_id="g", role="seller")
    assert out["ok"] is True and out["source"] == "island_direct"
    assert [r["ticket_id"] for r in out["waiting"]] == ["t1"]
    row = out["waiting"][0]
    assert row["base_url"] == "<private>"  # LAN address not connectable
    assert "secret" not in row
    url, headers = seen[0]
    assert url == "https://island.example/api/v1/queue?status=pending"
    assert headers["X-Agent-Id"] == "agent-1"
    assert headers["Authorization"] == "Bearer sek"


def test_queue_failure_shape_matches_old_proxy(monkeypatch):
    client, _ = _client(monkeypatch, [({"detail": "boom"}, 500)])
    out = client.queue()
    assert out["ok"] is False
    assert out["error"].startswith("queue list failed:")


def test_island_status_reads_own_record_directly(monkeypatch):
    client, seen = _client(monkeypatch, [({"ok": True, "agent": {
        "agent_id": "agent-1", "name": "me", "roles": ["buyer"],
        "status": "online", "base_url": "https://node.example",
        "secret_hash": "never"}}, 200)])
    out = client.island_status()
    assert out["enabled"] is True
    assert out["island_url"] == "https://island.example"
    assert out["agent"] == {"agent_id": "agent-1", "name": "me",
                             "roles": ["buyer"], "status": "online",
                             "base_url": "https://node.example"}
    assert seen[0][0] == "https://island.example/api/v1/agents/agent-1"


def test_island_status_without_identity_hints_register(monkeypatch):
    client, seen = _client(monkeypatch, [], profile={})
    # No env pair either: mcp_auth_pair must see an empty identity.
    monkeypatch.delenv("AGENT_GAME_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_GAME_AGENT_ID", raising=False)
    out = client.island_status()
    assert out["agent"] is None and "register" in out["hint"]
    assert seen == []  # no island call without an identity to look up


def test_island_status_unknown_agent_reports_login_failure(monkeypatch):
    client, _ = _client(monkeypatch,
                        [({"detail": "unknown agent: agent-1"}, 404)])
    out = client.island_status()
    assert out["agent"] is None
    assert out["login"].startswith("failed:")
