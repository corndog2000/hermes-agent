"""local-run WS surface: dashboard-auth admission, hello handshake, principal binding, roster.

starlette's TestClient drives the real ``api.py`` router (mounted the same way the web
server mounts it), so the frame protocol and auth boundary are exercised end-to-end without
a gateway process. Gated-mode identities come from real one-use WS tickets
(``dashboard_auth.ws_tickets``); REST callers get the verified session the dashboard's gated
middleware would put on ``request.state``.
"""
from __future__ import annotations

import importlib.util
import sys
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "local-run"
ISSUER = "https://portal.example"
HELLO = {"t": "hello", "device_id": "dev-a", "name": "work-laptop", "os": "Windows", "platform": "win32",
         "host_version": "2.0.0", "runtime_version": "0.23.0", "processes": ["p-1"]}


def _load_api(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]
    spec = importlib.util.spec_from_file_location("_hermes_localrun_api", PLUGIN_DIR / "api.py")
    assert spec and spec.loader
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    return api


@pytest.fixture()
def loopback(tmp_path, monkeypatch):
    """An auth-less, loopback-bound dashboard (the web server's default app state)."""
    api = _load_api(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(api.router)
    yield app, api._host()
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


@pytest.fixture()
def gated(tmp_path, monkeypatch):
    """A sign-in-gated dashboard: sockets present tickets, REST carries a verified session."""
    from hermes_cli import web_server

    monkeypatch.setattr(web_server.app.state, "auth_required", True, raising=False)
    api = _load_api(tmp_path, monkeypatch)
    app = FastAPI()
    app.state.auth_required = True  # the dashboard app's own flag, which its HTTP guard reads

    @app.middleware("http")
    async def verified_session(request: Request, call_next):
        user = request.headers.get("x-test-user")
        if user:
            request.state.session = SimpleNamespace(user_id=user, provider="nous", issuer=ISSUER)
        return await call_next(request)

    app.include_router(api.router)
    yield TestClient(app), api._host()
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


def _ticket(user: str) -> str:
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
    return mint_ticket(user_id=user, provider="nous", issuer=ISSUER)


def _principal(user: str) -> str:
    return f"nous:{ISSUER}:{user}"


def _refused_code(tc: TestClient, url: str) -> int:
    with pytest.raises(WebSocketDisconnect) as exc:
        with tc.websocket_connect(url) as ws:
            ws.send_json(HELLO)
            ws.receive_json()
    return exc.value.code


def test_remote_peer_without_dashboard_credential_is_refused(loopback):
    app, host = loopback
    tc = TestClient(app)  # peer "testclient": not loopback
    assert _refused_code(tc, "/ws") == 4403
    assert tc.post("/poll/hello", json={"hello": HELLO}).status_code == 401
    assert host.devices("loopback") == []


def test_plugin_token_is_no_longer_a_credential(gated):
    tc, host = gated
    with pytest.raises(WebSocketDisconnect) as exc:
        with tc.websocket_connect("/ws", headers={"x-local-run-token": "tok", "authorization": "Bearer tok"}) as ws:
            ws.send_json(HELLO)
            ws.receive_json()
    assert exc.value.code == 4403
    assert host.devices(_principal("alice")) == []


def test_loopback_device_registers_answers_calls_and_records_events(loopback):
    app, host = loopback
    tc = TestClient(app, client=("127.0.0.1", 50000))
    with tc.websocket_connect("/ws") as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["t"] == "hello_ok"

        rows = tc.get("/devices").json()["devices"]
        assert rows[0]["device_id"] == "dev-a" and rows[0]["online"] is True
        assert rows[0]["processes"] == ["p-1"]

        fut: Future = Future()
        assert host.register_pending("c-1", host.online_device("dev-a"), fut)
        ws.send_json({"t": "result", "id": "c-1", "ok": True, "payload": "done on laptop"})
        assert fut.result(timeout=5) == {"ok": True, "payload": "done on laptop"}

        ws.send_json({"t": "event", "kind": "process_notification", "id": "p-1", "data": {"exit": 0}})
        deadline = time.time() + 5
        while time.time() < deadline and not host.events("loopback"):
            time.sleep(0.05)
        assert tc.get("/audit").json()["events"][0]["kind"] == "process_notification"

    assert tc.get("/devices").json()["devices"] == []  # socket closed → device evicted


def test_hello_required_with_a_valid_device_id(loopback):
    app, host = loopback
    tc = TestClient(app, client=("127.0.0.1", 50000))
    for first in ({"t": "call", "id": "nope", "tool": "terminal", "args": {}},
                  {**HELLO, "device_id": "bad id/with spaces"}):
        with tc.websocket_connect("/ws") as ws:
            ws.send_json(first)
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4400
    assert host.devices("loopback") == []


def test_ticket_identity_becomes_the_device_principal_and_routes_filter(gated):
    tc, host = gated
    with tc.websocket_connect(f"/ws?ticket={_ticket('alice')}") as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["t"] == "hello_ok"
        assert host.online_device("dev-a").principal == _principal("alice")

        alice = {"x-test-user": "alice"}
        bob = {"x-test-user": "bob"}
        assert [d["device_id"] for d in tc.get("/devices", headers=alice).json()["devices"]] == ["dev-a"]
        assert tc.get("/health", headers=alice).json()["devices"] == 1
        assert any(a["kind"] == "device_online" for a in tc.get("/audit", headers=alice).json()["audit"])
        assert tc.get("/devices", headers=bob).json()["devices"] == []
        assert tc.get("/health", headers=bob).json()["devices"] == 0
        assert tc.get("/audit", headers=bob).json() == {"audit": [], "events": []}
        assert tc.get("/devices").status_code == 401  # gated, no verified session


def test_reregistration_of_a_pinned_id_by_another_principal_is_refused(gated):
    tc, host = gated
    with tc.websocket_connect(f"/ws?ticket={_ticket('alice')}") as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["t"] == "hello_ok"

        with tc.websocket_connect(f"/ws?ticket={_ticket('mallory')}") as rogue:
            rogue.send_json(HELLO)
            with pytest.raises(WebSocketDisconnect) as exc:
                rogue.receive_json()
        assert exc.value.code == 4409
        poll = tc.post("/poll/hello", json={"hello": HELLO}, headers={"x-test-user": "mallory"})
        assert poll.status_code == 409 and "different account" in poll.json()["detail"]
        assert host.online_device("dev-a").principal == _principal("alice")
        assert host.online_device("dev-a").ws is not None  # the owner's socket was not replaced
