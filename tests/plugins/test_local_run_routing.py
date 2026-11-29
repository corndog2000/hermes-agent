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
    shot = {"_multimodal": True, "content": [{"type": "image", "data": "iVBO"}], "text_summary": "shot"}
    assert protocol.decode_frame(protocol.encode_frame(protocol.build_result("abc123", shot)))["payload"] == shot

    with pytest.raises(protocol.FrameError):
        protocol.encode_frame({"t": "nonsense"})
    with pytest.raises(protocol.FrameError):
        protocol.encode_frame({"t": "result", "id": "x"})          # ok without payload
    with pytest.raises(protocol.FrameError):
        protocol.encode_frame({"t": "result", "id": "x", "ok": True, "payload": {"no": "envelope"}})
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
        self.unload = cb

    def register_hook(self, name, callback):
        self.hooks = {**getattr(self, "hooks", {}), name: callback}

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


@pytest.fixture()
def device_loop():
    loop = asyncio.new_event_loop()
    threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True).start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)


def test_claimed_offline_device_never_runs_on_another_device(gateway, device_loop):
    """Last-used and default_device place only UNCLAIMED sessions: a session claimed to an
    offline laptop must not silently run on whichever other device is online."""
    ctx, host = gateway["ctx"], gateway["host"]
    other = FakeSocket(lambda f: {"t": "result", "id": f["id"], "ok": True, "payload": "ran-on-other"})
    host.attach("dev-other", other, device_loop, {"name": "other", "os": "Linux", "platform": "linux"})
    host.note_used("dev-other")
    ctx.settings["default_device"] = "dev-other"
    host.claim("s-mine", "dev-mine")

    raw = ctx.tools["terminal"]["handler"]({"command": "ls"}, session_id="s-mine")

    assert "dev-mine" in json.loads(raw)["error"]
    assert other.sent == [] and gateway["calls"] == []


def test_multimodal_result_stays_an_envelope_on_device_and_gateway_paths(plugin_modules, monkeypatch, device_loop):
    """computer_use screenshots reach the registry as the multimodal dict, never as text."""
    import model_tools  # discovery first: it would overwrite the fake entries
    import tools.registry as tool_registry

    shot = {"_multimodal": True, "content": [{"type": "image", "data": "iVBO"}], "text_summary": "screen"}
    monkeypatch.setitem(tool_registry.registry._tools, "computer_use",
                        _entry("computer_use", "computer_use", lambda args, **kw: dict(shot)))
    ctx = FakeCtx({"fallback_to_gateway": True})
    plugin_modules.register(ctx)
    host = plugin_modules._load_sibling("host").get_host()
    handler = ctx.tools["computer_use"]["handler"]

    fallback = handler({"action": "capture"}, session_id="s-none")
    assert fallback["_multimodal"] is True and fallback["content"][0] == shot["content"][0]
    assert "ran on gateway server" in fallback["text_summary"]
    assert "ran on gateway server" in fallback["content"][-1]["text"]

    host.attach("dev-cu", FakeSocket(lambda f: {"t": "result", "id": f["id"], "ok": True, "payload": shot}),
                device_loop, {"name": "n", "os": "macOS", "platform": "darwin"})
    host.claim("s-cu", "dev-cu")
    assert handler({"action": "capture"}, session_id="s-cu") == shot


def test_stalled_send_is_a_hard_error_never_rerun_on_gateway(gateway, device_loop, plugin_modules, monkeypatch):
    """A send whose delivery is unknown may still reach the device: running the built-in too
    would execute the command twice, so even an unclaimed session gets the error."""
    ctx, host = gateway["ctx"], gateway["host"]
    monkeypatch.setattr(plugin_modules._load_sibling("bus"), "SEND_TIMEOUT_SECS", 0.2)

    class StalledSocket(FakeSocket):
        async def send_text(self, text):
            await asyncio.sleep(5)

    host.attach("dev-slow", StalledSocket(), device_loop, {"name": "n", "os": "Linux", "platform": "linux"})
    host.note_used("dev-slow")

    raw = ctx.tools["terminal"]["handler"]({"command": "touch once"}, session_id="s-unclaimed")

    assert "stalled" in json.loads(raw)["error"]
    assert gateway["calls"] == []


def test_interrupt_sends_cancel_and_stops_waiting(gateway, device_loop):
    from tools.interrupt import set_interrupt

    ctx, host = gateway["ctx"], gateway["host"]
    sock = FakeSocket(lambda f: None)  # the device never answers
    host.attach("dev-int", sock, device_loop, {"name": "n", "os": "Linux", "platform": "linux"})
    host.claim("s-int", "dev-int")
    result: list = []
    worker = threading.Thread(target=lambda: result.append(
        ctx.tools["terminal"]["handler"]({"command": "sleep 600"}, session_id="s-int")))
    worker.start()
    try:
        deadline = time.time() + 5
        while not sock.sent and time.time() < deadline:
            time.sleep(0.02)
        set_interrupt(True, worker.ident)
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert "interrupted" in json.loads(result[0])["error"]
        deadline = time.time() + 5
        while len(sock.sent) < 2 and time.time() < deadline:
            time.sleep(0.02)
        assert sock.sent[1] == {"t": "cancel", "id": sock.sent[0]["id"]}
    finally:
        set_interrupt(False, worker.ident)


def test_reregistration_settles_old_calls_and_prompts(plugin_modules):
    """A ToolHost restart never answers its predecessor's calls or prompts: they settle at once,
    and a prompt row's server fields cannot be overridden by the device's data."""
    host = plugin_modules._load_sibling("host").get_host()
    hello = {"name": "n", "os": "Linux", "platform": "linux"}
    host.attach("dev-r", FakeSocket(), None, hello)
    pending: Future = Future()
    assert host.register_pending("c-1", "dev-r", pending)
    host.register_prompt("p-1", "dev-r", "secret", {"device_id": "victim-laptop", "kind": "text", "title": "t"})
    [row] = host.prompts()
    assert (row["device_id"], row["kind"], row["title"]) == ("dev-r", "secret", "t")

    host.attach("dev-r", FakeSocket(), None, hello)

    assert pending.result(timeout=1)["ok"] is False
    assert host.prompts() == []
