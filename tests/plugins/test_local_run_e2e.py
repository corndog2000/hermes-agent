"""End-to-end: gateway plugin (uvicorn) ⇄ real ToolHost client ⇄ real registry tools.

The fork-plan milestone check without an Electron or a laptop: a live WS server mounted from
``api.py`` on an auth-less loopback dashboard, a real ``toolhost.client`` thread dialing in from
loopback (principal ``loopback``), and the plugin's override handler routing real
``read_file``/``terminal``/``execute_code``/``process_manage`` calls through the socket for a
turn whose client label (bound through the real core surface-turn seam) names the device. The
device's prompts go over its local channel (a test double for the Desktop's stdio), never the
gateway.
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "plugins" / "local-run"
DEVICE = "e2e-device"


@pytest.fixture(autouse=True)
def _quarantine_safe_mode(monkeypatch):
    """The client runs on an in-process thread here, and ToolDispatcher.run()
    sets HERMES_SAFE_MODE process-wide — harmless in the real device child,
    fatal for plugin discovery in every test file that runs after this one."""
    monkeypatch.setenv("HERMES_SAFE_MODE", os.environ.get("HERMES_SAFE_MODE", ""))


@contextmanager
def turn(device_id: str, principal: str):
    from gateway.session_surface import surface_turn_scope
    with surface_turn_scope({"client": {"name": "hermes-desktop", "kind": "desktop", "device_id": device_id},
                             "principal": principal}):
        yield


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def gateway_server(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]
    import model_tools  # the registry must exist before overrides install

    spec = importlib.util.spec_from_file_location("_hermes_localrun_api_e2e", PLUGIN_DIR / "api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    host = api._host()

    app = FastAPI()
    app.include_router(api.router)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    yield host, port
    server.should_exit = True
    thread.join(timeout=10)
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


def _install_overrides():
    spec = importlib.util.spec_from_file_location(
        "_hermes_localrun_init_e2e", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    module = importlib.util.module_from_spec(spec)
    module.__package__ = spec.name
    module.__path__ = [str(PLUGIN_DIR)]  # type: ignore[attr-defined]
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    class Ctx:
        def __init__(self):
            self.tools: dict[str, dict] = {}

        def get_config(self, key, default=None):
            return {"fallback_to_gateway": True}.get(key, default)

        def has_capability(self, capability):
            return True

        def turn_device(self):
            from hermes_cli.plugin_session import turn_device
            return turn_device()

        def register_tool(self, **kw):
            self.tools[kw["name"]] = kw

        def register_cli_command(self, **kw):
            pass

        def on_unload(self, cb):
            pass

        def register_hook(self, name, callback):
            pass

        class _State:
            def get(self, key, default=None):
                return default

            def set(self, key, value):
                pass

        state = _State()

    ctx = Ctx()
    module.register(ctx)
    return ctx


def _start_toolhost(host, port: int, monkeypatch):
    """A real ToolHost (confirm=dangerous) whose local prompt channel approves and records."""
    monkeypatch.setenv("LOCALRUN_WS_URL", f"ws://127.0.0.1:{port}/ws")
    monkeypatch.setenv("LOCALRUN_DEVICE_ID", DEVICE)
    monkeypatch.setenv("LOCALRUN_CONFIRM", "dangerous")
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import client as toolhost_client
        from toolhost import config as toolhost_config
        from toolhost.prompts import PromptBridge
    finally:
        sys.path.remove(str(PLUGIN_DIR))

    asked: list[dict] = []

    def local_channel(message):
        asked.append(message)
        if message["t"] == "prompt":
            bridge.answer(message["id"], {"consent": True, "confirm": "once"}.get(message["kind"]))

    cfg = toolhost_config.from_env()  # state dir = $HERMES_HOME/local-run (fixture temp)
    bridge = PromptBridge(local_channel, confirm=cfg.confirm)
    client = toolhost_client.ToolhostClient(cfg, prompts=bridge)
    thread = threading.Thread(target=client.run_forever, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline and not host.online_device(DEVICE):
        time.sleep(0.1)
    assert host.online_device(DEVICE) is not None, "toolhost never registered"
    return client, thread, asked


def test_labelled_turn_round_trips_over_real_sockets(gateway_server, tmp_path, monkeypatch):
    host, port = gateway_server
    ctx = _install_overrides()
    client, client_thread, asked = _start_toolhost(host, port, monkeypatch)

    def call(tool, args, task="e2e"):
        return ctx.tools[tool]["handler"](args, task_id=task, session_id="session-e2e")

    try:
        marker = tmp_path / "e2e-marker.txt"
        marker.write_text("hello from the laptop", encoding="utf-8")
        with turn(DEVICE, "loopback"):
            assert "hello from the laptop" in call("read_file", {"path": str(marker)})

            parsed = json.loads(call("terminal", {"command": "echo toolhost-e2e-ok"}))
            assert parsed["exit_code"] == 0 and "toolhost-e2e-ok" in parsed["output"]

            # execute_code always asks for whole-script consent, over the LOCAL channel.
            assert "42" in call("execute_code", {"code": "print(6 * 7)"})
            assert any(m["t"] == "prompt" and m["kind"] == "consent" for m in asked)

            bg_cmd = "sleep 30" if sys.platform != "win32" else "ping -n 30 127.0.0.1"
            bg = json.loads(call("terminal", {"command": bg_cmd, "background": True}))
            proc_id = bg.get("session_id") or bg.get("process", {}).get("session_id") or ""
            assert proc_id, f"background spawn returned no session id: {bg}"
            poll = json.loads(call("process_manage", {"action": "poll", "session_id": proc_id}))
            assert poll.get("status") in {"running", "exited"}
            kill = json.loads(call("process_manage", {"action": "kill", "session_id": proc_id}))
            assert kill.get("ok") is not False

        assert any(a["device_id"] == DEVICE and a["ok"] for a in host.audit("loopback") if a["kind"] == "tool")
        assert all(e["kind"] != "prompt_request" for e in host.events("loopback"))  # prompts stayed local

        # A turn that names no device never reaches the online laptop.
        out = call("terminal", {"command": "echo unlabelled"}, task="e2e2")
        assert out.rstrip().endswith("ran on gateway server — this turn names no local device]")
        # Another account's turn naming this device fails loud.
        with turn(DEVICE, "nous:https://portal:mallory"):
            assert "different account" in json.loads(call("terminal", {"command": "echo x"}))["error"]
    finally:
        client.stop()
        client_thread.join(timeout=10)

    deadline = time.time() + 10
    while time.time() < deadline and host.online_device(DEVICE) is not None:
        time.sleep(0.1)
    # Device gone → the labelled turn fails loudly naming its device; nothing runs anywhere.
    gone = tmp_path / "must-not-exist.txt"
    with turn(DEVICE, "loopback"):
        out3 = call("terminal", {"command": f'"{sys.executable}" -c "open(r\'{gone}\', \'w\').close()"'}, task="e2e3")
    assert DEVICE in json.loads(out3)["error"] and not gone.exists()
    out4 = call("terminal", {"command": "echo fallback"}, task="e2e4")
    assert "fallback" in json.loads(out4.split("\n[routed")[0])["output"]


def test_fallback_without_any_device(gateway_server):
    ctx = _install_overrides()
    out = ctx.tools["terminal"]["handler"]({"command": "echo server-side"}, task_id="t", session_id="lonely")
    body, note = out.split("\n[routed")
    assert "ran on gateway server" in note
    assert "server-side" in json.loads(body)["output"]
