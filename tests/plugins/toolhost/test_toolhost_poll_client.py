"""PollClient transport loop: hello → work → dispatch → result POST, auth exit,
re-registration after a lost session — against a scripted fake HTTP client.

Also covers the WS client's ticket lifecycle rule: a spawn's ``LOCALRUN_WS_TICKET``
is spent after the first dial, so ticketed sessions never retry in-process
(AuthRejected → exit 75 → supervisor mints a fresh ticket), while unticketed
loopback/LAN dials keep the classic reconnect loop.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"


@pytest.fixture()
def toolhost(monkeypatch):
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from tools.process_registry import process_registry
        from toolhost import client as client_mod
        from toolhost import poll_client as poll_mod

        # main() adopts checkpointed processes into the process-wide registry; not in tests.
        monkeypatch.setattr(process_registry, "recover_from_checkpoint", lambda: 0)
        yield client_mod, poll_mod
    finally:
        sys.path.remove(str(PLUGIN_DIR))


@pytest.fixture()
def config(tmp_path):
    from toolhost import config as config_mod
    return config_mod.HostConfig(
        ws_url="wss://gw.example/api/plugins/local-run/ws", ws_ticket="t-1",
        device_id="dev-1", device_name="laptop",
        state_dir=tmp_path / "state",
        ws_headers={"authorization": "Bearer session-jwt"},
    )


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict:
        return self._payload


class _FakeHTTP:
    """Scripted httpx stand-in: each request pops one callable (method, url)."""

    def __init__(self):
        self.script: list = []
        self.sent: list[dict] = []

    def request(self, method, url, params=None, json=None, headers=None):
        self.sent.append({"method": method, "url": url, "params": params,
                          "json": json, "headers": dict(headers or {})})
        action = self.script.pop(0)
        return action(method, url)

    def posted_results(self) -> list[dict]:
        return [s["json"]["frame"] for s in self.sent
                if s["url"].endswith("poll/frame") and s["json"]["frame"].get("t") == "result"]


class _StubDispatcher:
    def __init__(self):
        self.frames: list[dict] = []
        self.cancelled: list[str] = []

    def submit(self, frame, send_chunk=None, gate=None):
        self.frames.append(frame)
        return lambda: {"t": "result", "id": frame.get("id"), "ok": True, "payload": "ran"}

    def cancel(self, call_id):
        self.cancelled.append(call_id)

    def shutdown(self, wait=False):
        pass


def _make(poll_mod, config, dispatcher, script) -> tuple:
    """script(fake, client_ref) → list of actions; client_ref is filled pre-run."""
    fake = _FakeHTTP()
    ref: dict = {}
    fake.script = list(script(fake, ref))
    client = poll_mod.PollClient(config, dispatcher=dispatcher, host_version="0-test",
                                 http_factory=lambda: fake)
    ref["client"] = client
    return client, fake


def _stop_now(fake, ref):
    def action(method, url):
        ref["client"].stop()
        return _Response(200, {"frames": []})
    return action


def test_poll_loop_delivers_call_and_posts_result(toolhost, config):
    _client_mod, poll_mod = toolhost
    call_frame = {"t": "call", "id": "c-9", "tool": "terminal",
                  "args": {"command": "echo hi"}, "timeout_secs": 5}
    dispatcher = _StubDispatcher()

    def wait_then_stop(fake, ref):
        def action(method, url):
            deadline = time.time() + 5
            while time.time() < deadline and not fake.posted_results():
                time.sleep(0.02)
            ref["client"].stop()
            return _Response(200, {"frames": []})
        return action

    client, fake = _make(poll_mod, config, dispatcher, lambda fake, ref: [
        lambda m, u: _Response(200, {"ok": True, "heartbeat_secs": 20, "poll_secret": "ps-1"}),  # hello
        lambda m, u: _Response(200, {"frames": [json.dumps(call_frame),        # work #1
                                                json.dumps({"t": "pong"})]}),
        wait_then_stop(fake, ref),                                              # work #2
    ])
    client.run_forever()

    hellos = [s for s in fake.sent if s["url"].endswith("poll/hello")]
    assert len(hellos) == 1 and hellos[0]["json"]["hello"]["t"] == "hello"
    assert hellos[0]["json"]["hello"]["device_id"] == "dev-1"
    assert hellos[0]["headers"] == {"authorization": "Bearer session-jwt"}
    # The wss dial URL becomes https for plain HTTP requests; the ticket is WS-only.
    assert hellos[0]["url"] == "https://gw.example/api/plugins/local-run/poll/hello"
    later = [s for s in fake.sent if not s["url"].endswith("poll/hello")]
    assert later and all(s["headers"]["X-LocalRun-Poll-Secret"] == "ps-1" for s in later)
    works = [s for s in later if s["url"].endswith("poll/work")]
    assert works[0]["params"] == {"wait": poll_mod.POLL_HOLD_SECS}
    frames = [s["json"] for s in later if s["url"].endswith("poll/frame")]
    assert frames == [{"frame": {"t": "result", "id": "c-9", "ok": True, "payload": "ran"}}]
    assert dispatcher.frames == [call_frame]


@pytest.mark.parametrize(("ws_url", "root"), [
    ("wss://gw.example/api/plugins/local-run/ws", "https://gw.example/api/plugins/local-run/poll/"),
    ("ws://127.0.0.1:9119/api/plugins/local-run/ws", "http://127.0.0.1:9119/api/plugins/local-run/poll/"),
])
def test_poll_root_maps_the_ws_scheme_to_http(toolhost, ws_url, root):
    _client_mod, poll_mod = toolhost
    assert poll_mod.poll_root(ws_url) == root


def test_poll_hello_without_a_poll_secret_does_not_register(toolhost, config):
    _client_mod, poll_mod = toolhost
    client, fake = _make(poll_mod, config, _StubDispatcher(), lambda fake, ref: [
        lambda m, u: _Response(200, {"ok": True, "heartbeat_secs": 20}),   # hello without a secret
        lambda m, u: (ref["client"].stop(), _Response(200, {"ok": True, "poll_secret": "ps"}))[1],
    ])
    client.run_forever()
    assert [s["url"].rsplit("/", 1)[1] for s in fake.sent] == ["hello", "hello"]  # never polled work


def test_poll_auth_refusal_exits_auth_rejected(toolhost, config):
    _client_mod, poll_mod = toolhost
    client, _fake = _make(poll_mod, config, _StubDispatcher(),
                          lambda fake, ref: [lambda m, u: _Response(401, {"detail": "bad-token"})])
    with pytest.raises(poll_mod.AuthRejected):
        client.run_forever()


def test_poll_lost_registration_re_hellos(toolhost, config):
    _client_mod, poll_mod = toolhost
    client, fake = _make(poll_mod, config, _StubDispatcher(), lambda fake, ref: [
        lambda m, u: _Response(200, {"ok": True, "poll_secret": "ps-1"}),  # hello #1
        lambda m, u: _Response(404, {"detail": "no poll registration"}),   # work → lost
        lambda m, u: _Response(200, {"ok": True, "poll_secret": "ps-2"}),  # hello #2
        _stop_now(fake, ref),                                              # work → exit
    ])
    client.run_forever()
    hellos = [s for s in fake.sent if s["url"].endswith("poll/hello")]
    assert len(hellos) == 2
    assert fake.sent[-1]["headers"]["X-LocalRun-Poll-Secret"] == "ps-2"  # the fresh registration's


def test_poll_cancel_is_handled_and_stray_frames_are_ignored(toolhost, config):
    _client_mod, poll_mod = toolhost
    dispatcher = _StubDispatcher()

    client, _fake = _make(poll_mod, config, dispatcher, lambda fake, ref: [
        lambda m, u: _Response(200, {"ok": True, "poll_secret": "ps-1"}),
        lambda m, u: _Response(200, {"frames": [
            json.dumps({"t": "prompt_answer", "id": "pr-1", "value": "hunter2"}),  # no such frame any more
            json.dumps({"t": "cancel", "id": "c-9"}),
            json.dumps({"t": "call"}),  # malformed-but-typed: unknown id, must not crash
        ]}),
        _stop_now(fake, ref),
    ])
    client.run_forever()
    assert dispatcher.frames == [{"t": "call"}]
    assert dispatcher.cancelled == ["c-9"]


# ---- WS client ticket lifecycle ----------------------------------------

def test_ticketed_session_failure_exits_immediately(toolhost, config):
    client_mod, _poll_mod = toolhost
    client = client_mod.ToolhostClient(config, host_version="0-test")  # config carries a ticket
    dials = []

    async def failing_session():
        dials.append(1)
        raise ConnectionError("socket died")

    client._session = failing_session
    with pytest.raises(client_mod.TicketSpent):
        client.run_forever()
    assert len(dials) == 1  # no in-process retry with a spent ticket


def test_ticketed_clean_session_end_also_exits(toolhost, config):
    client_mod, _poll_mod = toolhost
    client = client_mod.ToolhostClient(config, host_version="0-test")
    dials = []

    async def ended_session():
        dials.append(1)  # server closed the socket: _session returns normally

    client._session = ended_session
    with pytest.raises(client_mod.TicketSpent):
        client.run_forever()
    assert len(dials) == 1


def test_unticketed_url_keeps_reconnect_loop(toolhost, tmp_path):
    client_mod, _poll_mod = toolhost
    cfg = client_mod.HostConfig(
        ws_url="ws://127.0.0.1:9119/api/plugins/local-run/ws",
        device_id="dev-1", device_name="laptop", state_dir=tmp_path / "state",
    )
    client = client_mod.ToolhostClient(cfg, host_version="0-test")
    dials = []

    async def flaky_session():
        dials.append(1)
        if len(dials) == 1:
            raise ConnectionError("transient")
        client.stop()  # second dial ends the run cleanly

    client._session = flaky_session
    client.run_forever()  # would raise AuthRejected if the fail-fast applied here
    assert len(dials) == 2


def test_main_auto_falls_back_to_poll_when_ws_refused(toolhost, monkeypatch, capsys):
    """The proxy-refuses-WS scenario: an HTTP refusal of the WS upgrade must retry over
    long-poll in the same spawn instead of waiting for a supervisor respawn."""
    client_mod, poll_mod = toolhost
    from toolhost import __main__ as toolhost_main

    monkeypatch.setenv("LOCALRUN_WS_URL", "https://gw.example/api/plugins/local-run/ws")
    monkeypatch.setenv("LOCALRUN_WS_TICKET", "t")
    monkeypatch.delenv("LOCALRUN_TRANSPORT", raising=False)  # default "auto"
    monkeypatch.setattr(
        client_mod.ToolhostClient, "run_forever",
        lambda self: (_ for _ in ()).throw(client_mod.HandshakeRefused("HTTP 403")),
    )
    monkeypatch.setattr(poll_mod.PollClient, "run_forever", lambda self: None)

    assert toolhost_main.main([]) == 0
    err = capsys.readouterr().err
    assert "HTTP 403" in err and "falling back to HTTPS long-poll" in err


def test_main_auto_spent_ticket_respawns_on_ws(toolhost, monkeypatch, capsys):
    """A working WS session that dropped is not a refused upgrade: exit 75 for a fresh
    ticket, never a permanent switch to long-poll."""
    client_mod, poll_mod = toolhost
    from toolhost import __main__ as toolhost_main

    monkeypatch.setenv("LOCALRUN_WS_URL", "https://gw.example/api/plugins/local-run/ws")
    monkeypatch.setenv("LOCALRUN_WS_TICKET", "t")
    monkeypatch.delenv("LOCALRUN_TRANSPORT", raising=False)
    monkeypatch.setattr(
        client_mod.ToolhostClient, "run_forever",
        lambda self: (_ for _ in ()).throw(client_mod.TicketSpent("ticketed session ended")),
    )
    built = []
    monkeypatch.setattr(poll_mod, "PollClient", lambda *a, **k: built.append(1))

    assert toolhost_main.main([]) == 75
    assert not built
    assert "falling back" not in capsys.readouterr().err


def test_main_auto_exit75_when_poll_also_refused(toolhost, monkeypatch, capsys):
    client_mod, poll_mod = toolhost
    from toolhost import __main__ as toolhost_main

    monkeypatch.setenv("LOCALRUN_WS_URL", "https://gw.example/api/plugins/local-run/ws")
    monkeypatch.delenv("LOCALRUN_TRANSPORT", raising=False)
    monkeypatch.setattr(
        client_mod.ToolhostClient, "run_forever",
        lambda self: (_ for _ in ()).throw(client_mod.HandshakeRefused("HTTP 403")),
    )
    monkeypatch.setattr(
        poll_mod.PollClient, "run_forever",
        lambda self: (_ for _ in ()).throw(client_mod.AuthRejected("HTTP 401")),
    )

    assert toolhost_main.main([]) == 75
    err = capsys.readouterr().err
    assert "HTTP 401" in err


def test_main_explicit_ws_transport_does_not_fall_back(toolhost, monkeypatch, capsys):
    """LOCALRUN_TRANSPORT=ws is an operator override: a refusal exits 75 for the
    supervisor without silently switching transports."""
    client_mod, poll_mod = toolhost
    from toolhost import __main__ as toolhost_main

    monkeypatch.setenv("LOCALRUN_WS_URL", "wss://gw.example/api/plugins/local-run/ws")
    monkeypatch.setenv("LOCALRUN_TRANSPORT", "ws")
    monkeypatch.setattr(
        client_mod.ToolhostClient, "run_forever",
        lambda self: (_ for _ in ()).throw(client_mod.HandshakeRefused("HTTP 403")),
    )
    built = []
    monkeypatch.setattr(poll_mod, "PollClient",
                        lambda *a, **k: built.append(1))

    assert toolhost_main.main([]) == 75
    assert not built
    assert "falling back" not in capsys.readouterr().err
