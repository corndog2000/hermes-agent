"""PromptBridge contract: vault and approval prompts travel as event/prompt_answer frames.

The bridge installs the same per-thread callback slots the CLI panel uses (vault
unlock / code / save_login + the approval callback) around every device call, so the
real handlers work unmodified. These tests prove the plumbing (frame shape, answer
delivery, fail-closed on socket loss/timeout, install/restore around the dispatcher's
gate) and the approval behaviour on the device: dangerous terminal commands and
computer_use actions ask the Desktop pane and run only on an explicit yes.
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


def _answer_first_prompt(bridge, sent: list, value) -> threading.Thread:
    def _answer():
        deadline = time.time() + 30
        while time.time() < deadline and not sent:
            time.sleep(0.01)  # health: allow HX013 -- waiting for the worker thread to raise its prompt
        if sent:
            bridge.answer(sent[0]["id"], value)

    thread = threading.Thread(target=_answer, daemon=True)
    thread.start()
    return thread


def test_ask_sends_prompt_request_frame_and_answer_resolves(toolhost):
    sent: list = []
    bridge = _bridge(sent)
    answerer = _answer_first_prompt(bridge, sent, "master-password")
    value = bridge.ask("secret", {"title": "Unlock 1Password", "detail": "d"})
    answerer.join(timeout=5)
    assert value == "master-password"
    frame = sent[0]
    assert frame["t"] == "event" and frame["kind"] == "prompt_request"
    assert frame["data"]["prompt_kind"] == "secret"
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

    sent: list = []
    bridge = _bridge(sent)

    def _sentinel_unlock(_backend, _display):
        return "sentinel"

    results: list = []

    def _worker():
        # The gate must chain the thread's OWN previous callback, whatever it was.
        vault_unlock.set_unlock_prompt_callback(_sentinel_unlock)

        def _inside():
            assert vault_unlock.get_unlock_prompt_callback() is not _sentinel_unlock
            return vault_unlock.get_code_prompt_callback()("site", "hint")

        results.append(bridge.gated(_inside))
        # Same worker thread, outside the gate: the thread's slot is restored.
        results.append(vault_unlock.get_unlock_prompt_callback())

    answerer = _answer_first_prompt(bridge, sent, "999999")
    t = threading.Thread(target=_worker)
    t.start()
    t.join(timeout=10)
    answerer.join(timeout=10)
    assert results == ["999999", _sentinel_unlock]


def test_dispatcher_gate_wraps_handler_invocation(toolhost):
    from tools.registry import registry
    from toolhost.dispatch import ToolDispatcher

    registry.register(name="lrtest_gated", toolset="lrtest",
                      schema={"name": "lrtest_gated", "description": "gated"},
                      handler=lambda args, **kw: json.dumps({"ran": args.get("x")}))
    d = ToolDispatcher(max_workers=2, ensure_tools=False)
    try:
        gated: list = []

        def _gate(invoke):
            gated.append(1)
            return invoke()

        frame = {"t": "call", "id": "c1", "tool": "lrtest_gated", "args": {"x": 7}, "timeout_secs": 5}
        result = d.run(frame, None, gate=_gate)
        assert gated == [1]
        assert result["ok"] is True and json.loads(result["payload"]) == {"ran": 7}

        unknown = {"t": "call", "id": "c2", "tool": "lrtest_missing", "args": {}, "timeout_secs": 5}
        assert d.run(unknown, None, gate=_gate)["ok"] is False
        assert gated == [1]  # unknown tools never reach the gate
    finally:
        d.shutdown()
        registry.deregister("lrtest_gated")


# ---- approvals on the device ------------------------------------------------

@pytest.fixture()
def device(toolhost):
    from toolhost.dispatch import ToolDispatcher

    sent: list = []
    bridge = _bridge(sent)
    d = ToolDispatcher(max_workers=2)
    try:
        yield d, bridge, sent
    finally:
        d.shutdown()


def _consents(sent: list) -> list[dict]:
    return [f["data"] for f in sent if f["data"]["prompt_kind"] == "consent"]


def _rm_call(target: Path) -> dict:
    return {"id": "rm", "tool": "terminal", "args": {"command": f"rm -rf {target.as_posix()}"},
            "timeout_secs": 60}


def test_dangerous_terminal_command_asks_and_a_no_denies(device, tmp_path):
    d, bridge, sent = device
    target = tmp_path / "scratch"
    target.mkdir()
    answerer = _answer_first_prompt(bridge, sent, False)
    result = d.run(_rm_call(target), gate=bridge.gated)
    answerer.join(timeout=5)

    [consent] = _consents(sent)
    assert "rm -rf" in consent["command"] and consent["title"] and consent["description"]
    assert result["ok"] is True and "denied" in result["payload"].lower()
    assert target.exists()


def test_dangerous_terminal_command_unanswered_denies(device, tmp_path):
    d, bridge, sent = device
    target = tmp_path / "scratch"
    target.mkdir()
    result = d.run(_rm_call(target), gate=bridge.gated)

    assert len(_consents(sent)) == 1
    assert result["ok"] is True and "BLOCKED" in result["payload"]
    assert target.exists()
    assert bridge.waiting_count() == 0


def test_computer_use_click_asks_and_proceeds_on_yes(device, tmp_path):
    d, bridge, sent = device
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    # No real driver: past the approval gate the call stops at backend selection.
    (home / "config.yaml").write_text("computer_use:\n  backend: lrtest-no-such-backend\n", encoding="utf-8")
    answerer = _answer_first_prompt(bridge, sent, True)
    result = d.run({"id": "cu", "tool": "computer_use", "session_id": "lrtest-cu",
                    "args": {"action": "click", "x": 5, "y": 5}, "timeout_secs": 60}, gate=bridge.gated)
    answerer.join(timeout=5)

    [consent] = _consents(sent)
    assert "click" in consent["command"]
    payload = json.loads(result["payload"])
    assert "backend unavailable" in payload["error"]
    assert "BLOCKED" not in payload["error"]
