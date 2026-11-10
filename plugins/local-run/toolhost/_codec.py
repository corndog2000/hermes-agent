"""Single import point for the shared frame codec.

``protocol.py`` lives at the plugin root and reaches us via PYTHONPATH (the
Electron supervisor exports plugin-dir + repo-root). The relative fallback
keeps ``toolhost`` importable when it is loaded as a subpackage of the plugin
directory without that PYTHONPATH entry.
"""
from __future__ import annotations

try:
    import protocol
except ImportError:  # pragma: no cover - depends on launch PYTHONPATH
    from . import protocol  # type: ignore[no-redef]

FrameError = protocol.FrameError
MAX_FRAME_BYTES = protocol.MAX_FRAME_BYTES
encode_frame = protocol.encode_frame
decode_frame = protocol.decode_frame
frame_from_gateway = protocol.frame_from_gateway
build_hello = protocol.build_hello
build_result = protocol.build_result
build_error = protocol.build_error
build_chunk = protocol.build_chunk

__all__ = [
    "MAX_FRAME_BYTES",
    "FrameError",
    "build_chunk",
    "build_error",
    "build_hello",
    "build_result",
    "decode_frame",
    "encode_frame",
    "frame_from_gateway",
]
