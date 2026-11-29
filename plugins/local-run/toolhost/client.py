"""Persistent dial-out WebSocket client: gateway ``call`` frames → local registry.

The device never listens; it dials the gateway (``LOCALRUN_WS_URL``), registers
with ``hello``, then serves ``call`` / ``cancel`` / ``prompt_answer`` / ``ping``
frames until the socket dies, and reconnects with capped exponential backoff.
All frames go through ``_codec`` (the shared ``protocol.py``), so both peers
validate the same envelope.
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
from websockets.exceptions import InvalidStatus

from ._codec import (
    MAX_FRAME_BYTES, FrameError, build_chunk, build_hello, decode_frame,
    encode_frame, frame_from_gateway,
)
from .config import HostConfig, redact_url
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
# Handshake refusals the retry loop can never fix: the bearer/token or the
# single-use remote ticket this process was spawned with is spent or wrong.
# The child exits with EX_TEMPFAIL so the Desktop supervisor respawns it —
# the fresh spawn re-evaluates the bridge env (a remote OAuth gateway mints a
# fresh ticket per spawn).
AUTH_REFUSAL_STATUSES = frozenset({401, 403})
AUTH_EXIT_CODE = 75


class AuthRejected(RuntimeError):
    """This spawn's credential can never work again: exit for a supervisor respawn."""


class HandshakeRefused(AuthRejected):
    """The gateway (or a proxy in front of it) answered the WS upgrade with an HTTP refusal.
    Under ``LOCALRUN_TRANSPORT=auto`` this is the one failure that switches to long-poll."""


class TicketSpent(AuthRejected):
    """A ticketed session ended or failed after its single-use ticket was presented; only a
    respawn (fresh ticket) can reconnect. The WS transport itself worked."""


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
        logger.debug("runtime version unavailable: %s", exc, exc_info=True)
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
        # A ?ticket= URL carries single-use gateway auth minted for THIS spawn: the
        # first dial consumes it, so every later in-process retry would present a
        # spent ticket and draw a 403 (the gateway's ticket middleware, which the
        # reverse proxy relabels with its own Server header). Fail to the supervisor
        # instead — exit 75 makes it mint a fresh ticket and respawn. Unticketed
        # dials (direct/LAN URLs) keep the backoff loop: nothing to re-mint.
        ticketed = "ticket=" in self.config.ws_url
        while not self._stopping:
            try:
                await self._session()
                attempt = 0
                if ticketed and not self._stopping:
                    raise TicketSpent("ticketed session ended; the ticket is spent — "
                                      "respawn needs a freshly minted one")
            except asyncio.CancelledError:
                raise
            except AuthRejected:
                raise
            except Exception as exc:
                if self._stopping:
                    break
                logger.warning("connection ended: %s: %s", type(exc).__name__, exc, exc_info=True)
                if ticketed:
                    raise TicketSpent(f"ticketed connection failed ({type(exc).__name__}); "
                                      "the ticket is spent — respawn needs a fresh one") from exc
            if self._stopping:
                break
            delay = next_backoff(attempt)
            attempt += 1
            logger.info("reconnecting in %.2fs (attempt %d)", delay, attempt)
            try:
                # stop() sets _wake; a timeout just means "retry now".
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            if self._stopping:
                break
        logger.info("stopped")

    async def _session(self) -> None:
        headers = list((self.config.ws_headers or {}).items())
        if not any(str(name).lower() == "authorization" for name, _ in headers):
            headers.append(("Authorization", f"Bearer {self.config.token}"))
        elif self.config.token:
            # The remote session's Authorization already rides the proxy/gateway
            # auth layer; the plugin-layer token keeps its dedicated header slot
            # (api._authorize prefers x-local-run-token over the bearer).
            headers.append(("x-local-run-token", self.config.token))
        if self.config.ws_headers:
            logger.info("dialing with %d bridge header(s): %s",
                        len(self.config.ws_headers), ", ".join(sorted(self.config.ws_headers)))
        logger.info("connecting to %s as %s", redact_url(self.config.ws_url), self.config.device_id)
        try:
            ws_ctx = await connect(
                self.config.ws_url,
                additional_headers=headers,
                open_timeout=HELLO_OK_TIMEOUT_SECONDS,
                max_size=MAX_FRAME_BYTES,
                # The gateway owns keepalive (application-level ping frames).
                ping_interval=None,
                ping_timeout=None,
            )
        except InvalidStatus as exc:
            status = getattr(exc, "status_code", None) or getattr(
                getattr(exc, "response", None), "status_code", None)
            if status in AUTH_REFUSAL_STATUSES:
                response = getattr(exc, "response", None)
                headers = getattr(response, "headers", None) or {}
                origin = headers.get("server") or headers.get("www-authenticate") or "unknown"
                logger.error("handshake refused by %r (reason: %s)",
                             origin, getattr(response, "reason_phrase", None))
                raise HandshakeRefused(
                    f"gateway refused the handshake (HTTP {status}); the credential or "
                    "single-use ticket for this spawn is spent — a respawn needs a fresh one"
                ) from exc
            raise
        async with ws_ctx as ws:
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
        except TimeoutError as exc:
            raise ConnectionError("hello_ok timed out") from exc
        frame = decode_frame(raw)
        if frame is None or frame.get("t") != "hello_ok":
            raise ConnectionError(f"expected hello_ok, got {frame!r}")
        logger.info("registered (heartbeat_secs=%s)", frame.get("heartbeat_secs"))

    async def _serve(self, ws) -> None:
        while not self._stopping:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=INBOUND_DEAD_SECONDS)
            except TimeoutError:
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
        handler = self._FRAME_HANDLERS.get(kind)
        if handler is None:
            logger.debug("ignoring unknown frame type %r", kind)
            return
        await handler(self, ws, frame)

    async def _on_ping(self, ws, frame: dict[str, Any]) -> None:
        await ws.send(encode_frame({"t": "pong"}))

    async def _on_prompt_answer(self, ws, frame: dict[str, Any]) -> None:
        self.prompts.answer(frame.get("id") or "", frame.get("value"))

    async def _on_call(self, ws, frame: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()

        def send_chunk(call_id: str, data: str) -> None:
            future = asyncio.run_coroutine_threadsafe(
                self._maybe_send(ws, build_chunk(call_id, str(data))), loop)
            with contextlib.suppress(Exception):
                future.result(timeout=INBOUND_DEAD_SECONDS)

        # Submitted here, on the recv loop, so a cancel frame read next finds the call.
        wait = self.dispatcher.submit(frame, send_chunk, gate=self.prompts.gated)
        task = asyncio.create_task(self._finish_call(ws, frame, wait))
        self._call_tasks.add(task)
        task.add_done_callback(self._call_tasks.discard)

    async def _on_cancel(self, ws, frame: dict[str, Any]) -> None:
        self.dispatcher.cancel(frame["id"])
        logger.info("cancel %s", frame["id"])

    _FRAME_HANDLERS = {"ping": _on_ping, "prompt_answer": _on_prompt_answer,
                       "call": _on_call, "cancel": _on_cancel}

    async def _finish_call(self, ws, frame: dict[str, Any], wait) -> None:
        # The handler body runs in the dispatcher's pool; this coroutine only
        # awaits its outcome so the recv loop stays free for pings/cancels.
        result_frame = await asyncio.get_running_loop().run_in_executor(None, wait)
        await self._maybe_send(ws, result_frame)
        logger.info("call %s %s → %s", frame.get("id"), frame.get("tool"),
                    "ok" if result_frame.get("ok") else "error")

    async def _maybe_send(self, ws, frame: dict) -> bool:
        """Send on *ws* unless it is not the live socket (late result on a dead call);
        True when the frame went out."""
        if self._stopping or ws is not self._ws:
            logger.debug("dropping frame for stale connection: %s", frame.get("t"))
            return False
        try:
            await ws.send(encode_frame(frame))
        except Exception as exc:
            logger.warning("send failed (%s): %s", frame.get("t"), exc, exc_info=True)
            return False
        return True

    def _send_from_thread(self, frame: dict) -> None:
        """Thread-safe send for the process relay and prompt bridge; raises unless it went out."""
        loop = self._loop
        ws = self._ws
        if loop is None or ws is None or self._stopping:
            raise ConnectionError("not connected")
        future = asyncio.run_coroutine_threadsafe(self._maybe_send(ws, frame), loop)
        if not future.result(timeout=INBOUND_DEAD_SECONDS):
            raise ConnectionError(f"{frame.get('t')} frame not sent")
