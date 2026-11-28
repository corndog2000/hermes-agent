"""``python -m toolhost`` — env config → ToolhostClient → serve forever.

Environment: ``LOCALRUN_WS_URL`` (required), ``LOCALRUN_TOKEN`` (secret),
``LOCALRUN_DEVICE_ID`` (else persisted under the state dir),
``LOCALRUN_DEVICE_NAME`` (else the hostname), ``LOCALRUN_WS_HEADERS``
(JSON object of extra handshake headers from the app's remote connection).
SIGTERM/SIGINT stop the client gracefully (close the socket, shut the worker
pool down, exit 0).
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
    from .client import AUTH_EXIT_CODE, AuthRejected, ToolhostClient
    from .config import ConfigError, from_env, log_config
    from .dispatch import disable_plugin_loading

    # Kill plugin loading before anything can lazily discover: the ToolHost executes
    # built-in tools only (see dispatch.disable_plugin_loading for why).
    disable_plugin_loading()

    try:
        config = from_env()
    except ConfigError as exc:
        print(f"toolhost: {exc}", file=sys.stderr)
        return 2
    log_config(config)

    def _build_client(kind: str):
        if kind == "poll":
            from .poll_client import PollClient
            return PollClient(config, host_version=__version__)
        return ToolhostClient(config, host_version=__version__)

    holder: dict = {"client": None}

    def _handle_signal(signum: int, _frame) -> None:
        # Signal handlers run on the main thread between bytecodes; stop() is
        # thread-safe and wakes the reconnect sleep, so this cannot deadlock
        # against the event loop we are currently blocked in.
        client = holder["client"]
        if client is not None:
            logger.info("received signal %s; stopping", signum)
            client.stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _handle_signal)

    def _run_client(kind: str) -> int:
        # Built here (not earlier): run_forever() configures logging first, and
        # the signal handler needs the instance this call actually runs.
        client = _build_client("poll" if kind == "poll" else "ws")
        holder["client"] = client
        try:
            client.run_forever()
        except AuthRejected as exc:
            # An auth refusal cannot be retried with this spawn's credential (a
            # remote ticket is single-use). EX_TEMPFAIL tells the Desktop
            # supervisor this was an unexpected exit: it respawns, and the fresh
            # spawn evaluates the LOCALRUN_* bridge again (fresh ticket).
            print(f"toolhost: {exc}", file=sys.stderr)
            return AUTH_EXIT_CODE
        return 0

    exit_code = _run_client(config.transport)
    if exit_code == AUTH_EXIT_CODE and config.transport == "auto":
        # The WS dial was refused — the exact failure the plan §2 fallback exists
        # for (a reverse proxy that rejects upgrades; long-poll rides plain HTTPS,
        # which demonstrably passes). Same auth headers, no WS involvement.
        print("toolhost: WS handshake refused; falling back to HTTPS long-poll transport",
              file=sys.stderr)
        try:
            exit_code = _run_client("poll")
        except ImportError as exc:  # payload python without httpx
            print(f"toolhost: poll transport unavailable ({exc}); keeping WS refusal exit",
                  file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
