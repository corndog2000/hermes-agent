"""The packaged Desktop's ToolHost imports from the payload snapshot (plan P6).

The packaged Desktop runs ``python -m toolhost`` from the payload's own tree:
electron/toolhost-runtime.ts puts the payload's core on PYTHONPATH and then
``<payload.repoDir>/plugins/local-run``. The payload's repoDir is a ``git archive`` snapshot
(``scripts/bundles/payload.snapshot`` with ``INERT_SNAPSHOT_DIRS``), so a plugin tree the
snapshot drops, or a toolhost module left untracked, only fails once an installer ships.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from scripts.bundles.payload import INERT_SNAPSHOT_DIRS, snapshot

ROOT = Path(__file__).resolve().parents[2]

PROBE = """
import sys
from pathlib import Path
import toolhost.client, toolhost.dispatch, tools.registry
payload = Path(sys.argv[1]).resolve()
for module in (toolhost.client, tools.registry):
    assert Path(module.__file__).resolve().is_relative_to(payload), module.__file__
"""


def test_toolhost_imports_from_the_payload_snapshot(tmp_path):
    payload = tmp_path / "agent"
    snapshot(ROOT, "HEAD", payload, exclude=INERT_SNAPSHOT_DIRS)
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join([str(payload), str(payload / "plugins" / "local-run")]),
           "HERMES_HOME": str(tmp_path / "home")}
    done = subprocess.run([sys.executable, "-c", PROBE, str(payload)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=180, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
