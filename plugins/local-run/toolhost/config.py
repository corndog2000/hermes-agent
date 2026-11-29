"""ToolHost launch configuration: env vars + persisted device identity.

The dial (URL, the primary connection's handshake headers, an optional single-use WS ticket)
comes from the environment the Desktop sets per spawn; the device id is persisted under
``get_hermes_home()/local-run/`` so a host keeps one identity across restarts without the app
having to pass one (HX001: never a literal ``~/.hermes``).

The dial URL must be ``wss://``/``https://``; cleartext ``ws://``/``http://`` is accepted only
for a loopback host, so credentials and tool traffic never cross a network unencrypted.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import secrets
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from .policy import DEFAULT_CONFIRM_MODE, normalize_confirm_mode

logger = logging.getLogger("toolhost")

DEVICE_ID_FILE = "device_id"

# Launch inputs that carry credentials: the remote session's handshake headers and the
# single-use WS ticket (and the URL, which names where they go). Read once, then removed from
# os.environ: every terminal/execute_code/background child inherits this process's environment,
# and the model can print it.
SECRET_ENV_KEYS = ("LOCALRUN_WS_HEADERS", "LOCALRUN_WS_URL", "LOCALRUN_WS_TICKET")
_WS_SCHEMES = {"wss": "wss", "https": "wss", "ws": "ws", "http": "ws"}
_CLEARTEXT_SCHEMES = frozenset({"ws", "http"})


def default_state_dir() -> Path:
    """``<HERMES_HOME>/local-run/`` — resolved at call time so each served profile
    gets its own state (never a module constant). Late import so a patch on
    ``hermes_constants.get_hermes_home`` is honored here too."""
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()) / "local-run"


class ConfigError(RuntimeError):
    """Launch configuration is unusable (e.g. ``LOCALRUN_WS_URL`` missing or cleartext to a remote host)."""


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


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def dial_url(raw: str) -> str:
    """*raw* as the ``ws``/``wss`` URL to dial; ConfigError for another scheme, or cleartext to a
    host that is not loopback."""
    parts = urlsplit(raw.strip())
    scheme = parts.scheme.lower()
    if scheme not in _WS_SCHEMES or not parts.hostname:
        raise ConfigError("LOCALRUN_WS_URL must be a wss:// or https:// URL")
    if scheme in _CLEARTEXT_SCHEMES and not _is_loopback(parts.hostname):
        raise ConfigError(f"LOCALRUN_WS_URL must use wss:// or https:// for {parts.hostname} "
                          "(cleartext is allowed for loopback hosts only)")
    return urlunsplit(parts._replace(scheme=_WS_SCHEMES[scheme]))


@dataclass
class HostConfig:
    ws_url: str = field(repr=False)
    device_id: str
    device_name: str
    state_dir: Path = field(default_factory=default_state_dir)
    # Handshake headers from the Desktop's primary connection (LOCALRUN_WS_HEADERS, JSON
    # object): a reverse proxy in front of the gateway challenges every WS upgrade and poll
    # request, so the child rides the same session headers as the app's own gateway socket.
    ws_headers: dict[str, str] = field(default_factory=dict, repr=False)
    # LOCALRUN_WS_TICKET: a single-use gateway ticket minted for this spawn, offered as the
    # ``hermes-gateway-ticket.`` WS subprotocol (never in the URL, where proxy logs keep it).
    ws_ticket: str = field(default="", repr=False)
    # LOCALRUN_TRANSPORT: "ws" | "poll" | "auto" (default). "auto" dials WS and,
    # when the upgrade is refused (a proxy that blocks WS), switches to the
    # plan §2 HTTPS long-poll fallback on its own.
    transport: str = "auto"
    # LOCALRUN_CONFIRM: which calls ask this machine's user first (policy.CONFIRM_MODES).
    confirm: str = DEFAULT_CONFIRM_MODE

    @classmethod
    def from_env(cls, environ: Optional[dict] = None,
                 state_dir: Optional[Path] = None) -> HostConfig:
        env = os.environ if environ is None else environ
        raw_url = env.get("LOCALRUN_WS_URL", "").strip()
        if not raw_url:
            raise ConfigError(
                "LOCALRUN_WS_URL is required (e.g. wss://host/api/plugins/local-run/ws)")
        ws_url = dial_url(raw_url)
        directory = Path(state_dir) if state_dir is not None else default_state_dir()
        device_id = env.get("LOCALRUN_DEVICE_ID", "").strip() or _load_or_create_device_id(directory)
        device_name = env.get("LOCALRUN_DEVICE_NAME", "").strip() or socket.gethostname()
        transport = env.get("LOCALRUN_TRANSPORT", "auto").strip().lower()
        if transport not in ("ws", "poll", "auto"):
            logger.warning("LOCALRUN_TRANSPORT=%r is not ws/poll/auto; using auto", transport)
            transport = "auto"
        return cls(
            ws_url=ws_url,
            device_id=device_id,
            device_name=device_name,
            state_dir=directory,
            ws_headers=_parse_ws_headers(env.get("LOCALRUN_WS_HEADERS", "")),
            ws_ticket=env.get("LOCALRUN_WS_TICKET", "").strip(),
            transport=transport,
            confirm=_confirm_mode(env.get("LOCALRUN_CONFIRM", "")),
        )


def _confirm_mode(raw: str) -> str:
    mode = normalize_confirm_mode(raw)
    if mode is None:
        if raw.strip():
            logger.warning("LOCALRUN_CONFIRM=%r is not dangerous/changes/all; using %s", raw, DEFAULT_CONFIRM_MODE)
        return DEFAULT_CONFIRM_MODE
    return mode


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


def log_config(config: HostConfig) -> None:
    """Log the resolved identity to stderr (credentials are never logged)."""
    print(
        f"toolhost: device_id={config.device_id} name={config.device_name!r} "
        f"url={config.ws_url} ticket={'set' if config.ws_ticket else 'unset'} "
        f"confirm={config.confirm} state_dir={config.state_dir}",
        file=sys.stderr, flush=True,
    )
