"""Dashboard router for ``local-run``: the ToolHost dial-out socket + roster/claims API.

Mounted at ``/api/plugins/local-run/`` by the web server (loaded standalone, so NO relative
imports here — host/bus state comes through the pinned ``_hermes_localrun_host`` sys.modules
key, the same object the plugin package uses).

The WS route is the device boundary: auth = shared bearer (``settings.token``) until per-device
keys land (P7). The consent/disabled gate already ran before this router (PluginApiWebSocketGate
+ dashboard auth); this module only checks the token and the hello handshake.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket

logger = logging.getLogger("local-run.api")
router = APIRouter()

HELLO_TIMEOUT_SECS = 10.0
PING_INTERVAL_SECS = 20.0
# Two missed pings (40s) + margin: silence past this closes the socket. The device also pongs,
# so any live traffic resets the deadline.
DEAD_SECS = 65.0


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
    try:
        module = sys.modules.get("_hermes_localrun_host") or _load_pinned("host")
    except ImportError as exc:
        raise HTTPException(status_code=503, detail=f"local-run host unavailable: {exc}") from exc
    return module.get_host()


def _authorize(request_headers, host) -> Optional[str]:
    """None when authorized, else the refusal reason. Empty configured token = open LAN mode
    (the v1 behaviour on a home network): refuse only when a token IS configured."""
    expected = str(host.config("token", "") or "")
    if not expected:
        return None
    header = request_headers.get("authorization", "") if hasattr(request_headers, "get") else ""
    supplied = header.removeprefix("Bearer ").strip() if header.lower().startswith("bearer ") else ""
    if not supplied:
        supplied = str(request_headers.get("x-local-run-token", "") or "")
    return "bad-token" if supplied != expected else None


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


@router.websocket("/ws")
async def toolhost_ws(ws: WebSocket) -> None:
    host = _host()
    reason = _authorize(ws.headers, host)
    if reason:
        # Close before accept: the client sees the same 403 handshake answer as the consent gate.
        await ws.close(code=4403)
        return
    await ws.accept()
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
    try:
        frame = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return frame if isinstance(frame, dict) else None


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
            kind = frame.get("t")
            host.touch(device_id)
            if kind == "result":
                host.resolve_pending(frame)
            elif kind == "event":
                host.record_event(device_id, frame)
            elif kind in ("chunk", "pong"):
                pass  # chunk payloads land in v2.1 (process output relay UI); ack-and-ignore now
            elif kind == "hello":
                continue  # duplicate hello after resume: last_seen already touched
            else:
                logger.debug("local-run: ignoring frame %r from %s", kind, device_id)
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
            return
