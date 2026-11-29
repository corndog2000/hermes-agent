"""Real PluginManager startup: local-run must load and override under the deadline.

Regression for a silent failure: the plugin loader joins its deadline worker while holding
the module-namespace lock, so any heavy import inside ``register()`` deadlocks until
``plugins.load_timeout_seconds`` (default 10 s) and *every* registration is then ignored —
the gateway would run with plain built-in tools and no error. Runs the real
``discover_plugins()`` in a subprocess (fresh interpreter: sys.modules and the import lock
can't be reset in-process) and asserts every load order ends with all 12 overrides:

* warm    — ``model_tools`` imported before discovery → overrides land at load.
* cold    — nothing imported → ``register()`` returns instantly; the first session start
            (the agent loop has imported the built-ins by then) installs them.
* partial — only the file tools registered at discovery → those are overridden at load and
            the session start fills in the rest instead of leaving them on the gateway.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

SCRIPT = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {root!r})
    mode = {mode!r}
    if mode == "warm":
        import model_tools
    elif mode == "partial":
        import tools.registry, tools.file_tools

    from hermes_cli.plugins import discover_plugins, invoke_hook
    t0 = time.perf_counter()
    discover_plugins(force=True)
    load_secs = time.perf_counter() - t0

    import model_tools  # what the agent loop imports before a session starts
    invoke_hook("on_session_start", session_id="load-test", model="m", platform="cli")

    import tools.registry as tr
    names = ("terminal", "process_manage", "read_file", "write_file", "patch", "search_files",
             "execute_code", "browser_exec", "computer_use", "browser_dialog", "browser_vault", "browser_cdp")
    owners = {{n: getattr(tr.registry.get_entry(n), "handler", None) for n in names}}
    overridden = [n for n, h in owners.items() if h is not None and "local_run" in (h.__module__ or "")]
    print(f"RESULT load_secs={{load_secs:.1f}} overridden={{len(overridden)}}")
    assert load_secs < 9, f"plugin load hit the loader deadline: {{load_secs:.1f}}s"
    assert len(overridden) == len(names), f"only {{overridden}} overridden"
""")


def _run(tmp_path: Path, mode: str) -> str:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n"
        "    - local-run\n"
        "  entries:\n"
        "    local-run:\n"
        "      allow_tool_override: true\n"
        "      settings:\n"
        "        token: t\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-c", SCRIPT.format(root=str(ROOT), mode=mode)],
        capture_output=True, text=True, timeout=180,
        env={**__import__("os").environ, "HERMES_HOME": str(home)},
        cwd=str(ROOT),
        check=False,
    )
    assert proc.returncode == 0, f"loader run failed:\n{proc.stdout}\n{proc.stderr}"
    return proc.stdout + proc.stderr


@pytest.mark.parametrize("mode", ["warm", "cold", "partial"])
def test_plugin_loads_and_overrides_under_real_manager(tmp_path, mode):
    output = _run(tmp_path, mode)
    assert "load timed out" not in output, "loader reported a timeout"
    line = next(l for l in output.splitlines() if l.startswith("RESULT"))
    assert "overridden=12" in line, output
