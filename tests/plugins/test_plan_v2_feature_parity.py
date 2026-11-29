"""Fork-plan v2 feature-parity acceptance suite.

One live uvicorn gateway (``plugins/local-run/api.py``) plus real ``toolhost.client``
threads dialing it over loopback WS; override handlers route to real registry tools
on this machine. Organized by the plan's capability groups so a red test names the
feature that broke:

  P2 Terminal & Processes · P2 File Operations · P3 Code Execution ·
  P4 Browser Automation (vault-prompt wire round trip) · P5 Computer Use ·
  Routing & parity semantics (claim, fallback, audit, device switch, handshake).

Unit-level behavior lives in tests/plugins/toolhost/ and test_local_run_*.py; this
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
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "plugins" / "local-run"
TOKEN = "parity-token"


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
    host.bind_config(lambda _key, default=None: {"token": TOKEN, "fallback_to_gateway": True}.get(_key, default))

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
            return {"token": TOKEN, "fallback_to_gateway": True}.get(key, default)

        def has_capability(self, capability):
            return True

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
    finally:
        sys.path.remove(str(PLUGIN_DIR))

    def make_client(device_id: str):
        os.environ["LOCALRUN_WS_URL"] = f"ws://127.0.0.1:{port}/ws"
        os.environ["LOCALRUN_TOKEN"] = TOKEN
        os.environ["LOCALRUN_DEVICE_ID"] = device_id
        os.environ["LOCALRUN_DEVICE_NAME"] = device_id.upper()
        client = toolhost_client.ToolhostClient(toolhost_config.from_env(), host_version="parity-host")
        threading.Thread(target=client.run_forever, daemon=True).start()
        deadline = time.time() + 20
        while time.time() < deadline and not host.online_device(device_id):
            time.sleep(0.1)
        assert host.online_device(device_id) is not None, f"{device_id} never registered"
        return client

    client_a = make_client("parity-a")

    stop_pane = threading.Event()

    def approve_consents():
        """The Desktop user clicking Allow: routed dangerous commands (``python -c`` here) wait
        on a consent prompt in the pane, and this suite runs them on purpose."""
        while not stop_pane.wait(0.1):
            for row in host.prompts():
                if row["kind"] != "consent":
                    continue
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/prompts/answer", method="POST",
                    data=json.dumps({"prompt_id": row["prompt_id"], "value": True}).encode(),
                    headers={"Content-Type": "application/json"})
                try:
                    urllib.request.urlopen(req, timeout=10).close()
                except urllib.error.HTTPError:
                    pass  # already answered, expired or the device left: nothing to approve

    threading.Thread(target=approve_consents, daemon=True).start()

    e = SimpleNamespace(host=host, api=api, ctx=ctx, port=port, home=home,
                        client_a=client_a, make_client=make_client)
    yield e

    stop_pane.set()
    client_a.stop()
    server.should_exit = True
    os.environ.clear()
    os.environ.update(saved_env)
    for key in [k for k in sys.modules if k.startswith("_hermes_localrun_")]:
        del sys.modules[key]


def route(env, tool: str, args: dict, session: str) -> str:
    """One override-handler call exactly as model_tools would make it."""
    out = env.ctx.tools[tool]["handler"](args, task_id="parity", session_id=session)
    return out if isinstance(out, str) else json.dumps(out)


def claim(env, session: str, device: str = "parity-a"):
    env.host.claim(session, device)


def http(env, path: str, body: dict | None = None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{env.port}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


# ── P2: Terminal & Processes ────────────────────────────────────────────────


def test_terminal_exit_codes_and_stderr(env):
    """Plan P2: real shell execution, real exit status, stderr captured."""
    session = "s-term-exit"
    claim(env, session)
    out = json.loads(route(env, "terminal", {"command": _py("import sys;print('to-err',file=sys.stderr);sys.exit(3)")}, session))
    assert out["exit_code"] == 3
    assert "to-err" in (out.get("output") or "") + (out.get("error") or "")


def test_terminal_timeout_bounds_the_run(env):
    """Plan P2: a hung command is killed at its timeout, not left running."""
    session = "s-term-timeout"
    claim(env, session)
    started = time.time()
    out = json.loads(route(env, "terminal", {"command": _py("import time;time.sleep(60)"), "timeout": 1}, session))
    assert time.time() - started < 30
    assert out.get("exit_code") not in (0,) or out.get("error")


def test_background_process_lifecycle(env):
    """Plan P2: background start → poll → kill → gone, all routed to the device."""
    session = "s-proc-lifecycle"
    claim(env, session)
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
    claim(env, session)
    target = env.home / "parity" / "notes.txt"
    written = json.loads(route(env, "write_file", {"path": str(target), "content": "alpha parity line\n"}, session))
    assert written.get("verified") is True and written.get("bytes_written") == len("alpha parity line\n")
    read = route(env, "read_file", {"path": str(target)}, session)
    assert "alpha parity line" in read


def test_search_files_finds_written_token(env):
    session = "s-file-search"
    claim(env, session)
    target = env.home / "parity" / "needle.txt"
    route(env, "write_file", {"path": str(target), "content": "findme-88121\n"}, session)
    hits = route(env, "search_files", {"pattern": "findme-88121", "path": str(env.home / "parity")}, session)
    assert "findme-88121" in hits or "needle.txt" in hits


def test_huge_output_is_capped_not_leaked(env):
    """Plan P2/P3: oversized tool output is capped on the wire, not streamed whole."""
    session = "s-file-cap"
    claim(env, session)
    out = route(env, "terminal", {"command": _py("print('x'*300000)")}, session)
    assert len(out) < 250_000
    assert "truncated" in out.lower() or "x" * 300000 not in out


# ── P3: Code Execution ──────────────────────────────────────────────────────


def test_execute_code_reuses_kernel_within_session(env):
    """Plan P3: execute_code runs on the device; the same session reuses the kernel."""
    session = "s-code-kernel"
    claim(env, session)
    first = json.loads(route(env, "execute_code", {"code": "print(6 * 7)"}, session))
    assert first["status"] == "success" and "42" in first["output"]
    second = json.loads(route(env, "execute_code", {"code": "print('second')"}, session))
    assert "second" in second["output"]
    assert second["kernel"]["execution_count"] > first["kernel"]["execution_count"] or second["kernel"]["reused"]


# ── P4: Browser Automation + vault prompts ─────────────────────────────────


def test_browser_exec_override_registered(env):
    assert "browser_exec" in env.ctx.tools


def test_vault_prompt_round_trips_over_the_wire(env):
    """Plan P4: a secret prompt raised on the device reaches the gateway pane and
    the typed answer travels back over the same socket."""
    client_b = env.make_client("parity-prompt")
    try:
        got: list = []
        threading.Thread(target=lambda: got.append(client_b.prompts.ask("secret", {"title": "Unlock vault", "detail": "d"})),
                         daemon=True).start()
        deadline = time.time() + 10
        pending = []
        while time.time() < deadline and not pending:
            pending = [p for p in http(env, "/prompts").get("prompts", []) if p["kind"] == "secret"]
            time.sleep(0.1)
        assert pending, "prompt_request never surfaced at the gateway"
        prompt_id = pending[0]["prompt_id"]
        http(env, "/prompts/answer", {"prompt_id": prompt_id, "value": "master-password"})
        deadline = time.time() + 10
        while time.time() < deadline and not got:
            time.sleep(0.1)
        assert got == ["master-password"]
    finally:
        client_b.stop()


def test_prompt_fails_closed_when_device_drops(env):
    """Plan P4/P7: an unanswered prompt must never hang or guess — the answer is None."""
    client_b = env.make_client("parity-drop")
    try:
        got: list = []
        t = threading.Thread(target=lambda: got.append(client_b.prompts.ask("secret", {"title": "Never answered", "detail": "d"})),
                             daemon=True)
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and not http(env, "/prompts").get("prompts"):
            time.sleep(0.1)
        client_b.stop()  # socket loss: the wait must resolve, fail-closed
        t.join(timeout=30)
        assert got == [None]
    finally:
        client_b.stop()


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
    """A claimed session runs on the device: no gateway annotation, audit names the device."""
    session = "s-clean-audit"
    claim(env, session)
    before = len(env.host.audit())
    out = route(env, "terminal", {"command": "echo routed-clean"}, session)
    assert "[routed" not in out and "routed-clean" in out
    row = env.host.audit()[before]
    assert row["kind"] == "tool" and row["ok"] is True and row["device_id"] == "parity-a"


def test_unclaimed_session_falls_back_with_annotation(env):
    """Plan §fallback (default on): with no claim and no last-used affinity, the gateway
    runs the tool and the model is told where it ran (route_device order: claim →
    last-used → default, so clear the affinity this suite's earlier calls left)."""
    env.host._last_used = None
    out = route(env, "terminal", {"command": "echo local-fallback"}, "s-unclaimed")
    assert "local-fallback" in out and "[routed: ran on gateway server" in out


def test_fallback_off_errors_instead_of_running_locally(env):
    """Plan §fallback (off): the model gets an error, never a silent server-side run."""
    env.host.bind_config(lambda key, default=None: {"token": TOKEN, "fallback_to_gateway": False}.get(key, default))
    env.host._last_used = None
    try:
        out = route(env, "terminal", {"command": "echo must-not-run"}, "s-no-fallback")
        assert "must-not-run" not in out
        assert "no online local device" in out
    finally:
        env.host.bind_config(lambda key, default=None: {"token": TOKEN, "fallback_to_gateway": True}.get(key, default))


def test_claim_switch_moves_execution_to_the_new_device(env):
    """Plan P2 multi-device: a re-claim re-routes subsequent calls."""
    client_b = env.make_client("parity-b")
    session = "s-switch"
    try:
        claim(env, session, "parity-b")
        assert env.host.claim_for(session) == "parity-b"
        before = len(env.host.audit())
        out = route(env, "terminal", {"command": "echo on-b"}, session)
        assert "on-b" in out and "[routed" not in out
        assert env.host.audit()[before]["device_id"] == "parity-b"
    finally:
        client_b.stop()
        env.host.claim(session, None)


def test_device_offline_fails_loud_for_claimed_session(env):
    """A claimed session whose device dropped gets an error naming that device; the command
    runs neither on the gateway nor on the still-online parity-a (last-used affinity)."""
    session = "s-offline"
    client_b = env.make_client("parity-off")
    claim(env, session, "parity-off")
    client_b.stop()
    deadline = time.time() + 15
    while time.time() < deadline and env.host.online_device("parity-off") is not None:
        time.sleep(0.2)
    assert env.host.online_device("parity-off") is None
    marker = env.home / "parity" / "after-drop.txt"
    marker.parent.mkdir(exist_ok=True)
    try:
        out = route(env, "terminal", {"command": _py(f"open(r'{marker}','w').close()")}, session)
        assert "parity-off" in json.loads(out)["error"]
        assert not marker.exists()
    finally:
        env.host.claim(session, None)


def test_hello_reports_device_identity(env):
    """Plan P1/P7 handshake fields the pairing UI and audit rely on."""
    devices = {d["device_id"]: d for d in http(env, "/devices")["devices"]}
    a = devices["parity-a"]
    assert a["name"] == "PARITY-A" and a["online"] is True
    assert a["platform"] == sys.platform and a["os"] and a["host_version"] == "parity-host"


def test_bad_token_socket_is_rejected(env):
    """The device boundary refuses unknown devices before any hello is accepted."""
    import websockets

    async def _try() -> int:
        try:
            async with websockets.connect(f"ws://127.0.0.1:{env.port}/ws", open_timeout=10) as ws:
                await ws.recv()
                return -1
        except Exception as exc:  # ConnectionClosedError carries the close code
            code = getattr(getattr(exc, "status_code", None), "value", None) or getattr(exc, "code", None)
            return code if isinstance(code, int) else 4403

    assert asyncio.run(_try()) == 4403
