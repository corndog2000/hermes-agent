"""Gateway-side RPC dispatch: a tool-override handler (sync worker thread) → ToolHost call.

The override handlers run on ``model_tools`` worker threads while the device sockets live on
the gateway's asyncio loop: the call frame goes over with ``run_coroutine_threadsafe`` and the
worker waits on a thread-safe future until the device's result frame (or the tool's timeout)
settles it, checking the tool thread's interrupt between short slices so a user's /stop
cancels the device call. Wire frames live in ``protocol.py`` (shared verbatim with the device).
"""
from __future__ import annotations

import asyncio
import sys
import time
from concurrent.futures import Future as ThreadFuture
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Optional

try:  # loaded as a package submodule (PluginManager)
    from .host import Device, LocalRunHost
    from .protocol import FrameError, build_call, build_cancel, encode_frame
except ImportError:  # file-located pinned loader (``__init__._load_sibling`` order guarantees both)
    _host_mod = sys.modules["_hermes_localrun_host"]
    _proto_mod = sys.modules["_hermes_localrun_protocol"]
    Device, LocalRunHost = _host_mod.Device, _host_mod.LocalRunHost
    FrameError = _proto_mod.FrameError
    build_call, build_cancel, encode_frame = _proto_mod.build_call, _proto_mod.build_cancel, _proto_mod.encode_frame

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
    # Vault fills can park on a local Desktop prompt (≤300s device-side wait) plus the page work.
    "browser_vault": 360.0,
    "browser_dialog": 60.0,
    "browser_cdp": 330.0,
    "computer_use": 300.0,
}
SEND_TIMEOUT_SECS = 15.0
# The device asks its user before a call under its confirmation policy (a confirm, then possibly
# a consent; each wait capped at 300s, fail closed) with the handler's timeout paused: the
# gateway waits that long on top.
CONFIRM_WAIT_MAX_SECS = 2 * 300.0
# How often a waiting worker checks its interrupt flag and the device's liveness.
WAIT_SLICE_SECS = 0.25


class DeviceUnavailable(RuntimeError):
    """The call was never delivered (device offline, loop gone, send refused): it ran nowhere."""


class DeliveryUnknown(RuntimeError):
    """The send stalled: the device may or may not have the call. Never retried anywhere, so
    the tool cannot run twice."""


def dispatch_tool(host: LocalRunHost, device: Device, tool: str, args: dict[str, Any],
                  *, task_id: Optional[str] = None, session_id: Optional[str] = None) -> dict[str, Any]:
    """Send one call frame and block for the device's result.

    Returns ``{"ok": True, "payload": str | multimodal dict}`` or ``{"ok": False, "error": str}``
    (device error, timeout, disconnect mid-call, user interrupt). Raises ``DeviceUnavailable``
    when the frame was never delivered and ``DeliveryUnknown`` when the send stalled."""
    if device.transport != "poll" and (device.loop is None or device.loop.is_closed()):
        raise DeviceUnavailable(f"device {device.device_id} has no live event loop")
    call_id = host.new_call_id()
    frame = build_call(call_id, tool, args, TOOL_TIMEOUTS.get(tool, DEFAULT_TIMEOUT_SECS))
    if task_id:
        frame["task_id"] = task_id
    if session_id:
        frame["session_id"] = session_id
    try:
        frame_json = encode_frame(frame)
    except FrameError as exc:
        return {"ok": False, "error": f"local-run: {tool} call cannot be sent: {exc}"}
    future: ThreadFuture[dict[str, Any]] = ThreadFuture()
    if not host.register_pending(call_id, device, future):
        raise DeviceUnavailable(f"device {device.device_id} is offline")
    start = time.monotonic()
    try:
        _send(host, device, frame_json)
    except BaseException:
        host.remove_pending(call_id)
        raise
    result = _await_result(host, device, call_id, future, tool,
                           frame["timeout_secs"] + CONFIRM_WAIT_MAX_SECS + SEND_TIMEOUT_SECS)
    host.audit_tool(tool, device, bool(result.get("ok")), int((time.monotonic() - start) * 1000))
    return result


def _send(host: LocalRunHost, device: Device, frame_json: str) -> None:
    if device.transport == "poll":
        try:
            host.enqueue_poll_frame(device.device_id, frame_json)
        except LookupError as exc:
            raise DeviceUnavailable(f"device {device.device_id} cannot take the call: {exc}") from exc
        return
    try:
        sent = asyncio.run_coroutine_threadsafe(device.ws.send_text(frame_json), device.loop)
    except RuntimeError as exc:  # the loop closed after the check above
        raise DeviceUnavailable(f"device {device.device_id} has no live event loop") from exc
    try:
        sent.result(timeout=SEND_TIMEOUT_SECS)
    except FutureTimeout as exc:
        sent.cancel()
        raise DeliveryUnknown(
            f"local-run: sending the call to device {device.device_id} stalled for {SEND_TIMEOUT_SECS:.0f}s; "
            "it may or may not have run there, so it was not retried anywhere") from exc
    except Exception as exc:  # the socket died before the frame went out
        raise DeviceUnavailable(f"device {device.device_id} send failed: {exc}") from exc


def _await_result(host: LocalRunHost, device: Device, call_id: str, future: ThreadFuture[dict[str, Any]],
                  tool: str, timeout: float) -> dict[str, Any]:
    from tools.interrupt import is_interrupted

    deadline = time.monotonic() + timeout
    while True:
        try:
            return future.result(timeout=WAIT_SLICE_SECS)
        except FutureTimeout:
            pass
        if is_interrupted():
            host.remove_pending(call_id)  # a late result for this id is dropped
            _send_cancel(host, device, call_id)
            return {"ok": False, "error": f"local-run: {tool} interrupted; cancel sent to device {device.device_id}"}
        # Liveness check settles the future when a poll device stopped polling.
        host.online_device(device.device_id)
        if time.monotonic() >= deadline:
            host.remove_pending(call_id)
            return {"ok": False, "error": f"local-run: {tool} timed out waiting for device {device.device_id}"}


def _send_cancel(host: LocalRunHost, device: Device, call_id: str) -> None:
    """Best effort: the device may already be gone, and the interrupted error stands either way."""
    frame_json = encode_frame(build_cancel(call_id))
    try:
        if device.transport == "poll":
            host.enqueue_poll_frame(device.device_id, frame_json)
        elif device.loop is not None and not device.loop.is_closed():
            asyncio.run_coroutine_threadsafe(device.ws.send_text(frame_json), device.loop)
    except (LookupError, RuntimeError):
        pass
