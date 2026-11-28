"""Relay ``tools.process_registry`` completion notifications as ``event`` frames.

A daemon thread polls the registry's completion queue ~1/s and hands each
queued notification to the client's send callback as a
``{"t":"event","kind":"process_notification",...}`` frame. The queue is the
gateway/CLI drain surface; consuming it here means a background process
started on this device reports its completion to the remote gateway brain.
Anything not JSON-safe is coerced with ``default=str`` by the codec.
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger("toolhost")

POLL_INTERVAL_SECONDS = 1.0


def _registry():
    from tools.process_registry import process_registry
    return process_registry


def live_process_ids() -> list[str]:
    """Ids of processes still running in the registry (hello resume payload)."""
    try:
        registry = _registry()
        with registry._lock:
            return [s.id for s in registry._running.values() if not s.exited]
    except Exception as exc:
        logger.warning("live_process_ids failed: %s", exc, exc_info=True)
        return []


class ProcessNotificationRelay:
    """Polls the completion queue and emits event frames via ``send``.

    ``send(frame_dict)`` may raise while the socket is down: dropped events are
    lost (the device re-declares live processes in the next ``hello``), never
    retried — the queue is destructive to read, and replaying a stale
    completion into a new session would double-notify.
    """

    def __init__(self, send: Callable[[dict], None],
                 poll_interval: float = POLL_INTERVAL_SECONDS):
        self._send = send
        self._interval = poll_interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop, name="toolhost-notify-relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=self._interval * 3)
        self._thread = None

    def drain_once(self) -> int:
        """Drain the queue once; returns the number of events emitted."""
        try:
            registry = _registry()
        except Exception as exc:
            logger.debug("process registry unavailable: %s", exc, exc_info=True)
            return 0
        emitted = 0
        completion_queue: queue.Queue = registry.completion_queue
        while True:
            try:
                notification = completion_queue.get_nowait()
            except queue.Empty:
                break
            emitted += self._emit(notification)
        return emitted

    def _emit(self, notification: Any) -> int:
        if not isinstance(notification, dict):
            logger.debug("dropping non-dict process notification: %r", notification)
            return 0
        frame = {
            "t": "event",
            "kind": "process_notification",
            "id": str(notification.get("session_id") or ""),
            "data": notification,
        }
        try:
            self._send(frame)
        except Exception as exc:
            logger.debug("process notification dropped (not connected?): %s", exc, exc_info=True)
            return 0
        return 1

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.drain_once()
            except Exception:
                logger.exception("process notification relay iteration failed")
