"""Dashboard router for ``local-run``: the ToolHost dial-out socket + roster/claims API.

Mounted at ``/api/plugins/local-run/`` by the web server (loaded standalone, so NO relative
imports here — host/bus state comes through the pinned ``_hermes_localrun_host`` sys.modules
key, the same object the plugin package uses). Every route runs in the requesting profile's
scope, so ``_host()`` is that profile's device registry.

The device boundary is ``/ws`` and ``/poll/*``. Core HTTP auth covers the REST routes, but a
WebSocket upgrade only passes the plugin gate's Host/Origin/peer check, which admits any peer on
a gated or non-loopback dashboard. So both device transports admit a device here only when it
presents the plugin ``token``, or the dashboard's own credential (``?token=``/``?ticket=``/
native grant on the socket, the session token or gated session over HTTP), or — with no plugin
token configured — when the dashboard is loopback-bound and the device connects from loopback.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import queue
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
# The ``{"device_id", "frame"}`` / ``{"hello"}`` wrapper around one frame on the poll routes.
POLL_ENVELOPE_BYTES = 4096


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


def _host():
    """The requesting profile's host (protocol pinned first: host resolves it from sys.modules)."""
    try:
        _load_pinned("protocol")
        module = _load_pinned("host")
    except ImportError as exc:
        raise HTTPException(status_code=503, detail=f"local-run host unavailable: {exc}") from exc
    return module.get_host()


def _supplied_token(headers) -> str:
    # x-local-run-token wins: behind a remote gateway the Authorization header belongs to the
    # connection's own credential (the OAuth session the proxy and gateway auth layers check),
    # and the plugin token carries its slot.
    supplied = str(headers.get("x-local-run-token", "") or "")
    if supplied:
        return supplied
    header = str(headers.get("authorization", "") or "")
    return header[len("bearer "):].strip() if header.lower().startswith("bearer ") else ""


def _dashboard_admits(conn: HTTPConnection, *, websocket: bool) -> bool:
    """The dashboard's own credential check for this connection (kanban's socket runs the same)."""
    if websocket:
        from hermes_cli import web_server_chat
        return bool(web_server_chat._ws_auth_ok(conn))
    from hermes_cli.plugin_host_http_auth import admitted_for_sensitive_route
    return admitted_for_sensitive_route(conn)


def _loopback_device(conn: HTTPConnection) -> bool:
    """A loopback peer on a loopback-bound, ungated dashboard: the same machine's ToolHost."""
    from hermes_cli import web_server_chat
    if web_server_chat._ws_auth_mode() != "loopback":
        return False
    try:
        return ipaddress.ip_address(conn.client.host if conn.client else "").is_loopback
    except ValueError:
        return False


def _refusal(conn: HTTPConnection, host, *, websocket: bool) -> Optional[str]:
    """None when the device may connect, else the refusal reason (see the module docstring)."""
    expected = str(host.config("token", "") or "")
    supplied = _supplied_token(conn.headers)
    if expected and supplied and hmac.compare_digest(supplied.encode(), expected.encode()):
        return None
    if _dashboard_admits(conn, websocket=websocket):
        return None
    if not expected and _loopback_device(conn):
        return None
    return "bad-token" if expected else "unauthenticated"


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    host = _host()
    return {"ok": True, "devices": len(host.devices()), "ts": time.time()}


@router.get("/devices")
async def devices(request: Request) -> dict[str, Any]:
    return {"devices": _host().devices()}


@router.get("/audit")
async def audit(request: Request) -> dict[str, Any]:
    return {"audit": _host().audit()[-50:], "events": _host().events()[-20:]}


@router.post("/devices/claim")
async def claim(request: Request) -> dict[str, Any]:
    """``{session_key, device_id|null}`` — set or clear a session's device claim.

    The Desktop pane claims on last-focus (device identity comes from the socket, not the pane,
    for chat sessions; the pane POST is the explicit override path)."""
    body = await request.json()
    session_key = str(body.get("session_key") or "").strip()
    if not session_key:
        raise HTTPException(status_code=400, detail="session_key required")
    device_id = body.get("device_id")
    host = _host()
    if device_id not in (None, "") and host.get_device(str(device_id)) is None:
        raise HTTPException(status_code=404, detail=f"unknown device: {device_id}")
    host.claim(session_key, str(device_id) if device_id else None)
    return {"ok": True, "session_key": session_key, "device_id": device_id or None}


@router.get("/devices/claim")
async def get_claim(request: Request) -> dict[str, Any]:
    session_key = request.query_params.get("session_key", "")
    if not session_key:
        raise HTTPException(status_code=400, detail="session_key required")
    host = _host()
    device = host.route_device(session_key, default_device=str(host.config("default_device", "") or ""))
    return {"session_key": session_key, "claimed": host.claim_for(session_key),
            "routing_to": device.device_id if device is not None else None}


def _register_prompt_event(host, device_id: str, frame: dict[str, Any]) -> None:
    """Track a device prompt_request so the Desktop pane can list and answer it.
    Malformed frames are ignored (the record_event ring keeps the raw entry either way)."""
    prompt_id = frame.get("id")
    data = frame.get("data")
    if not isinstance(prompt_id, str) or not prompt_id or not isinstance(data, dict):
        return
    kind = str(data.get("prompt_kind") or "")
    if kind not in ("secret", "text", "save_login", "consent"):
        logger.debug("local-run: unknown prompt kind %r from %s", kind, device_id)
        return
    host.register_prompt(prompt_id, device_id, kind, data)


@router.get("/prompts")
async def list_prompts(request: Request) -> dict[str, Any]:
    """Device prompts waiting for a human (vault master password / 2FA code / save-login /
    payment-card or command-approval consent). The Desktop pane polls this and renders one form
    per kind; only the REQUEST is visible here — answers travel one way."""
    return {"prompts": _host().prompts()}


@router.post("/prompts/answer")
async def answer_prompt(request: Request) -> dict[str, Any]:
    """``{prompt_id, value}`` — the pane's answer; see toolhost/prompts.py for the
    per-kind value shape. 404 when the wait is already gone (expired/declined/device left)."""
    body = await request.json()
    prompt_id = str(body.get("prompt_id") or "").strip()
    if not prompt_id:
        raise HTTPException(status_code=400, detail="prompt_id required")
    host = _host()
    prompt = host.take_prompt(prompt_id)
    if prompt is None:
        raise HTTPException(status_code=404, detail=f"no pending prompt: {prompt_id}")
    proto = _load_pinned("protocol")
    frame = proto.encode_frame(proto.build_prompt_answer(prompt_id, body.get("value")))
    device = host.online_device(prompt.device_id)
    if device is None or (device.transport != "poll" and (device.loop is None or device.loop.is_closed())):
        raise HTTPException(status_code=410, detail="device is offline")
    try:
        if device.transport == "poll":
            host.enqueue_poll_frame(prompt.device_id, frame)
        else:
            await asyncio.wait_for(asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(device.ws.send_text(frame), device.loop)), timeout=10)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"device send failed: {exc}") from exc
    return {"ok": True, "prompt_id": prompt_id}


@router.websocket("/ws")
async def toolhost_ws(ws: WebSocket) -> None:
    host = _host()
    if _refusal(ws, host, websocket=True):
        # Close before accept: the client sees the same 403 handshake answer as the consent gate.
        await ws.close(code=4403)
        return
    await ws.accept(subprotocol=getattr(ws, "_hermes_ws_subprotocol", None))
    device_id = ""
    try:
        hello = await _recv_frame(ws, HELLO_TIMEOUT_SECS)
        if hello is None or hello.get("t") != "hello":
            await ws.close(code=4400)
            return
        device_id = str(hello.get("device_id") or "").strip()
        if not device_id:
            await ws.close(code=4400)
            return
        loop = asyncio.get_running_loop()
        host.attach(device_id, ws, loop, hello)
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
    host.resolve_pending(frame)


def _handle_device_event(host, device_id: str, frame: dict) -> None:
    # process_notification events only reach this ring (and /audit): the gateway delivers
    # background-process completions from its own per-process watchers (README, "Processes").
    host.record_event(device_id, frame)
    if frame.get("kind") == "prompt_request":
        _register_prompt_event(host, device_id, frame)


_FRAME_HANDLERS = {"result": _handle_result, "event": _handle_device_event}
# chunk payloads land in v2.1 (process output relay UI); hello = duplicate after resume.
_IGNORED_FRAMES = frozenset({"chunk", "pong", "hello"})


def _apply_device_frame(host, device_id: str, frame: dict[str, Any]) -> None:
    """One device-originated frame, from either transport (WS ``_serve`` or POST /poll/frame):
    liveness refresh + dispatch by ``t``."""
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


# ── long-poll transport (plan §2 proxy fallback) ─────────────────────────────
# Some reverse proxies in front of a remote gateway refuse WS upgrades. The
# same protocol then rides plain HTTPS: POST /poll/hello registers the device,
# GET /poll/work long-polls for gateway→device call frames (25s default hold,
# the plan's cadence), POST /poll/frame returns device→gateway result/event
# frames. Liveness is the poll cadence (host.POLL_STALE_SECS), not a socket.

POLL_WAIT_DEFAULT_SECS = 25.0
POLL_WAIT_MAX_SECS = 50.0


def _poll_authorize(request: Request, host) -> None:
    """The device gate of ``/ws`` (see the module docstring), as HTTP 401."""
    reason = _refusal(request, host, websocket=False)
    if reason:
        raise HTTPException(status_code=401, detail=reason)


async def _poll_body(request: Request) -> Any:
    """The JSON body, capped at one frame plus its envelope (413 past it, before buffering more)."""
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


@router.post("/poll/hello")
async def poll_hello(request: Request) -> dict[str, Any]:
    """Register a long-poll device with the same ``hello`` frame the WS handshake
    sends. Re-registration (reconnect after a restart) replaces the old poll
    session, settles its in-flight calls and closes any stale WS the device left behind."""
    host = _host()
    _poll_authorize(request, host)
    body = await _poll_body(request)
    hello = body.get("hello") if isinstance(body, dict) else None
    if not isinstance(hello, dict) or hello.get("t") != "hello":
        raise HTTPException(status_code=400, detail="hello frame required")
    device_id = str(hello.get("device_id") or "").strip()
    if not device_id:
        raise HTTPException(status_code=400, detail="device_id required")
    host.attach_poll(device_id, asyncio.get_running_loop(), hello, queue.SimpleQueue())
    logger.info("local-run: poll device %s registered", device_id)
    return {"ok": True, "heartbeat_secs": PING_INTERVAL_SECS}


@router.get("/poll/work")
async def poll_work(request: Request) -> dict[str, Any]:
    """Long-poll for queued call frames: holds up to ``wait`` seconds (default 25,
    cap 50 — under typical proxy read timeouts), returns ``{"frames": [...]}``
    (JSON strings, protocol-verbatim) as soon as one lands. An empty list just
    means "poll again" — the request itself is the heartbeat."""
    host = _host()
    _poll_authorize(request, host)
    device_id = request.query_params.get("device_id", "")
    device = host.get_device(device_id) if device_id else None
    if device is None or device.transport != "poll" or device.outbox is None:
        raise HTTPException(status_code=404, detail="no poll registration (POST /poll/hello first)")
    host.touch(device_id)
    try:
        wait = float(request.query_params.get("wait", POLL_WAIT_DEFAULT_SECS))
    except ValueError:
        wait = POLL_WAIT_DEFAULT_SECS
    wait = min(max(wait, 0.0), POLL_WAIT_MAX_SECS)
    # SimpleQueue is not asyncio-aware: poll it on the loop at relay-latence
    # (50ms ≪ the 25s hold this endpoint exists to wait out).
    deadline = time.monotonic() + wait
    frames: list[str] = []
    while True:
        try:
            frames.append(device.outbox.get_nowait())
            break
        except queue.Empty:
            if time.monotonic() >= deadline:
                return {"frames": []}
            await asyncio.sleep(min(0.05, deadline - time.monotonic()))
    while True:
        try:
            frames.append(device.outbox.get_nowait())
        except queue.Empty:
            break
    return {"frames": frames}


@router.post("/poll/frame")
async def poll_frame(request: Request) -> dict[str, Any]:
    """One device→gateway frame (``{"device_id", "frame"}``): result, event, pong,
    prompt_request — handled exactly like the WS receive path."""
    host = _host()
    _poll_authorize(request, host)
    body = await _poll_body(request)
    device_id = str(body.get("device_id") or "") if isinstance(body, dict) else ""
    frame = body.get("frame") if isinstance(body, dict) else None
    if host.get_device(device_id) is None:
        raise HTTPException(status_code=404, detail=f"unknown device: {device_id}")
    if not isinstance(frame, dict):
        raise HTTPException(status_code=400, detail="frame must be an object with a string 't'")
    _apply_device_frame(host, device_id, frame)
    return {"ok": True}
