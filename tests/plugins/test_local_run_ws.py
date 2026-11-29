"""local-run WS surface: bearer gate, hello handshake, roster, claim routing.

starlette's TestClient drives the real ``api.py`` router (mounted the same way the web
server mounts it), so the frame protocol and auth boundary are exercised end-to-end without
a gateway process.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "local-run"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]
    spec = importlib.util.spec_from_file_location("_hermes_localrun_api", PLUGIN_DIR / "api.py")
    assert spec and spec.loader
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    host = api._host()
    host.bind_config(lambda key, default=None: {"token": "tok123"}.get(key, default))
    app = FastAPI()
    app.include_router(api.router)
    yield TestClient(app), host
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


def test_ws_requires_bearer_token(client):
    from starlette.websockets import WebSocketDisconnect

    tc, host = client
    with pytest.raises(WebSocketDisconnect) as exc:
        with tc.websocket_connect("/ws") as ws:
            ws.send_json({"t": "hello", "device_id": "x"})
            ws.receive_json()
    assert exc.value.code == 4403  # refused before accept
    assert host.devices() == []


def test_ws_hello_registers_device_and_answers_calls(client):
    tc, _host = client
    with tc.websocket_connect("/ws", headers={"authorization": "Bearer tok123"}) as ws:
        ws.send_json({"t": "hello", "device_id": "dev-a", "name": "work-laptop",
                      "os": "Windows", "platform": "win32", "host_version": "2.0.0",
                      "runtime_version": "0.23.0", "processes": ["p-1"]})
        assert ws.receive_json()["t"] == "hello_ok"

        rows = tc.get("/devices").json()["devices"]
        assert rows[0]["device_id"] == "dev-a" and rows[0]["online"] is True
        assert rows[0]["processes"] == ["p-1"]

        # A pending call resolves from the device's result frame over the same socket.
        from _hermes_localrun_host import get_host
        from concurrent.futures import Future
        h = get_host()
        fut: Future = Future()
        h.register_pending("c-1", "dev-a", fut)
        ws.send_json({"t": "result", "id": "c-1", "ok": True, "payload": "done on laptop"})
        assert fut.result(timeout=5) == {"ok": True, "payload": "done on laptop"}

        # event frames land in the audit trail (the server task reads them asynchronously)
        ws.send_json({"t": "event", "kind": "process_notification", "id": "p-1", "data": {"exit": 0}})
        deadline = time.time() + 5
        while time.time() < deadline and not any(e["kind"] == "process_notification" for e in h.events()):
            time.sleep(0.05)
        assert any(e["kind"] == "process_notification" for e in h.events())

    # socket closed → device evicted
    assert tc.get("/devices").json()["devices"] == []


def test_ws_hello_required_within_handshake(client):
    tc, host = client
    with tc.websocket_connect("/ws", headers={"authorization": "Bearer tok123"}) as ws:
        ws.send_json({"t": "call", "id": "nope", "tool": "terminal", "args": {}})  # not hello
        # 4400 close: further receives raise
        with pytest.raises(Exception):
            ws.receive_json()
    assert host.devices() == []


def test_claim_endpoints(client):
    tc, host = client
    host.attach("dev-b", object(), None, {"name": "n", "os": "x", "platform": "y"})  # offline entry (ws set)
    # make it look online: attach with a sentinel socket
    assert tc.post("/devices/claim", json={"session_key": "s-1", "device_id": "nope"}).status_code == 404
    resp = tc.post("/devices/claim", json={"session_key": "s-1", "device_id": "dev-b"})
    assert resp.json()["ok"] is True
    claim = tc.get("/devices/claim", params={"session_key": "s-1"}).json()
    assert claim["claimed"] == "dev-b"
    # offline (ws=None after detach) → routing falls through to gateway (routing_to null)
    host.detach("dev-b", host.get_device("dev-b").ws)
    assert tc.get("/devices/claim", params={"session_key": "s-1"}).json()["routing_to"] is None
    assert tc.post("/devices/claim", json={"session_key": "s-1", "device_id": None}).json()["device_id"] is None
    assert json.loads(tc.post("/devices/claim", json={}).content)  # 400 body parses
    assert tc.post("/devices/claim", json={"session_key": "s-1", "device_id": None}).status_code == 200


def test_tokenless_gateway_refuses_remote_devices(client):
    """No plugin token and no dashboard credential: a non-loopback peer gets neither the
    socket nor the poll transport (it would otherwise receive every routed tool call)."""
    from starlette.websockets import WebSocketDisconnect

    tc, host = client
    host.bind_config(lambda key, default=None: default)  # token unset
    with pytest.raises(WebSocketDisconnect) as exc:
        with tc.websocket_connect("/ws") as ws:
            ws.send_json({"t": "hello", "device_id": "dev-remote"})
            ws.receive_json()
    assert exc.value.code == 4403
    hello = {"t": "hello", "device_id": "dev-remote", "name": "n", "os": "x", "platform": "y"}
    assert tc.post("/poll/hello", json={"hello": hello}).status_code == 401
    assert host.devices() == []


def test_tokenless_gateway_admits_loopback_device(client):
    """The same machine's ToolHost on a loopback-bound dashboard needs no token."""
    tc, host = client
    host.bind_config(lambda key, default=None: default)  # token unset
    local = TestClient(tc.app, client=("127.0.0.1", 50000))
    with local.websocket_connect("/ws") as ws:
        ws.send_json({"t": "hello", "device_id": "dev-local", "name": "n", "os": "x", "platform": "y"})
        assert ws.receive_json()["t"] == "hello_ok"
