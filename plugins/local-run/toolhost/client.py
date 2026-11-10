"""Persistent dial-out WebSocket client: gateway ``call`` frames → local registry.

The device never listens; it dials the gateway (``LOCALRUN_WS_URL``), registers
with ``hello``, then serves ``call`` / ``cancel`` / ``ping`` frames until the
socket dies, and reconnects with capped exponential backoff. All frames go
through ``_codec`` (the shared ``protocol.py``), so both peers validate the
same envelope.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import logging.handlers
import platform
import random
import sys
from typing import Any, Callable, Optional

from websockets.asyncio.client import connect

from ._codec import (
    MAX_FRAME_BYTES, FrameError, build_chunk, build_hello, decode_frame,
    encode_frame, frame_from_gateway,
)
from .config import HostConfig
from .dispatch import ToolDispatcher
from .process_relay import ProcessNotificationRelay, live_process_ids
from .prompts import PromptBridge

logger = logging.getLogger("toolhost")

BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 30.0
BACKOFF_JITTER_SECONDS = 0.5
HELLO_OK_TIMEOUT_SECONDS = 10.0
# The gateway pings every 20s; nothing inbound for this long means the socket
# is a black hole (half-open TCP), so drop it and reconnect.
INBOUND_DEAD_SECONDS = 60.0
MAX_SENDERS = 4


def next_backoff(attempt: int, rng: Callable[[], float] = random.random) -> float:
    """Delay before reconnect attempt *attempt* (0-based): 1s doubling, capped
    at 30s, plus 0-500 ms jitter to de-synchronize a fleet behind one gateway."""
    delay = min(BACKOFF_BASE_SECONDS * (2 ** attempt), BACKOFF_CAP_SECONDS)
    return delay + rng() * BACKOFF_JITTER_SECONDS


def runtime_version() -> str:
    """The repo's own version string (install stamp / git), for the hello frame."""
    try:
        from hermes_cli.version_info import get_version_info
        return get_version_info().display_version
    except Exception as exc:
        logger.debug("runtime version unavailable: %s", exc)
        return "unknown"


def configure_logging(state_dir) -> None:
    """stderr + ``<state_dir>/toolhost.log`` (rotating, 2 x 2 MiB).

    A host that cannot open its log file (read-only home, another process
    mid-rotation on Windows) still logs to stderr — the supervisor scrapes
    stderr, so file logging is a convenience, never a dependency.
    """
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    if logger.handlers:
        return
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.INFO)
    stderr_handler.setFormatter(logging.Formatter("toolhost: %(message)s"))
    logger.addHandler(stderr_handler)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            state_dir / "toolhost.log", maxBytes=2 * 1024 * 1024, backupCount=2,
            encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(file_handler)
    except OSError as exc:
        logger.warning("file logging disabled (%s): %s", state_dir / "toolhost.log", exc)


class ToolhostClient:
    """Blocking, self-reconnecting device client. ``run_forever()`` until ``stop()``."""

    def __init__(self, config: HostConfig, *,
                 dispatcher: Optional[ToolDispatcher] = None,
                 host_version: str = ""):
        self.config = config
        self.dispatcher = dispatcher or ToolDispatcher(max_workers=MAX_SENDERS)
        self.host_version = host_version
        self._stopping = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws = None
        self._wake: Optional[asyncio.Event] = None
        self._relay = ProcessNotificationRelay(self._send_from_thread)
        self.prompts = PromptBridge(self._send_from_thread)
        self._call_tasks: set[asyncio.Task] = set()

    # ---- lifecycle ----------------------------------------------------

    def run_forever(self) -> None:
        """Serve until :meth:`stop` (or a KeyboardInterrupt). Blocking."""
        configure_logging(self.config.state_dir)
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            loop.run_until_complete(self._run())
        except KeyboardInterrupt:
            logger.info("interrupted; shutting down")
        finally:
            self._relay.stop()
            self.dispatcher.shutdown(wait=False)
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
            self._loop = None

    def stop(self) -> None:
        """Request a clean exit and wake the reconnect sleep. Thread-safe."""
        self._stopping = True
        loop = self._loop
        if loop is None:
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._wake_and_close)

    def _wake_and_close(self) -> None:
        if self._wake is not None:
            self._wake.set()
        if self._ws is not None:
            with contextlib.suppress(RuntimeError):
                self._loop.create_task(self._ws.close())

    async def _run(self) -> None:
        self._wake = asyncio.Event()
        attempt = 0
        while not self._stopping:
            try:
                await self._session()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._stopping:
                    break
                logger.warning("connection ended: %s: %s", type(exc).__name__, exc)
            if self._stopping:
                break
            delay = next_backoff(attempt)
            attempt += 1
            logger.info("reconnecting in %.2fs (attempt %d)", delay, attempt)
            try:
                # stop() sets _wake; a timeout just means "retry now".
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            if self._stopping:
                break
        logger.info("stopped")

    async def _session(self) -> None:
        headers = [("Authorization", f"Bearer {self.config.token}")]
        logger.info("connecting to %s as %s", self.config.ws_url, self.config.device_id)
        async with connect(
            self.config.ws_url,
            additional_headers=headers,
            open_timeout=HELLO_OK_TIMEOUT_SECONDS,
            max_size=MAX_FRAME_BYTES,
            # The gateway owns keepalive (application-level ping frames).
            ping_interval=None,
            ping_timeout=None,
        ) as ws:
            self._ws = ws
            try:
                await self._handshake(ws)
                self._relay.start()
                await self._serve(ws)
            finally:
                self._ws = None
                self._relay.stop()
                # Nobody on the far side can answer now: fail every open prompt closed
                # instead of leaving its worker parked until the wait timeout.
                self.prompts.fail_all()

    async def _handshake(self, ws) -> None:
        hello = build_hello(
            self.config.device_id, self.config.device_name,
            platform.system(), sys.platform,
            host_version=self.host_version, runtime_version=runtime_version(),
            processes=live_process_ids(),
        )
        await ws.send(encode_frame(hello))
        logger.info("hello sent (%d live processes); awaiting hello_ok", len(hello["processes"]))
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=HELLO_OK_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise ConnectionError("hello_ok timed out") from exc
        frame = decode_frame(raw)
        if frame is None or frame.get("t") != "hello_ok":
            raise ConnectionError(f"expected hello_ok, got {frame!r}")
        logger.info("registered (heartbeat_secs=%s)", frame.get("heartbeat_secs"))

    async def _serve(self, ws) -> None:
        while not self._stopping:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=INBOUND_DEAD_SECONDS)
            except asyncio.TimeoutError:
                raise ConnectionError(f"no inbound frames for {INBOUND_DEAD_SECONDS:g}s")
            try:
                frame = decode_frame(raw)
            except FrameError as exc:
                logger.warning("dropping malformed frame: %s", exc)
                continue
            if frame is None:
                continue
            await self._handle_frame(ws, frame)

    async def _handle_frame(self, ws, frame: dict[str, Any]) -> None:
        kind = frame["t"]
        if not frame_from_gateway(kind):
            logger.debug("ignoring device-direction frame %r from peer", kind)
            return
        if kind == "ping":
            await ws.send(encode_frame({"t": "pong"}))
        elif kind == "prompt_answer":
            self.prompts.answer(frame.get("id") or "", frame.get("value"))
        elif kind == "call":
            task = asyncio.create_task(self._run_call(ws, frame))
            self._call_tasks.add(task)
            task.add_done_callback(self._call_tasks.discard)
        elif kind == "cancel":
            call_id = frame.get("id")
            if isinstance(call_id, str):
                self.dispatcher.cancel(call_id)
                logger.info("cancel %s (stop-relay; running handler is not killed)", call_id)
        else:
            logger.debug("ignoring unknown frame type %r", kind)

    async def _run_call(self, ws, frame: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()
        connection = ws

        def send_chunk(call_id: str, data: str) -> None:
            future = asyncio.run_coroutine_threadsafe(
                self._maybe_send(connection, build_chunk(call_id, str(data))), loop)
            with contextlib.suppress(Exception):
                future.result(timeout=INBOUND_DEAD_SECONDS)

        # The handler body runs in the dispatcher's pool; this coroutine only
        # awaits its outcome so the recv loop stays free for pings/cancels.
        result_frame = await loop.run_in_executor(
            None, lambda: self.dispatcher.run(frame, send_chunk, gate=self.prompts.gated))
        await self._maybe_send(connection, result_frame)
        logger.info("call %s %s → %s", frame.get("id"), frame.get("tool"),
                    "ok" if result_frame.get("ok") else "error")

    async def _maybe_send(self, ws, frame: dict) -> None:
        """Send on *ws* unless it is not the live socket (late result on a dead call)."""
        if self._stopping or ws is not self._ws:
            logger.debug("dropping frame for stale connection: %s", frame.get("t"))
            return
        try:
            await ws.send(encode_frame(frame))
        except Exception as exc:
            logger.debug("send failed (%s): %s", frame.get("t"), exc)

    def _send_from_thread(self, frame: dict) -> None:
        """Thread-safe send used by the process-notification relay."""
        loop = self._loop
        ws = self._ws
        if loop is None or ws is None or self._stopping:
            raise ConnectionError("not connected")
        future = asyncio.run_coroutine_threadsafe(self._maybe_send(ws, frame), loop)
        future.result(timeout=INBOUND_DEAD_SECONDS)
