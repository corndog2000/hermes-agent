"""``local-run`` — run the agent's hands on a paired laptop, not the gateway.

Overrides the machine-bound built-in tools (``terminal``/``process_manage``, file tools,
``execute_code``, browser tools, ``computer_use``) with routing handlers that RPC the call over a
dial-out WebSocket (or HTTPS long-poll) to an online device (a headless Hermes ToolHost; the
Hermes Desktop app supervises it). A session claimed to a device runs there or fails loudly;
an unclaimed session follows the last-used device, then ``default_device``, then (annotated)
the saved built-in on the gateway — a chat from the phone never hard-fails because a laptop
is asleep.

Operator config (``plugins.entries.local-run.settings``):
  token             shared bearer ToolHosts present; without it only the dashboard's own
                    credential or a loopback device on a loopback dashboard is admitted
  default_device    routing target for unclaimed sessions with no last-used device
  fallback_to_gateway  true (default); false = 'no device' error to the model instead
"""
from __future__ import annotations

import importlib.util
import logging
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

logger = logging.getLogger("local-run")

# name -> (toolset, emoji) mirroring the built-ins' own registrations; presence in the
# registry gates the override (a built-in not registered yet is filled in later).
_OVERRIDES: dict[str, tuple[str, str]] = {
    "terminal": ("terminal", "💻"),
    "process_manage": ("terminal", "⚙️"),
    "read_file": ("file", "📖"),
    "write_file": ("file", "✍️"),
    "patch": ("file", "🔧"),
    "search_files": ("file", "🔎"),
    "execute_code": ("code_execution", "🧮"),
    "browser_exec": ("browser-use", "🌐"),
    # The follow-on browser surfaces must ride the SAME device as their browser_exec
    # session: dialogs are answered on the task's supervisor, vault fills drive the
    # live page — both are keyed by task_id, so routing them elsewhere is always wrong.
    "browser_dialog": ("browser-cdp", "💬"),
    "browser_vault": ("browser", "🔐"),
    "browser_cdp": ("browser-cdp", "🧪"),
    "computer_use": ("computer_use", "🖱️"),
}

_GATEWAY_NOTE = "[routed: ran on gateway server — no online local device for this session]"


def _load_sibling(name: str) -> ModuleType:
    """Import ``plugins/local-run/<name>.py`` pinned under ``_hermes_localrun_<name>``.

    The plugin dir name carries a hyphen and api.py is loaded standalone (no package), so
    relative imports cannot be the only path; loading by file location under a pinned
    sys.modules key gives every loader the same module object regardless of how it entered."""
    key = f"_hermes_localrun_{name}"
    module = sys.modules.get(key)
    if module is not None:
        return module
    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(key, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"local-run: cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module  # protocol/host import each other by this key
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return module


def register(ctx) -> None:
    """Bind this profile's host to config/state, add the CLI, and install the routing overrides.

    Must stay import-light: the plugin loader joins its deadline worker while holding the
    module-namespace lock, so a heavy import here (``model_tools`` costs seconds) deadlocks
    against the lock and the load times out. Built-ins already registered are overridden now;
    any still missing are filled in by ``on_session_start``, which runs inside the session's
    profile scope before that session's first tool call (the agent loop has imported the
    built-ins by then)."""
    _load_sibling("protocol")  # pinned before host/bus: they resolve it from sys.modules
    host_module = _load_sibling("host")
    bus_module = _load_sibling("bus")
    profile = host_module.profile_key()  # register() runs in the registering profile's scope
    host = host_module.get_host(profile)
    host.bind_config(ctx.get_config)
    host.bind_persistence(lambda doc: ctx.state.set("claims_v2", doc), ctx.state.get("claims_v2", {}) or {})

    ctx.register_cli_command(
        name="local-run", help="Run agent tools on a paired laptop (settings, pairing)",
        setup_fn=_setup_cli, handler_fn=_cli_command,
        description=("Override machine-bound built-in tools and execute them on an online device over "
                     "the dial-out ToolHost socket. See: hermes local-run status"))

    installer = _Installer(ctx, host, bus_module)

    def _on_unload() -> None:
        installer.close()
        host_module.close_host(profile)

    ctx.on_unload(_on_unload)
    # tools.override is a declared privileged capability (plugin.yaml): bundled builds are
    # trusted, installed copies need the consent grant. Without it the built-ins stay in
    # place and every tool runs on the gateway — degrade gracefully, don't half-install.
    if not ctx.has_capability("tools.override"):
        logger.warning(
            "local-run: tools.override not granted; built-in tools stay in place "
            "(grant: hermes plugins enable local-run --allow-tool-override, or the consent prompt)"
        )
        return
    ctx.register_hook("on_session_start", installer.fill)
    if "tools.registry" in sys.modules:
        installer.fill()


class _Installer:
    """One profile's overrides: each built-in is captured and overridden once, the first time it
    is registered; later ``fill()`` calls cover only the ones still missing."""

    def __init__(self, ctx, host, bus_module: ModuleType) -> None:
        self._ctx, self._host, self._bus = ctx, host, bus_module
        self._lock = threading.Lock()
        self._installed: set[str] = set()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def fill(self, **_hook_kwargs: Any) -> None:
        if len(self._installed) == len(_OVERRIDES):
            return
        from tools.registry import registry

        with self._lock:
            added = []
            for name, (toolset, emoji) in _OVERRIDES.items():
                if self._closed or name in self._installed:
                    continue
                # Implicit-scope lookup = exactly what registry.dispatch would call for this
                # profile (overlay then global); captured BEFORE our override replaces it.
                entry = registry.get_entry(name)
                if entry is None:
                    continue
                # check_fn=None deliberately: the built-in's probe answers for the GATEWAY
                # machine, but this tool now runs where the device is; a server without Chrome
                # must still expose browser_exec to sessions whose laptop has it. Per-call
                # metadata (deadline floor, dynamic schema, result cap) is inherited from the
                # replaced entry by register(override=True).
                self._ctx.register_tool(
                    name=name, toolset=toolset, schema=entry.schema,
                    handler=self._handler(name, entry.handler), override=True, emoji=emoji)
                self._installed.add(name)
                added.append(name)
        if added:
            logger.info("local-run: overriding %d built-in tool(s): %s", len(added), ", ".join(added))

    def _handler(self, tool_name: str, original: Callable) -> Callable:
        def _handler(args, **kw):
            return _route(self._host, self._bus, tool_name, args, kw, original)
        return _handler


def _route(host, bus_module, tool_name: str, args: Any, kw: dict, original: Callable) -> Any:
    """One tool call: routed device → RPC; unclaimed with no device → the gateway's own handler."""
    from tools.registry import tool_error

    if not isinstance(args, dict):
        args = {}
    session_key = str(kw.get("session_id") or kw.get("task_id") or "")
    claimed = host.claim_for(session_key) if session_key else None
    device = host.route_device(session_key, default_device=str(host.config("default_device", "") or ""))
    if device is not None:
        try:
            outcome = bus_module.dispatch_tool(
                host, device, tool_name, args, task_id=kw.get("task_id"), session_id=kw.get("session_id"))
        except bus_module.DeliveryUnknown as exc:
            return tool_error(str(exc))
        except bus_module.DeviceUnavailable as exc:
            if claimed:
                return _claimed_offline_error(tool_error, claimed)
            if not host.config("fallback_to_gateway", True):
                return tool_error(f"local-run: {exc}")
            return _annotate_gateway(original(args, **kw))
        if outcome.get("ok"):
            return outcome["payload"]
        return tool_error(outcome.get("error") or "device call failed")
    # A session explicitly claimed to a device must NEVER run elsewhere: the user asked for
    # their machine (the model cannot tell a container screenshot from a laptop one). Only
    # unclaimed sessions honor fallback_to_gateway (channels and headless clients).
    if claimed:
        return _claimed_offline_error(tool_error, claimed)
    if not host.config("fallback_to_gateway", True):
        return tool_error("local-run: no online local device and fallback_to_gateway is off")
    return _annotate_gateway(original(args, **kw))


def _claimed_offline_error(tool_error, device_id: str) -> str:
    return tool_error(
        f"local-run: this session is claimed to device {device_id} but that device is offline. "
        "Start Hermes Desktop (ToolHost) on that machine; the tool did NOT run anywhere.")


def _annotate_gateway(result: Any) -> Any:
    """Tell the model where the tool ran, keeping the result's shape: a multimodal envelope
    stays a dict (its screenshot survives), the note goes into its text."""
    if isinstance(result, str):
        return result + "\n" + _GATEWAY_NOTE
    if isinstance(result, dict) and result.get("_multimodal") is True and isinstance(result.get("content"), list):
        summary = result.get("text_summary")
        return {**result, "content": [*result["content"], {"type": "text", "text": _GATEWAY_NOTE}],
                "text_summary": f"{summary}\n{_GATEWAY_NOTE}" if summary else _GATEWAY_NOTE}
    return result  # anything else is the registry's to reject, unchanged


# ── CLI: hermes local-run {status,pair} ───────────────────────────────────────
# The roster and claims live in the running gateway; ``GET/POST /api/plugins/local-run/devices``
# (and ``/devices/claim``) on its dashboard are their surface. The CLI reports this profile's
# configuration only.
def _setup_cli(subparser) -> None:
    subs = subparser.add_subparsers(dest="local_run_command")
    subs.add_parser("status", help="this profile's local-run settings")
    subs.add_parser("pair", help="print the ToolHost connection settings (token + ws url)")


def _cli_command(args) -> int:
    host = _load_sibling("host").get_host()
    token = str(host.config("token", "") or "")
    if getattr(args, "local_run_command", None) == "pair":
        print("ToolHost environment (set these on the laptop, or let Hermes Desktop manage them):")
        print("  LOCALRUN_WS_URL=wss://<gateway-host>/api/plugins/local-run/ws")
        print(f"  LOCALRUN_TOKEN={token or '(unset — set plugins.entries.local-run.settings.token; without it the gateway admits only dashboard-authenticated or loopback devices)'}")
        return 0
    print("local-run (configuration; the device roster lives in the running gateway: "
          "GET /api/plugins/local-run/devices)")
    print(f"  fallback_to_gateway  : {bool(host.config('fallback_to_gateway', True))}")
    print(f"  default_device       : {host.config('default_device', '') or '(none)'}")
    print(f"  token configured     : {bool(token)}")
    return 0
