"""Run registry tools on behalf of gateway ``call`` frames.

Tool discovery: importing ``model_tools`` once triggers built-in discovery (each
``tools/*.py`` self-registers on import; see the ``model_tools.py`` header). If
that import fails outright, fall back to importing the tool modules the
local-run plugin overrides. Availability problems inside a tool module are
already handled by discovery itself (it logs and continues per module).

Cancellation is deliberately soft: a ``cancel`` frame flips a flag and the
worker keeps running to completion. The underlying terminal/process sessions
may be shared with other surfaces, so the host never hard-kills anything on
cancel — cancel means stop-relaying the call; the gateway treats the eventual
result as late.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import inspect
import json
import logging
import math
import os
import threading
from typing import Any, Callable, Optional

from ._codec import build_error, build_result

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


def disable_plugin_loading() -> None:
    """Built-ins only, process-wide, for the whole child lifetime.

    Upstream lazily calls ``hermes_cli.plugins.discover_plugins()`` /
    ``_ensure_plugins_discovered()`` from several tool modules (approval_prompt,
    mcp handlers, skills) on worker threads, so a scope-local
    ``suppress_plugin_discovery()`` cannot cover them. Without this, the bundled
    local-run plugin loads INSIDE the ToolHost child (bundled plugins now load
    unconditionally and are trusted for overrides), its overrides nest around the
    real tools, and every device result comes back annotated "ran on gateway
    server".

    HERMES_SAFE_MODE is core's existing discovery-skip flag
    (``PluginManager.discover_and_load`` returns before scanning, even with
    ``force=True``); its only other consumers (outbound webhooks, shell hooks)
    are inert in a headless tool executor. Set here — not in the supervisor —
    so every child entry point is covered (``-m toolhost``, test harnesses)
    and no core attribute is rebound.
    """
    global _plugin_loading_disabled
    if _plugin_loading_disabled:
        return
    os.environ["HERMES_SAFE_MODE"] = "1"
    _plugin_loading_disabled = True


def ensure_tools_imported() -> Optional[str]:
    """Import the built-in tool modules once; return the mechanism that ran (None on total failure)."""
    global _discovery_state
    with _discovery_lock:
        if _discovery_state is not None:
            return _discovery_state
        try:
            # The child must run the BUILT-INS, never its own plugin: importing model_tools runs
            # plugin discovery, and upstream now loads bundled plugins unconditionally with
            # override rights ("bundled plugins are trusted"). See disable_plugin_loading().
            disable_plugin_loading()
            import model_tools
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


def _invoke(entry: Any, args: dict, kwargs: dict) -> str:
    """Run one handler in a worker thread; async handlers get a fresh event loop here."""
    result = entry.handler(args, **kwargs)
    if entry.is_async and inspect.isawaitable(result):
        result = asyncio.run(result)
    if isinstance(result, str):
        return result
    if result is None:
        return ""
    return json.dumps(result, default=str)


class ToolDispatcher:
    """Dispatches ``call`` frames onto the process-wide tool registry."""

    def __init__(self, max_workers: int = 4, ensure_tools: bool = True):
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="toolhost-worker")
        self.max_workers = max_workers
        self._lock = threading.Lock()
        self._cancelled: set[str] = set()
        if ensure_tools:
            ensure_tools_imported()

    def cancel(self, call_id: str) -> None:
        """Mark an in-flight call cancelled. Soft by design (see module docstring)."""
        with self._lock:
            self._cancelled.add(call_id)

    def is_cancelled(self, call_id: str) -> bool:
        with self._lock:
            return call_id in self._cancelled

    def shutdown(self, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def run(self, call: dict[str, Any], send_chunk: Optional[Callable[[str, str], None]] = None,
            gate: Optional[Callable[[str, Callable[[], Any]], Any]] = None) -> dict:
        """Execute one ``call`` frame; always returns a ``result`` frame dict.

        ``send_chunk(call_id, data)`` is forwarded to handlers that declare a
        ``send_chunk`` kwarg; handlers without it simply never emit ``chunk``.
        ``gate(tool_name, invoke)`` wraps the handler invocation (the prompt
        bridge installs its per-thread callbacks around browser tools).
        """
        from tools.registry import _kwargs_accepted_by, registry

        call_id = call.get("id")
        if not isinstance(call_id, str):
            call_id = ""
        name = call.get("tool")
        args = call.get("args")
        if not isinstance(args, dict):
            args = {}
        entry = registry.get_entry(name) if isinstance(name, str) and name else None
        if entry is None:
            with self._lock:
                self._cancelled.discard(call_id)
            return build_error(call_id, f"toolhost: unknown tool: {name!r}")
        kwargs: dict[str, Any] = {}
        for key in ("task_id", "session_id"):
            if call.get(key) is not None:
                kwargs[key] = call[key]
        if call.get("user_task") is not None:
            kwargs["user_task"] = call["user_task"]
        if send_chunk is not None:
            kwargs["send_chunk"] = send_chunk
        kwargs = _kwargs_accepted_by(entry.handler, kwargs)
        timeout = _timeout_secs(call.get("timeout_secs"))
        cancelled = False
        try:
            if gate is not None:
                future = self._executor.submit(gate, name, lambda: _invoke(entry, args, kwargs))
            else:
                future = self._executor.submit(_invoke, entry, args, kwargs)
            try:
                payload = future.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                # The worker keeps running (shared sessions); its result is discarded.
                return build_error(
                    call_id, f"toolhost: {name} timed out after {timeout:g}s")
        except Exception as exc:
            logger.exception("tool %s raised", name)
            return build_error(call_id, f"toolhost: {name} failed: {type(exc).__name__}: {exc}")
        finally:
            # Read-then-clear: the late-outcome note must see a cancel that raced
            # the handler, and the flag must not outlive the call id.
            with self._lock:
                cancelled = call_id in self._cancelled
                self._cancelled.discard(call_id)
        if cancelled:
            logger.info("call %s (%s) was cancelled; result sent as late outcome", call_id, name)
        return build_result(call_id, _cap_payload(payload, entry.max_result_size_chars))
