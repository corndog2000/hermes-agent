"""Ed25519 device identity for the ToolHost (plan §3 pairing, P7 device keys).

The device mints ONE keypair under ``<HERMES_HOME>/local-run/`` and proves it on
every WS connect: the gateway's ``auth_challenge`` carries a nonce, the device
signs ``"hermes-localrun-auth-v1|<device_id>|<nonce>"``, and the gateway checks
the signature against the public key pairing bound to that device id. The
shared bearer token stays accepted for unpaired devices (v1 compat) until the
operator turns on ``require_device_keys``.

Pairing (``python -m toolhost pair <code>``): redeems a one-time code issued by
``hermes local-run pair`` on the gateway over the plugin's REST door (same
bearer auth as the WS), binding this machine's public key to its device id.
Redeem is single-use: a replayed code is refused.

The private key file is ``base64(PKCS8-der)`` at mode 0600 (created via
os.open so the mode applies at creation). ``cryptography`` is a core runtime
dependency of the same runtime the ToolHost runs in.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

try:  # same dual-mode import as _codec.py (plugin root on PYTHONPATH, or subpackage)
    import protocol as _protocol
except ImportError:  # pragma: no cover - depends on launch PYTHONPATH
    from .. import protocol as _protocol  # type: ignore[no-redef]

logger = logging.getLogger("toolhost")

KEY_FILE = "device_key"
PAIRING_FILE = "pairing.json"


class PairError(RuntimeError):
    """Pairing is unusable (bad code, replay, gateway refusal, transport failure)."""


def _ed25519_private():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey


def auth_message(device_id: str, nonce: str) -> bytes:
    """The exact bytes signed/verified — binds the challenge to protocol, device, nonce."""
    return f"{_protocol.AUTH_MESSAGE_PREFIX}|{device_id}|{nonce}".encode()


def load_or_create_private_key(state_dir: Path):
    """The persisted Ed25519 private key, minted (and persisted 0600) on first use."""
    private_type = _ed25519_private()
    path = state_dir / KEY_FILE
    try:
        der = base64.b64decode(path.read_text(encoding="ascii").strip(), validate=True)
        return private_type.from_private_bytes(der)
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as exc:  # corrupt/unreadable: mint fresh, keep the file for forensics
        logger.warning("device key at %s unreadable (%s); minting a fresh one — this machine must re-pair", path, exc)
        try:
            path.rename(path.with_name(KEY_FILE + ".corrupt"))
        except OSError:
            pass
    key = private_type.generate()
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    encoded = base64.b64encode(key.private_bytes_raw()).decode("ascii") + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(encoded)
    try:
        os.chmod(path, 0o600)  # tighten when the file already existed with looser perms
    except OSError:
        pass
    return key


def public_key_hex(private_key) -> str:
    return private_key.public_key().public_bytes_raw().hex()


def sign_auth_response(private_key, device_id: str, nonce: str) -> str:
    return private_key.sign(auth_message(device_id, nonce)).hex()


def pairing_path(state_dir: Path) -> Path:
    return state_dir / PAIRING_FILE


def read_pairing(state_dir: Path) -> Optional[dict[str, Any]]:
    """The pairing record ({ws_url, device_pubkey, paired_at}) when this machine is paired."""
    try:
        record = json.loads(pairing_path(state_dir).read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError, OSError):
        return None
    return record if isinstance(record, dict) and record.get("device_pubkey") else None


def rest_base_from_ws(ws_url: str) -> str:
    """`wss://host/api/plugins/local-run/ws` → `https://host/api/plugins/local-run`."""
    base = ws_url.strip()
    if base.startswith("wss://"):
        base = "https://" + base[len("wss://"):]
    elif base.startswith("ws://"):
        base = "http://" + base[len("ws://"):]
    base = base.removesuffix("/ws")
    return base.rstrip("/")


def pair(code: str, *, ws_url: str, token: str, state_dir: Path,
         device_id: str, device_name: str = "",
         opener: Optional[Callable] = None) -> dict[str, Any]:
    """Redeem a one-time pairing code over REST, binding this machine's keypair.

    Returns the stored pairing record; raises :class:`PairError` on any refusal,
    including replay of an already-redeemed code."""
    if not code:
        raise PairError("pairing code required (shown by `hermes local-run pair` on the gateway)")
    private = load_or_create_private_key(state_dir)
    body = json.dumps({
        "code": code,
        "device_id": device_id,
        "device_pubkey": public_key_hex(private),
        "name": device_name or socket.gethostname(),
        "os": sys.platform,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{rest_base_from_ws(ws_url)}/pair/redeem",
                                     data=body, method="POST", headers=headers)
    open_target = opener or urllib.request.urlopen
    try:
        with open_target(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise PairError(f"gateway refused the pairing code (HTTP {exc.code}): {detail}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        raise PairError(f"pairing request failed: {exc}") from exc
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise PairError(f"unexpected pairing response: {payload!r}")
    record = {
        "ws_url": ws_url,
        "device_pubkey": str(payload.get("device_pubkey") or public_key_hex(private)),
        "paired_at": payload.get("paired_at"),
    }
    path = pairing_path(state_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record, indent=2) + "\n")
    return record


def run(argv: list[str], environ: Optional[dict] = None) -> int:
    """Entry for ``python -m toolhost pair <code>`` — one-time pairing, then exit."""
    env = os.environ if environ is None else environ
    code = " ".join(a for a in argv if a and not a.startswith("-")).strip()
    from .config import ConfigError, HostConfig

    try:
        config = HostConfig.from_env(env)
    except ConfigError as exc:
        print(f"toolhost pair: {exc}", file=sys.stderr)
        return 2
    try:
        record = pair(code, ws_url=config.ws_url, token=config.token,
                      state_dir=config.state_dir, device_id=config.device_id,
                      device_name=config.device_name)
    except PairError as exc:
        print(f"toolhost pair: {exc}", file=sys.stderr)
        return 1
    print(f"paired: device {config.device_id} bound to {record['ws_url']} "
          f"(public key {record['device_pubkey'][:16]}…); the ToolHost authenticates by key from now on")
    return 0
