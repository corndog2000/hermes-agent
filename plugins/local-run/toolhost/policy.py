"""What this device runs and what it asks its user first.

The ToolHost serves exactly the tools the gateway plugin overrides (:data:`SERVED_TOOLS`); any
other name a call frame carries is refused. Before a served call runs, the prompt bridge asks
this module two questions:

* :func:`sensitive_targets`: does the call read, search or write a sensitive location (SSH/cloud
  keys, browser profiles, OS autostart entries, shell rc files, the Hermes home's secrets)? Such a
  call always needs the user's one-time consent, in every confirm mode.
* :func:`call_kind`: does the call change state or leave the machine (``"change"``), or only read
  (``"read"``)? The device's confirm mode decides which kinds get a confirm prompt:
  ``dangerous`` none (only the always-on consents), ``changes`` (the default) every change,
  ``all`` every call.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

CONFIRM_MODES = ("dangerous", "changes", "all")
DEFAULT_CONFIRM_MODE = "changes"

# The tools the local-run gateway plugin overrides (plugins/local-run/__init__.py ``_OVERRIDES``).
SERVED_TOOLS = frozenset({
    "terminal", "process_manage", "read_file", "write_file", "patch", "search_files",
    "execute_code", "browser_exec", "browser_dialog", "browser_vault", "browser_cdp",
    "computer_use",
})

_READ_TOOLS = frozenset({"read_file", "search_files"})
# Per-action tools: the listed actions only observe; every other action (unknown ones included) changes.
_READ_ACTIONS = {
    "computer_use": frozenset({"capture", "list_apps", "list_windows", "wait"}),
    "process_manage": frozenset({"list", "poll", "log", "wait"}),
}
_PATH_TOOLS = frozenset({"read_file", "write_file", "patch", "search_files"})
_SUMMARY_KEYS = {
    "terminal": ("command",), "execute_code": ("code",), "read_file": ("path",),
    "write_file": ("path",), "patch": ("path", "patch"), "search_files": ("pattern", "path"),
    "process_manage": ("action", "session_id", "data"),
}
_SUMMARY_CHARS = 1000
_V4A_PATH = re.compile(r"^\*\*\* (?:Update|Add|Delete|Move) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$")


def normalize_confirm_mode(raw: str | None) -> str | None:
    """The mode *raw* names, or None when it names none."""
    mode = (raw or "").strip().lower()
    return mode if mode in CONFIRM_MODES else None


def call_kind(tool: str, args: dict[str, Any]) -> str:
    """``"read"`` for a call that only observes this machine, else ``"change"``."""
    if tool in _READ_ACTIONS:
        return "read" if args.get("action") in _READ_ACTIONS[tool] else "change"
    return "read" if tool in _READ_TOOLS else "change"


def needs_confirm(mode: str, kind: str) -> bool:
    return mode == "all" or (mode == "changes" and kind == "change")


def summarize(tool: str, args: dict[str, Any]) -> str:
    """A short, human-readable account of the call for the confirm prompt."""
    keys = _SUMMARY_KEYS.get(tool)
    if keys:
        parts = [str(args[key]) for key in keys if args.get(key) not in (None, "")]
        text = "\n".join(parts)
    else:
        text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= _SUMMARY_CHARS else text[:_SUMMARY_CHARS] + "…"


# ---- sensitive locations ---------------------------------------------------

def _env_dir(name: str, fallback: Path) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else fallback


def _browser_profile_dirs(home: Path, local: Path, roaming: Path) -> list[Path]:
    support = home / "Library" / "Application Support"
    return [
        local / "Google" / "Chrome" / "User Data", local / "Microsoft" / "Edge" / "User Data",
        local / "BraveSoftware" / "Brave-Browser" / "User Data", local / "Chromium" / "User Data",
        roaming / "Mozilla" / "Firefox",
        support / "Google" / "Chrome", support / "Microsoft Edge", support / "BraveSoftware",
        support / "Chromium", support / "Firefox", home / "Library" / "Safari",
        home / "Library" / "Cookies",
        home / ".config" / "google-chrome", home / ".config" / "chromium",
        home / ".config" / "microsoft-edge", home / ".config" / "BraveSoftware", home / ".mozilla",
    ]


def _autostart_paths(home: Path, roaming: Path) -> list[Path]:
    program_data = _env_dir("PROGRAMDATA", Path("C:/ProgramData"))
    start_menu = Path("Microsoft") / "Windows" / "Start Menu" / "Programs"
    rc_files = (".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".profile", ".zshrc",
                ".zprofile", ".zshenv", ".zlogin")
    return [
        roaming / start_menu / "Startup", program_data / start_menu / "StartUp",
        home / "Documents" / "PowerShell", home / "Documents" / "WindowsPowerShell",
        home / "Library" / "LaunchAgents", Path("/Library/LaunchAgents"), Path("/Library/LaunchDaemons"),
        home / "Library" / "Application Support" / "com.apple.backgroundtaskmanagementagent",
        home / ".config" / "autostart", home / ".config" / "systemd" / "user", Path("/etc/xdg/autostart"),
        home / ".config" / "fish" / "config.fish",
        *(home / name for name in rc_files),
    ]


def _hermes_secret_paths() -> list[Path]:
    from hermes_constants import get_hermes_home

    hermes_home = Path(get_hermes_home())
    return [hermes_home / name for name in (".env", "auth.json", "vault", "mcp-tokens", "webapp",
                                            "browser-profile")]


def sensitive_roots() -> list[str]:
    """Every sensitive location (normalized, resolved), across operating systems: a path that does
    not exist on this one never matches anything."""
    home = Path.home()
    local = _env_dir("LOCALAPPDATA", home / "AppData" / "Local")
    roaming = _env_dir("APPDATA", home / "AppData" / "Roaming")
    roots = [
        home / ".ssh", home / ".aws", home / ".gnupg", home / ".config" / "gcloud", home / ".kube",
        home / ".docker" / "config.json",
        *_browser_profile_dirs(home, local, roaming), *_autostart_paths(home, roaming),
        *_hermes_secret_paths(),
    ]
    return [_normalize(str(root)) for root in roots]


def _normalize(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _call_paths(tool: str, args: dict[str, Any]) -> list[str]:
    paths = [args.get("path") if tool != "search_files" else (args.get("path") or ".")]
    if tool == "patch" and isinstance(args.get("patch"), str):
        for line in args["patch"].splitlines():
            match = _V4A_PATH.match(line)
            if match:
                paths.extend(part.strip() for part in (match.group(1) or match.group(2)).split(" -> "))
    return [path for path in paths if isinstance(path, str) and path.strip()]


def _resolved_candidates(path: str) -> set[str]:
    """Where the tool may land for *path*: a relative path is anchored on this process's cwd and
    on the terminal working directory (``TERMINAL_CWD``) the file tools use; either one matching
    is enough to ask."""
    expanded = os.path.expanduser(path)
    if os.path.isabs(expanded):
        return {_normalize(expanded)}
    bases = {os.getcwd(), os.environ.get("TERMINAL_CWD", "").strip() or os.getcwd()}
    return {_normalize(os.path.join(base, expanded)) for base in bases}


def sensitive_targets(tool: str, args: dict[str, Any]) -> list[str]:
    """The call's paths that touch a sensitive location. A search also matches when it would
    descend INTO one (its root is an ancestor, e.g. a search of the home directory)."""
    if tool not in _PATH_TOOLS:
        return []
    roots = sensitive_roots()
    hits = []
    for path in _call_paths(tool, args):
        if _touches(_resolved_candidates(path), roots, descend=tool == "search_files"):
            hits.append(path)
    return hits


def _touches(candidates: Iterable[str], roots: list[str], *, descend: bool) -> bool:
    for candidate in candidates:
        for root in roots:
            if _within(candidate, root) or (descend and _within(root, candidate)):
                return True
    return False
