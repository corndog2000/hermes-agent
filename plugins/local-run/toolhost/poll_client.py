"""Long-poll device transport — the plan §2 fallback for proxies that refuse WS.

Same frames, dispatcher, prompts, and process relay as the WS client; the wire
is plain HTTPS: ``POST poll/hello`` registers (identical ``hello`` frame),
``GET poll/work`` long-polls ~25s for call frames, ``POST poll/frame`` carries
device→gateway results/events. Liveness is the poll cadence itself (the gateway
drops registrations after ``host.POLL_STALE_SECS`` of silence).

Auth is header-only — the bridge ``Authorization`` (remote session bearer, which
the gateway's auth layer accepts on plain REST) plus the plugin token in
``x-local-run-token``. No single-use ticket rides here, so unlike the WS client
a poll reconnect costs nothing and keeps the same credential for the process
lifetime; a 401/403 still exits via ``AuthRejected`` so the supervisor can
re-evaluate the LOCALRUN_* bridge (expired remote session).
"""
from __future__ import annotations

import json
import logging
import platform
import sys
import threading
from typing import Any, Callable, Optional

from ._codec import build_chunk, build_hello, frame_from_gateway
from .client import (
    MAX_SENDERS, AuthRejected, configure_logging, next_backoff,
    runtime_version,
)
from .config import HostConfig
from .dispatch import ToolDispatcher
from .process_relay import ProcessNotificationRelay, live_process_ids
from .prompts import PromptBridge

logger = logging.getLogger("toolhost")

POLL_HOLD_SECS = 25.0            # plan §2: "25s polling, deltas per tick"
POLL_REQUEST_TIMEOUT_SECS = 40.  # hold + proxy slack
_POLL_AUTH_STATUSES = (401, 403)


class PollClient:
    """Blocking, self-reconnecting long-poll client. ``run_forever()`` until ``stop()``."""

    def __init__(self, config: HostConfig, *,
                 dispatcher: Optional[ToolDispatcher] = None,
                 host_version: str = "",
                 http_factory: Optional[Callable[[], Any]] = None):
        self.config = config
        self.dispatcher = dispatcher or ToolDispatcher(max_workers=MAX_SENDERS)
        self.host_version = host_version
        self._stopping = False
        self._wake = threading.Event()
        base, _, _query = config.ws_url.partition("?")
        base = base.removesuffix("/ws")
        self._root = base.rstrip("/") + "/poll/"
        # The ?ticket= query is deliberately dropped: it is single-use WS auth, and
        # every poll request is a separate call — REST rides the bridge bearer,
        # which the gateway's auth layer demonstrably accepts on /api/plugins/*.
        self._headers: dict[str, str] = {}
        bridge = dict(config.ws_headers or {})
        self._headers.update(bridge)
        has_auth = any(str(name).lower() == "authorization" for name in bridge)
        if config.token:
            if has_auth:
                self._headers["x-local-run-token"] = config.token
            else:
                self._headers["Authorization"] = f"Bearer {config.token}"
        if http_factory is not None:
            self._http = http_factory()
        else:
            import httpx  # lazy: only the poll transport needs it (payload python may lack it)
            self._http = httpx.Client(timeout=httpx.Timeout(POLL_REQUEST_TIMEOUT_SECS, connect=10.0))
        self._relay = ProcessNotificationRelay(self._post_frame)
        self.prompts = PromptBridge(self._post_frame)
        self._call_threads: set[threading.Thread] = set()

    # ---- wire helpers ---------------------------------------------------

    def _url(self, endpoint: str) -> str:
        return f"{self._root}{endpoint}"

    def _request(self, method: str, endpoint: str, *,
                 params: Optional[dict] = None, json_body: Optional[dict] = None) -> Any:
        try:
            response = self._http.request(method, self._url(endpoint),
                                          params=params, json=json_body, headers=self._headers)
        except Exception as exc:  # httpx.TransportError and friends
            raise ConnectionError(f"poll {endpoint}: {type(exc).__name__}: {exc}") from exc
        if response.status_code in _POLL_AUTH_STATUSES:
            raise AuthRejected(
                f"gateway refused the poll {endpoint} (HTTP {response.status_code}); the remote "
                "session is spent or the plugin token mismatched — a respawn re-reads the bridge"
            )
        return response

    def _post_frame(self, frame: dict[str, Any]) -> None:
        """Sender-thread send (process relay, prompt workers): POST poll/frame."""
        response = self._request("POST", "frame",
                                 json_body={"device_id": self.config.device_id, "frame": frame})
        if response.status_code != 200:
            raise ConnectionError(f"poll frame POST -> HTTP {response.status_code}")

    # ---- lifecycle ------------------------------------------------------

    def run_forever(self) -> None:
        configure_logging(self.config.state_dir)
        attempt = 0
        while not self._stopping:
            try:
                self._hello()
                self._relay.start()
                attempt = 0
                self._work_loop()
            except AuthRejected:
                raise
            except Exception as exc:
                if self._stopping:
                    break
                logger.warning("poll session ended: %s: %s", type(exc).__name__, exc)
            finally:
                self._relay.stop()
                self.prompts.fail_all()
            if self._stopping:
                break
            delay = next_backoff(attempt)
            attempt += 1
            logger.info("poll re-registration in %.2fs (attempt %d)", delay, attempt)
            self._wake.wait(delay)
        self.dispatcher.shutdown(wait=False)
        logger.info("poll client stopped")

    def stop(self) -> None:
        """Request a clean exit. Thread-safe; in-flight long-polls end on timeout."""
        self._stopping = True
        self._wake.set()

    def _hello(self) -> None:
        hello = build_hello(
            self.config.device_id, self.config.device_name,
            platform.system(), sys.platform,
            host_version=self.host_version, runtime_version=runtime_version(),
            processes=live_process_ids(),
        )
        logger.info("poll hello to %s as %s", self._url("hello"), self.config.device_id)
        response = self._request("POST", "hello", json_body={"hello": hello})
        if response.status_code != 200:
            raise ConnectionError(f"poll hello -> HTTP {response.status_code}")
        logger.info("poll registered (heartbeat_secs=%s)", response.json().get("heartbeat_secs"))

    def _work_loop(self) -> None:
        while not self._stopping:
            response = self._request("GET", "work",
                                     params={"device_id": self.config.device_id, "wait": POLL_HOLD_SECS})
            if response.status_code == 404:
                raise ConnectionError("poll registration lost (gateway restart?) — re-hello")
            if response.status_code != 200:
                raise ConnectionError(f"poll work -> HTTP {response.status_code}")
            for raw in response.json().get("frames", []):
                try:
                    frame = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    continue
                if isinstance(frame, dict):
                    self._handle_frame(frame)

    # ---- frames ----------------------------------------------------------

    def _handle_frame(self, frame: dict[str, Any]) -> None:
        kind = frame.get("t")
        if not isinstance(kind, str) or not frame_from_gateway(kind):
            logger.debug("ignoring frame %r from peer (poll)", kind)
            return
        if kind == "call":
            thread = threading.Thread(target=self._run_call, args=(frame,), daemon=True,
                                      name=f"localrun-call-{str(frame.get('id') or '?')[:16]}")
            self._call_threads.add(thread)
            thread.start()
        elif kind == "cancel":
            call_id = frame.get("id")
            if isinstance(call_id, str):
                self.dispatcher.cancel(call_id)
                logger.info("cancel %s (stop-relay; running handler is not killed)", call_id)
        elif kind == "prompt_answer":
            self.prompts.answer(str(frame.get("id") or ""), frame.get("value"))
        # ping/pong: the poll request itself is the heartbeat — nothing to answer.

    def _run_call(self, frame: dict[str, Any]) -> None:
        def send_chunk(call_id: str, data: str) -> None:
            try:
                self._post_frame(build_chunk(call_id, str(data)))
            except Exception as exc:  # relay is best-effort; the result frame carries the truth
                logger.debug("poll chunk send failed for %s: %s", call_id, exc)

        try:
            result_frame = self.dispatcher.run(frame, send_chunk, gate=self.prompts.gated)
            self._post_frame(result_frame)
            logger.info("call %s %s → %s", frame.get("id"), frame.get("tool"),
                        "ok" if result_frame.get("ok") else "error")
        except AuthRejected:
            # An answer/chunk POST proved the session dead: end the whole transport.
            self.stop()
            raise
        except Exception as exc:
            logger.warning("call %s could not be reported: %s", frame.get("id"), exc)
