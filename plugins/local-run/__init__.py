"""``local-run`` — run the agent's hands on a paired laptop, not the gateway.

Overrides the machine-bound built-in tools (``terminal``/``process_manage``, file tools,
``execute_code``, ``browser_exec``, ``computer_use``) with routing handlers that RPC the call
over a dial-out WebSocket to the session's claimed online device (a headless Hermes ToolHost;
the Hermes Desktop app supervises it). Sessions with no online device execute the saved
built-in handler on the gateway and annotate the result — a chat from the phone never
hard-fails because a laptop is asleep.

Operator config (``plugins.entries.local-run.settings``):
  token             shared bearer ToolHosts present (until device keys, P7); empty = open LAN
  default_device    routing fallback when nothing is claimed / used last
  fallback_to_gateway  true (default); false = 'no device' error to the model instead
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

logger = logging.getLogger("local-run")

# Pin the host module under a loader-neutral key: __init__ runs as ``hermes_plugins.<slug>``
# (or inside the plugin host child), api.py is loaded standalone — both must reach ONE
# registry object without importing each other across namespaces.
_HOST_KEY = "_hermes_localrun_host"

# name -> (toolset, emoji) mirroring the built-ins' own registrations; presence in the
# registry gates the override (skipped with a debug log when the built-in is absent).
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
    """Bind config/state + CLI, and install the routing overrides.

    Must stay import-light: the plugin loader joins its deadline worker while holding the
    module-namespace lock, so any heavy import inside ``register()`` (``model_tools`` costs
    seconds) deadlocks against the lock and the load times out. When the built-ins are not
    imported yet, a background thread pays that cost and installs the overrides late; the
    agent loop imports them anyway before the first turn."""
    _load_sibling("protocol")  # pinned before bus: its fallback resolves it from sys.modules
    host_module = _load_sibling("host")
    bus_module = _load_sibling("bus")
    host = host_module.get_host()
    host.bind_config(ctx.get_config)
    host.bind_persistence(lambda doc: ctx.state.set("claims_v2", doc), ctx.state.get("claims_v2", {}) or {})

    ctx.register_cli_command(
        name="local-run", help="Run agent tools on a paired laptop (device roster, claims, pairing)",
        setup_fn=_setup_cli, handler_fn=_cli_command,
        description=("Override machine-bound built-in tools and execute them on a claimed online "
                     "device over the dial-out ToolHost socket; gateway fallback when none is online. "
                     "See: hermes local-run status"))
    ctx.on_unload(_make_on_unload(host_module))

    # tools.override is a declared privileged capability (plugin.yaml): bundled builds are
    # trusted, installed copies need the consent grant. Without it the built-ins stay in
    # place and every tool runs on the gateway — degrade gracefully, don't half-install.
    if not ctx.has_capability("tools.override"):
        logger.warning(
            "local-run: tools.override not granted; built-in tools stay in place "
            "(grant: hermes plugins enable local-run --allow-tool-override, or the consent prompt)"
        )
        return

    if _install_overrides(ctx, host, bus_module):
        return
    threading.Thread(
        target=_bootstrap_overrides, args=(ctx, host, bus_module),
        name="local-run-override-install", daemon=True,
    ).start()


_install_lock = threading.Lock()
_installed = False
_unloaded = False


def _make_on_unload(host_module: ModuleType) -> Callable[[], None]:
    def _on_unload() -> None:
        global _unloaded
        _unloaded = True
        host_module.close_all()
    return _on_unload


def _install_overrides(ctx, host, bus_module: ModuleType) -> bool:
    """Capture the built-ins and register overrides now; False when the built-ins have not
    been imported yet (their modules self-register on import)."""
    if _installed or "tools.registry" not in sys.modules:
        return False
    with _install_lock:
        if _installed or _unloaded:
            return _installed
        return _capture_and_register(ctx, host, bus_module)


def _bootstrap_overrides(ctx, host, bus_module: ModuleType) -> None:
    try:
        importlib.import_module("model_tools")  # runs built-in discovery; heavy, off the load path
    except Exception as exc:  # pragma: no cover - env-specific import failure
        logger.warning("local-run: tool discovery failed (%s); overrides not installed", exc, exc_info=True)
        return
    if not _install_overrides(ctx, host, bus_module):
        logger.warning("local-run: built-in tools still absent; overrides not installed")


def _capture_and_register(ctx, host, bus_module: ModuleType) -> bool:
    from tools.registry import registry

    originals: dict[str, Callable] = {}
    schemas: dict[str, dict] = {}
    for name in _OVERRIDES:
        # Implicit-scope lookup = exactly what registry.dispatch would call for this profile
        # (overlay then global); capturing BEFORE registering our override is the whole point.
        entry = registry.get_entry(name)
        if entry is None:
            continue
        originals[name] = entry.handler
        schemas[name] = entry.schema
    if not originals:
        return False

    def make_handler(tool_name: str):
        def _handler(args, **kw):
            return _route(ctx, host, bus_module, tool_name, args, kw, originals[tool_name])
        return _handler

    for name, (toolset, emoji) in _OVERRIDES.items():
        if name not in originals or _unloaded:
            continue
        # check_fn=None deliberately: the built-in's probe answers for the GATEWAY machine, but
        # this tool now runs where the device is; a server without Chrome must still expose
        # browser_exec to sessions whose laptop has it. Fallback carries the gateway's own
        # failure message when neither can run. (registry TTL-caches check_fns process-wide.)
        ctx.register_tool(
            name=name, toolset=toolset, schema=schemas[name], handler=make_handler(name),
            override=True, emoji=emoji,
        )
    global _installed
    _installed = True
    logger.info("local-run: overriding %d built-in tool(s): %s",
                len(originals), ", ".join(originals))
    return True


def _route(ctx, host, bus_module, tool_name: str, args: Any, kw: dict, original: Callable) -> str:
    """One tool call: claimed online device → RPC; otherwise the gateway's own handler."""
    from tools.registry import tool_error

    if not isinstance(args, dict):
        args = {}
    session_key = kw.get("session_id") or kw.get("task_id")
    default_device = str(host.config("default_device", "") or "")
    device = host.route_device(session_key, default_device=default_device)
    if device is None:
        # A session explicitly claimed to a device must NEVER silently run on the
        # gateway: the user asked for their machine and got the server (the model
        # cannot tell a container screenshot from a laptop one). Only unclaimed
        # sessions honor fallback_to_gateway (channels and headless clients).
        claimed = host.claim_for(str(session_key or ""))
        if claimed:
            return tool_error(
                f"local-run: this session is claimed to device {claimed} but that device is offline. "
                "Start Hermes Desktop (ToolHost) on that machine; the tool did NOT run anywhere."
            )
        if not host.config("fallback_to_gateway", True):
            return tool_error("local-run: no online local device and fallback_to_gateway is off")
        result = original(args, **kw)
        return _annotate_gateway(result)
    try:
        outcome = bus_module.dispatch_tool(
            host, device, tool_name, args,
            task_id=kw.get("task_id"), session_id=kw.get("session_id"))
    except bus_module.DeviceUnavailable as exc:
        if not host.config("fallback_to_gateway", True):
            return tool_error(f"local-run: {exc}")
        return _annotate_gateway(original(args, **kw))
    if outcome.get("ok"):
        payload = outcome.get("payload")
        return payload if isinstance(payload, str) else str(payload)
    return tool_error(outcome.get("error") or "device call failed")


def _annotate_gateway(result: Any) -> str:
    text = result if isinstance(result, str) else str(result)
    return text + "\n[routed: ran on gateway server — no online local device for this session]"


# ── CLI: hermes local-run {status,devices,claim,pair} ─────────────────────────
def _setup_cli(subparser) -> None:
    subs = subparser.add_subparsers(dest="local_run_command")
    subs.add_parser("status", help="override state, settings, connected devices")
    subs.add_parser("devices", help="device roster (from this process's registry)")
    p_claim = subs.add_parser("claim", help="bind a session to a device")
    p_claim.add_argument("session_key")
    p_claim.add_argument("device_id", nargs="?", default=None, help="omit to clear the claim")
    subs.add_parser("pair", help="print the ToolHost connection settings (token + ws url)")


def _cli_command(args) -> int:
    host = _load_sibling("host").get_host()
    sub = getattr(args, "local_run_command", None)
    if sub == "devices":
        rows = host.devices()
        if not rows:
            print("no devices have connected to this gateway process")
            return 0
        for row in rows:
            print(f"  {row['device_id']:<24} {row['name']:<20} {row['os']:<10} "
                  f"{'online' if row['online'] else 'offline'}  host={row['host_version']}")
        return 0
    if sub == "claim":
        host.claim(args.session_key, args.device_id)
        print(f"session {args.session_key!r} → {args.device_id or '(cleared — last-used/default/gateway)'}")
        return 0
    if sub == "pair":
        token = str(host.config("token", "") or "")
        print("ToolHost environment (set these on the laptop, or let Hermes Desktop manage them):")
        print("  LOCALRUN_WS_URL=wss://<gateway-host>/api/plugins/local-run/ws")
        print(f"  LOCALRUN_TOKEN={token or '(unset — open LAN mode; set plugins.entries.local-run.settings.token)'}")
        return 0
    # status (and no subcommand)
    print("local-run")
    print(f"  overrides registered : {'yes' if sys.modules.get('model_tools') else 'yes (model_tools lazy)'}")
    print(f"  fallback_to_gateway  : {host.config('fallback_to_gateway', True)}")
    print(f"  default_device       : {host.config('default_device', '') or '(none)'}")
    print(f"  token configured     : {bool(str(host.config('token', '') or ''))}")
    rows = host.devices()
    print(f"  devices online       : {sum(1 for r in rows if r['online'])} of {len(rows)}")
    for row in rows:
        print(f"    {row['device_id']:<24} {'online' if row['online'] else 'offline':<8} {row['name']}")
    recent = host.audit()[-5:]
    if recent:
        print("  recent audit:")
        for entry in recent:
            print(f"    {entry}")
    return 0
