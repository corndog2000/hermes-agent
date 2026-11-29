"""``python -m toolhost`` — env config → ToolhostClient → serve forever.

Environment (set per spawn by Hermes Desktop): ``LOCALRUN_WS_URL`` (required;
wss:// or https://, cleartext only to a loopback host), ``LOCALRUN_WS_HEADERS``
(JSON object of the primary connection's handshake headers),
``LOCALRUN_WS_TICKET`` (optional single-use WS ticket, sent as a subprotocol),
``LOCALRUN_DEVICE_ID`` (else persisted under the state dir),
``LOCALRUN_DEVICE_NAME`` (else the hostname), ``LOCALRUN_TRANSPORT`` (ws | poll
| auto, default auto), ``LOCALRUN_CONFIRM`` (dangerous | changes | all, default
changes: which calls ask this machine's user first) and ``LOCALRUN_PROMPT_NONCE``
(32 hex chars: opens the local prompt channel on stdin/stdout; without it every
prompt is declined). The credential-bearing variables and the nonce are removed
from the environment once read, so tool children never inherit them.
SIGTERM/SIGINT stop the client gracefully (close the socket, shut the worker
pool down, exit 0).

Subcommands: ``deps check|install`` (browser dependencies) and
``computer-use check|install|grant`` (Computer-Use onboarding) answer the
Desktop's setup questions on this machine and exit without dialing.
"""
from __future__ import annotations

import logging
import signal
import sys
from typing import Any, Optional, TextIO

logger = logging.getLogger("toolhost")


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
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

    state: dict[str, Any] = {"client": None, "prompts": None, "stop": False}

    def _handle_signal(signum: int, _frame) -> None:
        # Signal handlers run on the main thread between bytecodes; stop() is
        # thread-safe and wakes the reconnect sleep, so this cannot deadlock
        # against the event loop we are currently blocked in. The flag covers a
        # signal that lands before a client exists (tool imports take seconds).
        logger.info("received signal %s; stopping", signum)
        state["stop"] = True
        client = state["client"]
        if client is not None:
            client.stop()

    previous = {sig: signal.signal(sig, _handle_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        return _serve(state)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _serve(state: dict[str, Any]) -> int:
    from .channel import isolate_stdio, pop_nonce
    from .client import AUTH_EXIT_CODE
    from .config import ConfigError, from_env, log_config, scrub_secret_env
    from .dispatch import disable_plugin_loading

    nonce = pop_nonce()
    # With a local channel, stdout carries channel lines only: take the real stdio before any
    # import can print, and give fds 0/1 to the null device and stderr.
    streams = isolate_stdio() if nonce is not None else None
    # Kill plugin loading before anything can lazily discover: the ToolHost executes
    # built-in tools only (see dispatch.disable_plugin_loading for why).
    disable_plugin_loading()

    try:
        config = from_env()
    except ConfigError as exc:
        print(f"toolhost: {exc}", file=sys.stderr)
        return 2
    finally:
        scrub_secret_env()
    log_config(config)
    state["prompts"] = _prompt_bridge(nonce, streams, config.confirm)
    _recover_processes()

    exit_code = _run_client(config, "poll" if config.transport == "poll" else "ws", state)
    if exit_code is not None:
        return exit_code
    if config.transport != "auto":
        return AUTH_EXIT_CODE
    # The WS upgrade was refused — the exact failure the plan §2 fallback exists for
    # (a reverse proxy that rejects upgrades; long-poll rides plain HTTPS, which
    # demonstrably passes). Same auth headers, no WS involvement.
    print("toolhost: WS handshake refused; falling back to HTTPS long-poll transport",
          file=sys.stderr)
    try:
        exit_code = _run_client(config, "poll", state)
    except ImportError as exc:  # payload python without httpx
        print(f"toolhost: poll transport unavailable ({exc}); keeping WS refusal exit",
              file=sys.stderr)
        exit_code = None
    return AUTH_EXIT_CODE if exit_code is None else exit_code


def _prompt_bridge(nonce: Optional[str], streams: Optional[tuple[TextIO, TextIO]], confirm: str):
    """The device's prompt bridge, on the Desktop's local channel when this spawn has one."""
    from .channel import LocalChannel
    from .prompts import PromptBridge

    if nonce is None or streams is None:
        print("toolhost: no local prompt channel; every prompt will be declined", file=sys.stderr)
        return PromptBridge(None, confirm=confirm)
    reader, writer = streams
    channel = LocalChannel(nonce, writer, reader)
    bridge = PromptBridge(channel.send, confirm=confirm)
    channel.start(bridge.answer, bridge.fail_all)
    return bridge


def _run_client(config, kind: str, state: dict[str, Any]) -> Optional[int]:
    """Serve on one transport; the exit code, or None when the WS upgrade was refused."""
    from . import __version__
    from .client import AUTH_EXIT_CODE, AuthRejected, HandshakeRefused, ToolhostClient

    if state["stop"]:
        return 0
    if kind == "poll":
        from .poll_client import PollClient
        client = PollClient(config, prompts=state["prompts"], host_version=__version__)
    else:
        client = ToolhostClient(config, prompts=state["prompts"], host_version=__version__)
    state["client"] = client
    if state["stop"]:  # the signal landed while the client was being built
        return 0
    try:
        client.run_forever()
    except AuthRejected as exc:
        # An auth refusal cannot be retried with this spawn's credential (a remote
        # ticket is single-use). EX_TEMPFAIL tells the Desktop supervisor this was
        # an unexpected exit: it respawns, and the fresh spawn evaluates the
        # LOCALRUN_* bridge again (fresh ticket).
        print(f"toolhost: {exc}", file=sys.stderr)
        return None if isinstance(exc, HandshakeRefused) else AUTH_EXIT_CODE
    return 0


def _recover_processes() -> None:
    """Re-adopt background processes an earlier ToolHost child left running (their
    checkpoint lives under HERMES_HOME), so the first ``hello`` declares them and
    ``process_manage`` still reaches them, as the gateway does at startup. With a
    ticket every dropped socket ends the child, so this runs on every respawn."""
    from tools.process_registry import process_registry

    try:
        recovered = process_registry.recover_from_checkpoint()
    except Exception as exc:  # recovery is best-effort; serving tools is not
        logger.warning("process checkpoint recovery failed: %s", exc, exc_info=True)
        return
    if recovered:
        logger.info("recovered %d background process(es) from the checkpoint", recovered)


if __name__ == "__main__":
    raise SystemExit(main())
