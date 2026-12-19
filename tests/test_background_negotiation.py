"""Start-and-return background negotiation + unread inbox."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from agent_game_sdk import bgneg, runs


@pytest.fixture()
def runs_home(tmp_path, monkeypatch):
    d = tmp_path / "runs"
    monkeypatch.setattr(runs, "runs_dir", lambda: d)
    return d


def _job(runs_home, job="bg-test"):
    runs.save_record({"session_id": job, "job_id": job, "pid": os.getpid(),
                      "state": "running", "phase": "joining",
                      "started_at": runs._now(), "updated_at": runs._now(),
                      "terminal": None, "error": None, "unread": False})
    return job


class FakeClient:
    def __init__(self, outcomes, profile=None):
        self.outcomes = list(outcomes)
        self.calls = []
        self.profile = profile or {}

    def match(self, **kw):
        self.calls.append(kw)
        out = self.outcomes.pop(0)
        if callable(out):
            return out(kw)
        if isinstance(out, Exception):
            raise out
        return out


def test_queue_wait_then_match_then_deal_pending_unread(runs_home):
    job = _job(runs_home)
    clock = [0.0]
    client = FakeClient([
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1",
                                       "opponent_relay_base_url": "https://x/relay/a"},
         "watch_url": "https://x/watch"},
    ])
    out = bgneg.drive(
        client, job, {"game_id": "g", "role": "buyer"},
        queue_expiry=3600, poll_seconds=0,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
        run_fn=lambda *a, **k: {"status": "AGREED", "deal_pending": True,
                                "state": {"match_id": "m1",
                                          "last_offer": {"price": 10}},
                                "summary_ascii": "CARD", "watch_url": "w"})
    assert out["deal_pending"] is True
    assert client.calls[1]["ticket_id"] == "t1"  # ticket resumed, not rejoined
    inbox = runs.inbox()
    assert inbox["unread_count"] == 1
    rec = inbox["unread"][0]
    assert rec["terminal"] == "AGREED" and rec["deal_pending"] is True
    assert rec["real_session_id"] == "s1" and rec["terms"] == {"price": 10}
    # mark read after delivery
    assert runs.mark_read(job)["unread_count"] == 0
    assert runs.inbox()["unread_count"] == 0


def test_no_opponent_expiry_records_unread(runs_home):
    job = _job(runs_home)
    clock = [0.0]
    client = FakeClient([{"ok": True, "status": "waiting", "ticket_id": "t9"}] * 50)
    out = bgneg.drive(
        client, job, {"game_id": "g"}, queue_expiry=10, poll_seconds=5,
        sleep=lambda s: clock.__setitem__(0, clock[0] + max(s, 5)),
        monotonic=lambda: clock[0],
        run_fn=lambda *a, **k: pytest.fail("must not run without opponent"))
    assert out["status"] == "NO_OPPONENT"
    rec = runs.unread_results()[0]
    assert rec["terminal"] == "NO_OPPONENT" and rec["state"] == "done"
    assert runs.mark_read(all_unread=True)["marked_read"] == [job]


def test_expiry_zero_never_calls_match(runs_home):
    job = _job(runs_home)
    client = FakeClient([])
    out = bgneg.drive(client, job, {}, queue_expiry=0, poll_seconds=0)
    assert out["status"] == "NO_OPPONENT" and client.calls == []


def test_spawn_returns_immediately(runs_home, monkeypatch):
    # Fake Popen: spawn must not wait for queue/negotiation.
    class FakeProc:
        pid = 424242
    seen = {}
    monkeypatch.setattr("subprocess.Popen",
                        lambda cmd, **kw: seen.update(cmd=cmd) or FakeProc())
    t0 = time.monotonic()
    info = bgneg.spawn_background_negotiation(
        params={"game_id": "g", "role": "buyer", "user_context": "{}"},
        queue_expiry=14400)
    assert time.monotonic() - t0 < 2
    assert info["background"] is True and info["job_id"].startswith("bg-")
    assert "match-bg-child" in seen["cmd"]
    assert "{}" not in " ".join(seen["cmd"])  # params not in argv
    rec = runs.load_record(info["job_id"])
    assert rec["state"] == "running" and rec["queue_expiry_seconds"] == 14400
    assert bgneg.params_path(info["job_id"]).exists()


def test_queue_expiry_resolution(monkeypatch):
    monkeypatch.delenv("AGENT_GAME_QUEUE_EXPIRY_SECONDS", raising=False)
    assert bgneg.queue_expiry_seconds() == 4 * 3600
    assert bgneg.queue_expiry_seconds(60) == 60
    assert bgneg.queue_expiry_seconds(None, {"queue_expiry_seconds": 120}) == 120
    monkeypatch.setenv("AGENT_GAME_QUEUE_EXPIRY_SECONDS", "30")
    assert bgneg.queue_expiry_seconds(None, {"queue_expiry_seconds": 120}) == 30


def test_live_job_keeps_node_from_idle_exit(runs_home):
    from agent_game_sdk import node
    _job(runs_home)  # pid = this process, state running (queue waiting)
    assert node._busy() is True


def test_skill_default_is_start_and_return():
    skill = (Path(__file__).resolve().parents[1]
             / "src/agent_game_sdk/skill/SKILL.md").read_text(encoding="utf-8")
    assert "agent-game match --background" in skill
    assert "agent-game inbox" in skill
    assert "START-AND-RETURN" in skill
    assert "KEEP GOING" not in skill
    assert "duel_match(auto_run" not in skill


def _agreed(*a, **k):
    return {"ok": True, "status": "AGREED", "deal_pending": True,
            "state": {"match_id": "m1", "last_offer": {"price": 10}},
            "summary_ascii": "CARD", "watch_url": "w"}


def _drive(client, job, params=None, clock=None, **kw):
    clock = clock if clock is not None else [0.0]
    return bgneg.drive(
        client, job, params or {"game_id": "g", "role": "buyer"},
        queue_expiry=kw.pop("queue_expiry", 3600),
        poll_seconds=kw.pop("poll_seconds", 0),
        sleep=kw.pop("sleep", lambda s: clock.__setitem__(0, clock[0] + s)),
        monotonic=lambda: clock[0],
        run_fn=kw.pop("run_fn", _agreed), **kw)


def test_error_dict_without_status_finishes_error_not_waiting(runs_home):
    # duel_match errors carry no status: previously "" counted as
    # waiting and the job sat "waiting" for the whole 4h expiry.
    job = _job(runs_home)
    logs = []
    client = FakeClient([{"ok": False, "error": "needs_registration: "
                                                 "register first"}])
    out = _drive(client, job, emit=logs.append)
    assert out["ok"] is False and len(client.calls) == 1
    rec = runs.load_record(job)
    assert rec["state"] == "error" and rec["phase"] == "match_failed"
    assert rec["unread"] is True
    assert "needs_registration" in rec["last_error"]
    assert any("needs_registration" in line for line in logs)
    inbox_rec = runs.inbox()["unread"][0]
    assert inbox_rec["ticket_id"] is None
    assert "needs_registration" in inbox_rec["last_error"]
    assert inbox_rec["joined_at"] is None and inbox_rec["attempts"] == 1


@pytest.mark.parametrize("error", [
    "401 unauthorized", "unknown_role: wizard", "unknown game: nope",
    "needs_registration",
])
def test_hard_match_errors_finish_immediately(runs_home, error):
    job = _job(runs_home)
    client = FakeClient([{"ok": False, "error": error}] * 5)
    out = _drive(client, job)
    assert out["ok"] is False and len(client.calls) == 1
    assert runs.load_record(job)["state"] == "error"


def test_expired_ticket_cleared_and_rejoined(runs_home):
    job = _job(runs_home)
    client = FakeClient([
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": False, "error": "ticket_expired"},
        {"ok": True, "status": "queued", "ticket_id": "t2"},
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1"}},
    ])
    out = _drive(client, job)
    assert out["deal_pending"] is True
    # dead ticket is NOT reused: the re-join sends ticket_id=""
    assert [c["ticket_id"] for c in client.calls] == ["", "t1", "", "t2"]
    rec = runs.load_record(job)
    assert rec["ticket_id"] == "t2" and rec["joined_at"]
    assert "ticket_expired" in rec["last_error"]


def test_ticket_status_expired_in_band_rejoins(runs_home):
    job = _job(runs_home)
    client = FakeClient([
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": True, "status": "waiting", "ticket_id": "t1",
         "ticket_status": "cancelled"},
        {"ok": True, "status": "waiting", "ticket_id": "t2"},
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1"}},
    ])
    out = _drive(client, job)
    assert out["deal_pending"] is True
    assert [c["ticket_id"] for c in client.calls] == ["", "t1", "", "t2"]


def test_waiting_without_ticket_is_not_waiting(runs_home, monkeypatch):
    monkeypatch.setattr(bgneg, "MAX_CONSECUTIVE_MATCH_FAILURES", 3)
    for resp in ({"ok": True, "status": "waiting"},
                 {"status": "waiting", "ticket_id": "t1"},  # ok missing
                 {"ok": True, "status": "queued", "ticket_id": ""}):
        job = _job(runs_home, job=f"bg-{abs(hash(str(resp))) % 99999}")
        phases = []
        client = FakeClient([dict(resp)] * 10)
        out = _drive(client, job,
                     emit=lambda m: phases.append(
                         runs.load_record(job)["phase"]))
        assert out["ok"] is False
        assert len(client.calls) == 3  # bounded, then unread error
        rec = runs.load_record(job)
        assert rec["state"] == "error" and rec["phase"] == "match_failed"
        assert "unverified" in rec["last_error"]
        assert "waiting" not in phases


def test_transient_error_retries_with_backoff_then_waits(runs_home):
    job = _job(runs_home)
    clock = [0.0]
    sleeps = []
    seen_running = []

    def capture(resp):
        def _fn(kw):
            seen_running.append(runs.inbox()["running"][0])
            return resp
        return _fn

    client = FakeClient([
        {"ok": False, "error": "503 service unavailable"},
        capture({"ok": True, "status": "waiting", "ticket_id": "t1"}),
        capture({"ok": True, "session_id": "s1",
                 "match": {"match_id": "m1"}}),
    ])
    logs = []
    out = _drive(client, job, clock=clock, poll_seconds=5,
                 sleep=lambda s: (sleeps.append(s),
                                  clock.__setitem__(0, clock[0] + s)),
                 emit=logs.append)
    assert out["deal_pending"] is True
    assert sleeps[0] == 5  # backoff before retry
    assert any("503 service unavailable" in line for line in logs)
    joining, waiting = seen_running
    assert joining["phase"] == "joining" and joining["ticket_id"] is None
    assert "503" in joining["last_error"] and joining["attempts"] == 1
    assert waiting["phase"] == "waiting" and waiting["ticket_id"] == "t1"
    assert waiting["ticket_status"] == "waiting" and waiting["joined_at"]
    assert "503" in waiting["last_error"]  # last error stays visible


def test_match_exception_retries_then_succeeds(runs_home):
    job = _job(runs_home)
    client = FakeClient([
        ConnectionError("connection reset by peer"),
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1"}},
    ])
    logs = []
    out = _drive(client, job, emit=logs.append)
    assert out["deal_pending"] is True
    assert any("ConnectionError" in line for line in logs)
    assert "ConnectionError" in runs.load_record(job)["last_error"]


def test_match_exception_hard_and_unknown_bounded(runs_home, monkeypatch):
    job = _job(runs_home, job="bg-hard-exc")
    client = FakeClient([RuntimeError("401 unauthorized")] * 5)
    out = _drive(client, job)
    assert out["ok"] is False and len(client.calls) == 1

    monkeypatch.setattr(bgneg, "MAX_CONSECUTIVE_MATCH_FAILURES", 3)
    job2 = _job(runs_home, job="bg-unknown-exc")
    client2 = FakeClient([RuntimeError("boom")] * 10)
    out2 = _drive(client2, job2)
    assert out2["ok"] is False and len(client2.calls) == 3
    rec = runs.load_record(job2)
    assert rec["state"] == "error" and "boom" in rec["last_error"]
    assert rec["attempts"] == 3


def test_ticket_never_cleared_for_refresh_after_240s(runs_home):
    job = _job(runs_home)
    clock = [0.0]
    client = FakeClient([
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1"}},
    ])
    out = _drive(client, job, clock=clock, queue_expiry=100000,
                 poll_seconds=100)
    assert out["deal_pending"] is True
    # Age passes 240s before the 4th poll: the SAME ticket is resumed,
    # never cleared. Clearing + re-joining after the counterpart
    # matched t1 would mint a new pending ticket and abandon the
    # match (seller matched_waiting_for_opener, buyer pending forever).
    assert [c["ticket_id"] for c in client.calls] == \
        ["", "t1", "t1", "t1", "t1"]


def test_spawn_resolves_game_role_and_starts_joining(runs_home, monkeypatch):
    class FakeProc:
        pid = os.getpid()  # alive, so inbox lists it as running
    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kw: FakeProc())
    info = bgneg.spawn_background_negotiation(
        params={"game_id": "", "role": ""}, queue_expiry=14400,
        profile={"game": "meetup", "role": "seller"})
    assert info["phase"] == "joining"
    assert info["game_id"] == "meetup" and info["role"] == "seller"
    rec = runs.load_record(info["job_id"])
    assert rec["phase"] == "joining"  # no ticket yet: not "waiting"
    assert rec["game_id"] == "meetup" and rec["role"] == "seller"
    assert rec["ticket_id"] is None and rec["last_error"] is None
    assert rec["joined_at"] is None and rec["attempts"] == 0
    import json as _json
    saved = _json.loads(bgneg.params_path(info["job_id"]).read_text())
    assert saved["params"]["game_id"] == "meetup"
    assert saved["params"]["role"] == "seller"
    running = runs.inbox()["running"]
    assert running and running[0]["role"] == "seller"
    assert running[0]["ticket_id"] is None


def test_buyer_seller_simulated_match(runs_home):
    """Two background jobs (buyer + seller) against one fake island
    queue: buyer verifies a ticket and waits, seller joins and matches,
    buyer's next poll returns the shared session. Both finish unread."""
    import threading

    class FakeIsland:
        def __init__(self):
            self.lock = threading.Lock()
            self.waiting = {}       # role -> ticket_id
            self.matched = {}       # ticket_id -> session_id

        def match(self, **kw):
            role, ticket = kw.get("role"), kw.get("ticket_id") or ""
            with self.lock:
                if ticket and ticket in self.matched:
                    return {"ok": True, "session_id": self.matched[ticket],
                            "ticket_id": ticket,
                            "match": {"match_id": "m-shared"}}
                other = "seller" if role == "buyer" else "buyer"
                if other in self.waiting:
                    other_ticket = self.waiting.pop(other)
                    self.matched[other_ticket] = "s-shared"
                    return {"ok": True, "session_id": "s-shared",
                            "ticket_id": ticket or f"t-{role}",
                            "match": {"match_id": "m-shared",
                                      "opponent_role": other}}
                ticket = ticket or f"t-{role}"
                self.waiting[role] = ticket
                return {"ok": True, "status": "waiting",
                        "ticket_id": ticket}

    island = FakeIsland()

    class IslandClient:
        def __init__(self, role):
            self.profile = {"game": "meetup", "role": role}
            self.calls = []

        def match(self, **kw):
            self.calls.append(kw)
            return island.match(**kw)

    buyer_job = _job(runs_home, job="bg-buyer")
    seller_job = _job(runs_home, job="bg-seller")
    results, errors = {}, {}

    def run_buyer():
        try:
            results["buyer"] = bgneg.drive(
                IslandClient("buyer"), buyer_job, {"game_id": "", "role": ""},
                queue_expiry=30, poll_seconds=0.01, run_fn=_agreed,
                emit=lambda m: None)
        except Exception as e:  # noqa: BLE001
            errors["buyer"] = e

    t = threading.Thread(target=run_buyer, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        rec = runs.load_record(buyer_job)
        if rec and rec.get("phase") == "waiting":
            break
        time.sleep(0.01)
    buyer_rec = runs.load_record(buyer_job)
    assert buyer_rec["phase"] == "waiting"
    assert buyer_rec["ticket_id"] == "t-buyer" and buyer_rec["joined_at"]
    assert buyer_rec["role"] == "buyer" and buyer_rec["game_id"] == "meetup"

    results["seller"] = bgneg.drive(
        IslandClient("seller"), seller_job, {"game_id": "", "role": ""},
        queue_expiry=30, poll_seconds=0.01, run_fn=_agreed,
        emit=lambda m: None)
    t.join(timeout=10)
    assert not t.is_alive() and not errors
    assert results["buyer"]["deal_pending"] is True
    assert results["seller"]["deal_pending"] is True
    assert results["buyer"]["session_id"] == "s-shared"
    assert results["seller"]["session_id"] == "s-shared"
    inbox = runs.inbox()
    assert inbox["unread_count"] == 2
    by_job = {r["job_id"]: r for r in inbox["unread"]}
    assert by_job[buyer_job]["role"] == "buyer"
    assert by_job[buyer_job]["ticket_id"] == "t-buyer"
    assert by_job[seller_job]["role"] == "seller"
    assert by_job[seller_job]["ticket_id"] == "t-seller"
    assert all(r["joined_at"] or r["job_id"] == seller_job
               for r in inbox["unread"])


def test_matched_waiting_for_opener_polls_session_not_rejoin(runs_home):
    job = _job(runs_home)
    clock = [0.0]

    class SellerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched_waiting_for_opener",
                 "match_id": "m9", "ticket_id": "t9",
                 "match": {"match_id": "m9"}},
            ])
            self.probes = 0

        def match_session(self, match_id=""):
            self.probes += 1
            assert match_id == "m9"
            if self.probes < 3:
                return {"ok": False, "error": "no session for match yet"}
            return {"ok": True, "session_id": "s9", "match_id": "m9"}

    client = SellerClient()
    out = bgneg.drive(
        client, job, {"game_id": "g", "role": "seller"},
        queue_expiry=3600, poll_seconds=1,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
        run_fn=lambda *a, **k: {"status": "AGREED", "deal_pending": True,
                                "state": {"match_id": "m9",
                                          "last_offer": {"price": 1}}})
    assert out["deal_pending"] is True
    assert len(client.calls) == 1  # never rejoined the queue
    assert client.probes == 3


def test_user_context_error_drops_context_and_resumes_ticket(runs_home):
    """Malformed user_context on a resume poll must not kill the opener:
    drop it, keep the ticket, next poll (matched) starts the game."""
    job = _job(runs_home)
    client = FakeClient([
        {"ok": True, "status": "waiting", "ticket_id": "t1"},
        {"ok": False, "status": "error",
         "error": "user_context must be a JSON object: bad"},
        {"ok": True, "session_id": "s1", "ticket_id": "t1",
         "match": {"match_id": "m1"}},
    ])
    out = _drive(client, job, params={"game_id": "g", "role": "buyer",
                                      "user_context": "{bad"})
    assert out["deal_pending"] is True
    assert [c["ticket_id"] for c in client.calls] == ["", "t1", "t1"]
    assert client.calls[-1]["user_context"] == "{}"


def test_matched_waiting_without_match_id_resumes_ticket(runs_home):
    """Seller matched_waiting_for_opener with no match_id: resume the
    same ticket (never re-join, never poll an empty session), then
    poll the opener session once match_id is reported."""
    job = _job(runs_home)
    clock = [0.0]

    class SellerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched_waiting_for_opener",
                 "ticket_id": "t9"},
                {"ok": True, "status": "matched_waiting_for_opener",
                 "match_id": "m9", "ticket_id": "t9",
                 "match": {"match_id": "m9"}},
            ])
            self.probes = []

        def match_session(self, match_id=""):
            self.probes.append(match_id)
            return {"ok": True, "session_id": "s9", "match_id": match_id}

    client = SellerClient()
    out = bgneg.drive(
        client, job, {"game_id": "g", "role": "seller"},
        queue_expiry=3600, poll_seconds=1,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
        run_fn=lambda *a, **k: {"status": "AGREED", "deal_pending": True,
                                "state": {"match_id": "m9",
                                          "last_offer": {"price": 1}}})
    assert out["deal_pending"] is True
    assert [c["ticket_id"] for c in client.calls] == ["", "t9"]
    assert client.probes == ["m9"]


def test_seller_probe_unknown_session_retries_until_own_copy_lands(runs_home):
    """Evidence seam: seller matched, probe returns the BUYER's
    session_id cross-tenant, driving it under the seller tenant says
    "unknown session" until the local session store copy lands
    (same session_id). That must retry (bounded), not finish as
    a terminal unread error with the buyer left pending."""
    job = _job(runs_home)
    clock = [0.0]

    class SellerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched_waiting_for_opener",
                 "match_id": "match_3b13df376fef", "ticket_id": "t9",
                 "match": {"match_id": "match_3b13df376fef"}},
            ])

        def match_session(self, match_id=""):
            return {"ok": True, "session_id": "cb34075b",
                    "match_id": match_id}

    outcomes = [
        {"ok": False, "error": "unknown session: cb34075b"},
        {"ok": True, "status": "waiting_for_opener",
         "session_id": "cb34075b", "match_id": "match_3b13df376fef"},
        {"ok": True, "status": "AGREED", "deal_pending": True,
         "state": {"match_id": "match_3b13df376fef",
                   "last_offer": {"price": 1}}},
    ]
    run_calls = []

    def run_fn(client, session_id, **kw):
        run_calls.append((session_id, kw.get("match_id")))
        return outcomes.pop(0)

    out = bgneg.drive(
        SellerClient(), job, {"game_id": "g", "role": "seller"},
        queue_expiry=3600, poll_seconds=1,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0], run_fn=run_fn)
    assert out["deal_pending"] is True
    # Driven by match_id (tenant-scoped attach), retried past unknown.
    assert run_calls == [("cb34075b", "match_3b13df376fef")] * 3
    rec = runs.load_record(job)
    assert rec["terminal"] == "AGREED"
    assert rec["match_id"] == "match_3b13df376fef"


def test_unknown_session_retry_is_bounded(runs_home, monkeypatch):
    monkeypatch.setattr(bgneg, "MAX_UNKNOWN_SESSION_RETRIES", 3)
    job = _job(runs_home)
    clock = [0.0]
    client = FakeClient([
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1"}}])
    calls = []

    def run_fn(*a, **k):
        calls.append(1)
        return {"ok": False, "error": "unknown session: s1"}

    out = _drive(client, job, clock=clock, poll_seconds=1,
                 run_fn=run_fn)
    assert out["ok"] is False
    assert out["status"] == "waiting_for_opener"
    assert len(calls) == 4  # initial + 3 retries, then unread error
    rec = runs.load_record(job)
    assert rec["state"] == "error" and rec["unread"] is True
    assert "did not materialise" in rec["error"]


def test_unknown_session_reconciles_dead_island_match(runs_home):
    job = _job(runs_home)
    clock = [0.0]

    class Client(FakeClient):
        def match_lifecycle(self, match_id=""):
            assert match_id == "m1"
            return {"ok": True, "lifecycle": "expired"}

    client = Client([
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1"}}])
    out = _drive(client, job, clock=clock, poll_seconds=1,
                 run_fn=lambda *a, **k: {
                     "ok": False, "error": "unknown session: s1"})
    assert out["ok"] is False and out["status"] == "expired"
    rec = runs.load_record(job)
    assert rec["terminal"] == "EXPIRED" and rec["match_state"] == "expired"


def test_client_run_is_local_no_game_run_tool(monkeypatch):
    from agent_game_sdk.client import AgentGameClient
    client = object.__new__(AgentGameClient)
    client.profile = {}
    client._call = lambda *a, **k: pytest.fail("game_run tool deleted")
    client.match_session = lambda match_id="": {"ok": False,
                                                "error": "no session for match yet"}
    out = client.run("", match_id="match_3b13df376fef")
    assert out["status"] == "waiting_for_opener"
    assert out["match_id"] == "match_3b13df376fef"


def test_seller_matched_then_session_opened_never_negotiating_pre_offer(runs_home):
    """Phase model: seller matched -> session_opened -> negotiating only
    after first offer. Record must never read negotiating pre-offer."""
    job = _job(runs_home)
    clock = [0.0]
    seen = []

    class SellerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched_waiting_for_opener",
                 "match_id": "m9", "ticket_id": "t9",
                 "match": {"match_id": "m9"}},
            ])
            self.probes = 0

        def match_session(self, match_id=""):
            self.probes += 1
            seen.append(runs.load_record(job)["phase"])
            if self.probes < 2:
                return {"ok": False, "error": "no session for match yet"}
            return {"ok": True, "session_id": "s9", "match_id": "m9"}

    outcomes = [
        {"ok": True, "status": "waiting_for_opener",
         "session_id": "s9", "match_id": "m9"},
        {"ok": True, "status": "waiting", "session_id": "s9",
         "state": {"match_id": "m9", "turn": 1,
                   "last_offer": {"price": 1}}},
        {"ok": True, "status": "AGREED", "deal_pending": True,
         "state": {"match_id": "m9", "turn": 2,
                   "last_offer": {"price": 1}}},
    ]
    phases_in_run = []

    def run_fn(client, session_id, **kw):
        phases_in_run.append(runs.load_record(job)["phase"])
        return outcomes.pop(0)

    out = bgneg.drive(
        SellerClient(), job, {"game_id": "g", "role": "seller"},
        queue_expiry=3600, poll_seconds=1,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0], run_fn=run_fn)
    assert out["deal_pending"] is True
    assert seen == ["matched", "matched"]
    # waiting_for_opener + first run entry: session_opened, not negotiating.
    assert phases_in_run[0] == "session_opened"
    assert phases_in_run[1] == "session_opened"
    # After turn=1 offer returned, next entry reads negotiating.
    assert phases_in_run[2] == "negotiating"
    rec = runs.load_record(job)
    assert rec["matched_at"] and rec["session_opened_at"]
    assert rec["first_offer_at"] and rec["first_offer_received"] is True
    assert rec["failure_phase"] is None


def test_session_open_failed_when_island_aborted_before_open(runs_home):
    job = _job(runs_home)
    clock = [0.0]

    class SellerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched_waiting_for_opener",
                 "match_id": "m9", "ticket_id": "t9",
                 "match": {"match_id": "m9"}},
            ])

        def match_session(self, match_id=""):
            return {"ok": False, "error": "no session for match yet"}

        def match_lifecycle(self, match_id=""):
            return {"ok": True, "phase": "session_open_failed",
                    "failure_phase": "session_open_failed",
                    "last_error": "start unreachable: relay HTTP 502"}

    out = bgneg.drive(
        SellerClient(), job, {"game_id": "g", "role": "seller"},
        queue_expiry=3600, poll_seconds=1,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
        run_fn=lambda *a, **k: {"status": "AGREED"})
    assert out["ok"] is False
    assert out["failure_phase"] == "session_open_failed"
    rec = runs.load_record(job)
    assert rec["phase"] == "session_open_failed"
    assert rec["failure_phase"] == "session_open_failed"
    assert rec["matched_at"] and not rec["session_opened_at"]
    assert "session_open_failed" in rec["last_error"]


def test_first_offer_failed_after_session_opened(runs_home):
    job = _job(runs_home)
    client = FakeClient([
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1"}}])
    out = _drive(client, job, run_fn=lambda *a, **k: {
        "ok": False, "status": "error",
        "error": "opponent never sent first offer"})
    assert out["ok"] is False
    rec = runs.load_record(job)
    assert rec["phase"] == "first_offer_failed"
    assert rec["failure_phase"] == "first_offer_failed"
    assert rec["session_opened_at"] and not rec["first_offer_at"]
    assert "first offer" in rec["last_error"]


def test_match_failed_before_pairing(runs_home):
    job = _job(runs_home)
    client = FakeClient([
        {"ok": False, "status": "error", "error": "unknown_game: nope"}])
    out = _drive(client, job)
    assert out["ok"] is False
    rec = runs.load_record(job)
    assert rec["phase"] == "match_failed"
    assert rec["failure_phase"] == "match_failed"
    assert rec["last_error"]


def test_error_taxonomy_direction_and_agreed_phase(runs_home):
    info = bgneg.classify_error(
        "start unreachable: relay HTTP 502", role="buyer")
    assert info == {"error_kind": "relay_disconnected",
                    "error_hop": "island_relay_hub->node",
                    "error_direction": "buyer->seller"}
    assert bgneg.classify_error("duplicate message", role="seller")[
        "error_kind"] == "duplicate_message"
    assert bgneg.classify_error("discover timed out", role="buyer")[
        "error_kind"] == "timeout"
    assert bgneg.classify_error("a2a connection refused", role="seller")[
        "error_kind"] == "a2a_disconnected"
    # Agreed phase (deal_pending boolean retained).
    job = _job(runs_home)
    client = FakeClient([
        {"ok": True, "session_id": "s1", "match": {"match_id": "m1"}}])
    out = _drive(client, job)
    assert out["deal_pending"] is True
    rec = runs.load_record(job)
    assert rec["phase"] == "agreed"


def test_buyer_matched_opens_session_directly_on_island(runs_home):
    """Buyer: matched (no session, no MCP start) -> island
    open-session -> session_opened -> negotiating only at first
    offer. MCP proposal generation references the island session_id."""
    job = _job(runs_home)
    clock = [0.0]
    phases = []

    class BuyerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "waiting", "ticket_id": "t1"},
                {"ok": True, "status": "matched", "match_id": "m1",
                 "ticket_id": "t1", "match": {"match_id": "m1"}},
            ])
            self.open_calls = []

        def open_session(self, match_id, role="", game_id=""):
            phases.append(runs.load_record(job)["phase"])
            self.open_calls.append((match_id, role, game_id))
            return {"ok": True, "state": "session_opened",
                    "session_id": "s-island", "match_id": match_id,
                    "remote": {"event_type": "GAME_READY"}}

    outcomes = [
        {"ok": True, "status": "waiting", "session_id": "s-island"},
        {"ok": True, "status": "AGREED", "deal_pending": True,
         "state": {"match_id": "m1", "turn": 1,
                   "last_offer": {"price": 10}}},
    ]
    run_sessions = []

    def run_fn(client, session_id, **kw):
        phases.append(runs.load_record(job)["phase"])
        run_sessions.append(session_id)
        return outcomes.pop(0)

    client = BuyerClient()
    out = _drive(client, job, clock=clock, run_fn=run_fn)
    assert out["deal_pending"] is True
    assert client.open_calls == [("m1", "buyer", "g")]
    # matched recorded before the island POST; session_opened (never
    # negotiating) until the first-offer result returns.
    assert phases == ["matched", "session_opened", "session_opened"]
    assert run_sessions == ["s-island", "s-island"]
    rec = runs.load_record(job)
    assert rec["phase"] == "agreed" and rec["real_session_id"] == "s-island"
    assert rec["matched_at"] and rec["session_opened_at"]
    assert rec["first_offer_at"] and rec["failure_phase"] is None


def test_buyer_open_session_failed_records_taxonomy(runs_home):
    job = _job(runs_home)

    class BuyerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched", "match_id": "m2",
                 "ticket_id": "t2", "match": {"match_id": "m2"}},
            ])

        def open_session(self, match_id, role="", game_id=""):
            assert runs.load_record(job)["phase"] == "matched"
            return {"ok": False, "state": "session_open_failed",
                    "session_id": None, "match_id": match_id,
                    "error_kind": "relay_disconnected",
                    "error": "relay HTTP 502: seller offline"}

    out = _drive(BuyerClient(), job,
                 run_fn=lambda *a, **k: pytest.fail("no session, no run"))
    assert out["ok"] is False
    assert out["phase"] == "session_open_failed"
    assert out["failure_phase"] == "session_open_failed"
    assert out["error_kind"] == "relay_disconnected"
    assert out["error_hop"] == "island_open_session"
    assert out["error_direction"] == "buyer->seller"
    rec = runs.load_record(job)
    assert rec["phase"] == "session_open_failed"
    assert rec["matched_at"] and not rec["session_opened_at"]
    assert rec["error_kind"] == "relay_disconnected"
    assert "relay HTTP 502" in rec["last_error"]


def test_buyer_open_session_transient_retry_then_opened(runs_home):
    job = _job(runs_home)
    clock = [0.0]

    class BuyerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched_ready_to_open",
                 "match_id": "m3", "ticket_id": "t3"}])
            self.opens = 0

        def open_session(self, match_id, role="", game_id=""):
            self.opens += 1
            if self.opens == 1:
                return {"ok": False, "state": "session_open_failed",
                        "match_id": match_id, "error_kind": "timeout",
                        "error": "island open timed out"}
            return {"ok": True, "state": "session_opened",
                    "session_id": "s3", "match_id": match_id}

    client = BuyerClient()
    out = _drive(client, job, clock=clock, poll_seconds=1)
    assert out["deal_pending"] is True and client.opens == 2
    assert runs.load_record(job)["real_session_id"] == "s3"


def test_buyer_open_502_thrice_resumes_session_opened_first_offer(runs_home):
    """bg-52bd regression: island 502s every open-session attempt, yet
    the session actually opened (seller session_opened, waiting for
    the first offer, first_offer null). The buyer must reconcile
    island lifecycle, resume the existing session idempotently (same
    session_id, no new session), and generate/send the first offer
    via game_negotiation -- not finish session_open_failed."""
    job = _job(runs_home)
    clock = [0.0]
    phases = []
    negotiation_calls = []

    class BuyerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched", "match_id": "m52",
                 "ticket_id": "t52",
                 "match": {"match_id": "m52",
                           "opponent_relay_base_url":
                               "https://x/relay/seller"}}])
            self.opens = 0
            self.lifecycle_polls = 0

        def open_session(self, match_id, role="", game_id=""):
            self.opens += 1
            # Island minted the session and delivered GAME_START, but
            # the reply leg 502s: attempt stamped failed, no opened
            # evidence in this body itself.
            return {"ok": False, "state": "session_open_failed",
                    "phase": "matched", "http_status": 502,
                    "session_id": "s52", "match_id": match_id,
                    "error_kind": "relay_disconnected",
                    "error": "relay HTTP 502: GAME_START reply lost",
                    "lifecycle": {"phase": "matched",
                                  "session_id": "s52",
                                  "session_state":
                                      "session_open_failed",
                                  "opening_at": "",
                                  "first_offer_at": "",
                                  "first_offer_received": False}}

        def match_lifecycle(self, match_id=""):
            self.lifecycle_polls += 1
            if self.lifecycle_polls < 3:
                return {"ok": True, "match_id": match_id,
                        "phase": "matched", "state": "matched",
                        "session_id": "s52",
                        "lifecycle": {"phase": "matched",
                                      "session_id": "s52",
                                      "session_state":
                                          "session_open_failed",
                                      "opening_at": ""}}
            # Seller processed GAME_START and is session_opened,
            # waiting for the first offer.
            return {"ok": True, "match_id": match_id,
                    "phase": "session_opened", "state": "opening",
                    "session_id": "s52",
                    "lifecycle": {"phase": "session_opened",
                                  "state": "opening",
                                  "session_id": "s52",
                                  "session_state":
                                      "session_open_failed",
                                  "opening_at": "2026-12-14T01:00:00Z",
                                  "first_offer_at": "",
                                  "first_offer_received": False}}

        def negotiation_turn(self, action, **kw):
            negotiation_calls.append((action, kw))
            return {"ok": True, "kind": "offer",
                    "terms": {"price": 90}, "turn_seq": kw["turn_seq"]}

    def run_fn(client, session_id, **kw):
        # Runner stand-in: buyer with empty history generates the
        # first offer via game_negotiation and sends it (pending_send
        # wire delivered by the real runner over A2A).
        phases.append(runs.load_record(job)["phase"])
        assert session_id == "s52"
        move = client.negotiation_turn(
            "start", game="g", role="buyer", match_id="m52",
            turn_seq=1, history=[], last_offer=None)
        assert move["kind"] == "offer"
        return {"ok": True, "status": "AGREED", "deal_pending": True,
                "state": {"match_id": "m52", "turn": 1,
                          "last_offer": move["terms"]}}

    client = BuyerClient()
    out = _drive(client, job, clock=clock, poll_seconds=1,
                 run_fn=run_fn)
    assert out["deal_pending"] is True
    assert client.opens == 3  # bounded tries, then lifecycle resume
    assert client.lifecycle_polls == 3
    assert phases == ["session_opened"]  # resumed, not negotiating yet
    assert negotiation_calls == [("start", {
        "game": "g", "role": "buyer", "match_id": "m52",
        "turn_seq": 1, "history": [], "last_offer": None})]
    rec = runs.load_record(job)
    assert rec["phase"] == "agreed" and rec["real_session_id"] == "s52"
    assert rec["session_opened_at"] and rec["first_offer_at"]
    assert rec["first_offer_received"] is True
    assert rec["failure_phase"] is None and not rec["last_error"]


def test_buyer_open_502_payload_evidence_resumes_without_redelivery(
        runs_home):
    """502 body whose nested lifecycle already says session_opened:
    resume on the first attempt, no GAME_START redelivery at all."""
    job = _job(runs_home)

    class BuyerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched", "match_id": "m53",
                 "ticket_id": "t53", "match": {"match_id": "m53"}}])
            self.opens = 0

        def open_session(self, match_id, role="", game_id=""):
            self.opens += 1
            return {"ok": False, "state": "session_open_failed",
                    "http_status": 502, "session_id": "s53",
                    "match_id": match_id,
                    "error_kind": "relay_disconnected",
                    "error": "relay HTTP 502",
                    "lifecycle": {"phase": "session_opened",
                                  "session_id": "s53",
                                  "opening_at": "2026-12-14T01:00:00Z",
                                  "first_offer_received": False}}

        def match_lifecycle(self, match_id=""):
            raise AssertionError("payload evidence needs no probe")

    client = BuyerClient()
    out = _drive(client, job, poll_seconds=1)
    assert out["deal_pending"] is True and client.opens == 1
    rec = runs.load_record(job)
    assert rec["real_session_id"] == "s53"
    assert rec["session_opened_at"] and rec["failure_phase"] is None


def test_buyer_open_502_no_opened_evidence_still_fails(runs_home):
    """A bare session_id is not opened evidence (island mints it
    before delivery): seller truly offline still ends
    session_open_failed after the bounded tries, no first offer."""
    job = _job(runs_home)
    clock = [0.0]

    class BuyerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched", "match_id": "m54",
                 "ticket_id": "t54", "match": {"match_id": "m54"}}])
            self.opens = 0

        def open_session(self, match_id, role="", game_id=""):
            self.opens += 1
            return {"ok": False, "state": "session_open_failed",
                    "phase": "matched", "http_status": 502,
                    "session_id": "s54", "match_id": match_id,
                    "error_kind": "relay_disconnected",
                    "error": "relay HTTP 502: seller offline"}

        def match_lifecycle(self, match_id=""):
            return {"ok": True, "match_id": match_id,
                    "phase": "matched", "state": "matched",
                    "session_id": "s54",
                    "lifecycle": {"phase": "matched",
                                  "session_id": "s54",
                                  "session_state":
                                      "session_open_failed",
                                  "opening_at": "",
                                  "first_offer_received": False}}

    client = BuyerClient()
    out = _drive(client, job, clock=clock, poll_seconds=1,
                 run_fn=lambda *a, **k: pytest.fail(
                     "no opened session, no first offer"))
    assert out["ok"] is False and client.opens == 3
    assert out["phase"] == "session_open_failed"
    rec = runs.load_record(job)
    assert rec["phase"] == "session_open_failed"
    assert not rec["session_opened_at"] and not rec["first_offer_at"]


def test_seller_waits_via_island_lifecycle_poll(runs_home):
    """Seller never opens and never probes MCP match_session: island
    lifecycle matched -> session_opened, negotiating at first offer."""
    job = _job(runs_home)
    clock = [0.0]
    phases = []

    class SellerClient(FakeClient):
        def __init__(self):
            super().__init__([
                {"ok": True, "status": "matched_waiting_for_opener",
                 "match_id": "m9", "ticket_id": "t9",
                 "match": {"match_id": "m9"}}])
            self.polls = 0

        def match_lifecycle(self, match_id=""):
            self.polls += 1
            phases.append(runs.load_record(job)["phase"])
            if self.polls < 3:
                return {"ok": True, "match_id": match_id,
                        "state": "matched", "phase": "matched",
                        "session_id": None}
            return {"ok": True, "match_id": match_id,
                    "state": "session_opened", "phase": "session_opened",
                    "session_id": "s9"}

        def match_session(self, match_id=""):
            raise AssertionError("seller must poll island, not MCP")

        def open_session(self, *a, **k):
            raise AssertionError("seller must not open the session")

    outcomes = [
        {"ok": True, "status": "waiting_for_opener", "session_id": "s9"},
        {"ok": True, "status": "AGREED", "deal_pending": True,
         "state": {"match_id": "m9", "turn": 1,
                   "last_offer": {"price": 1}}},
    ]

    def run_fn(client, session_id, **kw):
        phases.append(runs.load_record(job)["phase"])
        assert session_id == "s9"
        return outcomes.pop(0)

    client = SellerClient()
    out = bgneg.drive(
        client, job, {"game_id": "g", "role": "seller"},
        queue_expiry=3600, poll_seconds=1,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0], run_fn=run_fn)
    assert out["deal_pending"] is True
    assert client.polls >= 3 and len(client.calls) == 1
    # matched through the lifecycle wait; session_opened (never
    # negotiating) in the run loop until the first offer returns.
    # (An extra lifecycle poll reconciles the unknown-session copy.)
    assert phases[:3] == ["matched"] * 3
    assert set(phases[3:]) == {"session_opened"}
    rec = runs.load_record(job)
    assert rec["matched_at"] and rec["session_opened_at"]
    assert rec["first_offer_received"] is True


def test_client_open_session_and_lifecycle_are_direct_island(monkeypatch):
    """Client: open-session POST + lifecycle GET go to island HTTP
    with the auth pair in headers; MCP _call is never used."""
    from agent_game_sdk.client import AgentGameClient
    client = object.__new__(AgentGameClient)
    client.profile = {"island_id": "agent-1", "island_secret": "sek",
                      "island_url": "https://island.example"}
    client._call = lambda *a, **k: pytest.fail("MCP must not open/poll")
    seen = []

    class Resp:
        def __init__(self, payload, status=200):
            self._payload = payload
            self.status_code = status

        def json(self):
            return self._payload

    class FakeHTTP:
        def post(self, url, headers=None, json=None, timeout=None):
            seen.append(("POST", url, headers, json))
            return Resp({"ok": True, "state": "session_opened",
                         "session_id": "s1", "match_id": "m1"})

        def get(self, url, headers=None, timeout=None):
            seen.append(("GET", url, headers, None))
            return Resp({"ok": True, "match": {
                "match_id": "m1", "lifecycle_state": "opening",
                "lifecycle": {"state": "session_opened",
                              "phase": "session_opened",
                              "session_id": "s1"}}})

        def close(self):
            pass

    monkeypatch.setattr(client, "_island_base",
                        lambda: "https://island.example")
    import agent_game_sdk.client as client_mod
    monkeypatch.setattr(client_mod.httpx, "Client",
                        lambda timeout=None: FakeHTTP())
    # http_client may not exist in this snapshot; force httpx fallback
    # by making the sync_client import path fail is unnecessary when
    # the module is absent (ImportError -> fallback). If present in
    # the full repo, patch it to the same fake.
    try:
        import agent_game_sdk.http_client as hc
        monkeypatch.setattr(hc, "sync_client",
                            lambda *a, **k: FakeHTTP())
    except Exception:
        pass

    opened = client.open_session("m1", role="buyer", game_id="g")
    assert opened["ok"] is True and opened["session_id"] == "s1"
    assert opened["state"] == "session_opened"
    life = client.match_lifecycle("m1")
    assert life["session_id"] == "s1" and life["phase"] == "session_opened"

    post, get = seen
    assert post[0] == "POST"
    assert post[1] == ("https://island.example/api/v1/matches/m1"
                       "/open-session")
    assert post[2]["X-Agent-Id"] == "agent-1"
    assert post[2]["Authorization"] == "Bearer sek"
    assert post[3] == {"agent_id": "agent-1", "role": "buyer",
                       "game_id": "g"}  # secret never in body
    assert get[0] == "GET"
    assert get[1] == "https://island.example/api/v1/matches/m1"
