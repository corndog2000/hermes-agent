"""Dispatcher contract: gateway ``call`` frames execute against the REAL registry.

Fake tools are registered through ``tools.registry.registry`` (the dispatch
surface), so the test exercises the same lookup, kwargs filtering, timeout,
cancel and result-shape semantics production uses. HERMES_HOME is sandboxed to
tmp_path — never the real ``~/.hermes``.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"
# The fake tools these tests register (plus one never registered), served in place of the overrides.
SERVED = frozenset({"lrtest_echo", "lrtest_slow", "lrtest_busy", "lrtest_write", "lrtest_async",
                    "lrtest_big", "lrtest_shot", "lrtest_huge", "lrtest_chunky", "lrtest_next",
                    "lrtest_prompting", "lrtest_missing"})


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


@pytest.fixture()
def dispatcher(toolhost):
    from tools.registry import registry
    from toolhost.dispatch import ToolDispatcher

    d = ToolDispatcher(ensure_tools=False, served_tools=SERVED)
    yield d, registry
    d.shutdown()


@pytest.fixture()
def register(dispatcher):
    _, registry = dispatcher
    names: list[str] = []

    def _register(name, handler, *, is_async=False, max_result_size_chars=None):
        registry.register(
            name=name, toolset="lrtest", schema={"name": name, "description": name},
            handler=handler, is_async=is_async, max_result_size_chars=max_result_size_chars)
        names.append(name)

    yield _register
    for name in names:
        registry.deregister(name)


def _blocker():
    """A handler that runs until released or interrupted, recording what it saw."""
    started, release, seen = threading.Event(), threading.Event(), {}

    def handler(args, **kw):
        from tools.interrupt import is_interrupted

        started.set()
        deadline = time.monotonic() + 10
        while not release.is_set() and time.monotonic() < deadline:
            if is_interrupted():
                seen["interrupted"] = True
                return "stopped"
            time.sleep(0.01)  # health: allow HX013 -- polling the interrupt flag IS the behaviour under test
        return "released"

    return handler, started, release, seen


def test_dispatch_echo_result_with_kwargs_passthrough(dispatcher, register):
    d, _ = dispatcher
    register("lrtest_echo", lambda args, **kw: json.dumps({"text": args.get("text", ""), "kw": {
        k: kw[k] for k in ("task_id", "session_id", "user_task") if k in kw}}))
    chunks = []
    result = d.run(
        {"id": "c1", "tool": "lrtest_echo", "args": {"text": "hi"},
         "task_id": "t1", "session_id": "s1", "user_task": "do it", "timeout_secs": 30},
        send_chunk=lambda call_id, data: chunks.append((call_id, data)))
    assert result == {"t": "result", "id": "c1", "ok": True, "payload": json.dumps(
        {"text": "hi", "kw": {"task_id": "t1", "session_id": "s1", "user_task": "do it"}})}
    # Handler takes no send_chunk kwarg → no chunk frames for it.
    assert chunks == []


def test_dispatch_unknown_tool(dispatcher):
    d, _ = dispatcher
    result = d.run({"id": "c2", "tool": "lrtest_missing", "args": {}})
    assert result["t"] == "result" and result["ok"] is False
    assert "unknown tool" in result["error"]


def test_dispatch_refuses_tools_it_does_not_serve(dispatcher, register):
    d, _ = dispatcher
    register("lrtest_unserved", lambda args, **kw: "ran")
    result = d.run({"id": "c2b", "tool": "lrtest_unserved", "args": {}, "timeout_secs": 30})
    assert result == {"t": "result", "id": "c2b", "ok": False,
                      "error": "toolhost: 'lrtest_unserved' is not a tool this device serves"}


def test_prompt_waits_do_not_count_against_the_call_timeout(dispatcher, register):
    """A user reading a confirm prompt must not time the call out: timeout_secs bounds the handler."""
    from toolhost.dispatch import handler_clock_paused

    d, _ = dispatcher

    def handler(args, **kw):
        with handler_clock_paused():
            time.sleep(0.8)  # health: allow HX013 -- the paused wait IS the behaviour under test
        return "answered"

    register("lrtest_prompting", handler)
    result = d.run({"id": "p1", "tool": "lrtest_prompting", "args": {}, "timeout_secs": 0.3})
    assert result["ok"] is True and result["payload"] == "answered"


def test_dispatch_timeout(dispatcher, register):
    d, _ = dispatcher
    handler, _started, release, _seen = _blocker()
    register("lrtest_slow", handler)
    began = time.monotonic()
    result = d.run({"id": "slow", "tool": "lrtest_slow", "args": {}, "timeout_secs": 0.3})
    release.set()
    assert result["ok"] is False
    assert result["error"] == "toolhost: lrtest_slow timed out after 0.3s"
    assert time.monotonic() - began < 3.0  # returned on the deadline, not on the handler


def test_timed_out_call_still_queued_never_runs(toolhost, register):
    """The gateway was told the call failed; running it afterwards would apply its side
    effect after a failure report (and again on the agent's retry)."""
    from toolhost.dispatch import ToolDispatcher

    d = ToolDispatcher(max_workers=1, ensure_tools=False, served_tools=SERVED)
    handler, started, release, _seen = _blocker()
    executed: list = []
    register("lrtest_busy", handler)
    register("lrtest_write", lambda args, **kw: executed.append(1) or "wrote")
    try:
        busy = d.submit({"id": "busy", "tool": "lrtest_busy", "args": {}, "timeout_secs": 30})
        assert started.wait(5)
        result = d.run({"id": "w", "tool": "lrtest_write", "args": {}, "timeout_secs": 0.2})
        assert result["ok"] is False and "timed out" in result["error"]
        release.set()
        assert busy()["payload"] == "released"
        d.shutdown(wait=True)
        assert executed == []
    finally:
        release.set()
        d.shutdown()


def test_dispatch_async_handler(dispatcher, register):
    d, _ = dispatcher

    async def _async_handler(args, **kw):
        await asyncio.sleep(0)
        return json.dumps({"async": True})

    register("lrtest_async", _async_handler, is_async=True)
    result = d.run({"id": "c3", "tool": "lrtest_async", "args": {}, "timeout_secs": 30})
    assert result["ok"] is True
    assert json.loads(result["payload"]) == {"async": True}


def test_dispatch_output_cap_marker(dispatcher, register):
    d, _ = dispatcher
    register("lrtest_big", lambda args, **kw: "x" * 500, max_result_size_chars=100)
    result = d.run({"id": "c4", "tool": "lrtest_big", "args": {}, "timeout_secs": 30})
    assert result["ok"] is True
    assert result["payload"] == "x" * 100 + "… [truncated]"


def test_multimodal_result_travels_as_the_envelope(dispatcher, register):
    """A screenshot must reach the gateway as image parts, not as capped JSON text."""
    d, _ = dispatcher
    image = "data:image/png;base64," + "A" * 400_000
    envelope = {"_multimodal": True, "text_summary": "captured",
                "content": [{"type": "text", "text": "captured"},
                            {"type": "image_url", "image_url": {"url": image}}]}
    register("lrtest_shot", lambda args, **kw: envelope)
    result = d.run({"id": "c5", "tool": "lrtest_shot", "args": {}, "timeout_secs": 30})
    assert result == {"t": "result", "id": "c5", "ok": True, "payload": envelope}


def test_result_over_frame_limit_is_an_error_naming_its_size(dispatcher, register, monkeypatch):
    from toolhost import dispatch as dispatch_mod

    d, _ = dispatcher
    monkeypatch.setattr(dispatch_mod, "MAX_FRAME_BYTES", 1000)
    register("lrtest_huge", lambda args, **kw: {"_multimodal": True, "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 5000}}]})
    result = d.run({"id": "c6", "tool": "lrtest_huge", "args": {}, "timeout_secs": 30})
    assert result["ok"] is False
    assert "lrtest_huge result is" in result["error"] and "1000-byte frame limit" in result["error"]


def test_dispatch_send_chunk_passthrough(dispatcher, register):
    d, _ = dispatcher
    register("lrtest_chunky", lambda args, send_chunk=None, **kw: (
        send_chunk("c-chunky", "delta-1") if send_chunk else None, "streamed")[1])
    chunks = []
    result = d.run({"id": "c-chunky", "tool": "lrtest_chunky", "args": {}, "timeout_secs": 30},
                   send_chunk=lambda call_id, data: chunks.append((call_id, data)))
    assert result["ok"] is True
    assert chunks == [("c-chunky", "delta-1")]


def test_cancel_interrupts_the_running_handler(dispatcher, register):
    d, _ = dispatcher
    handler, started, _release, seen = _blocker()
    register("lrtest_slow", handler)
    wait = d.submit({"id": "slow", "tool": "lrtest_slow", "args": {}, "timeout_secs": 30})
    assert started.wait(5), "slow tool never started"
    d.cancel("slow")
    assert wait()["payload"] == "stopped"
    assert seen == {"interrupted": True}

    # The flag was the call's, not the pool thread's: the next call runs uninterrupted.
    handler2, _started2, release2, seen2 = _blocker()
    register("lrtest_next", handler2)
    release2.set()
    assert d.run({"id": "next", "tool": "lrtest_next", "args": {}, "timeout_secs": 30})["payload"] == "released"
    assert seen2 == {}


def test_cancel_of_a_queued_call_means_it_never_runs(toolhost, register):
    from toolhost.dispatch import ToolDispatcher

    d = ToolDispatcher(max_workers=1, ensure_tools=False, served_tools=SERVED)
    handler, started, release, _seen = _blocker()
    executed: list = []
    register("lrtest_busy", handler)
    register("lrtest_write", lambda args, **kw: executed.append(1) or "wrote")
    try:
        d.submit({"id": "busy", "tool": "lrtest_busy", "args": {}, "timeout_secs": 30})
        assert started.wait(5)
        queued = d.submit({"id": "w", "tool": "lrtest_write", "args": {}, "timeout_secs": 30})
        d.cancel("w")
        d.cancel("never-submitted")  # unknown ids are a no-op
        result = queued()
        assert result["ok"] is False and "cancelled" in result["error"]
        release.set()
        d.shutdown(wait=True)
        assert executed == []
    finally:
        release.set()
        d.shutdown()


def test_discovery_imports_all_override_tools(toolhost):
    """The import mechanism that runs headless: model_tools' import side effect."""
    from toolhost.dispatch import ensure_tools_imported

    assert ensure_tools_imported() == "model_tools"
    from tools.registry import registry
    for name in ("terminal", "process_manage", "read_file", "write_file", "patch",
                 "search_files", "execute_code", "browser_exec", "computer_use"):
        assert registry.get_entry(name) is not None, f"tool {name} did not register"


def test_child_discovery_does_not_nest_local_run_overrides(tmp_path):
    """Subprocess proof: the ToolHost's own tool import must load BUILT-INS, never the
    bundled local-run plugin's overrides. Upstream loads bundled plugins unconditionally
    and trusts them for overrides, so without suppression the child's terminal handler
    would be local-run's _route — device calls would nest and be annotated as if they
    ran on the gateway. Safe mode must not leak to tool children either."""
    import subprocess

    root = PLUGIN_DIR.parent.parent
    script = (
        "import os\n"
        "from toolhost.dispatch import ensure_tools_imported\n"
        "assert ensure_tools_imported() == 'model_tools'\n"
        "assert 'HERMES_SAFE_MODE' not in os.environ, 'safe mode leaks to tool children'\n"
        "from hermes_cli.plugins import discover_plugins\n"
        "discover_plugins()  # the lazy path tools/approval_prompt.py et al. take on worker threads\n"
        "from tools.registry import registry\n"
        "h = registry.get_entry('terminal').handler\n"
        "mod = getattr(h, '__module__', '') or ''\n"
        "qual = getattr(h, '__qualname__', '') or ''\n"
        "assert 'local_run' not in mod and 'local_run' not in qual, f'nested override leaked: {mod}.{qual}'\n"
        "print('clean-builtins')\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "HERMES_SAFE_MODE"}
    env.update(HERMES_HOME=str(tmp_path / "home"),
               PYTHONPATH=os.pathsep.join([str(root), str(PLUGIN_DIR)]))
    done = subprocess.run([sys.executable, "-c", script], cwd=str(root), env=env,
                          capture_output=True, text=True, timeout=180, check=False)
    assert done.returncode == 0, done.stderr[-800:]
    assert "clean-builtins" in done.stdout
