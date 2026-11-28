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
import sys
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
    # ToolhostClient.__init__ builds a ToolDispatcher → disable_plugin_loading()
    # sets HERMES_SAFE_MODE process-wide; keep it out of later test files.
    monkeypatch.setenv("HERMES_SAFE_MODE", os.environ.get("HERMES_SAFE_MODE", ""))
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import client as client_mod

        yield client_mod
    finally:
        sys.path.remove(str(PLUGIN_DIR))


def _client(toolhost, tmp_path):
    cfg = toolhost.HostConfig(
        ws_url="wss://gw.example/api/plugins/local-run/ws", token="t",
        device_id="dev-1", device_name="laptop", state_dir=tmp_path / "state",
    )
    client = toolhost.ToolhostClient(cfg, host_version="0-test")
    # Reconnect sleeps would only slow the loop-exit assertions down.
    return client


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

    with pytest.raises(toolhost.AuthRejected):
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


def test_main_maps_auth_rejection_to_exit_75(toolhost, tmp_path, monkeypatch, capsys):
    from toolhost import __main__ as toolhost_main

    monkeypatch.setenv("LOCALRUN_WS_URL", "wss://gw.example/api/plugins/local-run/ws")
    # Pin the transport: under the default "auto" a refusal would also try the
    # poll fallback, and this test is about the WS refusal exit itself.
    monkeypatch.setenv("LOCALRUN_TRANSPORT", "ws")
    # main() → disable_plugin_loading() sets HERMES_SAFE_MODE process-wide;
    # pre-registering it here lets monkeypatch restore/remove it afterwards.
    monkeypatch.setenv("HERMES_SAFE_MODE", "")
    monkeypatch.setattr(
        toolhost.ToolhostClient, "run_forever",
        lambda self: (_ for _ in ()).throw(toolhost.AuthRejected("HTTP 403")),
    )

    assert toolhost_main.main([]) == 75
    assert toolhost.AUTH_EXIT_CODE == 75
    assert "HTTP 403" in capsys.readouterr().err
