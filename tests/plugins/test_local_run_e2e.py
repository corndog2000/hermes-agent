"""End-to-end: gateway plugin (uvicorn) ⇄ real ToolHost client ⇄ real registry tools.

The fork-plan milestone check without an Electron or a laptop: a live WS server mounted from
``api.py``, a real ``toolhost.client`` thread dialing in, and the plugin's override handler
routing a real ``read_file``/``terminal`` call through the socket to execute against the real
tool implementations on this machine. The gateway fallback path (no device) is asserted too.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "plugins" / "local-run"
TOKEN = "integration-token"


@pytest.fixture(autouse=True)
def _quarantine_safe_mode(monkeypatch):
    """The client runs on an in-process thread here, and ToolDispatcher.run()
    sets HERMES_SAFE_MODE process-wide — harmless in the real device child,
    fatal for plugin discovery in every test file that runs after this one."""
    monkeypatch.setenv("HERMES_SAFE_MODE", os.environ.get("HERMES_SAFE_MODE", ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def gateway_server(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]
    import model_tools

    spec = importlib.util.spec_from_file_location("_hermes_localrun_api_e2e", PLUGIN_DIR / "api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    host = api._host()
    host.bind_config(lambda key, default=None: {"token": TOKEN}.get(key, default))

    app = FastAPI()
    app.include_router(api.router)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    yield host, port, api
    server.should_exit = True
    thread.join(timeout=10)
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


def _install_overrides(plugin_init_spec_name="_hermes_localrun_init_e2e"):
    spec = importlib.util.spec_from_file_location(
        plugin_init_spec_name, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    module = importlib.util.module_from_spec(spec)
    module.__package__ = spec.name
    module.__path__ = [str(PLUGIN_DIR)]  # type: ignore[attr-defined]
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    class Ctx:
        def __init__(self):
            self.tools: dict[str, dict] = {}

        def get_config(self, key, default=None):
            return {"token": TOKEN, "fallback_to_gateway": True}.get(key, default)

        def has_capability(self, capability):
            return True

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
    return module, ctx


def test_terminal_round_trip_over_real_sockets(gateway_server, tmp_path, monkeypatch):
    host, port, _api = gateway_server
    _plugin, ctx = _install_overrides()
    assert "terminal" in ctx.tools and "read_file" in ctx.tools

    # Real ToolHost client on a real thread, dialing the real server.
    monkeypatch.setenv("LOCALRUN_WS_URL", f"ws://127.0.0.1:{port}/ws")
    monkeypatch.setenv("LOCALRUN_TOKEN", TOKEN)
    monkeypatch.setenv("LOCALRUN_DEVICE_ID", "e2e-device")
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import client as toolhost_client
        from toolhost import config as toolhost_config
    finally:
        sys.path.remove(str(PLUGIN_DIR))

    cfg = toolhost_config.from_env()  # state dir = $HERMES_HOME/local-run (fixture temp)
    client = toolhost_client.ToolhostClient(cfg)
    client_thread = threading.Thread(target=client.run_forever, daemon=True)
    client_thread.start()

    deadline = time.time() + 20
    while time.time() < deadline and not host.online_device("e2e-device"):
        time.sleep(0.1)
    assert host.online_device("e2e-device") is not None, "toolhost never registered"

    try:
        host.claim("session-e2e", "e2e-device")
        marker = tmp_path / "e2e-marker.txt"
        marker.write_text("hello from the laptop", encoding="utf-8")

        payload = ctx.tools["read_file"]["handler"]({"path": str(marker)}, task_id="e2e", session_id="session-e2e")
        assert "hello from the laptop" in payload

        out = ctx.tools["terminal"]["handler"](
            {"command": "echo toolhost-e2e-ok"}, task_id="e2e", session_id="session-e2e")
        parsed = json.loads(out)
        assert parsed["exit_code"] == 0 and "toolhost-e2e-ok" in parsed["output"]

        # Code-execution group round-trips on the same channel.
        code = ctx.tools["execute_code"]["handler"](
            {"code": "print(6 * 7)"}, task_id="e2e", session_id="session-e2e")
        assert "42" in code

        # Process group: background terminal + process_manage on the device's registry.
        bg_cmd = "sleep 30" if sys.platform != "win32" else "ping -n 30 127.0.0.1"
        bg_raw = ctx.tools["terminal"]["handler"](
            {"command": bg_cmd, "background": True}, task_id="e2e", session_id="session-e2e")
        bg = json.loads(bg_raw)
        proc_id = bg.get("session_id") or bg.get("process", {}).get("session_id") or ""
        assert proc_id, f"background spawn returned no session id: {bg_raw[:200]}"
        poll = json.loads(ctx.tools["process_manage"]["handler"](
            {"action": "poll", "session_id": proc_id}, task_id="e2e", session_id="session-e2e"))
        assert poll.get("status") in {"running", "exited"}
        kill = json.loads(ctx.tools["process_manage"]["handler"](
            {"action": "kill", "session_id": proc_id}, task_id="e2e", session_id="session-e2e"))
        assert kill.get("ok", True) is True and "error" not in kill or kill.get("ok") is not False

        audit = [a for a in host.audit() if a.get("kind") == "tool"]
        assert any(a["device_id"] == "e2e-device" and a["ok"] for a in audit)

        # No claim for another session: last-used routing reaches the same device.
        out2 = ctx.tools["terminal"]["handler"]({"command": "echo second"}, task_id="e2e2", session_id="other")
        assert "second" in json.loads(out2)["output"]
    finally:
        client.stop()
        client_thread.join(timeout=10)

    deadline = time.time() + 10
    while time.time() < deadline and host.online_device("e2e-device") is not None:
        time.sleep(0.1)
    # Device gone → the claimed session fails loudly naming its device; nothing runs anywhere.
    marker = tmp_path / "must-not-exist.txt"
    write = f'"{sys.executable}" -c "open(r\'{marker}\', \'w\').close()"'
    out3 = ctx.tools["terminal"]["handler"]({"command": write}, task_id="e2e3", session_id="session-e2e")
    assert "e2e-device" in json.loads(out3)["error"] and not marker.exists()
    # An unclaimed session falls back to the gateway, annotated, and the SAME real tool answers.
    out4 = ctx.tools["terminal"]["handler"]({"command": "echo fallback"}, task_id="e2e4", session_id="unclaimed")
    assert out4.rstrip().endswith("ran on gateway server — no online local device for this session]")
    assert "fallback" in json.loads(out4.split("\n[routed")[0])["output"]


def test_fallback_without_any_device(gateway_server):
    _plugin, ctx = _install_overrides()
    out = ctx.tools["terminal"]["handler"]({"command": "echo server-side"}, task_id="t", session_id="lonely")
    body, note = out.split("\n[routed")
    assert "ran on gateway server" in note
    assert "server-side" in json.loads(body)["output"]


def _http(port: int, path: str, payload: dict | None = None):
    """One JSON request against the live uvicorn (GET when payload is None)."""
    import urllib.request
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                 headers={"content-type": "application/json"},
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def test_vault_prompt_round_trip_over_real_sockets(gateway_server, monkeypatch):
    """Device handler asks through the PromptBridge → event frame → GET /prompts shows it
    → pane POSTs /prompts/answer → prompt_answer frame resolves the device's wait. The
    whole P4 vault/dialog UX with real sockets on both ends and no Electron."""
    host, port, api = gateway_server
    monkeypatch.setenv("LOCALRUN_WS_URL", f"ws://127.0.0.1:{port}/ws")
    monkeypatch.setenv("LOCALRUN_TOKEN", TOKEN)
    monkeypatch.setenv("LOCALRUN_DEVICE_ID", "prompt-device")
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import client as toolhost_client
        from toolhost import config as toolhost_config
    finally:
        sys.path.remove(str(PLUGIN_DIR))

    # A device-side tool that asks the human, exactly like browser_vault's unlock path.
    import model_tools
    from tools.registry import registry

    def _ask(args, **kw):
        from agent.vault_backends import unlock as vault_unlock
        code_cb = vault_unlock.get_code_prompt_callback()
        return json.dumps({"asked": code_cb is not None,
                           "code": code_cb("example.test", "sms") if code_cb else None})

    registry.register(name="lrtest_prompt", toolset="lrtest",
                      schema={"name": "lrtest_prompt", "description": "asks"}, handler=_ask)
    client = toolhost_client.ToolhostClient(toolhost_config.from_env())
    client_thread = threading.Thread(target=client.run_forever, daemon=True)
    client_thread.start()
    try:
        deadline = time.time() + 20
        while time.time() < deadline and host.online_device("prompt-device") is None:
            time.sleep(0.1)
        device = host.online_device("prompt-device")
        assert device is not None, "toolhost never registered"

        api._load_pinned("protocol")  # register()'s order: bus's fallback resolves it from sys.modules
        bus = api._load_pinned("bus")
        outcome: dict = {}
        caller = threading.Thread(
            target=lambda: outcome.update(
                bus.dispatch_tool(host, device, "lrtest_prompt", {}, task_id="pt", session_id="prompt-session")),
            daemon=True)
        caller.start()

        prompt = None
        deadline = time.time() + 15
        while prompt is None:
            if time.time() > deadline:
                raise AssertionError(f"prompt never surfaced: {outcome}")
            time.sleep(0.1)
            rows = _http(port, "/prompts")["prompts"]
            prompt = next((r for r in rows if r["kind"] == "text"), None)
        assert prompt["prompt_kind"] == "text" and prompt["title"] == "Code for example.test"

        answered = _http(port, "/prompts/answer", {"prompt_id": prompt["prompt_id"], "value": "424242"})
        assert answered["ok"] is True
        caller.join(timeout=15)
        assert outcome.get("ok") is True, outcome
        assert json.loads(outcome["payload"]) == {"asked": True, "code": "424242"}
        # The pane polling again sees a clean board; answering twice is a 404-class no-op.
        assert _http(port, "/prompts")["prompts"] == []
    finally:
        registry.deregister("lrtest_prompt")
        client.stop()
        client_thread.join(timeout=10)
