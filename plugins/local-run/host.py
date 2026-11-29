"""Gateway-side shared state for the ``local-run`` plugin: device registry, claims, audit.

Loaded ONCE per gateway process under a pinned ``sys.modules`` key (``_hermes_localrun_host``)
so the plugin package (``__init__.py``, loaded as ``hermes_plugins.<slug>``) and the dashboard
router (``api.py``, loaded standalone by the web server) reach the SAME registry without
importing each other across their different module namespaces.

State is per profile: ``get_host()`` returns the :class:`LocalRunHost` of the profile whose
scope is bound (the registering profile in ``register()``, the request's profile in a dashboard
route), so one profile's token, claims, devices and last-used affinity never route another's
calls, and unloading the plugin in one profile closes only that profile's devices.

Threading model: the WS handler runs on the gateway's asyncio loop (the loop is captured on
attach); tool-override handlers run on sync worker threads from ``model_tools`` dispatch.
Crossing uses ``run_coroutine_threadsafe`` — the registry object itself only holds plain dicts
under one ``threading.RLock``.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future as ThreadFuture
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger("local-run.host")

AUDIT_LIMIT = 200
CLAIM_PERSIST_LIMIT = 500
# A device-side prompt (vault password / 2FA code / card confirm / approval) the pane hasn't
# answered in this long is stale: the device's own wait expires first (its data carries the
# timeout); this is only the gateway-side hygiene bound.
PROMPT_TTL_SECS = 300.0
# A long-poll device (plan §2 proxy fallback: WS upgrade refused, HTTPS long-poll
# instead) refreshes on every /poll/work (client waits ~25s). Two missed polls
# plus slack means the device is gone — lazily, at the next gate check.
POLL_STALE_SECS = 90.0


@dataclass
class Device:
    device_id: str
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
    # Long-poll transport: outbox is a queue.SimpleQueue of JSON frame strings
    # drained by GET /poll/work (thread-safe by design: producers are gateway
    # worker threads, the consumer is whatever loop serves the poll request).
    transport: str = "ws"
    outbox: Any = None

    @property
    def reachable(self) -> bool:
        """Call-deliverable now: live WS, or a poll registration seen inside the
        stale window (a poll device that stopped polling is already gone)."""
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


def _device_from_hello(device_id: str, hello: dict[str, Any], **wire: Any) -> Device:
    now = time.time()
    return Device(
        device_id=device_id,
        name=str(hello.get("name") or device_id),
        os_name=str(hello.get("os") or ""),
        platform=str(hello.get("platform") or ""),
        host_version=str(hello.get("host_version") or ""),
        runtime_version=str(hello.get("runtime_version") or ""),
        connected_at=now, last_seen=now,
        processes=list(hello.get("processes") or []),
        **wire,
    )


@dataclass
class _Pending:
    device_id: str
    future: ThreadFuture[dict[str, Any]]


@dataclass
class _Prompt:
    """One device→gateway prompt awaiting the pane's answer."""
    prompt_id: str
    device_id: str
    kind: str            # "secret" | "text" | "save_login" | "consent"
    data: dict[str, Any]
    created: float


class LocalRunHost:
    """One profile's connected devices, session claims, in-flight calls, pending prompts and audit."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._devices: dict[str, Device] = {}
        self._pending: dict[str, _Pending] = {}
        self._prompts: dict[str, _Prompt] = {}
        self._claims: dict[str, str] = {}          # session_key -> device_id
        self._last_used: Optional[str] = None      # most recent device a call actually ran on
        self._audit: deque[dict[str, Any]] = deque(maxlen=AUDIT_LIMIT)
        self._events: deque[dict[str, Any]] = deque(maxlen=AUDIT_LIMIT)
        self._state_persist: Optional[Callable[[dict[str, Any]], None]] = None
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

    def bind_persistence(self, persist: Callable[[dict[str, Any]], None], snapshot: dict[str, Any]) -> None:
        """Adopt the persisted claims snapshot (``{"claims": {...}, "last_used": id}``) and write
        through *persist* on every later change (never on bind: a CLI process that only discovers
        plugins must not rewrite the gateway's state)."""
        with self._lock:
            self._restore(snapshot if isinstance(snapshot, dict) else {})
            self._state_persist = persist

    def _restore(self, snapshot: dict[str, Any]) -> None:
        claims = snapshot.get("claims")
        if isinstance(claims, dict):
            self._claims = {str(k): str(v) for k, v in claims.items() if isinstance(v, str)}
        last = snapshot.get("last_used")
        self._last_used = str(last) if isinstance(last, str) and last else None

    def _persist_locked(self) -> None:
        if self._state_persist is None:
            return
        claims = dict(list(self._claims.items())[-CLAIM_PERSIST_LIMIT:])
        try:
            self._state_persist({"claims": claims, "last_used": self._last_used})
        except Exception:  # health: allow BLE001 -- persistence is a cache; routing works without it
            logger.debug("local-run: claim persistence failed", exc_info=True)

    # ── devices ──────────────────────────────────────────────────────────────
    def attach(self, device_id: str, ws: Any, loop: asyncio.AbstractEventLoop, hello: dict[str, Any]) -> Device:
        """Register a WS device after its hello. A reconnect with the same id replaces the old
        registration: its in-flight calls and prompts are settled (the restarted ToolHost will
        never answer them) and its socket is closed."""
        device = _device_from_hello(device_id, hello, ws=ws, loop=loop)
        with self._lock:
            self._replace_locked(device_id, device)
            return device

    def attach_poll(self, device_id: str, loop: asyncio.AbstractEventLoop,
                    hello: dict[str, Any], outbox: Any) -> Device:
        """Long-poll registration (plan §2 proxy fallback: WS upgrade refused by the reverse
        proxy, HTTPS long-poll instead). Same roster/audit as ``attach``; frames flow through
        ``outbox`` (a thread-safe ``queue.SimpleQueue`` of JSON strings) and liveness is the
        poll cadence (``POLL_STALE_SECS``), not a socket."""
        device = _device_from_hello(device_id, hello, loop=loop, transport="poll", outbox=outbox)
        with self._lock:
            self._replace_locked(device_id, device)
            return device

    def _replace_locked(self, device_id: str, device: Device) -> None:
        previous = self._devices.get(device_id)
        self._devices[device_id] = device
        if previous is not None:
            self._audit_event("device_replaced", device_id)
            self._settle_device_locked(device_id, "device re-registered mid-call")
            _schedule_close(previous)
        self._audit_event("device_online", device_id)

    def enqueue_poll_frame(self, device_id: str, frame_json: str) -> None:
        """Hand one gateway→device frame to a poll device's outbox (worker thread;
        ``queue.SimpleQueue`` is thread-safe, no loop hop needed). Raises
        ``KeyError`` when the device has no poll registration (the frame was not queued)."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or device.transport != "poll" or device.outbox is None:
                raise KeyError(f"device {device_id} has no live poll outbox")
            outbox = device.outbox
        outbox.put_nowait(frame_json)

    def detach(self, device_id: str, ws: Any) -> None:
        """Evict only if the CURRENT registration is *this* socket (a reconnect already replaced
        it → the dying old task must not evict the new device)."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or (ws is not None and device.ws is not ws):
                return
            device.ws = None
            del self._devices[device_id]
            self._settle_device_locked(device_id, "device disconnected mid-call")
            self._audit_event("device_offline", device_id)

    def _reachable_locked(self, device: Optional[Device]) -> bool:
        """``device.reachable``; a poll device found past its stale window has its calls and
        prompts settled here, so a worker never waits out the full tool timeout on a dead poller."""
        if device is None:
            return False
        if device.reachable:
            return True
        if device.transport == "poll" and device.outbox is not None:
            device.outbox = None
            self._settle_device_locked(device.device_id, "device stopped polling mid-call")
            self._audit_event("device_offline", device.device_id)
        return False

    def get_device(self, device_id: str) -> Optional[Device]:
        with self._lock:
            return self._devices.get(device_id)

    def online_device(self, device_id: str) -> Optional[Device]:
        with self._lock:
            device = self._devices.get(device_id)
            return device if self._reachable_locked(device) else None

    def devices(self) -> list[dict[str, Any]]:
        with self._lock:
            for device in self._devices.values():
                self._reachable_locked(device)
            return [d.public() for d in self._devices.values()]

    def touch(self, device_id: str) -> None:
        with self._lock:
            device = self._devices.get(device_id)
            if device is not None:
                device.last_seen = time.time()

    # ── claims (§4: explicit claim → last-used → configured default → none) ──
    def claim(self, session_key: str, device_id: Optional[str]) -> None:
        with self._lock:
            previous = self._claims.pop(session_key, None)
            if device_id:
                self._claims[session_key] = device_id  # re-inserted last: the persisted trim keeps recent claims
            if previous != (device_id or None):
                self._persist_locked()

    def claim_for(self, session_key: str) -> Optional[str]:
        with self._lock:
            return self._claims.get(session_key)

    def route_device(self, session_key: Optional[str], *, default_device: str = "") -> Optional[Device]:
        """The online device this session's tool calls should run on, or None.

        A claimed session goes to its claimed device or nowhere: last-used and the default only
        place sessions with no claim (plan §4), so a user who picked their machine never gets
        another one."""
        with self._lock:
            claimed = self._claims.get(session_key) if session_key else None
            candidates = [claimed] if claimed else [c for c in (self._last_used, default_device) if c]
            for device_id in candidates:
                device = self._devices.get(device_id)
                if self._reachable_locked(device):
                    return device
            return None

    def note_used(self, device_id: str) -> None:
        with self._lock:
            if self._last_used != device_id:
                self._last_used = device_id
                self._persist_locked()

    # ── calls ────────────────────────────────────────────────────────────────
    def register_pending(self, call_id: str, device_id: str, future: ThreadFuture[dict[str, Any]]) -> bool:
        """Register under the same lock ``detach`` uses to fail pending calls: a device that
        already left can never strand this future (returns False → caller raises)."""
        with self._lock:
            if not self._reachable_locked(self._devices.get(device_id)):
                return False
            self._pending[call_id] = _Pending(device_id, future)
            return True

    def remove_pending(self, call_id: str) -> None:
        with self._lock:
            self._pending.pop(call_id, None)

    def resolve_pending(self, frame: dict[str, Any]) -> None:
        """Settle a call from the device's result frame; results for unknown or already settled
        ids (timed out, cancelled, device replaced) are dropped."""
        from _hermes_localrun_protocol import is_multimodal

        call_id = frame.get("id", "")
        with self._lock:
            pending = self._pending.pop(call_id, None)
        if pending is None:
            logger.debug("local-run: result for unknown call %s (timed out or cancelled)", call_id)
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
        for prompt_id in [pid for pid, p in self._prompts.items() if p.device_id == device_id]:
            del self._prompts[prompt_id]

    def new_call_id(self) -> str:
        return uuid.uuid4().hex

    # ── device prompts (vault/2FA/save-login/approval consent, answered by the pane) ──
    def register_prompt(self, prompt_id: str, device_id: str, kind: str, data: dict[str, Any]) -> None:
        """Track one pending device prompt; ignored when the device already left."""
        with self._lock:
            if self._reachable_locked(self._devices.get(device_id)):
                self._prompts[prompt_id] = _Prompt(prompt_id, device_id, kind, dict(data), time.time())

    def take_prompt(self, prompt_id: str) -> Optional[_Prompt]:
        """Claim a pending prompt for answering (exactly one answer wins); None if gone."""
        with self._lock:
            return self._prompts.pop(prompt_id, None)

    def prompts(self) -> list[dict[str, Any]]:
        """Pending prompts for the pane; secret answers never appear here (only the request).
        The server's fields win over the device's data: a device cannot relabel its prompt as
        another device's (the Desktop shows a prompt only on the machine it names)."""
        now = time.time()
        with self._lock:
            for prompt_id in [pid for pid, p in self._prompts.items() if now - p.created > PROMPT_TTL_SECS]:
                del self._prompts[prompt_id]  # the device's own bounded wait already failed closed
            return [{**p.data, "prompt_id": p.prompt_id, "device_id": p.device_id, "kind": p.kind,
                     "age_secs": round(now - p.created, 1)} for p in self._prompts.values()]

    # ── audit / events ───────────────────────────────────────────────────────
    def _audit_event(self, kind: str, device_id: str, **extra: Any) -> None:
        entry = {"ts": time.time(), "kind": kind, "device_id": device_id, **extra}
        self._audit.append(entry)
        logger.info("local-run audit: %s", entry)

    def audit_tool(self, tool: str, device_id: str, ok: bool, ms: int) -> None:
        self._audit_event("tool", device_id, tool=tool, ok=ok, ms=ms)

    def record_event(self, device_id: str, frame: dict[str, Any]) -> None:
        entry = {"ts": time.time(), "device_id": device_id, "kind": frame.get("kind"),
                 "id": frame.get("id"), "data": frame.get("data")}
        self._events.append(entry)
        self._audit.append(entry)
        logger.info("local-run event from %s: %s %s", device_id, frame.get("kind"), frame.get("id"))

    def events(self) -> list[dict[str, Any]]:
        return list(self._events)

    def audit(self) -> list[dict[str, Any]]:
        return list(self._audit)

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
