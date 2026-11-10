"""Wire frames for the local-run RPC channel (gateway ⇄ ToolHost).

One JSON object per WebSocket text frame. Shared verbatim by the gateway plugin and the
device-side ``toolhost`` package (which imports it over PYTHONPATH), so the codec has exactly
one definition. Frame kinds:

  hello      device → gateway, first frame after connect: identity + live process ids (resume)
  hello_ok   gateway → device, registration accepted
  call       gateway → device: invoke a registry tool with args
  chunk      device → gateway: incremental output for a streaming call
  result     device → gateway: terminal outcome of a call (ok/error)
  cancel     gateway → device: best-effort abort of an in-flight call
  event          device → gateway: out-of-band notification (process completion, prompt request)
  prompt_answer  gateway → device: the user's answer to a pending prompt_request event
  ping/pong      gateway keepalive; two missed pings drops the connection
"""
from __future__ import annotations

import json
from typing import Any, Optional

MAX_FRAME_BYTES = 8 * 1024 * 1024

FRAME_TYPES = frozenset({"hello", "hello_ok", "call", "chunk", "result", "cancel", "event",
                         "prompt_answer", "ping", "pong"})
# Frames that carry a call id and must always have one.
_ID_REQUIRED = frozenset({"call", "chunk", "result", "cancel", "prompt_answer"})
# Frames only the device may send, and only the gateway (direction guard on both ends).
_FROM_DEVICE = frozenset({"hello", "chunk", "result", "event", "pong"})
_FROM_GATEWAY = frozenset({"hello_ok", "call", "cancel", "prompt_answer", "ping"})

PROTOCOL_VERSION = 1


class FrameError(ValueError):
    """A frame is not a decodable/valid protocol object."""


def encode_frame(frame: dict[str, Any]) -> str:
    kind = frame.get("t")
    if kind not in FRAME_TYPES:
        raise FrameError(f"unknown frame type: {kind!r}")
    if kind in _ID_REQUIRED and not isinstance(frame.get("id"), str):
        raise FrameError(f"{kind} frame requires a string 'id'")
    if kind == "result":
        if "ok" not in frame:
            raise FrameError("result frame requires 'ok'")
        if frame["ok"] and "payload" not in frame:
            raise FrameError("successful result frame requires 'payload'")
        if not frame["ok"] and not frame.get("error"):
            raise FrameError("failed result frame requires 'error'")
    data = json.dumps(frame, ensure_ascii=False, default=str)
    if len(data.encode("utf-8")) > MAX_FRAME_BYTES:
        raise FrameError(f"frame exceeds {MAX_FRAME_BYTES} bytes")
    return data


def decode_frame(raw: str | bytes) -> Optional[dict[str, Any]]:
    """Parse one frame; ``None`` for empty input, :class:`FrameError` for malformed content.

    Unknown ``t`` values decode fine (forward compatibility: peers ignore what they do not
    know); everything else about the envelope is validated here so downstream code can trust
    ``frame["t"]`` and the id/payload shape.
    """
    if not raw:
        return None
    if isinstance(raw, bytes):
        if len(raw) > MAX_FRAME_BYTES:
            raise FrameError("frame too large")
        raw = raw.decode("utf-8", "replace")
    elif len(raw.encode("utf-8", "replace")) > MAX_FRAME_BYTES:
        raise FrameError("frame too large")
    try:
        frame = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise FrameError(f"frame is not JSON: {exc}") from exc
    if not isinstance(frame, dict) or not isinstance(frame.get("t"), str):
        raise FrameError("frame must be an object with a string 't'")
    kind = frame["t"]
    if kind in _ID_REQUIRED and not isinstance(frame.get("id"), str):
        raise FrameError(f"{kind} frame requires a string 'id'")
    if kind == "result":
        if "ok" not in frame:
            raise FrameError("result frame requires 'ok'")
        if frame["ok"] and "payload" not in frame:
            raise FrameError("successful result frame requires 'payload'")
        if not frame["ok"] and not frame.get("error"):
            raise FrameError("failed result frame requires 'error'")
    return frame


def frame_from_device(kind: str) -> bool:
    """Direction guard: whether ``kind`` is a device→gateway frame (unknown kinds: allowed, ignored)."""
    return kind in _FROM_DEVICE


def frame_from_gateway(kind: str) -> bool:
    return kind in _FROM_GATEWAY


def build_hello(device_id: str, name: str, os_name: str, platform: str, *,
                host_version: str = "", runtime_version: str = "",
                processes: Optional[list[Any]] = None) -> dict[str, Any]:
    return {
        "t": "hello", "device_id": device_id, "name": name, "os": os_name, "platform": platform,
        "host_version": host_version, "runtime_version": runtime_version, "protocol": PROTOCOL_VERSION,
        "processes": processes or [],
    }


def build_call(call_id: str, tool: str, args: dict[str, Any], timeout_secs: float) -> dict[str, Any]:
    return {"t": "call", "id": call_id, "tool": tool, "args": args, "timeout_secs": timeout_secs}


def build_result(call_id: str, payload: str) -> dict[str, Any]:
    return {"t": "result", "id": call_id, "ok": True, "payload": payload}


def build_error(call_id: str, error: str) -> dict[str, Any]:
    return {"t": "result", "id": call_id, "ok": False, "error": error}


def build_chunk(call_id: str, data: str) -> dict[str, Any]:
    return {"t": "chunk", "id": call_id, "data": data}


def build_prompt_answer(prompt_id: str, value: Any) -> dict[str, Any]:
    """The gateway's answer to a device ``prompt_request`` event. ``value`` is the
    prompt kind's answer shape (see toolhost/prompts.py); None means declined/expired."""
    return {"t": "prompt_answer", "id": prompt_id, "value": value}
