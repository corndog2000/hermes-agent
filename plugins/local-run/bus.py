"""Gateway-side RPC dispatch: a tool-override handler (sync worker thread) → ToolHost call.

The override handlers run on ``model_tools`` worker threads while the device sockets live on
the gateway's asyncio loop: the call frame goes over with ``run_coroutine_threadsafe`` and the
worker blocks on a thread-safe future until the device's result frame (or the tool's timeout)
settles it. Wire frames live in ``protocol.py`` (shared verbatim with the device).
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from concurrent.futures import Future as ThreadFuture
from typing import Any, Optional

try:  # loaded as a package submodule (PluginManager)
    from .host import Device, LocalRunHost
    from .protocol import build_call
except ImportError:  # file-located pinned loader (``__init__._load_sibling`` order guarantees both)
    _host_mod = sys.modules["_hermes_localrun_host"]
    _proto_mod = sys.modules["_hermes_localrun_protocol"]
    Device, LocalRunHost = _host_mod.Device, _host_mod.LocalRunHost
    build_call = _proto_mod.build_call

# Per-tool ceilings mirror the built-ins' own timeouts; the device additionally enforces the
# frame's timeout_secs around the handler, so this only bounds the gateway-side wait.
DEFAULT_TIMEOUT_SECS = 120.0
TOOL_TIMEOUTS: dict[str, float] = {
    "terminal": 600.0,
    "process_manage": 660.0,   # a `wait` sub-call can itself wait minutes
    "read_file": 60.0,
    "write_file": 60.0,
    "patch": 60.0,
    "search_files": 180.0,
    "execute_code": 600.0,
    "browser_exec": 900.0,
    # Vault fills can park on a pane prompt (≤300s device-side wait) plus the page work.
    "browser_vault": 360.0,
    "browser_dialog": 60.0,
    "browser_cdp": 330.0,
    "computer_use": 300.0,
}


class DeviceUnavailable(RuntimeError):
    """No online device; the caller decides fallback vs error."""


def dispatch_tool(host: LocalRunHost, device: Device, tool: str, args: dict[str, Any],
                  *, task_id: Optional[str] = None, session_id: Optional[str] = None) -> dict[str, Any]:
    """Send one call frame and block for the device's result.

    Returns ``{"ok": bool, "payload": str}``. Raises ``DeviceUnavailable`` when the device is
    already offline or its loop is gone (caller falls back); a timeout returns ``ok=False``
    with an error payload (the device may still finish — its late result is dropped)."""
    loop = device.loop
    # Poll devices deliver through the thread-safe outbox: no event loop needed.
    if device.transport != "poll" and (loop is None or loop.is_closed()):
        raise DeviceUnavailable(f"device {device.device_id} has no live event loop")
    if not device.reachable:
        raise DeviceUnavailable(f"device {device.device_id} is offline")

    call_id = host.new_call_id()
    frame = build_call(call_id, tool, args, TOOL_TIMEOUTS.get(tool, DEFAULT_TIMEOUT_SECS))
    if task_id:
        frame["task_id"] = task_id
    if session_id:
        frame["session_id"] = session_id
    future: ThreadFuture[dict[str, Any]] = ThreadFuture()
    if not host.register_pending(call_id, device.device_id, future):
        raise DeviceUnavailable(f"device {device.device_id} went offline before the call was registered")
    start = time.monotonic()
    timeout = frame["timeout_secs"] + 15.0  # device-side handler timeout + slack
    try:
        try:
            if device.transport == "poll":
                # Long-poll device: the frame waits in the outbox until its next
                # GET /poll/work (KeyError → the generic handler below fails the call).
                host.enqueue_poll_frame(device.device_id, json.dumps(frame, default=str))
            else:
                asyncio.run_coroutine_threadsafe(
                    device.ws.send_text(json.dumps(frame, default=str)), loop).result(timeout=15)
        except TimeoutError as exc:
            raise DeviceUnavailable(f"device {device.device_id} stalled accepting the frame") from exc
        try:
            result = future.result(timeout=timeout)
        except TimeoutError:
            # Drop the pending entry so the device's late result is simply discarded.
            host.remove_pending(call_id)
            result = {"ok": False, "error": f"local-run: {tool} timed out waiting for device {device.device_id}"}
    except DeviceUnavailable:
        raise
    except Exception as exc:  # socket died between the ws check and the send
        host.resolve_pending({"id": call_id, "ok": False, "error": f"local-run: send failed: {exc}"})
        raise DeviceUnavailable(f"device {device.device_id} send failed: {exc}") from exc
    host.audit_tool(tool, device.device_id, bool(result.get("ok")), int((time.monotonic() - start) * 1000))
    if result.get("ok"):
        host.note_used(device.device_id)
    return result
