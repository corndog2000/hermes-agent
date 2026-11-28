"""Real PluginManager startup: local-run must load and override under the deadline.

Regression for a silent failure: the plugin loader joins its deadline worker while holding
the module-namespace lock, so any heavy import inside ``register()`` deadlocks until
``plugins.load_timeout_seconds`` (default 10 s) and *every* registration is then ignored —
the gateway would run with plain built-in tools and no error. Runs the real
``discover_plugins()`` in a subprocess (fresh interpreter: sys.modules and the import lock
can't be reset in-process) and asserts both load orders:

* warm  — ``model_tools`` imported before discovery → overrides land synchronously.
* cold  — nothing imported → ``register()`` returns instantly and a bootstrap thread
          installs the overrides shortly after.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

SCRIPT = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, {root!r})
    if {warm!r}:
        import model_tools  # noqa: F401

    from hermes_cli.plugins import discover_plugins
    t0 = time.perf_counter()
    discover_plugins(force=True)
    load_secs = time.perf_counter() - t0

    import tools.registry as tr
    def owners():
        out = {{}}
        for name in ("terminal", "process_manage", "read_file", "write_file", "patch",
                     "search_files", "execute_code", "browser_exec", "computer_use",
                     "browser_dialog", "browser_vault", "browser_cdp"):
            entry = tr.registry.get_entry(name)
            out[name] = (entry.handler.__module__ or "") if entry else ""
        return out

    deadline = time.time() + 20
    owners_map = owners()
    while time.time() < deadline and not any("local_run" in m for m in owners_map.values()):
        time.sleep(0.2)
        owners_map = owners()

    overridden = [n for n, m in owners_map.items() if "local_run" in m]
    print(f"RESULT load_secs={{load_secs:.1f}} overridden={{len(overridden)}}")
    assert load_secs < 9, f"plugin load hit the loader deadline: {{load_secs:.1f}}s"
    assert len(overridden) == 12, f"only {{len(overridden)}} overrides installed: {{owners_map}}"
""")


def _run(tmp_path: Path, warm: bool) -> str:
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
        [sys.executable, "-c", SCRIPT.format(root=str(ROOT), warm=warm)],
        capture_output=True, text=True, timeout=180,
        env={**__import__("os").environ, "HERMES_HOME": str(home)},
        cwd=str(ROOT),
        check=False,
    )
    assert proc.returncode == 0, f"loader run failed:\n{proc.stdout}\n{proc.stderr}"
    return proc.stdout + proc.stderr


@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cold"])
def test_plugin_loads_and_overrides_under_real_manager(tmp_path, warm):
    output = _run(tmp_path, warm)
    assert "load timed out" not in output, "loader reported a timeout"
    line = next(l for l in output.splitlines() if l.startswith("RESULT"))
    assert "overridden=12" in line, output
