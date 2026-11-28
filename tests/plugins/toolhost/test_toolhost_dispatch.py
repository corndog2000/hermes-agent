"""Dispatcher contract: gateway ``call`` frames execute against the REAL registry.

Fake tools are registered through ``tools.registry.registry`` (the dispatch
surface), so the test exercises the same lookup, kwargs filtering, timeout and
output-cap semantics production uses. HERMES_HOME is sandboxed to tmp_path —
never the real ``~/.hermes``.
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

SLOW_STARTED = threading.Event()

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"


@pytest.fixture()
def toolhost(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    # d.run() calls disable_plugin_loading() → HERMES_SAFE_MODE=1 process-wide.
    # Correct in the device child; here it would disable plugin discovery for
    # every test file collected after this directory (web/, platforms/…).
    monkeypatch.setenv("HERMES_SAFE_MODE", os.environ.get("HERMES_SAFE_MODE", ""))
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
    def _slow(args, **kw):
        SLOW_STARTED.set()
        time.sleep(2)  # health: allow HX013 -- the delay IS the behaviour under test: a call long enough to cancel mid-flight
        return "done"

    _register(registry, "lrtest_slow", _slow)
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
    SLOW_STARTED.clear()

    def worker():
        out["result"] = d.run({"id": "slow", "tool": "lrtest_slow", "args": {},
                               "timeout_secs": 30})
        done.set()

    thread = threading.Thread(target=worker)
    thread.start()
    assert SLOW_STARTED.wait(10), "slow tool never started"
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


def test_child_discovery_does_not_nest_local_run_overrides(tmp_path):
    """Subprocess proof: the ToolHost's own tool import must load BUILT-INS, never the
    bundled local-run plugin's overrides. Upstream loads bundled plugins unconditionally
    and trusts them for overrides, so without suppression the child's terminal handler
    would be local-run's _route — device calls would nest and be annotated as if they
    ran on the gateway."""
    import os
    import subprocess

    root = PLUGIN_DIR.parent.parent
    script = (
        "from toolhost.dispatch import ensure_tools_imported\n"
        "assert ensure_tools_imported() == 'model_tools'\n"
        "from hermes_cli.plugins import discover_plugins\n"
        "discover_plugins(force=True)  # the lazy path tools/approval_prompt.py et al. take on worker threads\n"
        "from tools.registry import registry\n"
        "h = registry.get_entry('terminal').handler\n"
        "mod = getattr(h, '__module__', '') or ''\n"
        "qual = getattr(h, '__qualname__', '') or ''\n"
        "assert 'local_run' not in mod and 'local_run' not in qual, f'nested override leaked: {mod}.{qual}'\n"
        "print('clean-builtins')\n"
    )
    env = dict(os.environ, HERMES_HOME=str(tmp_path / "home"),
               PYTHONPATH=os.pathsep.join([str(root), str(PLUGIN_DIR)]))
    done = subprocess.run([sys.executable, "-c", script], cwd=str(root), env=env,
                          capture_output=True, text=True, timeout=180, check=False)
    assert done.returncode == 0, done.stderr[-800:]
    assert "clean-builtins" in done.stdout
