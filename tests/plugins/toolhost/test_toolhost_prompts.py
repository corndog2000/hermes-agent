"""PromptBridge contract: vault/approval prompts travel as event/prompt_answer frames.

The bridge installs the same per-thread callback slots the CLI panel uses
(vault unlock / code / save_login + dangerous-command approval), so the real
``browser_vault`` handler works unmodified — these tests prove the plumbing:
frame shape, answer delivery, fail-closed on socket loss/timeout, tool gating,
and callback install/restore around the dispatcher's gate.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"


@pytest.fixture()
def toolhost(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        yield
    finally:
        sys.path.remove(str(PLUGIN_DIR))
        for key in [k for k in sys.modules if k == "toolhost" or k.startswith("toolhost.")]:
            del sys.modules[key]


def _bridge(sent: list):
    from toolhost.prompts import PromptBridge

    return PromptBridge(lambda frame: sent.append(frame), timeout_secs=5.0)


def test_ask_sends_prompt_request_frame_and_answer_resolves(toolhost):
    sent: list = []
    bridge = _bridge(sent)

    def _answer():
        deadline = time.time() + 5
        while time.time() < deadline and not sent:
            time.sleep(0.01)
        frame = sent[0]
        assert frame["t"] == "event" and frame["kind"] == "prompt_request"
        assert frame["data"]["prompt_kind"] == "secret"
        assert bridge.answer(frame["id"], "master-password")

    t = threading.Thread(target=_answer)
    t.start()
    value = bridge.ask("secret", {"title": "Unlock 1Password", "detail": "d"})
    t.join(timeout=5)
    assert value == "master-password"
    assert bridge.waiting_count() == 0


def test_ask_fails_closed_when_send_raises(toolhost):
    from toolhost.prompts import PromptBridge

    def _boom(_frame):
        raise ConnectionError("not connected")

    bridge = PromptBridge(_boom, timeout_secs=5.0)
    assert bridge.ask("text", {"title": "Code"}) is None
    assert bridge.waiting_count() == 0


def test_ask_times_out_and_late_answer_is_dropped(toolhost):
    sent: list = []
    bridge = _bridge(sent)
    started = time.monotonic()
    assert bridge.ask("consent", {"title": "Fill card?"}) is None
    assert 4.5 <= time.monotonic() - started < 9
    prompt_id = sent[0]["id"]
    assert bridge.answer(prompt_id, True) is False  # nobody waits anymore


def test_fail_all_settles_open_prompts_none(toolhost):
    sent: list = []
    bridge = _bridge(sent)

    def _answer_late():
        time.sleep(0.05)  # health: allow HX013 -- the delay IS the behaviour under test: fail_all must land after ask() is already waiting
        bridge.fail_all()

    t = threading.Thread(target=_answer_late)
    t.start()
    assert bridge.ask("secret", {"title": "x"}) is None
    t.join(timeout=5)


def test_gated_installs_and_restores_thread_callbacks(toolhost):
    from agent.vault_backends import unlock as vault_unlock
    from tools.terminal_tool import _get_approval_callback

    sent: list = []
    bridge = _bridge(sent)

    def _sentinel_unlock(_backend, _display):
        return "sentinel"

    results: list = []

    def _worker():
        # The gate must chain the thread's OWN previous callback, whatever it was.
        vault_unlock.set_unlock_prompt_callback(_sentinel_unlock)

        def _inside():
            # Inside the gate the bridge owns the slot; consent rides the approval slot.
            assert vault_unlock.get_unlock_prompt_callback() is not _sentinel_unlock
            assert _get_approval_callback() is not None
            return vault_unlock.get_code_prompt_callback()("site", "hint")

        results.append(bridge.gated("browser_vault", _inside))
        # Same worker thread, outside the gate: the thread's slot is restored.
        results.append(vault_unlock.get_unlock_prompt_callback())

    def _answer():
        deadline = time.time() + 5
        while time.time() < deadline and not sent:
            time.sleep(0.01)
        bridge.answer(sent[0]["id"], "999999")

    t = threading.Thread(target=_worker)
    a = threading.Thread(target=_answer)
    a.start()
    t.start()
    t.join(timeout=10)
    a.join(timeout=10)
    assert results == ["999999", _sentinel_unlock]


def test_gated_skips_non_browser_tools(toolhost):
    sent: list = []
    bridge = _bridge(sent)
    assert bridge.gated("terminal", lambda: "ran") == "ran"
    assert sent == []


def test_dispatcher_gate_wraps_handler_invocation(toolhost):
    from tools.registry import registry
    from toolhost.dispatch import ToolDispatcher

    registry.register(name="lrtest_gated", toolset="lrtest",
                      schema={"name": "lrtest_gated", "description": "gated"},
                      handler=lambda args, **kw: json.dumps({"ran": args.get("x")}))
    d = ToolDispatcher(max_workers=2, ensure_tools=False)
    try:
        seen: list = []

        def _gate(name, invoke):
            seen.append(name)
            return invoke()

        frame = {"t": "call", "id": "c1", "tool": "lrtest_gated", "args": {"x": 7}, "timeout_secs": 5}
        result = d.run(frame, None, gate=_gate)
        assert seen == ["lrtest_gated"]
        assert result["ok"] is True and json.loads(result["payload"]) == {"ran": 7}

        unknown = {"t": "call", "id": "c2", "tool": "lrtest_missing", "args": {}, "timeout_secs": 5}
        assert d.run(unknown, None, gate=_gate)["ok"] is False
        assert seen == ["lrtest_gated"]  # unknown tools never reach the gate
    finally:
        d.shutdown()
        registry.deregister("lrtest_gated")
