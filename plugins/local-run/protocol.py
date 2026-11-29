"""Wire frames for the local-run RPC channel (gateway ⇄ ToolHost).

One JSON object per WebSocket text frame (or long-poll message). Shared verbatim by the gateway
plugin and the device-side ``toolhost`` package (which imports it over PYTHONPATH), so the codec
has exactly one definition. Frame kinds:

  hello      device → gateway, first frame after connect: identity + live process ids (resume)
  hello_ok   gateway → device, registration accepted
  call       gateway → device: invoke a registry tool with args
  chunk      device → gateway: incremental output for a streaming call
  result     device → gateway: terminal outcome of a call (ok/error)
  cancel     gateway → device: abort a queued or running call (the user's /stop)
  event          device → gateway: out-of-band notification (process completion, prompt request)
  prompt_answer  gateway → device: the user's answer to a pending prompt_request event
  ping/pong      gateway keepalive; two missed pings drops the connection

A successful ``result`` carries ``payload``: the tool's string result, or the registry's
multimodal envelope ``{"_multimodal": true, "content": [...], "text_summary"?: str}`` unchanged
(computer_use / browser screenshots), which the gateway hands back to the registry as a dict.
"""
from __future__ import annotations

import json
from typing import Any, Optional

# One frame on every path: the gateway WS receive cap, the long-poll body caps and the device's
# websockets ``max_size`` all read this, so a frame one side accepts the other can carry.
MAX_FRAME_BYTES = 16 * 1024 * 1024

FRAME_TYPES = frozenset({"hello", "hello_ok", "call", "chunk", "result", "cancel", "event",
                         "prompt_answer", "ping", "pong"})
# Frames that carry a call id and must always have one.
_ID_REQUIRED = frozenset({"call", "chunk", "result", "cancel", "prompt_answer"})
# Frames only the gateway may send (the device's direction guard).
_FROM_GATEWAY = frozenset({"hello_ok", "call", "cancel", "prompt_answer", "ping"})

# Announced in hello. 1 = shared bearer token (the only auth the gateway implements).
PROTOCOL_VERSION = 1


class FrameError(ValueError):
    """A frame is not a decodable/valid protocol object."""


def is_multimodal(payload: Any) -> bool:
    """The registry's multimodal result envelope (same predicate ``registry`` normalizes on)."""
    return (isinstance(payload, dict) and payload.get("_multimodal") is True
            and isinstance(payload.get("content"), list))


def _validate(frame: dict[str, Any]) -> None:
    kind = frame["t"]
    if kind in _ID_REQUIRED and not isinstance(frame.get("id"), str):
        raise FrameError(f"{kind} frame requires a string 'id'")
    if kind != "result":
        return
    if "ok" not in frame:
        raise FrameError("result frame requires 'ok'")
    if frame["ok"] and not (isinstance(frame.get("payload"), str) or is_multimodal(frame.get("payload"))):
        raise FrameError("successful result frame requires a string or multimodal 'payload'")
    if not frame["ok"] and not frame.get("error"):
        raise FrameError("failed result frame requires 'error'")


def encode_frame(frame: dict[str, Any]) -> str:
    kind = frame.get("t")
    if kind not in FRAME_TYPES:
        raise FrameError(f"unknown frame type: {kind!r}")
    _validate(frame)
    data = json.dumps(frame, ensure_ascii=False, default=str)
    size = len(data.encode("utf-8"))
    if size > MAX_FRAME_BYTES:
        raise FrameError(f"frame is {size} bytes, over the {MAX_FRAME_BYTES}-byte frame limit")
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
    _validate(frame)
    return frame


def frame_from_gateway(kind: str) -> bool:
    """Direction guard: whether ``kind`` is a gateway→device frame."""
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


def build_cancel(call_id: str) -> dict[str, Any]:
    return {"t": "cancel", "id": call_id}


def build_result(call_id: str, payload: str | dict[str, Any]) -> dict[str, Any]:
    """``payload``: the tool's string result or its multimodal envelope dict, never re-encoded."""
    return {"t": "result", "id": call_id, "ok": True, "payload": payload}


def build_error(call_id: str, error: str) -> dict[str, Any]:
    return {"t": "result", "id": call_id, "ok": False, "error": error}


def build_chunk(call_id: str, data: str) -> dict[str, Any]:
    return {"t": "chunk", "id": call_id, "data": data}


def build_prompt_answer(prompt_id: str, value: Any) -> dict[str, Any]:
    """The gateway's answer to a device ``prompt_request`` event. ``value`` is the
    prompt kind's answer shape (see toolhost/prompts.py); None means declined/expired."""
    return {"t": "prompt_answer", "id": prompt_id, "value": value}
