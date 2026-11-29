"""P5 device-side Computer-Use probe: `python -m toolhost computer-use check|install|grant`.

These pin the onboarding contract the Desktop UI keys off: the report shape and
its derived fields (missing / warnings / wayland / can_grant), the JSONL event
stream of install and grant, and the grant exit codes. The readiness semantics
themselves live in tools.computer_use.permissions.computer_use_status — here we
inject it (and pm) so the probe is tested without a cua-driver binary.
"""
from __future__ import annotations

import json
import sys
import threading
import types
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"


@pytest.fixture()
def cu(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import computer_use_deps as m
        yield m
    finally:
        sys.path.remove(str(PLUGIN_DIR))
        for key in [k for k in sys.modules if k == "toolhost" or k.startswith("toolhost.")]:
            del sys.modules[key]


def _status(**over):
    base = {"platform": "win32", "platform_supported": True, "installed": True, "version": "cua-driver 0.21.0",
            "ready": True, "can_grant": False, "checks": [{"label": "daemon", "status": "pass", "message": "ok"}],
            "accessibility": None, "screen_recording": None, "error": None}
    base.update(over)
    return base


@pytest.fixture()
def inject(cu, monkeypatch):
    """Patch the lazily-imported probes; return a helper that (re)sets the status payload."""
    def _set_status(payload, *, opt_in=False):
        mod = types.ModuleType("tools.computer_use.permissions")
        mod.computer_use_status = lambda: dict(payload)
        pkg_tools = types.ModuleType("tools"); pkg_tools.__path__ = []
        pkg_cu = types.ModuleType("tools.computer_use"); pkg_cu.__path__ = []
        monkeypatch.setitem(sys.modules, "tools", pkg_tools)
        monkeypatch.setitem(sys.modules, "tools.computer_use", pkg_cu)
        monkeypatch.setitem(sys.modules, "tools.computer_use.permissions", mod)
        cfg = types.ModuleType("hermes_cli.config")
        cfg.load_config = lambda: {"computer_use": {"native_wayland": opt_in}}
        monkeypatch.setitem(sys.modules, "hermes_cli.config", cfg)
    return _set_status


def test_check_report_ready_machine_has_no_missing_no_warning(cu, inject):
    inject(_status())
    report = cu.check_report("win32", {})
    assert report["ready"] is True and report["missing"] == [] and report["warnings"] == []
    assert report["installed"] is True and report["backend"] == "cua"
    assert report["estimated_bytes"] == cu.CUA_DRIVER_ESTIMATE_BYTES


def test_check_report_missing_binary_lists_cua_driver(cu, inject):
    inject(_status(installed=False, version=None, ready=None))
    report = cu.check_report("win32", {})
    assert report["missing"] == ["cua-driver"] and report["can_grant"] is False


def test_wayland_without_opt_in_warns_and_opt_in_silences_it(cu, inject):
    wayland = {"WAYLAND_DISPLAY": "wayland-1"}
    inject(_status(platform="linux", platform_supported=True))
    report = cu.check_report("linux", wayland)
    assert report["warnings"] == [cu.WARN_WAYLAND] and report["display_server"] == "wayland"
    inject(_status(platform="linux"), opt_in=True)
    report = cu.check_report("linux", wayland)
    assert report["warnings"] == [] and report["native_wayland"] is True
    inject(_status(platform="linux"))
    report = cu.check_report("linux", {"DISPLAY": ":0"})
    assert report["display_server"] == "x11" and report["warnings"] == []
    assert cu.check_report("darwin", wayland)["display_server"] is None  # Linux-only concept


def test_can_grant_requires_macos_and_installed(cu, inject):
    inject(_status(platform="darwin", can_grant=True, accessibility=False, screen_recording=False, ready=False))
    report = cu.check_report("darwin", {})
    assert report["can_grant"] is True and report["ready"] is False
    inject(_status(platform="darwin", can_grant=True, installed=False))
    assert cu.check_report("darwin", {})["can_grant"] is False  # nothing to grant against


def test_status_import_failure_degrades_to_unsupported(cu, monkeypatch):
    boom = types.ModuleType("tools.computer_use.permissions")
    def _raise():
        raise RuntimeError("no runtime here")
    boom.computer_use_status = _raise
    pkg_tools = types.ModuleType("tools"); pkg_tools.__path__ = []
    pkg_cu = types.ModuleType("tools.computer_use"); pkg_cu.__path__ = []
    monkeypatch.setitem(sys.modules, "tools", pkg_tools)
    monkeypatch.setitem(sys.modules, "tools.computer_use", pkg_cu)
    monkeypatch.setitem(sys.modules, "tools.computer_use.permissions", boom)
    report = cu.check_report()
    assert report["ready"] is None and "status probe failed" in report["error"]


def _capture_events(monkeypatch, cu) -> list:
    events: list = []
    monkeypatch.setattr(cu, "_emit", events.append)
    return events


def test_run_check_prints_one_report(cu, inject, monkeypatch, capsys):
    inject(_status())
    assert cu.run(["check"]) == 0
    assert json.loads(capsys.readouterr().out) == cu.check_report()


def test_run_install_skips_pm_when_already_usable(cu, inject, monkeypatch):
    inject(_status())
    calls = []
    fake_pm = types.ModuleType("pm")
    fake_pm.ensure = lambda *a, **k: calls.append(a)
    monkeypatch.setitem(sys.modules, "pm", fake_pm)
    events = _capture_events(monkeypatch, cu)
    assert cu.run(["install"]) == 0
    assert calls == [] and [e["event"] for e in events] == ["report"]


def test_install_streams_progress_and_reports_after_pm_ensure(cu, inject, monkeypatch):
    inject(_status())
    def fake_ensure(name, *, explicit, progress):
        progress("download", 50, 100, "halfway")
    fake_pm = types.ModuleType("pm")
    fake_pm.ensure = fake_ensure
    monkeypatch.setitem(sys.modules, "pm", fake_pm)
    monkeypatch.setattr(cu, "_macos_register_app", lambda: None)
    events = _capture_events(monkeypatch, cu)
    assert cu.install() == 0
    kinds = [e["event"] for e in events]
    assert kinds == ["start", "progress", "done", "report"]
    assert events[1]["package"] == "cua-driver" and events[1]["done"] == 50


def test_install_reports_error_when_pm_fails(cu, inject, monkeypatch):
    inject(_status(installed=False, ready=None))
    def boom(name, **kw):
        raise RuntimeError("download refused")
    fake_pm = types.ModuleType("pm")
    fake_pm.ensure = boom
    monkeypatch.setitem(sys.modules, "pm", fake_pm)
    events = _capture_events(monkeypatch, cu)
    assert cu.install() == 1
    assert events[-1]["event"] == "error" and "download refused" in events[-1]["error"]


def test_grant_exit_codes_off_macos_and_without_binary(cu, inject, monkeypatch):
    inject(_status())
    events = _capture_events(monkeypatch, cu)
    assert cu.grant("win32") == 64 and events[-1]["event"] == "error"
    inject(_status(can_grant=True))
    monkeypatch.setattr(cu, "_resolve_binary", lambda: None)
    assert cu.grant("darwin") == 2


def test_grant_streams_driver_lines_and_refreshes_report(cu, inject, monkeypatch):
    inject(_status(platform="darwin", can_grant=True))
    class FakePopen:
        def __init__(self, cmd, **kw):
            self.stdout = iter(["Open System Settings...\n", "granted\n"])
            self.returncode = 0
        def wait(self, timeout=None):
            return self.returncode
        def kill(self):
            pass
    monkeypatch.setattr(cu.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(cu, "_resolve_binary", lambda: "/pm/cua-driver")
    events = _capture_events(monkeypatch, cu)
    assert cu.grant("darwin") == 0
    lines = [e for e in events if e["event"] == "grant_line"]
    assert [e["line"] for e in lines] == ["Open System Settings...", "granted"]
    assert events[-1]["event"] == "report" and events[-1]["can_grant"] is True


def test_grant_deadline_kills_a_driver_that_keeps_its_output_open(cu, inject, monkeypatch):
    """A hung grant must end: the deadline has to fire while the output loop is blocked."""
    inject(_status(platform="darwin", can_grant=True))
    killed = threading.Event()

    class HungPopen:
        def __init__(self, cmd, **kw):
            self.stdout = self._lines()
        def _lines(self):
            yield "Waiting for the user...\n"
            killed.wait(10)  # the driver holds stdout open until it dies
        def wait(self, timeout=None):
            return -9
        def kill(self):
            killed.set()
    monkeypatch.setattr(cu.subprocess, "Popen", HungPopen)
    monkeypatch.setattr(cu, "_resolve_binary", lambda: "/pm/cua-driver")
    monkeypatch.setattr(cu, "GRANT_TIMEOUT_SECS", 0.2)
    events = _capture_events(monkeypatch, cu)
    assert cu.grant("darwin") == 2
    assert killed.is_set()
    assert events[-1]["event"] == "error" and "timed out" in events[-1]["error"]


def test_run_unknown_command_is_two(cu, capsys):
    assert cu.run(["bogus"]) == 2
    assert "unknown command" in capsys.readouterr().err


def test_main_dispatches_computer_use_subcommand(cu, monkeypatch):
    from toolhost.__main__ import main
    seen = []
    monkeypatch.setattr("toolhost.computer_use_deps.run", lambda argv: seen.append(argv) or 0)
    monkeypatch.setattr("toolhost.config.from_env", lambda: (_ for _ in ()).throw(AssertionError("must not dial")))
    assert main(["computer-use", "check"]) == 0
    assert seen == [["check"]]
