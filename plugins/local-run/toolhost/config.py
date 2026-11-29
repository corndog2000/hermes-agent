"""ToolHost launch configuration: env vars + persisted device identity.

Secrets (the bearer token) come from the environment; the device id is
persisted under ``get_hermes_home()/local-run/`` so a host keeps one identity
across restarts without the app having to pass one (HX001: never a literal
``~/.hermes``).
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger("toolhost")

DEVICE_ID_FILE = "device_id"

# Launch inputs that carry credentials: the plugin token, the remote session's
# Authorization header, and the single-use ``?ticket=`` in the URL. Read once,
# then removed from os.environ: every terminal/execute_code/background child
# inherits this process's environment, and the model can print it.
SECRET_ENV_KEYS = ("LOCALRUN_TOKEN", "LOCALRUN_WS_HEADERS", "LOCALRUN_WS_URL")


def default_state_dir() -> Path:
    """``<HERMES_HOME>/local-run/`` — resolved at call time so each served profile
    gets its own state (never a module constant). Late import so a patch on
    ``hermes_constants.get_hermes_home`` is honored here too."""
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()) / "local-run"


class ConfigError(RuntimeError):
    """Launch configuration is unusable (e.g. ``LOCALRUN_WS_URL`` missing)."""


def _load_or_create_device_id(directory: Path) -> str:
    """Read the persisted device id, creating one (0600 file, 0700 dir) on first run."""
    path = directory / DEVICE_ID_FILE
    try:
        existing = path.read_text(encoding="utf-8-sig").strip()
        if existing:
            return existing
    except OSError:
        pass  # absent or unreadable — mint a fresh id below either way
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    device_id = secrets.token_hex(16)
    try:
        # Write-then-chmod leaves a brief window with default perms; a device id
        # is an identifier, not a credential, so that is acceptable here.
        path.write_text(device_id + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError as exc:
        logger.warning("Could not persist device id to %s (%s); using an ephemeral one", path, exc)
    return device_id


@dataclass
class HostConfig:
    ws_url: str = field(repr=False)
    token: str = field(repr=False)
    device_id: str
    device_name: str
    state_dir: Path = field(default_factory=default_state_dir)
    # Extra handshake headers from the Desktop's remote-OAuth connection
    # (LOCALRUN_WS_HEADERS, JSON object). A reverse proxy in front of the
    # gateway challenges every WS upgrade, so the child rides the same session
    # headers as the app's own gateway socket.
    ws_headers: dict[str, str] = field(default_factory=dict, repr=False)
    # LOCALRUN_TRANSPORT: "ws" | "poll" | "auto" (default). "auto" dials WS and,
    # when the upgrade is refused (a proxy that blocks WS), switches to the
    # plan §2 HTTPS long-poll fallback on its own.
    transport: str = "auto"

    @classmethod
    def from_env(cls, environ: Optional[dict] = None,
                 state_dir: Optional[Path] = None) -> HostConfig:
        env = os.environ if environ is None else environ
        ws_url = env.get("LOCALRUN_WS_URL", "").strip()
        if not ws_url:
            raise ConfigError(
                "LOCALRUN_WS_URL is required (e.g. wss://host/api/plugins/local-run/ws)")
        directory = Path(state_dir) if state_dir is not None else default_state_dir()
        device_id = env.get("LOCALRUN_DEVICE_ID", "").strip() or _load_or_create_device_id(directory)
        device_name = env.get("LOCALRUN_DEVICE_NAME", "").strip() or socket.gethostname()
        transport = env.get("LOCALRUN_TRANSPORT", "auto").strip().lower()
        if transport not in ("ws", "poll", "auto"):
            logger.warning("LOCALRUN_TRANSPORT=%r is not ws/poll/auto; using auto", transport)
            transport = "auto"
        return cls(
            ws_url=ws_url,
            token=env.get("LOCALRUN_TOKEN", ""),
            device_id=device_id,
            device_name=device_name,
            state_dir=directory,
            ws_headers=_parse_ws_headers(env.get("LOCALRUN_WS_HEADERS", "")),
            transport=transport,
        )


def _parse_ws_headers(raw: str) -> dict[str, str]:
    """JSON object of header name → value. Malformed input is never fatal:
    a bad bridge value degrades to "no extra headers" (the same answer as an
    unset one) and says so in the log."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        logger.warning("LOCALRUN_WS_HEADERS is not valid JSON (%s); ignoring", exc)
        return {}
    if not isinstance(parsed, dict):
        logger.warning("LOCALRUN_WS_HEADERS must be a JSON object; ignoring")
        return {}
    headers = {str(name): str(value) for name, value in parsed.items()
               if name and value and "\n" not in str(name) + str(value) and "\r" not in str(name) + str(value)}
    dropped = len(parsed) - len(headers)
    if dropped:
        logger.warning("LOCALRUN_WS_HEADERS: dropped %d malformed entr%s", dropped, "y" if dropped == 1 else "ies")
    return headers


def from_env(environ: Optional[dict] = None) -> HostConfig:
    """Module-level convenience wrapper over :meth:`HostConfig.from_env`."""
    return HostConfig.from_env(environ)


def scrub_secret_env(environ: Optional[dict] = None) -> None:
    """Remove :data:`SECRET_ENV_KEYS` from *environ* (default ``os.environ``)."""
    env = os.environ if environ is None else environ
    for key in SECRET_ENV_KEYS:
        env.pop(key, None)


def redact_url(url: str) -> str:
    """*url* without its query: a ``?ticket=`` is a live single-use credential until spent."""
    base, sep, _query = url.partition("?")
    return base + ("?<redacted>" if sep else "")


def log_config(config: HostConfig) -> None:
    """Log the resolved identity to stderr (credentials are never logged)."""
    print(
        f"toolhost: device_id={config.device_id} name={config.device_name!r} "
        f"url={redact_url(config.ws_url)} token={'set' if config.token else 'unset'} "
        f"state_dir={config.state_dir}",
        file=sys.stderr, flush=True,
    )
