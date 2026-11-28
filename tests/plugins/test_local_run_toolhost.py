"""ToolHost device side: launch config + registry dispatch (no sockets).

The client/WS loop is covered end-to-end in ``test_local_run_e2e.py``; this file
pins the pieces that must behave correctly before a socket ever opens: device
identity persistence, env parsing, and executing gateway ``call`` frames against
the REAL registry with timeout/cap/cancel semantics.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "local-run"


@pytest.fixture()
def toolhost_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALRUN_WS_URL", "wss://example.test/api/plugins/local-run/ws")
    monkeypatch.setenv("LOCALRUN_TOKEN", "tok")
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import config
        yield config
    finally:
        sys.path.remove(str(PLUGIN_DIR))
        for key in [k for k in sys.modules if k == "toolhost" or k.startswith("toolhost.")]:
            del sys.modules[key]


def test_from_env_requires_ws_url(toolhost_config, monkeypatch):
    monkeypatch.delenv("LOCALRUN_WS_URL")
    with pytest.raises(toolhost_config.ConfigError):
        toolhost_config.from_env()


def test_device_id_persists_across_calls(toolhost_config, tmp_path):
    import os

    first = toolhost_config.from_env()
    second = toolhost_config.from_env()
    assert first.device_id == second.device_id
    assert first.device_name  # hostname fallback
    assert str(tmp_path / "home") in str(first.state_dir)
    # explicit env id wins over the persisted one
    third = toolhost_config.from_env({**os.environ, "LOCALRUN_DEVICE_ID": "explicit-id"})
    assert third.device_id == "explicit-id"


@pytest.fixture()
def toolhost_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        yield
    finally:
        sys.path.remove(str(PLUGIN_DIR))
        for key in [k for k in sys.modules if k == "toolhost" or k.startswith("toolhost.")]:
            del sys.modules[key]


def test_dispatch_runs_real_registry_tools(toolhost_path, monkeypatch):
    import model_tools

    from toolhost.dispatch import ToolDispatcher

    # dispatcher.run() sets HERMES_SAFE_MODE process-wide — correct in the device
    # child process, but it would poison plugin discovery for every later test.
    monkeypatch.setenv("HERMES_SAFE_MODE", os.environ.get("HERMES_SAFE_MODE", ""))
    d = ToolDispatcher()
    try:
        result = d.run({"id": "c1", "tool": "terminal", "args": {"command": "echo toolhost-unit"}, "timeout_secs": 60})
        assert result["t"] == "result" and result["ok"] is True
        assert "toolhost-unit" in json.loads(result["payload"])["output"]

        unknown = d.run({"id": "c2", "tool": "definitely_not_a_tool", "args": {}})
        assert unknown["ok"] is False and "unknown tool" in unknown["error"]
    finally:
        d.shutdown()


def test_dispatch_timeout_returns_error_frame(toolhost_path, monkeypatch):
    import model_tools

    from toolhost.dispatch import ToolDispatcher

    monkeypatch.setenv("HERMES_SAFE_MODE", os.environ.get("HERMES_SAFE_MODE", ""))
    d = ToolDispatcher()
    try:
        # timeout_secs bounds the *gateway-side* wait frame; the sleep must outlive it.
        result = d.run({"id": "slow", "tool": "terminal",
                        "args": {"command": "sleep 5" if sys.platform != "win32" else "ping -n 6 127.0.0.1 > NUL"},
                        "timeout_secs": 0.5})
        assert result["ok"] is False and "timed out" in result["error"]
    finally:
        d.shutdown()
