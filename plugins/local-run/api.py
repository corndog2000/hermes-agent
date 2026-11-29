"""Dashboard router for ``local-run``: the ToolHost dial-out socket + roster API.

Mounted at ``/api/plugins/local-run/`` by the web server (loaded standalone, so NO relative
imports here — host/bus state comes through the pinned ``_hermes_localrun_host`` sys.modules
key, the same object the plugin package uses). Every route runs in the requesting profile's
scope, so ``_host()`` is that profile's device registry.

The device boundary is ``/ws`` and ``/poll/*``. A device is admitted only through the
dashboard's own auth: the WS-upgrade credential check (``?ticket=``/the ticket subprotocol/
``?token=``/native grant) on the socket, the dashboard's HTTP guard on poll — or, on a
loopback-bound dashboard without auth, a loopback peer (principal ``loopback``). The admitted
caller's principal (``plugin_session.principal_of``/``request_principal``) is the device's
owner: only that principal's turns route to it, and every REST read returns only the caller
principal's devices and audit entries.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import sys
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket
from starlette.requests import HTTPConnection

logger = logging.getLogger("local-run.api")
router = APIRouter()

HELLO_TIMEOUT_SECS = 10.0
PING_INTERVAL_SECS = 20.0
# Two missed pings (40s) + margin: silence past this closes the socket. The device also pongs,
# so any live traffic resets the deadline.
DEAD_SECS = 65.0
# The ``{"frame"}`` / ``{"hello"}`` wrapper around one frame on the poll routes.
POLL_ENVELOPE_BYTES = 4096
POLL_SECRET_HEADER = "x-localrun-poll-secret"


def _load_pinned(name: str):
    """Load a plugin sibling file under its pinned sys.modules key (same key the plugin
    package's loader uses — whoever got here first wins, everyone shares the object)."""
    key = f"_hermes_localrun_{name}"
    module = sys.modules.get(key)
    if module is not None:
        return module
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(key, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"local-run: cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return module


def _host_module():
    """The pinned host module (protocol pinned first: host resolves it from sys.modules)."""
    try:
        _load_pinned("protocol")
        return _load_pinned("host")
    except ImportError as exc:
        raise HTTPException(status_code=503, detail=f"local-run host unavailable: {exc}") from exc


def _host():
    """The requesting profile's host."""
    return _host_module().get_host()


def _loopback_device(conn: HTTPConnection) -> bool:
    """A loopback peer on a loopback-bound, ungated dashboard: the same machine's ToolHost."""
    from hermes_cli import web_server_chat
    if web_server_chat._ws_auth_mode() != "loopback":
        return False
    try:
        return ipaddress.ip_address(conn.client.host if conn.client else "").is_loopback
    except ValueError:
        return False


def _ws_principal(ws: WebSocket) -> Optional[str]:
    """The device socket's principal, or None when the dashboard does not admit it."""
    from hermes_cli import web_server_chat
    from hermes_cli.plugin_session import principal_of
    if web_server_chat._ws_auth_ok(ws):
        principal = principal_of(getattr(ws, "_hermes_auth_identity", None))
        if principal:
            return principal
    return "loopback" if _loopback_device(ws) else None


def _request_principal(request: Request, *, device: bool) -> str:
    """The HTTP caller's principal (401 when there is none). *device* routes (``/poll/*``) also
    pass the dashboard's sensitive-route guard, which REST reads leave to the auth middleware."""
    from hermes_cli.plugin_session import request_principal
    principal = None
    admitted = True
    if device:
        from hermes_cli.plugin_host_http_auth import admitted_for_sensitive_route
        admitted = admitted_for_sensitive_route(request)
    if admitted:
        principal = request_principal(request)
    if not principal and device and _loopback_device(request):
        principal = "loopback"
    if not principal:
        raise HTTPException(status_code=401, detail="unauthenticated")
    return principal


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    principal = _request_principal(request, device=False)
    return {"ok": True, "devices": len(_host().devices(principal)), "ts": time.time()}


@router.get("/devices")
async def devices(request: Request) -> dict[str, Any]:
    principal = _request_principal(request, device=False)
    return {"devices": _host().devices(principal)}


@router.get("/audit")
async def audit(request: Request) -> dict[str, Any]:
    principal = _request_principal(request, device=False)
    host = _host()
    return {"audit": host.audit(principal)[-50:], "events": host.events(principal)[-20:]}


def _hello_device_id(hello: Any) -> str:
    """The hello frame's device id, '' when the frame is not a valid hello."""
    if not isinstance(hello, dict) or hello.get("t") != "hello":
        return ""
    device_id = hello.get("device_id")
    return device_id if _host_module().valid_device_id(device_id) else ""


@router.websocket("/ws")
async def toolhost_ws(ws: WebSocket) -> None:
    host = _host()
    principal = _ws_principal(ws)
    if principal is None:
        # Close before accept: the client sees the same 403 handshake answer as the consent gate.
        await ws.close(code=4403)
        return
    await ws.accept(subprotocol=getattr(ws, "_hermes_ws_subprotocol", None))
    device_id = ""
    try:
        hello = await _recv_frame(ws, HELLO_TIMEOUT_SECS)
        if not _hello_device_id(hello):
            await ws.close(code=4400)
            return
        loop = asyncio.get_running_loop()
        try:
            host.attach(hello["device_id"], principal, ws, loop, hello)
        except _host_module().RegistrationRefused as exc:
            await ws.close(code=4409, reason=str(exc)[:120])
            return
        device_id = hello["device_id"]
        await ws.send_text(json.dumps({"t": "hello_ok", "heartbeat_secs": PING_INTERVAL_SECS}))
        await _serve(ws, host, device_id, loop)
    except asyncio.CancelledError:
        raise
    except Exception:  # health: allow BLE001 -- socket lifecycle errors are routine; log and evict
        logger.debug("local-run ws %s ended", device_id or "?", exc_info=True)
    finally:
        if device_id:
            host.detach(device_id, ws)


async def _recv_frame(ws: WebSocket, timeout: Optional[float]) -> Optional[dict[str, Any]]:
    coro = ws.receive_text()
    raw = await asyncio.wait_for(coro, timeout) if timeout else await coro
    if raw is None:
        return None
    max_bytes = _load_pinned("protocol").MAX_FRAME_BYTES
    # A char is at most 4 UTF-8 bytes: only a long text can be over, so only that one is encoded.
    if len(raw) * 4 > max_bytes and len(raw.encode("utf-8", "replace")) > max_bytes:
        await ws.close(code=1009)  # message too big: the device's codec never sends one
        return None
    try:
        frame = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return frame if isinstance(frame, dict) else None


def _handle_result(host, device_id: str, frame: dict) -> None:
    host.resolve_pending(device_id, frame)


def _handle_device_event(host, device_id: str, frame: dict) -> None:
    # process_notification events only reach this ring (and /audit): the gateway delivers
    # background-process completions from its own per-process watchers (README, "Processes").
    host.record_event(device_id, frame)


_FRAME_HANDLERS = {"result": _handle_result, "event": _handle_device_event}
# chunk payloads land in v2.1 (process output relay UI); hello = duplicate after resume.
_IGNORED_FRAMES = frozenset({"chunk", "pong", "hello"})


def _apply_device_frame(host, device_id: str, frame: dict[str, Any]) -> None:
    """One device-originated frame, from either transport (WS ``_serve`` or POST /poll/frame),
    always attributed to the registration it arrived on: liveness refresh + dispatch by ``t``."""
    host.touch(device_id)
    kind = frame.get("t")
    handler = _FRAME_HANDLERS.get(kind)
    if handler is not None:
        handler(host, device_id, frame)
    elif kind not in _IGNORED_FRAMES:
        logger.debug("local-run: ignoring frame %r from %s", kind, device_id)


async def _serve(ws: WebSocket, host, device_id: str, loop: asyncio.AbstractEventLoop) -> None:
    """Pump device frames until the socket dies or goes silent past DEAD_SECS.

    Silence is authoritative: live traffic (including our pings' pongs) resets the receive
    deadline, so two missed ping intervals (ping task below) is exactly DEAD_SECS of nothing."""
    stop = asyncio.Event()
    pinger = asyncio.create_task(_ping_loop(ws, device_id, stop))
    try:
        while True:
            try:
                frame = await _recv_frame(ws, DEAD_SECS)
            except TimeoutError:
                await ws.close(code=4000)
                return
            if frame is None:
                return  # disconnect (receive raises/None) — detach in the caller
            _apply_device_frame(host, device_id, frame)
    finally:
        stop.set()
        pinger.cancel()


async def _ping_loop(ws: WebSocket, device_id: str, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), PING_INTERVAL_SECS)
        except TimeoutError:
            pass
        if stop.is_set():
            return
        try:
            await ws.send_text(json.dumps({"t": "ping"}))
        except Exception:
            logger.debug("local-run: ping send failed for %s", device_id, exc_info=True)
            return


# ── long-poll transport (proxy fallback) ─────────────────────────────────────
# Some reverse proxies in front of a remote gateway refuse WS upgrades. The same protocol then
# rides plain HTTPS: POST /poll/hello registers the device and returns a random per-registration
# ``poll_secret``; GET /poll/work long-polls for gateway→device frames and POST /poll/frame
# returns device→gateway frames, both addressed ONLY by that secret (X-LocalRun-Poll-Secret),
# never by a device id the request names. Liveness is the poll cadence (host.POLL_STALE_SECS).

POLL_WAIT_DEFAULT_SECS = 25.0
POLL_WAIT_MAX_SECS = 50.0


async def _poll_body(request: Request) -> Any:
    """The JSON body (415 unless ``Content-Type: application/json``), capped at one frame plus
    its envelope (413 past it, before buffering more)."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="Content-Type must be application/json")
    limit = _load_pinned("protocol").MAX_FRAME_BYTES + POLL_ENVELOPE_BYTES
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise HTTPException(status_code=413, detail=f"poll body over the {limit}-byte frame limit")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="body must be JSON") from exc


def _poll_registration(request: Request, host):
    """The poll device this request's secret addresses, owned by the request's principal."""
    principal = _request_principal(request, device=True)
    device = host.poll_device(request.headers.get(POLL_SECRET_HEADER, ""))
    if device is None or device.principal != principal:
        raise HTTPException(status_code=404, detail="no poll registration (POST /poll/hello first)")
    return device


@router.post("/poll/hello")
async def poll_hello(request: Request) -> dict[str, Any]:
    """Register a long-poll device with the same ``hello`` frame the WS handshake sends.
    Re-registration (reconnect after a restart) by the same principal replaces the old
    registration, settles its in-flight calls and invalidates its poll secret."""
    host = _host()
    principal = _request_principal(request, device=True)
    body = await _poll_body(request)
    hello = body.get("hello") if isinstance(body, dict) else None
    if not _hello_device_id(hello):
        raise HTTPException(status_code=400, detail="hello frame with a valid device_id required")
    try:
        device = host.attach_poll(hello["device_id"], principal, hello)
    except _host_module().RegistrationRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    logger.debug("local-run: poll device %s registered", device.device_id)
    return {"ok": True, "heartbeat_secs": PING_INTERVAL_SECS, "poll_secret": device.poll_secret}


@router.get("/poll/work")
async def poll_work(request: Request) -> dict[str, Any]:
    """Long-poll for queued frames: holds up to ``wait`` seconds (default 25, cap 50 — under
    typical proxy read timeouts) and returns ``{"frames": [...]}`` (JSON strings,
    protocol-verbatim) the moment one is enqueued. An empty list just means "poll again" —
    the request itself is the heartbeat."""
    host = _host()
    device = _poll_registration(request, host)
    host.touch(device.device_id)
    try:
        wait = float(request.query_params.get("wait", POLL_WAIT_DEFAULT_SECS))
    except ValueError:
        wait = POLL_WAIT_DEFAULT_SECS
    outbox = device.outbox
    if outbox is None:  # evicted between the lookup and here
        raise HTTPException(status_code=404, detail="no poll registration (POST /poll/hello first)")
    return {"frames": await outbox.take(min(max(wait, 0.0), POLL_WAIT_MAX_SECS))}


@router.post("/poll/frame")
async def poll_frame(request: Request) -> dict[str, Any]:
    """One device→gateway frame (``{"frame"}``): result, event, pong — handled exactly like the
    WS receive path, attributed to the registration the secret names."""
    host = _host()
    device = _poll_registration(request, host)
    body = await _poll_body(request)
    frame = body.get("frame") if isinstance(body, dict) else None
    if not isinstance(frame, dict):
        raise HTTPException(status_code=400, detail="frame must be an object with a string 't'")
    _apply_device_frame(host, device.device_id, frame)
    return {"ok": True}
