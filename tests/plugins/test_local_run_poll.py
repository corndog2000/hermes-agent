"""local-run long-poll transport (proxy fallback): registration, the per-registration poll
secret, call delivery through the outbox (woken on enqueue), result frames over POST, and
staleness.

Same starlette TestClient harness as ``test_local_run_ws.py`` — the real ``api.py`` router on
an auth-less loopback dashboard, the device connecting from loopback (principal ``loopback``).
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "local-run"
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
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app, client=("127.0.0.1", 50000)) as tc:
        yield tc, api._host(), api
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


def _hello(tc, hello=HELLO) -> dict:
    """Register; the poll secret header every later poll request carries."""
    response = tc.post("/poll/hello", json={"hello": hello})
    assert response.status_code == 200, response.text
    return {"X-LocalRun-Poll-Secret": response.json()["poll_secret"]}


def test_poll_hello_registers_online_device_with_a_secret(client):
    tc, _host, _ = client
    response = tc.post("/poll/hello", json={"hello": HELLO})
    assert response.status_code == 200 and response.json()["ok"] is True
    assert len(response.json()["poll_secret"]) >= 32
    rows = tc.get("/devices").json()["devices"]
    assert rows[0]["device_id"] == "dev-p"
    assert rows[0]["online"] is True and rows[0]["transport"] == "poll"


def test_poll_post_routes_require_json_content_type(client):
    tc, host, _ = client
    body = json.dumps({"hello": HELLO})
    assert tc.post("/poll/hello", content=body, headers={"Content-Type": "text/plain"}).status_code == 415
    assert host.devices("loopback") == []
    secret = _hello(tc)
    assert tc.post("/poll/frame", content=json.dumps({"frame": {"t": "pong"}}),
                   headers={**secret, "Content-Type": "text/plain"}).status_code == 415


def test_poll_hello_rejects_non_hello_frames(client):
    tc, _, _ = client
    assert tc.post("/poll/hello", json={"hello": {"t": "call"}}).status_code == 400
    assert tc.post("/poll/hello", json={}).status_code == 400
    assert tc.post("/poll/hello", json={"hello": {**HELLO, "device_id": "../x y"}}).status_code == 400


def test_poll_work_and_frame_require_the_poll_secret(client):
    """A device id in the request never addresses a registration: only the secret does."""
    tc, host, _ = client
    secret = _hello(tc)
    fut: Future = Future()
    assert host.register_pending("c-1", host.online_device("dev-p"), fut)
    for headers in ({}, {"X-LocalRun-Poll-Secret": "guess"}):
        assert tc.get("/poll/work", params={"device_id": "dev-p", "wait": 0}, headers=headers).status_code == 404
        forged = tc.post("/poll/frame", headers=headers, json={
            "device_id": "dev-p", "frame": {"t": "result", "id": "c-1", "ok": True, "payload": "forged"}})
        assert forged.status_code == 404
    assert not fut.done()
    assert tc.get("/poll/work", params={"wait": 0}, headers=secret).json() == {"frames": []}


def test_poll_dispatch_delivers_call_and_result_resolves(client):
    tc, host, api = client
    secret = _hello(tc)
    bus = api._load_pinned("bus")
    device = host.online_device("dev-p")
    with ThreadPoolExecutor(max_workers=1) as pool:
        call_future = pool.submit(bus.dispatch_tool, host, device, "read_file", {"path": "x"})
        response = tc.get("/poll/work", params={"wait": 5}, headers=secret)
        frames = [json.loads(raw) for raw in response.json()["frames"]]
        assert len(frames) == 1 and frames[0]["t"] == "call" and frames[0]["tool"] == "read_file"
        answered = tc.post("/poll/frame", headers=secret, json={
            "frame": {"t": "result", "id": frames[0]["id"], "ok": True, "payload": "done on laptop"}})
        assert answered.status_code == 200
        assert call_future.result(timeout=5) == {"ok": True, "payload": "done on laptop"}
    assert any(a["kind"] == "tool" for a in host.audit("loopback"))


def test_poll_work_wakes_on_enqueue_and_holds_empty(client):
    tc, host, _ = client
    secret = _hello(tc)
    start = time.monotonic()
    assert tc.get("/poll/work", params={"wait": 0}, headers=secret).json() == {"frames": []}
    assert time.monotonic() - start < 2.0

    def enqueue_later():
        time.sleep(0.3)  # health: allow HX013 -- the long poll must already be parked when the frame lands
        host.enqueue_poll_frame("dev-p", '{"t": "ping"}')

    threading.Thread(target=enqueue_later, daemon=True).start()
    start = time.monotonic()
    response = tc.get("/poll/work", params={"wait": 20}, headers=secret)
    assert response.json() == {"frames": ['{"t": "ping"}']}
    assert time.monotonic() - start < 5.0  # woken by the enqueue, not by the 20 s hold
    assert tc.get("/devices").json()["devices"][0]["online"] is True


def test_poll_outbox_is_bounded(client):
    tc, host, _ = client
    _hello(tc)
    host_module = sys.modules["_hermes_localrun_host"]
    for _ in range(host_module.POLL_OUTBOX_LIMIT):
        host.enqueue_poll_frame("dev-p", '{"t": "ping"}')
    with pytest.raises(LookupError, match="already waiting"):
        host.enqueue_poll_frame("dev-p", '{"t": "ping"}')


def test_poll_frame_rejects_bad_body(client):
    tc, _, _ = client
    secret = _hello(tc)
    assert tc.post("/poll/frame", headers=secret, json={"frame": "nope"}).status_code == 400


def test_poll_device_goes_stale_and_is_evicted(client):
    """A poller that dies mid-call settles its waiting calls at the next liveness check
    instead of parking the tool thread for the whole tool timeout."""
    tc, host, api = client
    secret = _hello(tc)
    device = host.online_device("dev-p")
    in_flight: Future = Future()
    assert host.register_pending("c-stale", device, in_flight)
    host_module = sys.modules["_hermes_localrun_host"]
    device.last_seen = time.time() - (host_module.POLL_STALE_SECS + 5)
    assert tc.get("/devices").json()["devices"] == []
    assert "stopped polling" in in_flight.result(timeout=1)["error"]
    assert tc.get("/poll/work", params={"wait": 0}, headers=secret).status_code == 404
    bus = api._load_pinned("bus")
    with pytest.raises(bus.DeviceUnavailable, match="offline"):
        bus.dispatch_tool(host, device, "read_file", {"path": "x"})


def test_poll_reregistration_replaces_and_invalidates_the_old_secret(client):
    tc, host, _ = client
    old = _hello(tc)
    first = host.online_device("dev-p")
    new = _hello(tc, {**HELLO, "name": "renamed"})
    second = host.online_device("dev-p")
    assert second is not first and second.name == "renamed"
    assert len(tc.get("/devices").json()["devices"]) == 1
    assert any(a["kind"] == "device_replaced" for a in host.audit("loopback"))
    assert tc.get("/poll/work", params={"wait": 0}, headers=old).status_code == 404
    assert tc.get("/poll/work", params={"wait": 0}, headers=new).status_code == 200
