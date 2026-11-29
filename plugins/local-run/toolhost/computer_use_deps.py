"""Computer-Use readiness / install / macOS grant for the Desktop onboarding UI (P5).

``python -m toolhost computer-use check|install|grant`` answers what
``computer_use`` needs ON THIS MACHINE — the pinned cua-driver binary, its
health (doctor), the macOS TCC grants (Accessibility + Screen Recording), and
the Linux display-server caveats. Like ``toolhost deps`` (browser_deps.py), the
probe runs in the very Python the ToolHost child uses, so "ready" here means
ready for real; Electron never touches pm or cua-driver itself.

The readiness semantics are IMPORTED, not reimplemented:
``tools.computer_use.permissions.computer_use_status`` is the same probe the
gateway dashboard card uses (macOS: both TCC grants; elsewhere: driver health).
This module only adds what the onboarding UI additionally needs — a disk
estimate, the Wayland warning code, and machine-readable missing/warnings lists.

Output is JSONL on stdout (one object per line) so the Desktop can stream
install progress and grant output while the child runs.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from typing import Any, Callable, Optional

# Rough figure for the pinned cua-driver artifact (pm/lock.json darwin ships a
# universal tar.gz with the signed CuaDriver.app; win/linux ship bare-binary
# archives). Like browser_deps' CHROMIUM_ESTIMATE_BYTES this is the "ask
# before writing this to the disk" figure, not a measured one.
CUA_DRIVER_ESTIMATE_BYTES = 150 * 1024 * 1024

# Stable warning codes the UI localizes (unknown codes render verbatim).
WARN_WAYLAND = "wayland_x11_recommended"

# ``computer_use.backend`` when unset: cua-driver, the one this module installs and grants.
DEFAULT_BACKEND = "cua"


logger = logging.getLogger("toolhost.computer_use_deps")

GRANT_TIMEOUT_SECS = 180


def _emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _status() -> dict[str, Any]:
    """permissions.computer_use_status() with an import-failure floor (a broken
    checkout must still yield a renderable report, not a crashed probe)."""
    try:
        from tools.computer_use.permissions import computer_use_status

        return computer_use_status()
    except Exception as exc:  # missing deps, config error, bad plugin state
        logger.debug("computer-use status probe failed", exc_info=True)
        return {"platform": sys.platform, "platform_supported": False, "installed": False,
                "version": None, "ready": None, "can_grant": False, "checks": [],
                "accessibility": None, "screen_recording": None, "error": f"status probe failed: {exc}"}


def _display_server(platform: str, environ: Mapping[str, str]) -> Optional[str]:
    """Linux session kind: 'wayland' | 'x11' | 'none' | None (off Linux)."""
    if platform != "linux":
        return None
    if environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    return "x11" if environ.get("DISPLAY") else "none"


def _computer_use_config() -> dict[str, Any]:
    """The profile's ``computer_use`` config section ({} when unreadable)."""
    try:
        from hermes_cli.config import load_config

        section = load_config().get("computer_use")
    except Exception:
        logger.debug("computer_use config read failed", exc_info=True)
        return {}
    return section if isinstance(section, dict) else {}


def _store_disk() -> tuple[Optional[str], Optional[int]]:
    try:
        from pm import paths

        root = paths.writable_store_root()
        return str(root), shutil.disk_usage(root).free
    except Exception:
        logger.debug("cua store/disk probe failed", exc_info=True)
        return None, None  # no PM store on this machine: the UI skips the disk row


def check_report(platform: str = sys.platform, environ: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """One JSON-safe report of everything the Computer-Use onboarding UI needs."""
    st = _status()
    installed = bool(st.get("installed"))
    cfg = _computer_use_config()
    # A non-default backend (plugin driver) changes what install/grant mean.
    backend = str(cfg.get("backend") or "").strip() or DEFAULT_BACKEND
    display = _display_server(platform, os.environ if environ is None else environ)
    # computer_use.native_wayland: the bridge cua_driver_child_env sets from it.
    wayland_opt_in = display == "wayland" and bool(cfg.get("native_wayland", False))
    warnings: list[str] = []
    # cua-driver drives via X11/Wayland bridges; a plain Wayland session without
    # the native_wayland opt-in means captures/inputs go through XWayland and
    # native Wayland windows may be invisible to it (plan §P5: detect + warn).
    if display == "wayland" and not wayland_opt_in:
        warnings.append(WARN_WAYLAND)
    store_root, free_bytes = _store_disk()
    return {
        "platform": st.get("platform", platform),
        "platform_supported": st.get("platform_supported", False),
        "backend": backend,
        "installed": installed,
        "version": st.get("version"),
        "ready": st.get("ready"),
        "can_grant": bool(st.get("can_grant")) and installed,
        "accessibility": st.get("accessibility"),
        "screen_recording": st.get("screen_recording"),
        "display_server": display,
        "native_wayland": wayland_opt_in,
        "warnings": warnings,
        "checks": st.get("checks") or [],
        "store_root": store_root,
        "free_bytes": free_bytes,
        "estimated_bytes": CUA_DRIVER_ESTIMATE_BYTES,
        "missing": [] if installed else ["cua-driver"],
        "error": st.get("error"),
    }


def _child_env() -> dict[str, str]:
    """cua-driver child env (telemetry policy, native-Wayland bridge); os.environ on import error."""
    try:
        from tools.computer_use.cua_backend import sanitized_cua_driver_env

        return sanitized_cua_driver_env()
    except Exception:
        logger.debug("cua child env sanitizing failed; passing os.environ", exc_info=True)
        return dict(os.environ)


def _resolve_binary() -> Optional[str]:
    try:
        from tools.computer_use.cua_backend_driver import resolve_cua_driver_cmd

        return resolve_cua_driver_cmd()
    except Exception:
        logger.debug("cua-driver binary resolution failed", exc_info=True)
        return None


def _app_bundle(binary: str) -> Optional[str]:
    """The CuaDriver.app that carries *binary* (``….app/Contents/MacOS/cua-driver``), if any.
    Derived from the resolved binary only, never an /Applications lookup that could
    name a different install."""
    head, marker, _ = os.path.realpath(binary).partition(".app/Contents/MacOS/")
    return head + ".app" if marker else None


def _macos_register_app() -> None:
    """Best-effort ``lsregister`` of the CuaDriver.app after install.

    Mirrors what ``hermes computer-use install`` does on macOS (host integration
    part): TCC grant rows are keyed to the registered CuaDriver.app identity, so
    an unregistered bundle can make the grant dialog point at nothing. A failure
    here never fails the install — the tool still starts the daemon on demand
    (and verifies the bundle's signature before launching it).
    """
    if sys.platform != "darwin":
        return
    binary = _resolve_binary()
    app = _app_bundle(binary) if binary else None
    if not app:
        return
    try:
        subprocess.run(["/System/Library/Frameworks/CoreServices.framework/Frameworks/"
                        "LaunchServices.framework/Support/lsregister", "-f", app],
                       capture_output=True, text=True, timeout=15, check=False)
    except Exception as exc:
        logger.debug("macOS app registration failed", exc_info=True)
        _emit({"event": "note", "message": f"macOS app registration skipped: {exc}"})


def install(progress: Optional[Callable[[str, int, int, str], None]] = None) -> int:
    """pm-ensure the pinned cua-driver; JSONL progress; 0 when it ends usable."""
    import pm

    def _progress(stage: str, done: int, total: int, label: str) -> None:
        _emit({"event": "progress", "package": "cua-driver", "stage": stage,
               "done": done, "total": total, "label": label})
        if progress is not None:
            progress(stage, done, total, label)

    _emit({"event": "start", "package": "cua-driver"})
    try:
        pm.ensure("cua-driver", explicit=True, progress=_progress)
    except Exception as exc:  # health: allow BLE001 -- install boundary: the failure reaches the onboarding UI as an error event and exit 1
        _emit({"event": "error", "package": "cua-driver", "error": f"{type(exc).__name__}: {exc}"})
        return 1
    _emit({"event": "done", "package": "cua-driver"})
    _macos_register_app()
    report = check_report()
    _emit({"event": "report", **report})
    # Install success = the binary landed; macOS readiness additionally needs
    # the TCC grants, which the grant step (and the UI's grant button) owns.
    return 0 if report["installed"] else 1


def grant(platform: str = sys.platform) -> int:
    """Run ``cua-driver permissions grant`` (macOS), streaming its output as JSONL.

    Same command ``hermes computer-use permissions grant`` runs; not reused
    directly because it writes through the inherited stdout fd (bypassing a
    redirect), and the Desktop needs every line on the pipe. Exit codes mirror
    tools.computer_use.permissions.request_permissions_grant: 0 ok, 2 binary
    missing or timed out, 64 non-macOS (no TCC model to grant).
    """
    if platform != "darwin":
        _emit({"event": "error", "error": "Computer Use permissions are a macOS concept; nothing to grant here."})
        return 64
    binary = _resolve_binary()
    if not binary:
        _emit({"event": "error", "error": "cua-driver: not installed. Install it first."})
        return 2
    try:
        proc = subprocess.Popen([binary, "permissions", "grant"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", env=_child_env(), stdin=subprocess.DEVNULL)
    except Exception as exc:
        logger.debug("cua-driver permissions grant spawn failed", exc_info=True)
        _emit({"event": "error", "error": f"cua-driver permissions grant failed: {exc}"})
        return 2
    # The deadline must run while the output loop blocks: the driver holds stdout
    # open as long as it lives, so a wait() after the loop would never time out.
    expired = threading.Event()

    def _expire() -> None:
        expired.set()
        proc.kill()

    timer = threading.Timer(GRANT_TIMEOUT_SECS, _expire)
    timer.daemon = True
    timer.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                _emit({"event": "grant_line", "line": line})
        code = proc.wait()
    finally:
        timer.cancel()
    if expired.is_set():
        _emit({"event": "error",
               "error": f"cua-driver permissions grant timed out after {GRANT_TIMEOUT_SECS}s"})
        return 2
    _emit({"event": "report", **check_report(platform)})
    return code


def run(argv: list[str]) -> int:
    """Entry for ``python -m toolhost computer-use ...``; returns the process exit code."""
    command = argv[0] if argv else "check"
    if command == "check":
        _emit(check_report())
        return 0
    if command == "install":
        report = check_report()
        if report["installed"] and report["ready"] is not False:
            _emit({"event": "report", **report})
            return 0
        return install()
    if command == "grant":
        return grant()
    print(f"toolhost computer-use: unknown command {command!r} (use check|install|grant)", file=sys.stderr)
    return 2
