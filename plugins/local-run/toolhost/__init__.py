"""ToolHost: the device-side half of the local-run plugin.

A headless Hermes runtime (typically spawned by the desktop app) that dials
out to the gateway over WebSocket and executes the built-in tools locally on
the gateway's behalf. No model calls, no gateway startup, no memory/skills
init — only the tool registry and its tool modules.

Run with ``python -m toolhost`` (PYTHONPATH must include the plugin directory
— for ``protocol.py`` — and the repository root).
"""
from __future__ import annotations

__version__ = "2.0.0"


def main() -> int:
    """Entry point; see :mod:`toolhost.__main__` for the env contract."""
    from .__main__ import main as _main
    return _main()


__all__ = ["__version__", "main"]
