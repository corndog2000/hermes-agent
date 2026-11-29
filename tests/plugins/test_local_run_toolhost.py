"""ToolHost device side: launch config + registry dispatch (no sockets).

The client/WS loop is covered end-to-end in ``test_local_run_e2e.py``; this file
pins the pieces that must behave correctly before a socket ever opens: device
identity persistence, env parsing (dial URL scheme rules, confirm mode), and
executing gateway ``call`` frames against the REAL registry with timeout/cap/cancel
semantics and the served-tool restriction.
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
    first = toolhost_config.from_env()
    second = toolhost_config.from_env()
    assert first.device_id == second.device_id
    assert first.device_name  # hostname fallback
    assert str(tmp_path / "home") in str(first.state_dir)
    # explicit env id wins over the persisted one
    third = toolhost_config.from_env({**os.environ, "LOCALRUN_DEVICE_ID": "explicit-id"})
    assert third.device_id == "explicit-id"


def test_ticket_and_credentials_never_reach_logs(toolhost_config, capsys):
    config = toolhost_config.from_env({
        **os.environ, "LOCALRUN_WS_URL": "wss://gw.example/api/plugins/local-run/ws",
        "LOCALRUN_WS_TICKET": "t-secret", "LOCALRUN_WS_HEADERS": '{"Authorization": "Bearer oauth-secret"}'})
    toolhost_config.log_config(config)
    logged = capsys.readouterr().err + repr(config)
    assert "wss://gw.example/api/plugins/local-run/ws" in logged and "ticket=set" in logged
    for secret in ("t-secret", "oauth-secret"):
        assert secret not in logged


@pytest.mark.parametrize("url", [
    "ws://gw.example/api/plugins/local-run/ws",
    "http://10.0.0.100:9119/api/plugins/local-run/ws",
    "ftp://gw.example/ws",
])
def test_cleartext_dial_to_a_remote_host_is_refused(toolhost_config, url):
    with pytest.raises(toolhost_config.ConfigError):
        toolhost_config.from_env({**os.environ, "LOCALRUN_WS_URL": url})


@pytest.mark.parametrize(("url", "dialed"), [
    ("https://gw.example/api/plugins/local-run/ws", "wss://gw.example/api/plugins/local-run/ws"),
    ("ws://127.0.0.1:9119/api/plugins/local-run/ws", "ws://127.0.0.1:9119/api/plugins/local-run/ws"),
    ("http://localhost:9119/api/plugins/local-run/ws", "ws://localhost:9119/api/plugins/local-run/ws"),
    ("ws://[::1]:9119/api/plugins/local-run/ws", "ws://[::1]:9119/api/plugins/local-run/ws"),
])
def test_encrypted_or_loopback_dials_are_accepted(toolhost_config, url, dialed):
    assert toolhost_config.from_env({**os.environ, "LOCALRUN_WS_URL": url}).ws_url == dialed


@pytest.mark.parametrize(("raw", "mode"), [("", "changes"), ("ALL", "all"), ("dangerous", "dangerous"),
                                           ("everything", "changes")])
def test_confirm_mode_from_env_defaults_to_changes(toolhost_config, raw, mode):
    assert toolhost_config.from_env({**os.environ, "LOCALRUN_CONFIRM": raw}).confirm == mode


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


def test_dispatch_runs_real_registry_tools(toolhost_path):
    from toolhost.dispatch import ToolDispatcher

    d = ToolDispatcher()
    try:
        result = d.run({"id": "c1", "tool": "terminal", "args": {"command": "echo toolhost-unit"}, "timeout_secs": 60})
        assert result["t"] == "result" and result["ok"] is True
        assert "toolhost-unit" in json.loads(result["payload"])["output"]

        unknown = d.run({"id": "c2", "tool": "definitely_not_a_tool", "args": {}})
        assert unknown["ok"] is False and "not a tool this device serves" in unknown["error"]
    finally:
        d.shutdown()


def test_registered_tools_outside_the_overrides_are_refused(toolhost_path):
    from tools.registry import registry
    from toolhost.dispatch import ToolDispatcher
    from toolhost.policy import SERVED_TOOLS

    d = ToolDispatcher()
    try:
        other = next(name for name in registry.get_all_tool_names() if name not in SERVED_TOOLS)
        result = d.run({"id": "c3", "tool": other, "args": {}, "timeout_secs": 30})
        assert result["ok"] is False
        assert result["error"] == f"toolhost: {other!r} is not a tool this device serves"
    finally:
        d.shutdown()


def test_dispatch_timeout_returns_error_frame(toolhost_path):
    from toolhost.dispatch import ToolDispatcher

    d = ToolDispatcher()
    try:
        # timeout_secs bounds the *gateway-side* wait frame; the sleep must outlive it.
        result = d.run({"id": "slow", "tool": "terminal",
                        "args": {"command": "sleep 5" if sys.platform != "win32" else "ping -n 6 127.0.0.1 > NUL"},
                        "timeout_secs": 0.5})
        assert result["ok"] is False and "timed out" in result["error"]
    finally:
        d.shutdown()
