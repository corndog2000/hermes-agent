"""Backend entry for ``local-run`` under the dashboard-plugin contract.

The web server imports backend APIs only from ``<plugin>/dashboard/`` (validated relative
path inside the dashboard dir, GHSA-mcfc-hp25-cjv7), so this shim loads the real router from
the plugin root's ``api.py`` — which pins its siblings (host/protocol/bus) under the shared
``_hermes_localrun_*`` sys.modules keys — and re-exports its ``router`` unchanged.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_api_path = Path(__file__).resolve().parent.parent / "api.py"
_spec = importlib.util.spec_from_file_location("_hermes_localrun_dashboard_api", _api_path)
if _spec is None or _spec.loader is None:
    raise ImportError(f"local-run: cannot load dashboard api shim for {_api_path}")
_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _module
try:
    _spec.loader.exec_module(_module)
except BaseException:
    sys.modules.pop(_spec.name, None)
    raise

router = _module.router
