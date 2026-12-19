"""Role-change register must restart the node automatically."""
from agent_game_sdk import node as node_mod
from agent_game_sdk.node import needs_node_restart, node_restart


def test_role_change_needs_restart():
    assert needs_node_restart("nick", "buyer", "https://h:413",
                              "nick", "seller", "https://h:413")


def test_name_or_base_change_needs_restart():
    assert needs_node_restart("a", "buyer", "https://h:413",
                              "b", "buyer", "https://h:413")
    assert needs_node_restart("a", "buyer", "https://h:413",
                              "a", "buyer", "https://h:4813")


def test_new_island_signed_cert_needs_restart():
    assert needs_node_restart("a", "seller", "https://h:413",
                              "a", "seller", "https://h:413",
                              cert_status="issued")


def test_unchanged_no_restart():
    assert not needs_node_restart("a", "seller", "https://h:413/",
                                  "a", "seller", "https://h:413",
                                  cert_status="reused")


def test_node_restart_stops_then_starts(monkeypatch):
    calls = []
    states = iter([{"running": True, "port": 413, "pid": 111},
                   {"running": True, "port": 413, "pid": 222,
                    "node_url": "https://h:413"}])
    monkeypatch.setattr(node_mod, "node_status", lambda d=None, p=0: next(states))
    monkeypatch.setattr(node_mod, "node_stop",
                        lambda d=None, p=0: calls.append(("stop", p)) or
                        {"stopped": True, "pid": 111, "port": p})
    monkeypatch.setattr(node_mod, "node_start",
                        lambda d=None, p=0: calls.append(("start", p)) or
                        {"started": True, "pid": 222, "port": p, "ready": True})
    out = node_restart(None, reason="role changed")
    assert calls == [("stop", 413), ("start", 413)]
    assert out["restarted"] and out["serving"] and out["pid"] == 222
    assert out["was_running"] and out["old_pid"] == 111


def test_node_restart_when_not_running_just_starts(monkeypatch):
    calls = []
    states = iter([{"running": False, "port": 4813, "pid": None},
                   {"running": True, "port": 4813, "pid": 333,
                    "node_url": "https://h:4813"}])
    monkeypatch.setattr(node_mod, "node_status", lambda d=None, p=0: next(states))
    monkeypatch.setattr(node_mod, "node_stop",
                        lambda d=None, p=0: calls.append("stop") or {"stopped": True})
    monkeypatch.setattr(node_mod, "node_start",
                        lambda d=None, p=0: calls.append("start") or
                        {"started": True, "pid": 333, "port": p, "ready": True})
    out = node_restart(None)
    assert calls == ["start"] and out["restarted"] and not out["was_running"]


def test_node_restart_reports_stop_failure(monkeypatch):
    monkeypatch.setattr(node_mod, "node_status",
                        lambda d=None, p=0: {"running": True, "port": 413, "pid": 111})
    monkeypatch.setattr(node_mod, "node_stop",
                        lambda d=None, p=0: {"stopped": False, "reason": "busy"})
    out = node_restart(None)
    assert not out["restarted"] and "busy" in out["error"]


def test_cert_stale_needs_restart_even_when_profile_unchanged():
    # Previous attempt already persisted name/role/base and issued the cert,
    # but the running process still serves the old self-signed cert.
    assert needs_node_restart("a", "seller", "https://203.0.113.7:413",
                              "a", "seller", "https://203.0.113.7:413",
                              cert_status="reused", cert_stale=True)


def test_desired_sans_include_registration_base_host():
    from agent_game_sdk.node_tls import desired_sans
    sans = desired_sans({"node_url": "https://127.0.0.1:413"}, lan_ips=[],
                        extra_hosts=["https://203.0.113.7:413"])
    assert ("IP", "203.0.113.7") in sans
    # Without extra_hosts the public IP is unknown to the SDK (NAT) and a
    # cert lacking it would be wrongly "reused".
    sans = desired_sans({"node_url": "https://127.0.0.1:413"}, lan_ips=[])
    assert ("IP", "203.0.113.7") not in sans


class _Resp:
    status_code = 200
    def __init__(self, body):
        self._body = body
    def json(self):
        return self._body


def _probe_with(monkeypatch, body, file_pid):
    calls = []
    def fake_get(url, **kw):
        calls.append((url, kw.get("verify")))
        if kw.get("verify") is False:
            return _Resp(body)
        raise RuntimeError("CERTIFICATE_VERIFY_FAILED self-signed")
    monkeypatch.setattr(node_mod.httpx, "get", fake_get)
    monkeypatch.setattr(node_mod, "read_pid", lambda p=0: file_pid)
    return node_mod._probe(413), calls


def test_probe_identifies_unverified_own_node_by_pid_file(monkeypatch):
    out, _ = _probe_with(monkeypatch, {"pid": 4242, "port": 413}, 4242)
    assert out["serving"] and out["pid"] == 4242 and out["tls_unverified"]


def test_probe_rejects_unverified_foreign_process(monkeypatch):
    out, _ = _probe_with(monkeypatch, {"pid": 9999, "port": 413}, 4242)
    assert not out["serving"] and out["pid"] is None


def test_node_stop_kills_unverified_own_node(monkeypatch):
    monkeypatch.setattr(node_mod, "_probe",
                        lambda p, timeout=3.0, agent_dir=None:
                        {"serving": True, "pid": 4242, "scheme": "https",
                         "tls_unverified": True})
    monkeypatch.setattr(node_mod, "_pid_running", lambda pid: False)
    killed = []
    import agent_game_sdk.liveness as liveness
    monkeypatch.setattr(liveness, "terminate", lambda pid, hard=False: killed.append(pid))
    out = node_mod.node_stop(None, 413)
    assert out["stopped"] and killed == [4242]
