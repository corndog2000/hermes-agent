"""ToolHost launch configuration: env vars + persisted device identity.

Secrets (the bearer token) come from the environment; the device id is
persisted under ``get_hermes_home()/local-run/`` so a host keeps one identity
across restarts without the app having to pass one (HX001: never a literal
``~/.hermes``).
"""
from __future__ import annotations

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
        existing = path.read_text(encoding="utf-8").strip()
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
    ws_url: str
    token: str
    device_id: str
    device_name: str
    state_dir: Path = field(default_factory=default_state_dir)

    @classmethod
    def from_env(cls, environ: Optional[dict] = None,
                 state_dir: Optional[Path] = None) -> "HostConfig":
        env = os.environ if environ is None else environ
        ws_url = env.get("LOCALRUN_WS_URL", "").strip()
        if not ws_url:
            raise ConfigError(
                "LOCALRUN_WS_URL is required (e.g. wss://host/api/plugins/local-run/ws)")
        directory = Path(state_dir) if state_dir is not None else default_state_dir()
        device_id = env.get("LOCALRUN_DEVICE_ID", "").strip() or _load_or_create_device_id(directory)
        device_name = env.get("LOCALRUN_DEVICE_NAME", "").strip() or socket.gethostname()
        return cls(
            ws_url=ws_url,
            token=env.get("LOCALRUN_TOKEN", ""),
            device_id=device_id,
            device_name=device_name,
            state_dir=directory,
        )

    @property
    def log_path(self) -> Path:
        return self.state_dir / "toolhost.log"


def from_env(environ: Optional[dict] = None) -> HostConfig:
    """Module-level convenience wrapper over :meth:`HostConfig.from_env`."""
    return HostConfig.from_env(environ)


def log_config(config: HostConfig) -> None:
    """Log the resolved identity to stderr (the token is a secret: never logged)."""
    print(
        f"toolhost: device_id={config.device_id} name={config.device_name!r} "
        f"url={config.ws_url} token={'set' if config.token else 'unset'} "
        f"state_dir={config.state_dir}",
        file=sys.stderr, flush=True,
    )
