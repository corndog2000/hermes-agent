"""local-run gateway side: codec + routing contract.

Behaviour contracts on the REAL registry (temp HERMES_HOME, no ~/.hermes writes):
override registration replaces the built-in handler, claim routing reaches a fake
device, and no-device sessions execute the captured original with the annotation.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "local-run"


@pytest.fixture()
def plugin_modules(tmp_path, monkeypatch):
    """Load protocol/host/bus through the plugin's own pinned loader, then the package."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_hermes_localrun_pkg_init", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    module.__package__ = spec.name
    module.__path__ = [str(PLUGIN_DIR)]  # type: ignore[attr-defined]
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]
    sys.modules.pop(spec.name, None)


def test_frame_codec_roundtrip_and_validation(plugin_modules):
    protocol = plugin_modules._load_sibling("protocol")
    frame = protocol.build_call("abc123", "terminal", {"command": "echo hi"}, 60.0)
    decoded = protocol.decode_frame(protocol.encode_frame(frame))
    assert decoded == frame

    ok = protocol.build_result("abc123", "hi")
    assert protocol.decode_frame(protocol.encode_frame(ok))["payload"] == "hi"
    bad = protocol.build_error("abc123", "boom")
    assert protocol.decode_frame(protocol.encode_frame(bad))["ok"] is False

    with pytest.raises(protocol.FrameError):
        protocol.encode_frame({"t": "nonsense"})
    with pytest.raises(protocol.FrameError):
        protocol.encode_frame({"t": "result", "id": "x"})          # ok without payload
    with pytest.raises(protocol.FrameError):
        protocol.encode_frame({"t": "call", "tool": "terminal"})   # call without id
    assert protocol.decode_frame("") is None
    with pytest.raises(protocol.FrameError):
        protocol.decode_frame("not json")
    unknown = protocol.decode_frame('{"t": "future_thing", "x": 1}')  # forward compat
    assert unknown == {"t": "future_thing", "x": 1}


class FakeCtx:
    """Minimal plugin context: records tool registrations, feeds config, stores state."""

    def __init__(self, settings: dict):
        self.settings = settings
        self.tools: dict[str, dict] = {}
        self.state_data: dict = {}
        self._state = self

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def has_capability(self, capability):
        return True

    def register_tool(self, *, name, toolset, schema, handler, override=False, emoji="", **kw):
        if not override:
            raise AssertionError("local-run must register overrides with override=True")
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, "emoji": emoji}

    def register_cli_command(self, **kw):
        pass

    def on_unload(self, cb):
        pass

    @property
    def state(self):
        return self._state

    def get(self, key, default=None):
        return self.state_data.get(key, default)

    def set(self, key, value):
        self.state_data[key] = value


class FakeSocket:
    """Device stand-in: records sent frames, answers with a result on the loop."""

    def __init__(self, reply=lambda frame: None):
        self.sent: list[dict] = []
        self._reply = reply

    async def send_text(self, text):
        frame = json.loads(text)
        self.sent.append(frame)
        reply = self._reply(frame)
        if reply is not None:
            from _hermes_localrun_host import get_host
            get_host().resolve_pending(reply)

    async def close(self, code=1000):
        pass


def _entry(name: str, toolset: str, handler) -> object:
    import tools.registry as tool_registry

    return tool_registry.ToolEntry(name=name, toolset=toolset,
                                   schema={"name": name, "parameters": {"type": "object"}},
                                   handler=handler, check_fn=None, requires_env=[], is_async=False,
                                   description="", emoji="")


@pytest.fixture()
def gateway(plugin_modules, tmp_path, monkeypatch):
    """Register overrides against the real registry with a fake built-in injected."""
    import model_tools  # discovery first: its re-registration would overwrite the fake entry
    import tools.registry as tool_registry

    calls: list = []

    def fake_builtin(args, **kw):
        calls.append((args, kw))
        return "server-ran:" + json.dumps(args)

    monkeypatch.setitem(tool_registry.registry._tools, "terminal", _entry("terminal", "terminal", fake_builtin))
    ctx = FakeCtx({"token": "secret-token", "fallback_to_gateway": True, "default_device": ""})
    plugin_modules.register(ctx)
    return {"ctx": ctx, "calls": calls, "host": plugin_modules._load_sibling("host").get_host()}


def test_override_registers_and_captures_original(gateway, plugin_modules):
    ctx = gateway["ctx"]
    assert "terminal" in ctx.tools
    assert ctx.tools["terminal"]["toolset"] == "terminal"
    # No device online, no claim → the captured built-in runs, annotated.
    result = ctx.tools["terminal"]["handler"]({"command": "ls"}, task_id="t1", session_id="s1")
    assert result.startswith("server-ran:")
    assert "ran on gateway server" in result
    assert gateway["calls"] == [({"command": "ls"}, {"task_id": "t1", "session_id": "s1"})]


def test_claimed_online_device_routes_over_rpc(gateway):
    ctx, host = gateway["ctx"], gateway["host"]

    def reply(frame):
        return {"t": "result", "id": frame["id"], "ok": True, "payload": "laptop-ran"}

    loop = asyncio.new_event_loop()

    def spin():
        asyncio.set_event_loop(loop)
        loop.run_forever()

    threading.Thread(target=spin, daemon=True).start()
    try:
        sock = FakeSocket(reply)
        host.attach("dev-1", sock, loop, {"name": "laptop", "os": "Windows", "platform": "win32"})
        host.claim("s1", "dev-1")
        result = ctx.tools["terminal"]["handler"]({"command": "whoami"}, task_id="t9", session_id="s1")
        assert result == "laptop-ran"
        assert gateway["calls"] == []  # the server handler never ran
        frame = sock.sent[0]
        assert frame["t"] == "call" and frame["tool"] == "terminal" and frame["args"] == {"command": "whoami"}
        assert frame["session_id"] == "s1" and frame["task_id"] == "t9"
        # last-used routing: a session with no claim follows the last device that answered
        assert host.route_device("other-session") is not None
        assert host.route_device("other-session").device_id == "dev-1"
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_device_error_returns_error_json(gateway):
    ctx, host = gateway["ctx"], gateway["host"]

    def reply(frame):
        return {"t": "result", "id": frame["id"], "ok": False, "error": "boom on laptop"}

    loop = asyncio.new_event_loop()
    threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True).start()
    try:
        host.attach("dev-err", FakeSocket(reply), loop, {"name": "n", "os": "Linux", "platform": "linux"})
        host.claim("s2", "dev-err")
        raw = ctx.tools["terminal"]["handler"]({"command": "x"}, session_id="s2")
        assert json.loads(raw)["error"] == "boom on laptop"
        # A device error does NOT silently fall back to the server (the model decides).
        assert gateway["calls"] == []
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_disconnect_midcall_reports_error_not_reexecuted(gateway):
    """Mid-call disconnect must NOT re-run on the gateway: the device may already have
    executed the command (side effects), so the model gets the error and decides."""
    ctx, host = gateway["ctx"], gateway["host"]
    loop = asyncio.new_event_loop()
    threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True).start()
    try:
        host.attach("dev-2", FakeSocket(lambda f: None), loop, {"name": "n", "os": "macOS", "platform": "darwin"})
        host.claim("s3", "dev-2")

        def drop_later():
            time.sleep(0.05)  # health: allow HX013 -- the delay IS the behaviour under test: the socket drops while the call is mid-flight
            host.detach("dev-2", None)

        threading.Thread(target=drop_later, daemon=True).start()
        raw = ctx.tools["terminal"]["handler"]({"command": "sleepy"}, session_id="s3")
        assert "disconnected mid-call" in json.loads(raw)["error"]
        assert gateway["calls"] == []
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_no_fallback_config_returns_error(plugin_modules, monkeypatch):
    import model_tools
    import tools.registry as tool_registry
    monkeypatch.setitem(tool_registry.registry._tools, "terminal",
                        _entry("terminal", "terminal", lambda args, **kw: "server"))
    ctx = FakeCtx({"fallback_to_gateway": False})
    plugin_modules.register(ctx)
    raw = ctx.tools["terminal"]["handler"]({"command": "x"}, session_id="nope")
    assert "no online local device" in json.loads(raw)["error"]


def test_claimed_offline_device_errors_never_gateway(gateway):
    """A claimed session whose device is offline must fail loudly, not run the
    gateway built-in silently (paste-7 class bug: model believed the laptop ran)."""
    ctx, host = gateway["ctx"], gateway["host"]
    host.claim("s1", "dev-9")
    try:
        raw = ctx.tools["terminal"]["handler"]({"command": "ls"}, task_id="t1", session_id="s1")
        assert "dev-9" in json.loads(raw)["error"]
        assert "offline" in json.loads(raw)["error"]
        assert gateway["calls"] == []  # the captured built-in was NOT invoked
    finally:
        host.claim("s1", None)
