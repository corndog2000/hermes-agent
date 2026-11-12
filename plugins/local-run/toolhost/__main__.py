"""``python -m toolhost`` — env config → ToolhostClient → serve forever.

Environment: ``LOCALRUN_WS_URL`` (required), ``LOCALRUN_TOKEN`` (secret),
``LOCALRUN_DEVICE_ID`` (else persisted under the state dir),
``LOCALRUN_DEVICE_NAME`` (else the hostname). SIGTERM/SIGINT stop the client
gracefully (close the socket, shut the worker pool down, exit 0).
"""
from __future__ import annotations

import logging
import signal
import sys
from typing import Optional

logger = logging.getLogger("toolhost")


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    # ``python -m toolhost deps check|install`` answers the Desktop onboarding UI's
    # browser-dependency questions on this machine and exits; it never dials the gateway.
    if argv and argv[0] == "deps":
        from .browser_deps import run as run_deps
        return run_deps(argv[1:])

    # ``python -m toolhost computer-use check|install|grant`` — the P5 Computer-Use
    # onboarding surface (cua-driver readiness/install + macOS TCC grants), same pattern.
    if argv and argv[0] == "computer-use":
        from .computer_use_deps import run as run_computer_use
        return run_computer_use(argv[1:])

    from . import __version__
    from .client import ToolhostClient
    from .config import ConfigError, from_env, log_config

    try:
        config = from_env()
    except ConfigError as exc:
        print(f"toolhost: {exc}", file=sys.stderr)
        return 2
    log_config(config)

    client = ToolhostClient(config, host_version=__version__)

    def _handle_signal(signum: int, _frame) -> None:
        # Signal handlers run on the main thread between bytecodes; stop() is
        # thread-safe and wakes the reconnect sleep, so this cannot deadlock
        # against the event loop we are currently blocked in.
        logger.info("received signal %s; stopping", signum)
        client.stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _handle_signal)

    client.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
