"""Relay ``tools.process_registry`` completion notifications as ``event`` frames.

A daemon thread runs while a gateway session is up. It polls the registry's
completion queue about once a second and hands each queued notification to the
client's send callback as a
``{"t":"event","kind":"process_notification",...}`` frame, so a background
process started on this device reports its completion to the remote gateway.
Anything not JSON-safe is coerced with ``default=str`` by the codec.
"""
from __future__ import annotations

import collections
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
        return [s["session_id"] for s in _registry().list_sessions() if s["status"] == "running"]
    except Exception as exc:
        logger.warning("live_process_ids failed: %s", exc, exc_info=True)
        return []


class ProcessNotificationRelay:
    """Moves completions from the registry queue to ``send``, in order.

    The registry queue is destructive to read, so this relay holds the only copy of
    a drained notification. One that ``send`` cannot deliver (it raises while the
    gateway is unreachable) stays pending and goes out first once a session is up
    again; it is never dropped.
    """

    def __init__(self, send: Callable[[dict], None],
                 poll_interval: float = POLL_INTERVAL_SECONDS):
        self._send = send
        self._interval = poll_interval
        self._pending: collections.deque = collections.deque()
        self._drain_lock = threading.Lock()
        self._stop: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        # A fresh event per run: a previous thread whose join timed out keeps its own
        # (set) event and exits, instead of being revived alongside this one.
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._loop, args=(self._stop,), name="toolhost-notify-relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=self._interval * 3)
        self._thread = None

    def drain_once(self) -> int:
        """Drain the queue and send everything pending; returns the number of events sent."""
        try:
            registry = _registry()
        except Exception as exc:
            logger.debug("process registry unavailable: %s", exc, exc_info=True)
            return 0
        with self._drain_lock:
            completion_queue: queue.Queue = registry.completion_queue
            while True:
                try:
                    self._pending.append(completion_queue.get_nowait())
                except queue.Empty:
                    break
            return self._flush()

    def _flush(self) -> int:
        sent = 0
        while self._pending:
            notification = self._pending[0]
            if isinstance(notification, dict):
                try:
                    self._send(_frame(notification))
                except Exception as exc:
                    logger.debug("process notification kept for the next session: %s", exc, exc_info=True)
                    break
                sent += 1
            else:
                logger.debug("dropping non-dict process notification: %r", notification)
            self._pending.popleft()
        return sent

    def _loop(self, stop: threading.Event) -> None:
        while not stop.wait(self._interval):
            try:
                self.drain_once()
            except Exception:
                logger.exception("process notification relay iteration failed")


def _frame(notification: dict[str, Any]) -> dict[str, Any]:
    return {
        "t": "event",
        "kind": "process_notification",
        "id": str(notification.get("session_id") or ""),
        "data": notification,
    }
