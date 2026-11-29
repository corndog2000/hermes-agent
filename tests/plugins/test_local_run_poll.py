"""local-run long-poll transport (plan §2 proxy fallback): registration, call
delivery through the outbox, result frames over POST, auth and staleness.

Same starlette TestClient harness as ``test_local_run_ws.py`` — the real
``api.py`` router, so the poll routes, the shared frame handler, and the
bus poll branch are exercised end-to-end without a gateway process.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "local-run"
AUTH = {"x-local-run-token": "tok123"}
HELLO = {"t": "hello", "device_id": "dev-p", "name": "laptop", "os": "Windows",
         "platform": "win32", "host_version": "2.0.0", "runtime_version": "0.23.0"}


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
    yield TestClient(app), host, api
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


def test_poll_hello_registers_online_device(client):
    tc, _host, _ = client
    response = tc.post("/poll/hello", json={"hello": HELLO}, headers=AUTH)
    assert response.status_code == 200 and response.json()["ok"] is True
    rows = tc.get("/devices").json()["devices"]
    assert rows[0]["device_id"] == "dev-p"
    assert rows[0]["online"] is True and rows[0]["transport"] == "poll"


def test_poll_hello_requires_token(client):
    tc, host, _ = client
    assert tc.post("/poll/hello", json={"hello": HELLO}).status_code == 401
    assert tc.post("/poll/hello", json={"hello": HELLO},
                   headers={"x-local-run-token": "wrong"}).status_code == 401
    assert host.devices() == []


def test_poll_hello_rejects_non_hello_frames(client):
    tc, _, _ = client
    assert tc.post("/poll/hello", json={"hello": {"t": "call"}}, headers=AUTH).status_code == 400
    assert tc.post("/poll/hello", json={}, headers=AUTH).status_code == 400


def test_poll_work_requires_registration(client):
    tc, _, _ = client
    assert tc.get("/poll/work", params={"device_id": "ghost"}, headers=AUTH).status_code == 404
    # A WS-registered device must not drain through poll (it has a live socket).
    with tc.websocket_connect("/ws", headers={"authorization": "Bearer tok123"}) as ws:
        ws.send_json({**HELLO, "device_id": "dev-ws"})
        assert ws.receive_json()["t"] == "hello_ok"
        assert tc.get("/poll/work", params={"device_id": "dev-ws"}, headers=AUTH).status_code == 404


def test_poll_dispatch_delivers_call_and_result_resolves(client):
    tc, host, api = client
    assert tc.post("/poll/hello", json={"hello": HELLO}, headers=AUTH).status_code == 200
    api._load_pinned("protocol")
    bus = api._load_pinned("bus")
    device = host.get_device("dev-p")
    with ThreadPoolExecutor(max_workers=1) as pool:
        call_future = pool.submit(bus.dispatch_tool, host, device, "read_file", {"path": "x"})
        response = tc.get("/poll/work", params={"device_id": "dev-p", "wait": 5}, headers=AUTH)
        assert response.status_code == 200
        frames = [json.loads(raw) for raw in response.json()["frames"]]
        assert len(frames) == 1 and frames[0]["t"] == "call" and frames[0]["tool"] == "read_file"
        answered = tc.post("/poll/frame", headers=AUTH, json={
            "device_id": "dev-p",
            "frame": {"t": "result", "id": frames[0]["id"], "ok": True, "payload": "done on laptop"},
        })
        assert answered.status_code == 200
        assert call_future.result(timeout=5) == {"ok": True, "payload": "done on laptop"}
    assert host.audit() and any(a["kind"] == "tool" for a in host.audit())


def test_poll_work_returns_frames_promptly_and_holds_empty(client):
    tc, _host, _ = client
    tc.post("/poll/hello", json={"hello": HELLO}, headers=AUTH)
    start = time.monotonic()
    drained = tc.get("/poll/work", params={"device_id": "dev-p", "wait": 0}, headers=AUTH)
    assert drained.json() == {"frames": []}
    # wait=0 empty poll returns immediately; the device stays online (poll = heartbeat).
    assert time.monotonic() - start < 2.0
    assert tc.get("/devices").json()["devices"][0]["online"] is True


def test_poll_frame_carries_events_to_prompts(client):
    tc, host, _ = client
    tc.post("/poll/hello", json={"hello": HELLO}, headers=AUTH)
    posted = tc.post("/poll/frame", headers=AUTH, json={
        "device_id": "dev-p",
        "frame": {"t": "event", "kind": "prompt_request", "id": "pr-1",
                  "data": {"prompt_kind": "secret", "host": "example.com"}},
    })
    assert posted.status_code == 200
    prompts = tc.get("/prompts").json()["prompts"]
    assert [p["prompt_id"] for p in prompts] == ["pr-1"]
    assert any(e["kind"] == "prompt_request" for e in host.events())


def test_poll_frame_rejects_unknown_device_and_bad_body(client):
    tc, _, _ = client
    assert tc.post("/poll/frame", headers=AUTH,
                   json={"device_id": "ghost", "frame": {"t": "pong"}}).status_code == 404
    tc.post("/poll/hello", json={"hello": HELLO}, headers=AUTH)
    assert tc.post("/poll/frame", headers=AUTH,
                   json={"device_id": "dev-p", "frame": "nope"}).status_code == 400


def test_poll_device_goes_stale_without_polling(client):
    """A poller that dies mid-call settles its waiting calls at the next liveness check
    instead of parking the tool thread for the whole tool timeout."""
    from concurrent.futures import Future

    tc, host, api = client
    tc.post("/poll/hello", json={"hello": HELLO}, headers=AUTH)
    in_flight: Future = Future()
    assert host.register_pending("c-stale", "dev-p", in_flight)
    host_module = sys.modules["_hermes_localrun_host"]
    host.get_device("dev-p").last_seen = time.time() - (host_module.POLL_STALE_SECS + 5)
    assert tc.get("/devices").json()["devices"][0]["online"] is False
    assert "stopped polling" in in_flight.result(timeout=1)["error"]
    assert host.route_device("session-1") is None
    api._load_pinned("protocol")
    bus = api._load_pinned("bus")
    with pytest.raises(bus.DeviceUnavailable, match="offline"):
        bus.dispatch_tool(host, host.get_device("dev-p"), "read_file", {"path": "x"})


def test_poll_reregistration_replaces_and_closes_old(client):
    tc, host, _ = client
    tc.post("/poll/hello", json={"hello": HELLO}, headers=AUTH)
    first = host.get_device("dev-p")
    tc.post("/poll/hello", json={"hello": {**HELLO, "name": "renamed"}}, headers=AUTH)
    second = host.get_device("dev-p")
    assert second is not first and second.name == "renamed"
    assert len(tc.get("/devices").json()["devices"]) == 1
    assert any(a["kind"] == "device_replaced" for a in host.audit())
