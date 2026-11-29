"""Run registry tools on behalf of gateway ``call`` frames.

Tool discovery: importing ``model_tools`` once triggers built-in discovery (each
``tools/*.py`` self-registers on import; see the ``model_tools.py`` header). If
that import fails outright, fall back to importing the tool modules the
local-run plugin overrides. Availability problems inside a tool module are
already handled by discovery itself (it logs and continues per module).

Each call runs on the dispatcher's worker pool through ``registry.dispatch``, the
same argument checks, async bridging and result normalization an in-process call
gets. Only the tools the local-run plugin overrides are served
(``policy.SERVED_TOOLS``); any other name is refused. When the gateway stops
waiting for a call (a ``cancel`` frame after the user's /stop, or the call's own
``timeout_secs``), the call is withdrawn: a queued one never starts, and a running
one gets its worker thread's interrupt flag (``tools.interrupt``), the same signal
a local /stop sends and the long-running tools poll. ``timeout_secs`` bounds the
handler's own time: the clock stops while a local prompt waits for the user
(:func:`handler_clock_paused`).
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import importlib
import json
import logging
import math
import os
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Optional

from ._codec import MAX_FRAME_BYTES, build_error, build_result
from .policy import SERVED_TOOLS

logger = logging.getLogger("toolhost")

DEFAULT_RESULT_CAP_CHARS = 100_000
# Mirrors tools/registry._TOOL_ERROR_TRUNCATION_MARKER — same visible style.
_TRUNCATION_MARKER = "… [truncated]"

# model_tools' import side effect runs discover_builtin_tools(); the fallback
# list covers the tool modules the local-run plugin overrides.
_FALLBACK_TOOL_MODULES = (
    "tools.terminal_tool",
    "tools.process_registry",
    "tools.file_tools",
    "tools.code_execution_tool",
    "tools.browser_use_cli",
    "tools.computer_use_tool",
)

_discovery_lock = threading.Lock()
_discovery_state: Optional[str] = None  # "model_tools" | "per-module" once attempted
_plugin_loading_disabled = False

# gate(call_frame, invoke) wraps the handler invocation on the worker thread.
Gate = Callable[[dict, Callable[[], Any]], Any]
_running = threading.local()  # the _Call the current worker thread executes


def disable_plugin_loading() -> None:
    """Built-ins only, process-wide, for the whole child lifetime.

    Upstream lazily calls ``hermes_cli.plugins.discover_plugins()`` /
    ``_ensure_plugins_discovered()`` from several tool modules (approval_prompt,
    mcp handlers, skills) on worker threads, so a scope-local
    ``suppress_plugin_discovery()`` cannot cover them. Without this, the bundled
    local-run plugin loads INSIDE the ToolHost child (bundled plugins load
    unconditionally and are trusted for overrides), its overrides nest around the
    real tools, and every device result comes back annotated "ran on gateway
    server".

    So discovery runs once, here, under core's discovery-skip flag
    (HERMES_SAFE_MODE: ``PluginManager.discover_and_load`` marks the manager
    discovered without scanning), and every later lazy discovery finds it done.
    The flag is restored right after: tool children (terminal, execute_code,
    background processes) inherit this environment, and a ``hermes`` the agent
    runs on the laptop must keep its plugins, shell hooks and webhooks.
    """
    global _plugin_loading_disabled
    if _plugin_loading_disabled:
        return
    from hermes_cli.plugins import discover_plugins

    previous = os.environ.get("HERMES_SAFE_MODE")
    os.environ["HERMES_SAFE_MODE"] = "1"
    try:
        discover_plugins()
    finally:
        if previous is None:
            os.environ.pop("HERMES_SAFE_MODE", None)
        else:
            os.environ["HERMES_SAFE_MODE"] = previous
    _plugin_loading_disabled = True


def ensure_tools_imported() -> Optional[str]:
    """Import the built-in tool modules once; return the mechanism that ran (None on total failure)."""
    global _discovery_state
    with _discovery_lock:
        if _discovery_state is not None:
            return _discovery_state
        # The child must run the BUILT-INS, never its own plugin: importing model_tools runs
        # plugin discovery. See disable_plugin_loading().
        disable_plugin_loading()
        try:
            import model_tools  # import side effect: built-in tool discovery
            _discovery_state = "model_tools"
        except Exception as exc:
            logger.warning(
                "model_tools import failed (%s: %s); falling back to per-module tool imports",
                type(exc).__name__, exc, exc_info=True)
            imported = 0
            for module_name in _FALLBACK_TOOL_MODULES:
                try:
                    importlib.import_module(module_name)
                    imported += 1
                except Exception as mod_exc:
                    logger.warning("Could not import tool module %s: %s", module_name, mod_exc, exc_info=True)
            _discovery_state = "per-module" if imported else None
            if _discovery_state is None:
                logger.error("No fallback tool modules imported; only plugin-registered tools will resolve")
        return _discovery_state


def _timeout_secs(raw: Any) -> Optional[float]:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _cap_payload(payload: str, limit: Any) -> str:
    cap = DEFAULT_RESULT_CAP_CHARS
    if isinstance(limit, (int, float)) and not math.isnan(limit):
        if math.isinf(limit):
            return payload  # float("inf") disables the size guard, as in the registry
        cap = max(1, int(limit))
    if len(payload) <= cap:
        return payload
    return payload[:cap] + _TRUNCATION_MARKER


def _result_frame(call_id: str, name: str, payload: Any, cap: Any) -> dict:
    """The result frame for a normalized ``registry.dispatch`` outcome.

    Strings keep the per-tool character cap. The multimodal envelope travels as
    the dict itself (screenshots are base64 image parts the model must receive
    as images, not text), so it is never JSON-encoded or char-capped here. A
    result that cannot fit one frame becomes an error naming its size: the
    gateway otherwise waits out the call timeout for a frame that never comes.
    """
    frame = build_result(call_id, _cap_payload(payload, cap) if isinstance(payload, str) else payload)
    size = len(json.dumps(frame, ensure_ascii=False, default=str).encode("utf-8"))
    if size > MAX_FRAME_BYTES:
        return build_error(
            call_id, f"toolhost: {name} result is {size} bytes, over the {MAX_FRAME_BYTES}-byte frame limit")
    return frame


class _Call:
    """One submitted call: its future, while a worker runs it that worker's thread id, and the
    time its handler clock spent stopped for local prompts."""

    __slots__ = ("future", "pause_started", "paused_secs", "thread_id", "withdrawn")

    def __init__(self) -> None:
        self.future: Optional[concurrent.futures.Future] = None
        self.thread_id: Optional[int] = None
        self.withdrawn = False
        self.paused_secs = 0.0
        self.pause_started: Optional[float] = None

    def paused(self, now: float) -> float:
        started = self.pause_started
        return self.paused_secs + (now - started if started is not None else 0.0)


@contextlib.contextmanager
def handler_clock_paused() -> Iterator[None]:
    """Stop the current call's ``timeout_secs`` clock while the user answers a prompt. Outside a
    dispatched call (or nested inside a pause) it does nothing."""
    record: Optional[_Call] = getattr(_running, "record", None)
    if record is None or record.pause_started is not None:
        yield
        return
    record.pause_started = time.monotonic()
    try:
        yield
    finally:
        record.paused_secs += time.monotonic() - record.pause_started
        record.pause_started = None


class ToolDispatcher:
    """Dispatches ``call`` frames onto the process-wide tool registry."""

    def __init__(self, max_workers: int = 4, ensure_tools: bool = True,
                 served_tools: Iterable[str] = SERVED_TOOLS):
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="toolhost-worker")
        self.max_workers = max_workers
        self._served = frozenset(served_tools)
        self._lock = threading.Lock()
        self._calls: dict[str, _Call] = {}
        if ensure_tools:
            ensure_tools_imported()

    def cancel(self, call_id: str) -> None:
        """Withdraw a call the gateway stopped waiting for: a queued call never starts, a
        running one gets its worker's interrupt flag. Unknown or settled ids are a no-op,
        and nothing is remembered for them."""
        from tools.interrupt import set_interrupt

        with self._lock:
            call = self._calls.get(call_id)
            if call is None:
                return
            call.withdrawn = True
            if call.future is not None and call.future.cancel():
                return
            # Under the lock: the worker clears its flag under the same lock when it
            # finishes, so the flag can never land on a pool thread's NEXT call.
            if call.thread_id is not None:
                set_interrupt(True, call.thread_id)

    def shutdown(self, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def run(self, call: dict[str, Any], send_chunk: Optional[Callable[[str, str], None]] = None,
            gate: Optional[Gate] = None) -> dict:
        """Execute one ``call`` frame and block for its ``result`` frame."""
        return self.submit(call, send_chunk, gate)()

    def submit(self, call: dict[str, Any], send_chunk: Optional[Callable[[str, str], None]] = None,
               gate: Optional[Gate] = None) -> Callable[[], dict]:
        """Queue one ``call`` frame without blocking; returns the blocking wait for its
        ``result`` frame. Transports submit on the thread that reads frames, so a
        ``cancel`` read right after its ``call`` always finds the call registered.

        ``send_chunk(call_id, data)`` reaches handlers that declare a ``send_chunk``
        kwarg. ``gate(call, invoke)`` wraps the handler invocation on the worker thread (the
        prompt bridge applies the device's confirm policy and installs its per-thread human
        surface there).
        """
        from tools.registry import registry

        call_id = call.get("id") if isinstance(call.get("id"), str) else ""
        name = call.get("tool")
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        if name not in self._served:
            error = build_error(call_id, f"toolhost: {name!r} is not a tool this device serves")
            return lambda: error
        entry = registry.get_entry(name)
        if entry is None:
            error = build_error(call_id, f"toolhost: unknown tool: {name!r}")
            return lambda: error
        kwargs: dict[str, Any] = {key: call[key] for key in ("task_id", "session_id", "user_task")
                                  if call.get(key) is not None}
        if send_chunk is not None:
            kwargs["send_chunk"] = send_chunk

        def invoke() -> Any:
            return registry.dispatch(name, args, **kwargs)

        record = _Call()
        with self._lock:
            self._calls[call_id] = record
            record.future = self._executor.submit(self._execute, record, call, gate, invoke)
        timeout = _timeout_secs(call.get("timeout_secs"))
        return lambda: self._await(call_id, name, record, timeout, entry.max_result_size_chars)

    def _execute(self, record: _Call, call: dict, gate: Optional[Gate], invoke: Callable[[], Any]) -> Any:
        from tools.interrupt import set_interrupt

        thread_id = threading.get_ident()
        with self._lock:
            record.thread_id = thread_id
            if record.withdrawn:  # cancelled between dequeue and this line
                set_interrupt(True, thread_id)
        _running.record = record
        try:
            return gate(call, invoke) if gate is not None else invoke()
        finally:
            _running.record = None
            with self._lock:
                record.thread_id = None
                set_interrupt(False, thread_id)

    @staticmethod
    def _outcome(record: _Call, timeout: Optional[float]) -> Any:
        """The handler's outcome; raises TimeoutError once it ran *timeout* seconds of its own
        (prompt waits not counted)."""
        if timeout is None:
            return record.future.result()
        started = time.monotonic()
        while True:
            now = time.monotonic()
            remaining = started + timeout + record.paused(now) - now
            if remaining <= 0 and record.pause_started is None:
                raise concurrent.futures.TimeoutError()
            try:
                return record.future.result(timeout=max(remaining, 0.05))
            except concurrent.futures.TimeoutError:
                continue

    def _await(self, call_id: str, name: str, record: _Call, timeout: Optional[float], cap: Any) -> dict:
        try:
            payload = self._outcome(record, timeout)
        except concurrent.futures.TimeoutError:
            self.cancel(call_id)
            return build_error(call_id, f"toolhost: {name} timed out after {timeout:g}s")
        except concurrent.futures.CancelledError:
            return build_error(call_id, f"toolhost: {name} was cancelled before it started")
        except Exception as exc:  # the gate itself failed; handler errors are results already
            logger.exception("tool %s raised", name)
            return build_error(call_id, f"toolhost: {name} failed: {type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                if self._calls.get(call_id) is record:
                    del self._calls[call_id]
        return _result_frame(call_id, name, payload, cap)
