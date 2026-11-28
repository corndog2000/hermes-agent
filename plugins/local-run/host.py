"""Gateway-side shared state for the ``local-run`` plugin: device registry, claims, audit.

Loaded ONCE per gateway process under a pinned ``sys.modules`` key (``_hermes_localrun_host``)
so the plugin package (``__init__.py``, loaded as ``hermes_plugins.<slug>``) and the dashboard
router (``api.py``, loaded standalone by the web server) reach the SAME registry object without
importing each other across their different module namespaces. ``get_host()`` is the entry
point; everything else is internals.

Threading model: the WS handler runs on the gateway's asyncio loop (the loop is captured on
first attach); tool-override handlers run on sync worker threads from ``model_tools`` dispatch.
Crossing uses ``run_coroutine_threadsafe`` — the registry object itself only holds plain dicts
under one ``threading.RLock``.
"""
from __future__ import annotations

import asyncio
import json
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
# Audit entries older than this are pruned (plan §3: "audit log = the job frames
# themselves, pruned on TTL"). The ring bound already caps volume; the TTL caps
# how long one stale burst can push real history out.
AUDIT_TTL_SECS = 7 * 24 * 3600.0
# A pairing code that was never redeemed (nobody ran `toolhost pair`): expired
# codes are pruned on every issue/redeem.
PAIR_CODE_TTL_SECS = 600.0
# A device-side prompt (vault password / 2FA code / card confirm) the pane hasn't
# answered in this long is stale: the device's own wait expires first (its data
# carries the timeout); this is only the gateway-side hygiene bound.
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


@dataclass
class _Pending:
    device_id: str
    future: ThreadFuture[dict[str, Any]]


@dataclass
class _Prompt:
    """One device→gateway prompt awaiting the pane's answer (vault fill UX over the WS)."""
    prompt_id: str
    device_id: str
    kind: str            # "secret" | "text" | "save_login" | "consent"
    data: dict[str, Any]
    created: float
    future: ThreadFuture[Any]


class LocalRunHost:
    """Connected devices, per-session claims, in-flight calls, pending prompts, and the audit ring."""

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
        # P7 device keys: pairing codes (single-use), bound public keys, and the
        # optional require_device_keys policy. Persisted through bind_pairing().
        self._pair_codes: dict[str, dict[str, Any]] = {}   # code -> {expires, device_name}
        self._device_keys: dict[str, dict[str, Any]] = {}  # device_id -> {pubkey, name, os, paired_at}
        self._pairing_persist: Optional[Callable[[dict[str, Any]], None]] = None

    # ── persistence seam (PluginState lives in __init__.py; inject a writer) ──
    def bind_config(self, get_config: Callable[[str, Any], Any]) -> None:
        """Adopt the plugin settings reader (``ctx.get_config``); the standalone-loaded dashboard
        router has no ctx of its own and reads settings through here."""
        with self._lock:
            self._get_config = get_config

    def config(self, key: str, default: Any = None) -> Any:
        getter = getattr(self, "_get_config", None)
        if getter is None:
            return default
        try:
            value = getter(key, default)
        except Exception:  # health: allow BLE001 -- a broken settings read must not fail a tool call
            return default
        return default if value is None else value

    def bind_persistence(self, persist: Callable[[dict[str, Any]], None], snapshot: dict[str, Any]) -> None:
        """Adopt the persisted claims snapshot (``{"claims": {...}, "last_used": id}``) and start
        writing through *persist*. Called from ``register()`` once ctx.state is available."""
        with self._lock:
            self._restore(snapshot if isinstance(snapshot, dict) else {})
            self._state_persist = persist
        self._persist_locked()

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
        """Register a device after its hello. A reconnect with the same id replaces the old
        socket (the old task sees its socket die and exits without evicting this one)."""
        with self._lock:
            previous = self._devices.get(device_id)
            device = Device(
                device_id=device_id,
                name=str(hello.get("name") or device_id),
                os_name=str(hello.get("os") or ""),
                platform=str(hello.get("platform") or ""),
                host_version=str(hello.get("host_version") or ""),
                runtime_version=str(hello.get("runtime_version") or ""),
                ws=ws, loop=loop, connected_at=time.time(), last_seen=time.time(),
                processes=list(hello.get("processes") or []),
            )
            self._devices[device_id] = device
            register_socket(ws, loop)
            if previous is not None and previous.ws is not None and previous.ws is not ws:
                self._audit_event("device_replaced", device_id)
                stale_ws = previous.ws
                stale_loop = previous.loop
                if stale_loop is not None and not stale_loop.is_closed():
                    asyncio.run_coroutine_threadsafe(_close_ws(stale_ws), stale_loop)
            self._audit_event("device_online", device_id)
            return device

    def attach_poll(self, device_id: str, loop: asyncio.AbstractEventLoop,
                    hello: dict[str, Any], outbox: Any) -> Device:
        """Long-poll registration (plan §2 proxy fallback: WS upgrade refused by the reverse
        proxy, HTTPS long-poll instead). Same roster/audit as ``attach``; frames flow through
        ``outbox`` (a thread-safe ``queue.SimpleQueue`` of JSON strings) and liveness is the
        poll cadence (``POLL_STALE_SECS``), not a socket."""
        with self._lock:
            previous = self._devices.get(device_id)
            now = time.time()
            device = Device(
                device_id=device_id,
                name=str(hello.get("name") or device_id),
                os_name=str(hello.get("os") or ""),
                platform=str(hello.get("platform") or ""),
                host_version=str(hello.get("host_version") or ""),
                runtime_version=str(hello.get("runtime_version") or ""),
                loop=loop,
                connected_at=now,
                last_seen=now,
                transport="poll",
                outbox=outbox,
            )
            self._devices[device_id] = device
            if previous is not None:
                self._audit_event("device_replaced", device_id)
                if previous.ws is not None and previous.loop is not None and not previous.loop.is_closed():
                    asyncio.run_coroutine_threadsafe(_close_ws(previous.ws), previous.loop)
            self._audit_event("device_online", device_id)
            return device

    def enqueue_poll_frame(self, device_id: str, frame_json: str) -> None:
        """Hand one gateway→device frame to a poll device's outbox (worker thread;
        ``queue.SimpleQueue`` is thread-safe, no loop hop needed). Raises
        ``KeyError`` when the device has no poll registration (caller falls back)."""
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
            unregister_socket(ws)
            for call_id, pending in [(cid, p) for cid, p in self._pending.items() if p.device_id == device_id]:
                if not pending.future.done():
                    pending.future.set_result({"ok": False, "error": "local-run: device disconnected mid-call"})
                self._pending.pop(call_id, None)
            for prompt_id, prompt in [(pid, p) for pid, p in self._prompts.items() if p.device_id == device_id]:
                if not prompt.future.done():
                    prompt.future.set_result(None)
                self._prompts.pop(prompt_id, None)
            self._audit_event("device_offline", device_id)

    def get_device(self, device_id: str) -> Optional[Device]:
        with self._lock:
            return self._devices.get(device_id)

    def online_device(self, device_id: str) -> Optional[Device]:
        with self._lock:
            device = self._devices.get(device_id)
            return device if device is not None and device.reachable else None

    def devices(self) -> list[dict[str, Any]]:
        with self._lock:
            return [d.public() for d in self._devices.values()]

    def touch(self, device_id: str) -> None:
        with self._lock:
            device = self._devices.get(device_id)
            if device is not None:
                device.last_seen = time.time()

    # ── claims (§4: explicit claim → last-used → configured default → none) ──
    def claim(self, session_key: str, device_id: Optional[str]) -> None:
        with self._lock:
            if device_id:
                self._claims[session_key] = device_id
            else:
                self._claims.pop(session_key, None)
            self._persist_locked()

    def claim_for(self, session_key: str) -> Optional[str]:
        with self._lock:
            return self._claims.get(session_key)

    def route_device(self, session_key: Optional[str], *, default_device: str = "") -> Optional[Device]:
        """The online device this session's tool calls should run on, or None (gateway runs it)."""
        with self._lock:
            candidates: list[str] = []
            if session_key:
                claimed = self._claims.get(session_key)
                if claimed:
                    candidates.append(claimed)
            if self._last_used:
                candidates.append(self._last_used)
            if default_device:
                candidates.append(default_device)
            for device_id in candidates:
                device = self._devices.get(device_id)
                if device is not None and device.reachable:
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
            device = self._devices.get(device_id)
            if device is None or not device.reachable:
                return False
            self._pending[call_id] = _Pending(device_id, future)
            return True

    def remove_pending(self, call_id: str) -> None:
        with self._lock:
            self._pending.pop(call_id, None)

    def resolve_pending(self, frame: dict[str, Any]) -> None:
        call_id = frame.get("id", "")
        with self._lock:
            pending = self._pending.pop(call_id, None)
        if pending is None:
            logger.debug("local-run: result for unknown call %s (timed out?)", call_id)
            return
        if not pending.future.done():
            if frame.get("ok"):
                payload = frame.get("payload")
                pending.future.set_result({"ok": True, "payload": payload if isinstance(payload, str) else json.dumps(payload, default=str)})
            else:
                pending.future.set_result({"ok": False, "error": str(frame.get("error") or "device call failed")})

    def fail_device_pending(self, device_id: str, reason: str) -> None:
        with self._lock:
            for call_id, pending in [(cid, p) for cid, p in self._pending.items() if p.device_id == device_id]:
                if not pending.future.done():
                    pending.future.set_result({"ok": False, "error": f"local-run: {reason}"})
                self._pending.pop(call_id, None)
            for prompt_id, prompt in [(pid, p) for pid, p in self._prompts.items() if p.device_id == device_id]:
                if not prompt.future.done():
                    prompt.future.set_result(None)
                self._prompts.pop(prompt_id, None)

    def new_call_id(self) -> str:
        return uuid.uuid4().hex

    # ── device prompts (vault fill UX: secret / text / consent, answered by the pane) ──
    def register_prompt(self, prompt_id: str, device_id: str, kind: str,
                        data: dict[str, Any], future: ThreadFuture[Any]) -> bool:
        """Track one pending device prompt; False when the device already left."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or not device.reachable:
                return False
            self._prompts[prompt_id] = _Prompt(prompt_id, device_id, kind, dict(data),
                                               time.time(), future)
            return True

    def take_prompt(self, prompt_id: str) -> Optional[_Prompt]:
        """Claim a pending prompt for answering (exactly one answer wins); None if gone."""
        with self._lock:
            return self._prompts.pop(prompt_id, None)

    def prompts(self) -> list[dict[str, Any]]:
        """Pending prompts for the pane; secret answers never appear here (only the request)."""
        now = time.time()
        with self._lock:
            stale = [pid for pid, p in self._prompts.items() if now - p.created > PROMPT_TTL_SECS]
            for pid in stale:
                prompt = self._prompts.pop(pid)
                if not prompt.future.done():
                    prompt.future.set_result(None)  # expired: the device fails closed
            return [{"prompt_id": p.prompt_id, "device_id": p.device_id, "kind": p.kind,
                     "age_secs": round(now - p.created, 1), **p.data} for p in self._prompts.values()]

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


async def _close_ws(ws: Any) -> None:
    try:
        await ws.close(code=1000)
    except Exception:  # health: allow BLE001 -- the replaced socket may already be gone
        logger.debug("closing superseded device socket failed", exc_info=True)


_HOST: Optional[LocalRunHost] = None
_HOST_LOCK = threading.Lock()

# Sockets attached through api.py so unload can close them (the plugin host child has none).
_WS_CLEANUP: set[Any] = set()


def get_host() -> LocalRunHost:
    """Process-wide singleton (import path agnostic: the two loaders have different packages)."""
    global _HOST
    with _HOST_LOCK:
        if _HOST is None:
            _HOST = LocalRunHost()
        return _HOST


def register_socket(ws: Any, loop: asyncio.AbstractEventLoop) -> None:
    _WS_CLEANUP.add(ws)
    try:  # close_all needs the loop later; exotic doubles without __dict__ can't carry it
        ws._localrun_loop = loop
    except (AttributeError, TypeError):
        pass


def unregister_socket(ws: Any) -> None:
    _WS_CLEANUP.discard(ws)


def close_all() -> None:
    """ctx.on_unload: close device sockets (their serve loops detach themselves) and fail
    everything still waiting on a device so no worker thread hangs past unload."""
    host = get_host()
    for device in [d for d in host.devices() if d["online"]]:
        host.fail_device_pending(device["device_id"], "plugin unloaded")
    for ws in list(_WS_CLEANUP):
        loop = getattr(ws, "_localrun_loop", None)
        if loop is not None and not loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(_close_ws(ws), loop)
            except RuntimeError:  # loop already gone
                pass
    _WS_CLEANUP.clear()
