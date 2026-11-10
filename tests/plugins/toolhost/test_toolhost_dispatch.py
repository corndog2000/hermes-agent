"""Dispatcher contract: gateway ``call`` frames execute against the REAL registry.

Fake tools are registered through ``tools.registry.registry`` (the dispatch
surface), so the test exercises the same lookup, kwargs filtering, timeout and
output-cap semantics production uses. HERMES_HOME is sandboxed to tmp_path —
never the real ``~/.hermes``.
"""
from __future__ import annotations

import asyncio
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


@pytest.fixture()
def dispatcher(toolhost):
    from tools.registry import registry
    from toolhost.dispatch import ToolDispatcher

    d = ToolDispatcher(ensure_tools=False)
    yield d, registry
    d.shutdown()


def _register(registry, name, handler, *, is_async=False, max_result_size_chars=None):
    registry.register(
        name=name, toolset="lrtest", schema={"name": name, "description": name},
        handler=handler, is_async=is_async,
        max_result_size_chars=max_result_size_chars)


@pytest.fixture()
def fake_tools(dispatcher):
    _, registry = dispatcher
    names = ["lrtest_echo", "lrtest_slow", "lrtest_async", "lrtest_big", "lrtest_chunky"]
    _register(registry, "lrtest_echo",
              lambda args, **kw: json.dumps({"text": args.get("text", ""), "kw": {
                  k: kw[k] for k in ("task_id", "session_id", "user_task") if k in kw}}))
    _register(registry, "lrtest_slow",
              lambda args, **kw: (time.sleep(2), "done")[1])
    _register(registry, "lrtest_chunky",
              lambda args, send_chunk=None, **kw: (
                  send_chunk("c-chunky", "delta-1") if send_chunk else None, "streamed")[1])

    async def _async_handler(args, **kw):
        await asyncio.sleep(0)
        return {"async": True}

    _register(registry, "lrtest_async", _async_handler, is_async=True)
    _register(registry, "lrtest_big", lambda args, **kw: "x" * 500,
              max_result_size_chars=100)
    yield
    for name in names:
        registry.deregister(name)


def test_dispatch_echo_result_with_kwargs_passthrough(dispatcher, fake_tools):
    d, _ = dispatcher
    chunks = []
    result = d.run(
        {"id": "c1", "tool": "lrtest_echo", "args": {"text": "hi"},
         "task_id": "t1", "session_id": "s1", "user_task": "do it",
         "timeout_secs": 30},
        send_chunk=lambda call_id, data: chunks.append((call_id, data)))
    assert result == {"t": "result", "id": "c1", "ok": True, "payload": json.dumps(
        {"text": "hi", "kw": {"task_id": "t1", "session_id": "s1", "user_task": "do it"}})}
    # Handler takes no send_chunk kwarg → no chunk frames for it.
    assert chunks == []


def test_dispatch_unknown_tool(dispatcher):
    d, _ = dispatcher
    result = d.run({"id": "c2", "tool": "definitely_not_a_tool", "args": {}})
    assert result["t"] == "result" and result["ok"] is False
    assert "unknown tool" in result["error"]


def test_dispatch_timeout(dispatcher, fake_tools):
    d, _ = dispatcher
    started = time.monotonic()
    result = d.run({"id": "slow", "tool": "lrtest_slow", "args": {}, "timeout_secs": 0.3})
    assert result["ok"] is False
    assert result["error"] == "toolhost: lrtest_slow timed out after 0.3s"
    assert time.monotonic() - started < 3.0  # returned on the deadline, not on the sleep


def test_dispatch_async_handler(dispatcher, fake_tools):
    d, _ = dispatcher
    result = d.run({"id": "c3", "tool": "lrtest_async", "args": {}, "timeout_secs": 30})
    assert result["ok"] is True
    assert json.loads(result["payload"]) == {"async": True}


def test_dispatch_output_cap_marker(dispatcher, fake_tools):
    d, _ = dispatcher
    result = d.run({"id": "c4", "tool": "lrtest_big", "args": {}, "timeout_secs": 30})
    assert result["ok"] is True
    assert result["payload"] == "x" * 100 + "… [truncated]"


def test_dispatch_send_chunk_passthrough(dispatcher, fake_tools):
    d, _ = dispatcher
    chunks = []
    result = d.run({"id": "c-chunky", "tool": "lrtest_chunky", "args": {}, "timeout_secs": 30},
                   send_chunk=lambda call_id, data: chunks.append((call_id, data)))
    assert result["ok"] is True
    assert chunks == [("c-chunky", "delta-1")]


def test_cancel_marks_flag_and_reports_late_outcome(dispatcher, fake_tools):
    d, _ = dispatcher
    done = threading.Event()
    out = {}

    def worker():
        out["result"] = d.run({"id": "slow", "tool": "lrtest_slow", "args": {},
                               "timeout_secs": 30})
        done.set()

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.2)
    d.cancel("slow")
    assert done.wait(10)
    thread.join()
    # Soft cancel: the call still completes; only the log notes the late outcome.
    assert out["result"]["ok"] is True
    assert not d.is_cancelled("slow")  # flag does not outlive the call


def test_discovery_imports_all_override_tools(toolhost):
    """The import mechanism that runs headless: model_tools' import side effect."""
    from toolhost.dispatch import ensure_tools_imported

    assert ensure_tools_imported() == "model_tools"
    from tools.registry import registry
    for name in ("terminal", "process_manage", "read_file", "write_file", "patch",
                 "search_files", "execute_code", "browser_exec", "computer_use"):
        assert registry.get_entry(name) is not None, f"tool {name} did not register"
