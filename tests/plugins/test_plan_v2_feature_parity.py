"""Fork-plan v2 feature-parity acceptance suite.

One live uvicorn gateway (``plugins/local-run/api.py``, an auth-less loopback dashboard) plus
real ``toolhost.client`` threads dialing it over loopback WS (principal ``loopback``); override
handlers route to real registry tools on this machine for turns whose client label (bound
through the real core surface-turn seam) names the device. Organized by the plan's capability
groups so a red test names the feature that broke:

  P2 Terminal & Processes · P2 File Operations · P3 Code Execution ·
  P4 Browser Automation (local prompt channel) · P5 Computer Use ·
  Routing & parity semantics (per-turn device, fallback, audit, device switch, handshake).

Each device runs with confirm=``dangerous`` and a local prompt channel that approves (the
Desktop user clicking Allow): the suite runs ``python -c`` commands, which ask for consent, on
purpose. Unit-level behavior lives in tests/plugins/toolhost/ and test_local_run_*.py; this
file proves the end-to-end contracts the plan promises on the merged tree.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "plugins" / "local-run"
OWNER = "loopback"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _py(payload: str) -> str:
    """Shell-safe one-liner against the suite's own interpreter (Windows paths quoted)."""
    return f'"{sys.executable}" -c "{payload}"'


def _load_pinned(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    if filename == "__init__.py":
        module.__package__ = name
        module.__path__ = [str(PLUGIN_DIR)]
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@contextmanager
def turn(device: str, principal: str = OWNER):
    from gateway.session_surface import surface_turn_scope
    with surface_turn_scope({"client": {"name": "hermes-desktop", "kind": "desktop", "device_id": device},
                             "principal": principal}):
        yield


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    """Gateway + override ctx + device `parity-a`, alive for the whole module."""
    home = tmp_path_factory.mktemp("parity-home")
    saved_env = dict(os.environ)
    os.environ["HERMES_HOME"] = str(home)
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]
    import model_tools  # registry must exist before overrides install

    api = _load_pinned("_hermes_localrun_api_parity", "api.py")
    host = api._host()
    settings = {"fallback_to_gateway": True}
    host.bind_config(lambda key, default=None: settings.get(key, default))

    app = FastAPI()
    app.include_router(api.router)

    async def profile_scoped(scope, receive, send):
        """The dashboard binds each plugin request to its profile; the per-test HERMES_HOME the
        suite's conftest sets must not move this module-wide gateway to another profile."""
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        token = set_hermes_home_override(str(home))
        try:
            await app(scope, receive, send)
        finally:
            reset_hermes_home_override(token)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(profile_scoped, host="127.0.0.1", port=port,
                                           log_level="warning", lifespan="off"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"

    plugin = _load_pinned("_hermes_localrun_init_parity", "__init__.py")

    class Ctx:
        def __init__(self):
            self.tools: dict[str, dict] = {}

        def get_config(self, key, default=None):
            return settings.get(key, default)

        def has_capability(self, capability):
            return True

        def turn_device(self):
            from hermes_cli.plugin_session import turn_device
            return turn_device()

        def register_tool(self, **kw):
            self.tools[kw["name"]] = kw

        def register_cli_command(self, **kw):
            pass

        def on_unload(self, cb):
            pass

        def register_hook(self, name, callback):
            pass

        class _State:
            def get(self, key, default=None):
                return default

            def set(self, key, value):
                pass

        state = _State()

    ctx = Ctx()
    plugin.register(ctx)

    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import client as toolhost_client
        from toolhost import config as toolhost_config
        from toolhost.prompts import PromptBridge
    finally:
        sys.path.remove(str(PLUGIN_DIR))

    def make_client(device_id: str, answers: dict | None = None):
        """A ToolHost whose local channel answers each prompt kind from *answers* (default:
        allow consents and confirmations once)."""
        os.environ["LOCALRUN_WS_URL"] = f"ws://127.0.0.1:{port}/ws"
        os.environ["LOCALRUN_DEVICE_ID"] = device_id
        os.environ["LOCALRUN_DEVICE_NAME"] = device_id.upper()
        os.environ["LOCALRUN_CONFIRM"] = "dangerous"
        replies = {"consent": True, "confirm": "once", **(answers or {})}
        cfg = toolhost_config.from_env()

        def local_channel(message):
            if message["t"] == "prompt":
                bridge.answer(message["id"], replies.get(message["kind"]))

        bridge = PromptBridge(local_channel, confirm=cfg.confirm)
        client = toolhost_client.ToolhostClient(cfg, host_version="parity-host", prompts=bridge)
        threading.Thread(target=client.run_forever, daemon=True).start()
        deadline = time.time() + 20
        while time.time() < deadline and not host.online_device(device_id):
            time.sleep(0.1)
        assert host.online_device(device_id) is not None, f"{device_id} never registered"
        return client

    client_a = make_client("parity-a")

    e = SimpleNamespace(host=host, api=api, ctx=ctx, port=port, home=home, settings=settings,
                        client_a=client_a, make_client=make_client)
    yield e

    client_a.stop()
    server.should_exit = True
    os.environ.clear()
    os.environ.update(saved_env)
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


def route(env, tool: str, args: dict, session: str, device: str | None = "parity-a",
          principal: str = OWNER) -> str:
    """One override-handler call exactly as model_tools would make it, in a turn whose client
    names *device* (None: a turn that names no device)."""
    def call():
        out = env.ctx.tools[tool]["handler"](args, task_id="parity", session_id=session)
        return out if isinstance(out, str) else json.dumps(out)

    if device is None:
        return call()
    with turn(device, principal):
        return call()


def http(env, path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{env.port}{path}", timeout=15) as r:
        return json.loads(r.read())


# ── P2: Terminal & Processes ────────────────────────────────────────────────


def test_terminal_exit_codes_and_stderr(env):
    """Plan P2: real shell execution, real exit status, stderr captured."""
    out = json.loads(route(env, "terminal", {"command": _py("import sys;print('to-err',file=sys.stderr);sys.exit(3)")},
                           "s-term-exit"))
    assert out["exit_code"] == 3
    assert "to-err" in (out.get("output") or "") + (out.get("error") or "")


def test_terminal_timeout_bounds_the_run(env):
    """Plan P2: a hung command is killed at its timeout, not left running."""
    started = time.time()
    out = json.loads(route(env, "terminal", {"command": _py("import time;time.sleep(60)"), "timeout": 1},
                           "s-term-timeout"))
    assert time.time() - started < 30
    assert out.get("exit_code") not in (0,) or out.get("error")


def test_background_process_lifecycle(env):
    """Plan P2: background start → poll → kill → gone, all routed to the device."""
    session = "s-proc-lifecycle"
    started = json.loads(route(env, "terminal", {"command": _py("import time;time.sleep(120)"), "background": True}, session))
    proc_id = started.get("session_id") or started.get("process_id")
    assert proc_id, f"background start returned no id: {started}"
    try:
        poll = json.loads(route(env, "process_manage", {"action": "poll", "session_id": proc_id}, session))
        assert poll.get("status") != "not_found", poll
    finally:
        route(env, "process_manage", {"action": "kill", "session_id": proc_id}, session)
    deadline = time.time() + 10
    while time.time() < deadline:
        poll = json.loads(route(env, "process_manage", {"action": "poll", "session_id": proc_id}, session))
        if poll.get("status") in ("not_found", "exited", "killed"):
            break
        time.sleep(0.2)
    assert poll.get("status") != "running"


# ── P2: File Operations ─────────────────────────────────────────────────────


def test_file_write_read_round_trip(env):
    session = "s-file-roundtrip"
    target = env.home / "parity" / "notes.txt"
    written = json.loads(route(env, "write_file", {"path": str(target), "content": "alpha parity line\n"}, session))
    assert written.get("verified") is True and written.get("bytes_written") == len("alpha parity line\n")
    assert "alpha parity line" in route(env, "read_file", {"path": str(target)}, session)


def test_search_files_finds_written_token(env):
    session = "s-file-search"
    target = env.home / "parity" / "needle.txt"
    route(env, "write_file", {"path": str(target), "content": "findme-88121\n"}, session)
    hits = route(env, "search_files", {"pattern": "findme-88121", "path": str(env.home / "parity")}, session)
    assert "findme-88121" in hits or "needle.txt" in hits


def test_huge_output_is_capped_not_leaked(env):
    """Plan P2/P3: oversized tool output is capped on the wire, not streamed whole."""
    out = route(env, "terminal", {"command": _py("print('x'*300000)")}, "s-file-cap")
    assert len(out) < 250_000
    assert "truncated" in out.lower() or "x" * 300000 not in out


# ── P3: Code Execution ──────────────────────────────────────────────────────


def test_execute_code_reuses_kernel_within_session(env):
    """Plan P3: execute_code runs on the device; the same session reuses the kernel."""
    session = "s-code-kernel"
    first = json.loads(route(env, "execute_code", {"code": "print(6 * 7)"}, session))
    assert first["status"] == "success" and "42" in first["output"]
    second = json.loads(route(env, "execute_code", {"code": "print('second')"}, session))
    assert "second" in second["output"]
    assert second["kernel"]["execution_count"] > first["kernel"]["execution_count"] or second["kernel"]["reused"]


def test_execute_code_denied_on_the_device_never_runs(env):
    """Every execute_code script asks the device's own user; a decline runs nothing."""
    client = env.make_client("parity-deny", answers={"consent": False})
    marker = env.home / "parity" / "denied.txt"
    try:
        out = route(env, "execute_code", {"code": f"open(r'{marker}','w').close()"}, "s-deny", device="parity-deny")
        assert not marker.exists(), out
        assert "the user did not allow execute_code" in out
    finally:
        client.stop()


# ── P4: Browser Automation + local prompts ─────────────────────────────────


def test_browser_exec_override_registered(env):
    assert "browser_exec" in env.ctx.tools


def test_vault_prompt_is_answered_on_the_local_channel(env):
    """Plan P4: a secret prompt raised on the device is answered by the Desktop that launched
    it; nothing about it reaches the gateway."""
    client = env.make_client("parity-prompt", answers={"secret": "master-password"})
    try:
        assert client.prompts.ask("secret", {"title": "Unlock vault", "detail": "d"}) == "master-password"
        assert all(e["device_id"] != "parity-prompt" for e in http(env, "/audit")["events"])
    finally:
        client.stop()


# ── P5: Computer Use ────────────────────────────────────────────────────────


def test_computer_use_override_registered(env):
    assert "computer_use" in env.ctx.tools


def test_computer_use_check_cli_reports_schema(env):
    """Plan P5 onboarding question, answered by the ToolHost itself in a sandboxed home."""
    import subprocess

    done = subprocess.run(
        [sys.executable, "-m", "toolhost", "computer-use", "check"],
        cwd=str(ROOT), env=dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT), str(PLUGIN_DIR)]),
                                HERMES_HOME=str(env.home / "sandbox")),
        capture_output=True, text=True, timeout=180, check=False)
    assert done.returncode == 0, done.stderr[-500:]
    report = json.loads(done.stdout)
    assert {"platform", "platform_supported", "installed", "ready"} <= set(report)


def test_browser_deps_check_cli_reports_schema(env):
    import subprocess

    done = subprocess.run(
        [sys.executable, "-m", "toolhost", "deps", "check"],
        cwd=str(ROOT), env=dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT), str(PLUGIN_DIR)]),
                                HERMES_HOME=str(env.home / "sandbox")),
        capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode in (0, 1), done.stderr[-500:]  # 1 = deps missing, still a valid answer
    report = json.loads(done.stdout)
    assert isinstance(report, dict) and report


# ── Routing & parity semantics ──────────────────────────────────────────────


def test_routed_result_is_clean_and_audited(env):
    """A labelled turn runs on its device: no gateway annotation, audit names the device."""
    before = len(env.host.audit(OWNER))
    out = route(env, "terminal", {"command": "echo routed-clean"}, "s-clean-audit")
    assert "[routed" not in out and "routed-clean" in out
    row = env.host.audit(OWNER)[before]
    assert row["kind"] == "tool" and row["ok"] is True and row["device_id"] == "parity-a"


def test_unlabelled_turn_falls_back_with_annotation_while_device_online(env):
    """Plan §fallback (default on): a turn that names no device runs on the gateway, told so —
    even though parity-a is online and just ran calls for labelled turns."""
    assert env.host.online_device("parity-a") is not None
    out = route(env, "terminal", {"command": "echo local-fallback"}, "s-unlabelled", device=None)
    assert "local-fallback" in out and "[routed: ran on gateway server" in out


def test_fallback_off_errors_instead_of_running_locally(env):
    """Plan §fallback (off): the model gets an error, never a silent server-side run."""
    env.settings["fallback_to_gateway"] = False
    try:
        out = route(env, "terminal", {"command": "echo must-not-run"}, "s-no-fallback", device=None)
        assert "must-not-run" not in out and "names no local device" in out
    finally:
        env.settings["fallback_to_gateway"] = True


def test_turn_label_moves_execution_to_the_named_device(env):
    """Plan P2 multi-device: the device each turn names is where it runs."""
    client_b = env.make_client("parity-b")
    try:
        before = len(env.host.audit(OWNER))
        out = route(env, "terminal", {"command": "echo on-b"}, "s-switch", device="parity-b")
        assert "on-b" in out and "[routed" not in out
        assert env.host.audit(OWNER)[before]["device_id"] == "parity-b"
    finally:
        client_b.stop()


def test_another_accounts_turn_never_reaches_the_device(env):
    marker = env.home / "parity" / "foreign.txt"
    marker.parent.mkdir(exist_ok=True)
    out = route(env, "terminal", {"command": _py(f"open(r'{marker}','w').close()")}, "s-foreign",
                principal="nous:https://portal:mallory")
    assert "different account" in json.loads(out)["error"] and not marker.exists()


def test_device_offline_fails_loud_for_labelled_turn(env):
    """A turn naming a device that dropped gets an error naming that device; the command runs
    neither on the gateway nor on the still-online parity-a."""
    client_b = env.make_client("parity-off")
    client_b.stop()
    deadline = time.time() + 15
    while time.time() < deadline and env.host.online_device("parity-off") is not None:
        time.sleep(0.2)
    assert env.host.online_device("parity-off") is None
    marker = env.home / "parity" / "after-drop.txt"
    marker.parent.mkdir(exist_ok=True)
    out = route(env, "terminal", {"command": _py(f"open(r'{marker}','w').close()")}, "s-offline", device="parity-off")
    assert "parity-off" in json.loads(out)["error"]
    assert not marker.exists()


def test_hello_reports_device_identity(env):
    """Plan P1/P7 handshake fields the Desktop UI and audit rely on."""
    devices = {d["device_id"]: d for d in http(env, "/devices")["devices"]}
    a = devices["parity-a"]
    assert a["name"] == "PARITY-A" and a["online"] is True
    assert a["platform"] == sys.platform and a["os"] and a["host_version"] == "parity-host"


def test_socket_without_valid_hello_is_closed(env):
    """The device boundary registers nothing before a well-formed hello."""
    import websockets

    async def _try() -> int:
        async with websockets.connect(f"ws://127.0.0.1:{env.port}/ws", open_timeout=10) as ws:
            await ws.send(json.dumps({"t": "hello", "device_id": "has spaces/and slashes"}))
            try:
                await ws.recv()
            except websockets.ConnectionClosed as exc:
                return exc.rcvd.code if exc.rcvd else -1
            return -1

    assert asyncio.run(_try()) == 4400
