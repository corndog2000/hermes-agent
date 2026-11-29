"""Auth-refusal exit path: a 401/403 handshake refusal is fatal for the spawn.

A remote-OAuth ticket (or token) spent on this spawn's env can never be fixed
by retrying with the SAME env, so the client raises ``AuthRejected`` instead of
looping; ``python -m toolhost`` maps that to exit 75 (EX_TEMPFAIL) so the
Desktop supervisor respawns the child — and the fresh spawn re-evaluates the
LOCALRUN_* bridge (fresh ticket). Other handshake failures (404, network
errors) stay ordinary retryable errors.
"""
from __future__ import annotations

import asyncio
import os
import signal
import sys
import types
from pathlib import Path

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"


def _status(code: int) -> InvalidStatus:
    return InvalidStatus(Response(status_code=code, reason_phrase="denied", headers=Headers()))


@pytest.fixture()
def toolhost(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import client as client_mod

        yield client_mod
    finally:
        sys.path.remove(str(PLUGIN_DIR))


def _client(toolhost, tmp_path, **overrides):
    cfg = toolhost.HostConfig(
        ws_url="wss://gw.example/api/plugins/local-run/ws",
        device_id="dev-1", device_name="laptop", state_dir=tmp_path / "state", **overrides,
    )
    return toolhost.ToolhostClient(cfg, host_version="0-test")


def _failing_connect(toolhost, monkeypatch, exc_factory):
    calls = []

    async def fake_connect(uri, **kwargs):
        calls.append(uri)
        raise exc_factory(len(calls))

    monkeypatch.setattr(toolhost, "connect", fake_connect)
    monkeypatch.setattr(toolhost, "next_backoff", lambda attempt: 0.0)
    return calls


@pytest.mark.parametrize("code", [401, 403])
def test_auth_refusal_raises_and_propagates(toolhost, tmp_path, monkeypatch, code):
    calls = _failing_connect(toolhost, monkeypatch, lambda n: _status(code))
    client = _client(toolhost, tmp_path)

    with pytest.raises(toolhost.HandshakeRefused):
        asyncio.run(client._run())

    assert calls == [client.config.ws_url]  # fatal: exactly one attempt


def test_other_handshake_failures_stay_retryable(toolhost, tmp_path, monkeypatch):
    def factory(n):
        if n == 1:
            return _status(404)

        # Second attempt: a plain network fault plus the stop signal — the
        # loop must treat it as retryable (retry now) and exit via _stopping.
        client.stop()
        return OSError("network down")

    calls = _failing_connect(toolhost, monkeypatch, factory)
    client = _client(toolhost, tmp_path)

    asyncio.run(client._run())  # returns cleanly, no AuthRejected

    assert len(calls) == 2


@pytest.fixture()
def launch(toolhost, monkeypatch):
    """``python -m toolhost`` env for main(); the WS transport pinned unless a test overrides it.
    ``events`` records checkpoint recovery (stubbed: the registry is process-wide)."""
    from tools.process_registry import process_registry
    from toolhost import __main__ as toolhost_main

    monkeypatch.setenv("LOCALRUN_WS_URL", "wss://gw.example/api/plugins/local-run/ws")
    monkeypatch.setenv("LOCALRUN_WS_TICKET", "t-1")
    monkeypatch.setenv("LOCALRUN_WS_HEADERS", '{"Authorization": "Bearer oauth-secret"}')
    monkeypatch.setenv("LOCALRUN_TRANSPORT", "ws")
    events: list = []
    monkeypatch.setattr(process_registry, "recover_from_checkpoint", lambda: events.append("recover") or 0)
    return types.SimpleNamespace(main=toolhost_main.main, events=events)


def test_main_maps_auth_rejection_to_exit_75(toolhost, launch, monkeypatch, capsys):
    monkeypatch.setattr(
        toolhost.ToolhostClient, "run_forever",
        lambda self: (_ for _ in ()).throw(toolhost.HandshakeRefused("HTTP 403")),
    )

    assert launch.main([]) == 75
    assert toolhost.AUTH_EXIT_CODE == 75
    assert "HTTP 403" in capsys.readouterr().err


def test_main_removes_credentials_before_tools_can_read_them(toolhost, launch, monkeypatch):
    """Tool children inherit os.environ; the model must not be able to print the session or ticket."""
    seen: dict = {}
    keys = ("LOCALRUN_WS_TICKET", "LOCALRUN_WS_HEADERS", "LOCALRUN_WS_URL")

    def run_forever(self):
        seen["config"] = (self.config.ws_ticket, self.config.ws_headers, self.config.ws_url)
        seen["env"] = {k: os.environ.get(k) for k in keys}

    monkeypatch.setattr(toolhost.ToolhostClient, "run_forever", run_forever)
    assert launch.main([]) == 0
    assert seen["config"][0] == "t-1" and seen["config"][1] == {"Authorization": "Bearer oauth-secret"}
    assert seen["env"] == dict.fromkeys(keys)


def test_main_without_a_local_channel_declines_every_prompt(toolhost, launch, monkeypatch):
    """A ToolHost the Desktop did not spawn (no LOCALRUN_PROMPT_NONCE) has nobody to ask."""
    seen: dict = {}

    def run_forever(self):
        seen["answer"] = self.prompts.ask("consent", {"title": "t", "description": "d"})
        seen["confirm"] = self.prompts.confirm

    monkeypatch.setenv("LOCALRUN_CONFIRM", "all")
    monkeypatch.setattr(toolhost.ToolhostClient, "run_forever", run_forever)
    assert launch.main([]) == 0
    assert seen == {"answer": None, "confirm": "all"}


def test_the_ticket_rides_the_subprotocol_never_the_url(toolhost, tmp_path, monkeypatch):
    offered: list = []

    async def fake_connect(uri, **kwargs):
        offered.append((uri, kwargs.get("subprotocols"), kwargs.get("additional_headers")))
        raise _status(403)

    monkeypatch.setattr(toolhost, "connect", fake_connect)
    client = _client(toolhost, tmp_path, ws_ticket="tkt-1", ws_headers={"Cookie": "s=1"})
    with pytest.raises(toolhost.HandshakeRefused):
        asyncio.run(client._run())
    assert offered == [("wss://gw.example/api/plugins/local-run/ws",
                        ["hermes-gateway-v1", "hermes-gateway-ticket.tkt-1"], [("Cookie", "s=1")])]


def test_a_ticketed_session_never_redials_in_process(toolhost, tmp_path, monkeypatch):
    calls = _failing_connect(toolhost, monkeypatch, lambda n: OSError("network down"))
    client = _client(toolhost, tmp_path, ws_ticket="tkt-1")
    with pytest.raises(toolhost.TicketSpent):
        asyncio.run(client._run())
    assert len(calls) == 1


def test_main_recovers_checkpointed_processes_before_the_first_hello(toolhost, launch, monkeypatch):
    monkeypatch.setattr(toolhost.ToolhostClient, "run_forever", lambda self: launch.events.append("serve"))

    assert launch.main([]) == 0
    assert launch.events == ["recover", "serve"]


def test_main_restores_signal_handlers_and_honours_an_early_stop(toolhost, launch, monkeypatch):
    before = signal.getsignal(signal.SIGINT)
    served: list = []

    def build_then_signal(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # SIGTERM while the client is being built

    original_init = toolhost.ToolhostClient.__init__
    monkeypatch.setattr(toolhost.ToolhostClient, "__init__", build_then_signal)
    monkeypatch.setattr(toolhost.ToolhostClient, "run_forever", lambda self: served.append(1))

    assert launch.main([]) == 0
    assert served == []
    assert signal.getsignal(signal.SIGINT) is before
