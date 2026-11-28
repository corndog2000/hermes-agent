"""Browser dependency check/install for first-run onboarding.

Spawned by Hermes Desktop (``python -m toolhost deps check|install``) — the app
renders the JSON report and the JSONL progress stream; this module answers, in
the ToolHost's own runtime, "can ``browser_exec`` drive a browser on this
machine, and if not, what would it take".

Reality check against the fork plan's P4 wording: the old agent-browser/npx
engine is gone (``tools/browser_tool_install.py`` is a frozen stub). The engine
today is ``browser-harness`` — a core Python dependency, present wherever the
ToolHost imports — plus a real Chromium that ``tools.browser_launcher`` starts
via the PM store. Node is still what PM's Chromium-adjacent tooling and several
skills expect, so it is reported and installable, but nothing in
``browser_exec``'s path requires it.

``check`` prints one JSON object; ``install`` streams ``{"event": ...}`` JSONL
lines and exits 0 only when every required piece ended installed. Installs go
through ``pm.ensure(..., explicit=True)`` — the deliberate-install door, so the
lazy-install policy never silently blocks a button the user pressed, exactly
like the doctor's ``--fix`` path.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import shutil
import sys
from typing import Any, Callable, Optional

# Plan §P4's disk prompt: the Playwright CfT zip is ~170 MB and unpacks to more;
# 200 MB is the "ask before writing this to the disk" figure, not a measured one.
CHROMIUM_ESTIMATE_BYTES = 200 * 1024 * 1024
NODE_ESTIMATE_BYTES = 120 * 1024 * 1024

REQUIRED = ("chromium",)
OPTIONAL = ("node",)


def _emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _store_dir() -> Any:
    from pm import paths
    return paths.writable_store_root()


logger = logging.getLogger("toolhost.browser_deps")


def _chromium_path() -> Optional[str]:
    from hermes_cli.browser_runtime import chromium_executable
    found = chromium_executable()
    return str(found) if found else None


def _pm_binary(name: str) -> Optional[str]:
    try:
        from pm import installed_package
        installed = installed_package(name)
    except Exception:
        logger.debug("pm lookup for %s failed", name, exc_info=True)
        return None
    return str(installed.binary) if installed is not None and installed.binary else None


def check_report() -> dict[str, Any]:
    """One JSON-safe report of everything the onboarding UI needs."""
    harness = importlib.util.find_spec("browser_harness") is not None
    chromium = _chromium_path()
    node = _pm_binary("node")
    free_bytes: Optional[int] = None
    store_root: Optional[str] = None
    try:
        store_root = str(_store_dir())
        free_bytes = shutil.disk_usage(store_root).free
    except Exception:  # no PM store on this machine (exotic checkout): the UI just skips the disk row
        logger.debug("browser deps disk probe failed", exc_info=True)
    missing = [name for name in REQUIRED if not {"chromium": chromium}.get(name)]
    return {
        "harness": harness,
        "chromium": chromium,
        "node": node,
        "store_root": store_root,
        "free_bytes": free_bytes,
        "estimated_bytes": CHROMIUM_ESTIMATE_BYTES + (0 if node else NODE_ESTIMATE_BYTES),
        "missing": missing,
        "ready": harness and chromium is not None and not missing,
    }


def install(to_install: list[str], progress: Optional[Callable[[str, int, int, str], None]] = None) -> int:
    """pm-ensure each name; JSONL progress; 0 when everything ended usable."""
    import pm

    for name in to_install:
        def _progress(stage: str, done: int, total: int, label: str, *, name: str = name) -> None:
            _emit({"event": "progress", "package": name, "stage": stage,
                   "done": done, "total": total, "label": label})
            if progress is not None:
                progress(stage, done, total, label)

        _emit({"event": "start", "package": name})
        try:
            pm.ensure(name, explicit=True, progress=_progress)
        except Exception as exc:  # health: allow BLE001 -- install boundary: the failure reaches the onboarding UI as an error event and exit 1
            _emit({"event": "error", "package": name, "error": f"{type(exc).__name__}: {exc}"})
            return 1
        _emit({"event": "done", "package": name})
    report = check_report()
    _emit({"event": "report", **report})
    return 0 if not report["missing"] else 1


def run(argv: list[str]) -> int:
    """Entry for ``python -m toolhost deps ...``; returns the process exit code."""
    command = argv[0] if argv else "check"
    if command == "check":
        _emit(check_report())
        return 0
    if command == "install":
        names = REQUIRED + (OPTIONAL if "--with-node" in argv else ())
        # Only what is actually missing; installed packages cost pm.ensure a no-op anyway.
        report = check_report()
        to_install = [n for n in names if not report.get(n)]
        if not to_install:
            _emit({"event": "report", **report})
            return 0
        return install(list(to_install))
    print(f"toolhost deps: unknown command {command!r} (use check|install)", file=sys.stderr)
    return 2
