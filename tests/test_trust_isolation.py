"""Trust isolation: direct A2A LAN-only; island CA bundle direct-only."""
from __future__ import annotations

import ssl

import pytest

from agent_game_sdk import http_client as hc
from agent_game_sdk import routes, tls, transport


def test_lan_classification():
    for url in ("https://192.168.0.212:4813", "https://10.0.0.5:413",
                "https://172.29.194.203:4313", "https://100.64.1.2:413",
                "https://169.254.1.2:413", "https://127.0.0.1:413",
                "https://peer.local:413", "https://peer:413"):
        assert tls.is_lan_url(url), url
    for url in ("https://8.8.8.8:413", "https://122.32.117.5:413",
                "https://example.com:413",
                "https://896e-122-32-117-5.ngrok-free.app"):
        assert not tls.is_lan_url(url), url


def test_public_direct_candidates_dropped():
    addrs = routes.peer_addresses({
        "opponent_relay_base_url": "https://tun.example/relay/agent_b",
        "opponent_direct_candidates": ["https://8.8.8.8:413",
                                       "https://192.168.0.9:413"],
        "opponent_base_url": "https://example.com:413",
    })
    assert addrs["direct_candidates"] == ["https://192.168.0.9:413"]
    route = routes.RelayFirstRoute(
        "https://tun.example/relay/agent_b",
        ["https://8.8.8.8:413", "https://example.com:413"])
    assert route.direct_candidates == []
    assert route.current_path == "relay"
    assert route.start_probe() is False
    assert route.probe_state == "skipped"


def test_probe_refuses_public_without_network():
    ok, detail = routes.probe_direct("https://8.8.8.8:413")
    assert not ok and "relay only" in detail


def test_choose_drops_public_direct():
    out = routes.choose("https://8.8.8.8:413",
                        "https://tun.example/relay/agent_b")
    assert out["path"] == "relay" and out["direct_candidates"] == []
    out = routes.choose("https://8.8.8.8:413", "")
    assert out["path"] == "none"


def test_transport_trust_scopes():
    assert transport._trust_for("https://tun.example/relay/agent_b") \
        == tls.TRUST_SYSTEM
    assert transport._trust_for("https://192.168.0.9:413") \
        == tls.TRUST_DIRECT
    with pytest.raises(ValueError):
        transport._trust_for("https://8.8.8.8:413")


def test_system_context_ignores_island_bundle(tmp_path, monkeypatch):
    # A bogus bundle path must not even be read for system trust:
    # tunnel https/wss never touches the island CA bundle.
    monkeypatch.setenv(tls.CA_BUNDLE_ENV, str(tmp_path / "missing.pem"))
    ctx = tls.build_context("https://tun.example", trust=tls.TRUST_SYSTEM)
    assert isinstance(ctx, ssl.SSLContext)
    with pytest.raises(tls.TlsError):
        tls.build_context("https://192.168.0.9:413", trust=tls.TRUST_DIRECT)


def test_no_ca_refresh_on_system_trust(monkeypatch):
    calls = []
    monkeypatch.setattr(hc, "_refresh_ca",
                        lambda *a, **k: calls.append(1) or True)

    class Boom(Exception):
        pass

    def fn(_client):
        raise ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")

    with pytest.raises(ssl.SSLCertVerificationError):
        hc.with_ca_refresh("https://tun.example/island", fn)
    assert calls == []  # system trust: no refresh retry, ever
