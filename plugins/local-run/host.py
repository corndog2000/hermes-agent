"""Gateway-side shared state for the ``local-run`` plugin: device registry, principal pins, audit.

Loaded ONCE per gateway process under a pinned ``sys.modules`` key (``_hermes_localrun_host``)
so the plugin package (``__init__.py``, loaded as ``hermes_plugins.<slug>``) and the dashboard
router (``api.py``, loaded standalone by the web server) reach the SAME registry without
importing each other across their different module namespaces.

State is per profile: ``get_host()`` returns the :class:`LocalRunHost` of the profile whose
scope is bound (the registering profile in ``register()``, the request's profile in a dashboard
route), so one profile's devices and pins never route another's calls, and unloading the plugin
in one profile closes only that profile's devices.

Every device carries the **principal** (``plugin_session.principal_of``) that registered it. A
device id is pinned to its first principal (persisted per profile); a registration of a pinned
id by any other principal is refused, and every roster/audit read is filtered to the caller's
principal.

Threading model: the WS handler runs on the gateway's asyncio loop (the loop is captured on
attach); tool-override handlers run on sync worker threads from ``model_tools`` dispatch.
Crossing uses ``run_coroutine_threadsafe`` / ``call_soon_threadsafe`` — the registry object
itself only holds plain dicts under one ``threading.RLock``.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import secrets
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future as ThreadFuture
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger("local-run.host")

AUDIT_LIMIT = 200
# A device event's ``data`` is kept for /audit only up to this size; larger data is dropped
# with a note (a device must not park megabytes per event in gateway memory).
EVENT_DATA_MAX_BYTES = 8 * 1024
# Live devices one principal may have registered at once in a profile.
MAX_DEVICES_PER_PRINCIPAL = 16
# Pins one principal keeps; past it the principal's own oldest offline pin is forgotten.
MAX_PINS_PER_PRINCIPAL = 64
# Frames a poll device may have waiting (a device that stopped draining refuses new calls).
POLL_OUTBOX_LIMIT = 64
# A long-poll device refreshes on every /poll/work (client waits ~25s). Two missed polls
# plus slack means the device is gone — it is evicted at the next liveness check.
POLL_STALE_SECS = 90.0
_DEVICE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_HELLO_TEXT_MAX = 256
_HELLO_PROCESSES_MAX = 256


def valid_device_id(value: Any) -> bool:
    """The client-label ``device_id`` grammar: a registration outside it could never be routed to."""
    return isinstance(value, str) and _DEVICE_ID.fullmatch(value) is not None


class RegistrationRefused(Exception):
    """A device registration the gateway will not accept (pinned to another principal, cap)."""


class OutboxFull(LookupError):
    """A poll device has :data:`POLL_OUTBOX_LIMIT` frames waiting; the frame was not queued."""


class PollOutbox:
    """Gateway→device frames for one poll registration.

    Producers are gateway worker threads; the consumer is ``/poll/work`` on whatever loop serves
    it, parked on a future that ``put`` resolves through ``call_soon_threadsafe`` the moment a
    frame lands (no sleep loop)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frames: deque[str] = deque()
        self._waiter: Optional[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = None

    def put(self, frame_json: str) -> None:
        with self._lock:
            if len(self._frames) >= POLL_OUTBOX_LIMIT:
                raise OutboxFull(f"{POLL_OUTBOX_LIMIT} frames already waiting")
            self._frames.append(frame_json)
            waiter = self._waiter
        if waiter is None:
            return
        loop, future = waiter
        try:
            loop.call_soon_threadsafe(_wake, future)
        except RuntimeError:  # the waiting request's loop is gone; the next poll drains the frame
            logger.debug("local-run: poll waiter loop already closed")

    def _drain(self) -> list[str]:
        with self._lock:
            frames = list(self._frames)
            self._frames.clear()
        return frames

    async def take(self, wait_secs: float) -> list[str]:
        """Every waiting frame, holding up to *wait_secs* for the first one."""
        frames = self._drain()
        if frames or wait_secs <= 0:
            return frames
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        with self._lock:
            landed = bool(self._frames)  # between the drain and here
            if not landed:
                self._waiter = (loop, future)
        if landed:
            return self._drain()
        try:
            await asyncio.wait_for(future, wait_secs)
        except TimeoutError:
            pass
        finally:
            with self._lock:
                if self._waiter is not None and self._waiter[1] is future:
                    self._waiter = None
        return self._drain()


def _wake(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


@dataclass
class Device:
    device_id: str
    principal: str
    name: str
    os_name: str
    platform: str
    host_version: str
    runtime_version: str
    ws: Any = None                       # active fastapi WebSocket (or test double)
    loop: Optional[asyncio.AbstractEventLoop] = None
    connected_at: float = 0.0
    last_seen: float = 0.0
    processes: list[Any] = field(default_factory=list)
    # Long-poll transport: frames drained by GET /poll/work; the registration is addressed
    # by its random ``poll_secret`` only (never by a device id a request names).
    transport: str = "ws"
    outbox: Optional[PollOutbox] = None
    poll_secret: str = ""

    @property
    def reachable(self) -> bool:
        """Call-deliverable now: live WS, or a poll registration seen inside the stale window."""
        if self.ws is not None:
            return True
        return (self.transport == "poll" and self.outbox is not None
                and time.time() - self.last_seen < POLL_STALE_SECS)

    def public(self) -> dict[str, Any]:
        return {"device_id": self.device_id, "name": self.name, "os": self.os_name,
                "platform": self.platform, "host_version": self.host_version,
                "runtime_version": self.runtime_version, "online": self.reachable,
                "transport": self.transport,
                "connected_at": self.connected_at, "last_seen": self.last_seen,
                "processes": list(self.processes)}


def _text(hello: dict[str, Any], key: str, default: str = "") -> str:
    return str(hello.get(key) or default)[:_HELLO_TEXT_MAX]


def _device_from_hello(device_id: str, principal: str, hello: dict[str, Any], **wire: Any) -> Device:
    now = time.time()
    processes = hello.get("processes")
    return Device(
        device_id=device_id, principal=principal,
        name=_text(hello, "name", device_id),
        os_name=_text(hello, "os"),
        platform=_text(hello, "platform"),
        host_version=_text(hello, "host_version"),
        runtime_version=_text(hello, "runtime_version"),
        connected_at=now, last_seen=now,
        processes=list(processes)[:_HELLO_PROCESSES_MAX] if isinstance(processes, list) else [],
        **wire,
    )


@dataclass
class _Pending:
    device_id: str
    future: ThreadFuture[dict[str, Any]]


class LocalRunHost:
    """One profile's connected devices, principal pins, in-flight calls and audit."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._devices: dict[str, Device] = {}
        self._pending: dict[str, _Pending] = {}
        self._pins: dict[str, str] = {}             # device_id -> principal (insertion = age)
        self._audit: deque[dict[str, Any]] = deque(maxlen=AUDIT_LIMIT)
        self._events: deque[dict[str, Any]] = deque(maxlen=AUDIT_LIMIT)
        self._pin_persist: Optional[Callable[[dict[str, str]], None]] = None
        self._get_config: Optional[Callable[[str, Any], Any]] = None

    # ── config + persistence seams (PluginContext lives in __init__.py) ──
    def bind_config(self, get_config: Callable[[str, Any], Any]) -> None:
        """Adopt the plugin settings reader (``ctx.get_config``); the standalone-loaded dashboard
        router has no ctx of its own and reads settings through here."""
        with self._lock:
            self._get_config = get_config

    def config(self, key: str, default: Any = None) -> Any:
        getter = self._get_config
        if getter is None:
            return default
        try:
            value = getter(key, default)
        except Exception:  # health: allow BLE001 -- a broken settings read must not fail a tool call
            return default
        return default if value is None else value

    def bind_pins(self, persist: Callable[[dict[str, str]], None], snapshot: Any) -> None:
        """Adopt the persisted ``device_id → principal`` pins and write through *persist* on every
        later change (never on bind: a CLI process that only discovers plugins must not rewrite
        the gateway's state)."""
        with self._lock:
            if isinstance(snapshot, dict):
                self._pins = {k: v for k, v in snapshot.items()
                              if valid_device_id(k) and isinstance(v, str) and v}
            self._pin_persist = persist

    def _pin_locked(self, device_id: str, principal: str) -> None:
        """Pin *device_id* to *principal* (refused when another principal holds the pin)."""
        owner = self._pins.get(device_id)
        if owner is not None and owner != principal:
            raise RegistrationRefused(f"device {device_id} is registered by a different account")
        if owner is not None:
            return
        own = [d for d, p in self._pins.items() if p == principal and d not in self._devices]
        if sum(1 for p in self._pins.values() if p == principal) >= MAX_PINS_PER_PRINCIPAL and own:
            del self._pins[own[0]]
        self._pins[device_id] = principal
        if self._pin_persist is not None:
            try:
                self._pin_persist(dict(self._pins))
            except Exception:  # health: allow BLE001 -- the in-memory pin still holds for this process
                logger.warning("local-run: persisting device pins failed", exc_info=True)

    # ── devices ──────────────────────────────────────────────────────────────
    def attach(self, device_id: str, principal: str, ws: Any, loop: asyncio.AbstractEventLoop,
               hello: dict[str, Any]) -> Device:
        """Register a WS device after its hello. A reconnect with the same id (same principal)
        replaces the old registration: its in-flight calls are settled (the restarted ToolHost
        will never answer them) and its socket is closed. Raises :class:`RegistrationRefused`."""
        device = _device_from_hello(device_id, principal, hello, ws=ws, loop=loop)
        with self._lock:
            self._replace_locked(device)
            return device

    def attach_poll(self, device_id: str, principal: str, hello: dict[str, Any]) -> Device:
        """Long-poll registration (WS upgrade refused by a reverse proxy, HTTPS long-poll
        instead). Same roster/audit as ``attach``; the registration's random ``poll_secret``
        is the only handle ``/poll/work`` and ``/poll/frame`` accept."""
        device = _device_from_hello(device_id, principal, hello, transport="poll",
                                    outbox=PollOutbox(), poll_secret=secrets.token_urlsafe(32))
        with self._lock:
            self._replace_locked(device)
            return device

    def _replace_locked(self, device: Device) -> None:
        self._sweep_locked()
        device_id, principal = device.device_id, device.principal
        self._pin_locked(device_id, principal)
        live = sum(1 for d in self._devices.values() if d.principal == principal and d.device_id != device_id)
        if live >= MAX_DEVICES_PER_PRINCIPAL:
            raise RegistrationRefused(f"at most {MAX_DEVICES_PER_PRINCIPAL} devices per account")
        previous = self._devices.get(device_id)
        self._devices[device_id] = device
        if previous is not None:
            self._audit_event("device_replaced", previous)
            self._settle_device_locked(device_id, "device re-registered mid-call")
            _schedule_close(previous)
        self._audit_event("device_online", device)

    def poll_device(self, poll_secret: str) -> Optional[Device]:
        """The live poll registration holding *poll_secret* (constant-time compare), or None."""
        if not poll_secret:
            return None
        with self._lock:
            self._sweep_locked()
            for device in self._devices.values():
                if device.poll_secret and hmac.compare_digest(device.poll_secret, poll_secret):
                    return device
            return None

    def enqueue_poll_frame(self, device_id: str, frame_json: str) -> None:
        """Hand one gateway→device frame to a poll device's outbox (worker thread). Raises
        ``LookupError`` when the device has no poll registration or its outbox is full."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or device.transport != "poll" or device.outbox is None:
                raise LookupError(f"device {device_id} has no live poll outbox")
            outbox = device.outbox
        outbox.put(frame_json)

    def detach(self, device_id: str, ws: Any) -> None:
        """Evict only if the CURRENT registration is *this* socket (a reconnect already replaced
        it → the dying old task must not evict the new device)."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or (ws is not None and device.ws is not ws):
                return
            device.ws = None
            self._evict_locked(device, "device disconnected mid-call")

    def _evict_locked(self, device: Device, reason: str) -> None:
        del self._devices[device.device_id]
        device.outbox = None
        self._settle_device_locked(device.device_id, reason)
        self._audit_event("device_offline", device)

    def _sweep_locked(self) -> None:
        """Evict poll devices past their stale window, settling their calls (a worker never
        waits out the full tool timeout on a dead poller)."""
        for device in [d for d in self._devices.values() if d.transport == "poll" and not d.reachable]:
            self._evict_locked(device, "device stopped polling mid-call")

    def online_device(self, device_id: str) -> Optional[Device]:
        with self._lock:
            self._sweep_locked()
            device = self._devices.get(device_id)
            return device if device is not None and device.reachable else None

    def devices(self, principal: str) -> list[dict[str, Any]]:
        """*principal*'s devices only."""
        with self._lock:
            self._sweep_locked()
            return [d.public() for d in self._devices.values() if d.principal == principal]

    def touch(self, device_id: str) -> None:
        with self._lock:
            device = self._devices.get(device_id)
            if device is not None:
                device.last_seen = time.time()

    # ── calls ────────────────────────────────────────────────────────────────
    def register_pending(self, call_id: str, device: Device, future: ThreadFuture[dict[str, Any]]) -> bool:
        """Register under the same lock ``detach`` uses to fail pending calls: a device that
        already left (or was replaced by a newer registration) can never strand this future
        (returns False → caller raises)."""
        with self._lock:
            if self.online_device(device.device_id) is not device:
                return False
            self._pending[call_id] = _Pending(device.device_id, future)
            return True

    def remove_pending(self, call_id: str) -> None:
        with self._lock:
            self._pending.pop(call_id, None)

    def resolve_pending(self, device_id: str, frame: dict[str, Any]) -> None:
        """Settle a call from *device_id*'s result frame. A result for an unknown or already
        settled id (timed out, cancelled, device replaced), or from any device other than the
        one the call went to, is dropped and the call keeps waiting for its own device."""
        from _hermes_localrun_protocol import is_multimodal

        call_id = frame.get("id", "")
        with self._lock:
            pending = self._pending.get(call_id)
            if pending is None or pending.device_id != device_id:
                pending = None
            else:
                del self._pending[call_id]
        if pending is None:
            logger.debug("local-run: dropped result %s from %s (unknown call or not its device)", call_id, device_id)
            return
        if pending.future.done():
            return
        payload = frame.get("payload")
        if not frame.get("ok"):
            pending.future.set_result({"ok": False, "error": str(frame.get("error") or "device call failed")})
        elif isinstance(payload, str) or is_multimodal(payload):
            pending.future.set_result({"ok": True, "payload": payload})
        else:
            pending.future.set_result(
                {"ok": False, "error": f"local-run: device sent an unsupported result payload ({type(payload).__name__})"})

    def _settle_device_locked(self, device_id: str, reason: str) -> None:
        for call_id, pending in [(cid, p) for cid, p in self._pending.items() if p.device_id == device_id]:
            if not pending.future.done():
                pending.future.set_result({"ok": False, "error": f"local-run: {reason}"})
            del self._pending[call_id]

    def new_call_id(self) -> str:
        return uuid.uuid4().hex

    # ── audit / events ───────────────────────────────────────────────────────
    def _audit_event(self, kind: str, device: Device, **extra: Any) -> None:
        entry = {"ts": time.time(), "kind": kind, "device_id": device.device_id, **extra}
        self._audit.append((device.principal, entry))
        logger.debug("local-run audit: %s", entry)

    def audit_tool(self, tool: str, device: Device, ok: bool, ms: int) -> None:
        with self._lock:
            self._audit_event("tool", device, tool=tool, ok=ok, ms=ms)

    def record_event(self, device_id: str, frame: dict[str, Any]) -> None:
        """A device ``event`` frame: the events ring keeps its data up to
        :data:`EVENT_DATA_MAX_BYTES`; the audit ring keeps no data at all."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                return
            data = frame.get("data")
            size = len(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))
            if size > EVENT_DATA_MAX_BYTES:
                data = {"dropped": f"event data was {size} bytes, over the {EVENT_DATA_MAX_BYTES}-byte cap"}
            kind, event_id = str(frame.get("kind") or "")[:_HELLO_TEXT_MAX], frame.get("id")
            event_id = str(event_id)[:_HELLO_TEXT_MAX] if event_id is not None else None
            self._events.append((device.principal, {"ts": time.time(), "device_id": device_id,
                                                    "kind": kind, "id": event_id, "data": data}))
            self._audit_event(kind, device, id=event_id)

    def events(self, principal: str) -> list[dict[str, Any]]:
        with self._lock:
            return [entry for owner, entry in self._events if owner == principal]

    def audit(self, principal: str) -> list[dict[str, Any]]:
        with self._lock:
            return [entry for owner, entry in self._audit if owner == principal]

    def close(self) -> None:
        """Unload: fail everything still waiting on a device (no worker thread hangs past unload)
        and close every device socket; their serve loops then exit on their own."""
        with self._lock:
            for device_id, device in list(self._devices.items()):
                self._settle_device_locked(device_id, "plugin unloaded")
                _schedule_close(device)
            self._devices.clear()


def _schedule_close(device: Device) -> None:
    loop = device.loop
    if device.ws is None or loop is None or loop.is_closed():
        return
    try:
        asyncio.run_coroutine_threadsafe(_close_ws(device.ws), loop)
    except RuntimeError:  # loop stopped between the check and the hop
        logger.debug("local-run: socket loop for %s already gone", device.device_id)


async def _close_ws(ws: Any) -> None:
    try:
        await ws.close(code=1000)
    except Exception:  # health: allow BLE001 -- the replaced socket may already be gone
        logger.debug("closing superseded device socket failed", exc_info=True)


_HOSTS: dict[str, LocalRunHost] = {}
_HOSTS_LOCK = threading.Lock()


def profile_key() -> str:
    """The bound profile's key (the scope ``register()`` and every dashboard route run in)."""
    from hermes_constants import hermes_home_key
    return hermes_home_key()


def get_host(key: Optional[str] = None) -> LocalRunHost:
    """The host for profile *key* (default: the bound profile), created on first use."""
    key = key or profile_key()
    with _HOSTS_LOCK:
        host = _HOSTS.get(key)
        if host is None:
            host = _HOSTS[key] = LocalRunHost()
        return host


def close_host(key: str) -> None:
    """``ctx.on_unload`` for one profile: only that profile's devices and waits are closed."""
    with _HOSTS_LOCK:
        host = _HOSTS.pop(key, None)
    if host is not None:
        host.close()
